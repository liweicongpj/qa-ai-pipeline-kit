"""每一步都能直接调模型：网页、钩子、Jenkins 触发的时候旁边没有 AI 工具，全靠框架自己干。

一步的过程：
1. 拼资料：按步骤把要用的东西放进提示词（需求、知识库相关页、检索到的原文、配置表、现有文件……）
2. 边查边写：支持工具的模型（Claude、OpenAI 兼容接口）可以调只读的查资料工具（检索、找表查表、查缺陷、读文件）
3. 收结果：单个文件的步骤直接收正文；要改多个文件的步骤按“文件块”格式收，只许写这一步该写的文件
4. 检查：测试点能不能解析、知识库格式检查有没有新问题、用例代码能不能被 pytest 收集……
   检查不过就把问题发回去让模型改（最多 repair_rounds 轮）
5. 出错重试：限流、断网这类临时故障等一会儿重试；还不行换 stage_models 里配的下一个模型

人工关口不变：结果都停在待人审的状态——知识库改动不自动提交、测试点和需求变更要人审、用例清单要人确认。
"""
from __future__ import annotations

import contextlib
import fnmatch
import io
import json
import os
import py_compile
import re
import sys
import time
from pathlib import Path

import qa_models

from .common import PART, QaError, bigrams, fit_parts, md_cells, md_sep, now_iso, out, qa_cmd, read, render, run, stamp, strip_fence, sub_env, today, write
from .workspace import Ws, run_hook, ws_from_args
from .corpus import LINK_PAGE, all_links, in_req_dir, index_path, link_page_rows, open_index, req_excluded, retrieved_context
from .wiki import OBSOLETE, coupling_gaps, coupling_text, module_catalog, obsolete_bad_rows, wiki_check
from .reqs import coverage_problems, make_review, parse_points, pending_change
from .prompts import PROMPTS, TOOL_ONLY, StepSkip, prompt_values
from .gen import build_req_prompt, build_triage_prompt, log_call, usage_line, wiki_context
from .ingest import redact_text
from .autotest import FIXABLE
from . import clarify, coverage

GEN_DEFAULTS = {"retries": 2, "retry_wait": 5, "repair_rounds": 2, "max_tool_turns": 10, "tool_chars": 12000, "step_timeout": 1800}
WIKI_ALLOW, WIKI_DENY = ["wiki/*.md"], ["wiki/log.md"]
XREF_ALLOW = ["wiki/耦合关系.md", "wiki/risks/*.md", "wiki/过时资料.md", "wiki/配置关联.md"]
STEPS = {
    # mode：single = 模型输出就是那一个文件的正文；files = 按文件块输出，可以改多个文件
    "clarify": {"mode": "single", "title": "列待确认问题（需求澄清）"},
    "testpoints": {"mode": "single", "title": "生成测试点"},
    "triage": {"mode": "single", "title": "失败归因"},
    "compare": {"mode": "single", "title": "版本对比的差异归因"},
    "wiki-lint": {"mode": "single", "title": "知识库内容检查"},
    "wiki-build": {"mode": "files", "title": "整理知识库", "allow": lambda v: XREF_ALLOW if v.get("xref") else WIKI_ALLOW, "deny": WIKI_DENY},
    "wiki-update": {"mode": "files", "title": "按资料变化更新知识库", "allow": WIKI_ALLOW, "deny": WIKI_DENY},
    # may_be_empty：模型可以判断“没有要改的”，只写说明不输出文件
    "wiki-merge": {"mode": "files", "title": "定稿需求的新规则并进知识库", "allow": WIKI_ALLOW, "deny": WIKI_DENY, "may_be_empty": True},
    "feedback": {"mode": "files", "title": "漏测回流进知识库", "allow": WIKI_ALLOW, "deny": WIKI_DENY},
    "req-change": {"mode": "files", "title": "需求变更：测试点变更和回归", "allow": lambda v: [f"{v['change_dir']}/测试点变更.md"]},
    "cfg-check": {"mode": "files", "title": "配置出来后校对测试点和用例", "allow": lambda v: [f"{v['req_dir']}/最终测试点.md", "autotest/*.py"],
                  "deny": ["autotest/conftest.py"]},
    "api-doc": {"mode": "files", "title": "对照代码补全接口文档", "allow": lambda v: [f"{v['api_dir']}/接口补充_AI.md"]},
    "tests-plan": {"mode": "files", "title": "设计接口用例清单", "allow": ["autotest/用例清单.md", "autotest/组合因素.md"]},
    # 用例目录里的共用模块、测试自己的工具（造数据脚本、生成操作日志……）都能写；被测项目的代码不能改
    "tests-write": {"mode": "files", "title": "写接口用例代码", "allow": lambda v: [f"{v['tests_dir']}/*.py", "autotest/invariants.py", "autotest/tools/*"]},
    "tests-fix": {"mode": "files", "title": "按运行报错修接口用例", "allow": lambda v: [f"{v['tests_dir']}/*.py", "autotest/invariants.py", "autotest/tools/*"]},
}
assert set(STEPS) == set(PROMPTS) - set(TOOL_ONLY)

TOOLS = [
    {"name": "search", "description": "在资料索引里检索：策划文档、以前做过的需求和最终测试点（kind=doc，默认）、配置表（config）、历史缺陷（defect）。"
                                      "返回最相关的段落；标着“已过时”的句子不要用。",
     "schema": {"type": "object", "properties": {"query": {"type": "string", "description": "关键词或一句话"},
                                                 "kind": {"type": "string", "enum": ["doc", "config", "defect", "all"]}}, "required": ["query"]}},
    {"name": "cfg_find", "description": "按意思找配置表：返回表名、字段和表的注释。",
     "schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "cfg_show", "description": "精确查配置表的行。where 每条写成 字段=值；表大时一定要加条件。"
                                        "结尾会列出框架按取值自动认出的关联（这张表哪个字段对应哪张表的哪个字段，高 = 值全对上、名字也对得上，中 = 要核对）；"
                                        "expand=1 把这些行引用到的其他表的行一起带出来（只顺着“高”的），2 再往下一层。",
     "schema": {"type": "object", "properties": {"table": {"type": "string", "description": "表名，用 cfg_find 查到的"},
                                                 "where": {"type": "array", "items": {"type": "string"}},
                                                 "cols": {"type": "string", "description": "只要这些字段，逗号分隔"},
                                                 "limit": {"type": "integer"},
                                                 "expand": {"type": "integer", "description": "连带查关联表的层数，0～2"}}, "required": ["table"]}},
    {"name": "cfg_links", "description": "列出一张配置表和别的表的关联（引用了谁、被谁引用，带可信度和依据）。整理“配置在哪些表、表之间怎么关联”时先查这个。",
     "schema": {"type": "object", "properties": {"table": {"type": "string"}}, "required": ["table"]}},
    {"name": "history_find", "description": "查历史缺陷（缺陷系统导出的和本工作区登记的）。",
     "schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_doc", "description": "按文件名读资料索引里某份文档的全文（Word、PDF、网页都已经转成文字）。",
     "schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "read_file", "description": "读工作区里的文件：知识库页（wiki/…）、需求和测试点（reqs/…）、用例代码和接口文档（autotest/…）。路径相对工作区。",
     "schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
]
# 完整代码权限（access source）时才给：只读，限在 qa.config.json 的 source_paths 里
SOURCE_TOOLS = [
    {"name": "source_grep", "description": "在被测项目的代码里搜关键词（不分大小写），返回“文件:行号: 那一行”。"
                                           "核对规则、找某个配置字段在代码里怎么用（比如搜字段名 unlockMain、表名 legend）时用。",
     "schema": {"type": "object", "properties": {"query": {"type": "string"},
                                                 "glob": {"type": "string", "description": "只搜这些文件，比如 *.ts、cloud/**/*.ts"}},
                "required": ["query"]}},
    {"name": "source_read", "description": "读被测项目的代码文件（路径照 source_grep 返回的写），可以只读一段行。",
     "schema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer", "description": "从第几行开始，默认 1"},
                                                 "lines": {"type": "integer", "description": "读多少行，默认 200，最多 400"}},
                "required": ["path"]}},
]
# 要搜的代码后缀：漏一种，模型就会以为那些文件“不存在”（以前漏了 .mts，模型说造数据的脚本不在仓库里）
CODE_EXT = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".py", ".cs", ".lua", ".java", ".kt", ".kts",
            ".scala", ".groovy", ".gradle", ".go", ".dart", ".cpp", ".cc", ".c", ".h", ".hpp", ".php", ".rb", ".rs", ".swift", ".m", ".mm",
            ".gd", ".sh", ".ps1", ".bat", ".json", ".yaml", ".yml", ".toml", ".ini", ".xml", ".proto", ".sql", ".md"}
CODE_SKIP = {".git", ".svn", "node_modules", "__pycache__", ".qa", "dist", "build", "library", "temp", "out", ".next", "coverage",
             "venv", ".venv", "bin", "obj", "Library", "Temp", "Logs"}
# 代码内容会发给模型：隐藏文件（.env 等）和像密钥的文件不读，读出来的内容再脱敏一遍
SECRET_NAME = re.compile(r"(^|[._-])(secrets?|credentials?|passwords?|passwd|private[_-]?key|tokens?)([._-]|$)"
                         r"|\.(pem|key|p12|pfx|keystore|jks)$|^id_rsa", re.I)
BLOCK_RE = re.compile(r"^=====\s*文件[：:]\s*(.+?)\s*=====[ \t]*\n(.*?)\n=====\s*文件结束\s*=====[ \t]*$", re.M | re.S)
# 改表块：共用表只输出要加、要改的行（不用整份重写，表大了模型容易丢行、输出也贵）。结尾写“改表结束”或“文件结束”都认
ROWS_RE = re.compile(r"^=====\s*改表[：:]\s*(.+?)\s*=====[ \t]*\n(.*?)\n=====\s*(?:改表结束|文件结束)\s*=====[ \t]*$", re.M | re.S)
# 能用改表块的共用表，以及按前几格认“同一行”：键一样就替换那一行，键没有就加到表尾
SHARED_TABLES = {"wiki/模块清单.md": 1, "wiki/耦合关系.md": 1, "wiki/过时资料.md": 3, "wiki/配置关联.md": 3}


def gen_cfg(ws: Ws) -> dict:
    return {**GEN_DEFAULTS, **(ws.cfg.get("gen") or {})}


def clip(text: str, n: int) -> str:
    text = text.strip()
    return text if len(text) <= n else text[:n] + f"\n…（后面还有 {len(text) - n} 字没放进来，需要时用 read_file / read_doc 读全文）"


def model_limits(models: list[tuple[str, dict]], g: dict) -> dict:
    """模型清单里可以按模型写 max_input_chars（提示词最多多少字）、tool_chars、max_tool_turns：本地小模型上下文短，要比云端模型给得少。"""
    lim = {"max_input_chars": min((int(m["max_input_chars"]) for _, m in models if m.get("max_input_chars")), default=0)}
    for k in ("tool_chars", "max_tool_turns"):
        lim[k] = min([int(g[k])] + [int(m[k]) for _, m in models if m.get(k)])
    return lim


def file_section(ws: Ws, paths: list[Path], budget: int, each: int = 30000) -> str:
    parts, used = [], 0
    for p in paths:
        if not p.exists() or not p.is_file():
            continue
        block = f"===== {ws.rel(p)} =====\n{clip(read(p), each)}\n"
        if used + len(block) > budget:
            parts.append(f"（还有 {ws.rel(p)} 等文件没放进来，需要时用 read_file 读）")
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts) or "（没有）"


# ───────────────────────── 选模型 ─────────────────────────

def pick_models(ws: Ws, arg: str | None, step: str) -> list[tuple[str, dict]]:
    """--model 或 stage_models.<步骤>（没有就用 stage_models.default）；可以写多个，前一个失败就用下一个。"""
    reg = qa_models.load_registry(ws.cfg)
    sm = ws.cfg.get("stage_models") or {}
    names = arg or sm.get(step) or sm.get("default")
    if isinstance(names, str):
        names = [x.strip() for x in names.replace("，", ",").split(",") if x.strip()]
    if not names:
        raise QaError(f"没指定模型：加 --model <名字>，或在 qa.config.json 的 stage_models.{step} 里配"
                      f"（可以写成列表，前一个失败就用下一个）。可选：{', '.join(reg)}")
    missing = [n for n in names if n not in reg]
    if missing:
        raise QaError(f"模型清单里没有：{', '.join(missing)}。可选：{', '.join(reg)}（清单在 models.local.json，格式见 models.example.json）")
    return [(n, reg[n]) for n in names]


# ───────────────────────── 查资料工具 ─────────────────────────

def source_roots(ws: Ws) -> list[Path]:
    if ws.access != "source":
        return []
    return [Path(p).resolve() for p in ws.cfg.get("source_paths") or [] if Path(p).is_dir()]


def tool_list(ws: Ws) -> list[dict]:
    tools = TOOLS if index_path(ws).exists() else [t for t in TOOLS if t["name"] == "read_file"]
    return tools + (SOURCE_TOOLS if source_roots(ws) else [])


def code_files(roots: list[Path], glob: str = ""):
    """被测代码里要搜的文件：常见代码和配置后缀，跳过依赖、构建产物和 512KB 以上的大文件。"""
    for root in roots:
        # os.walk 默认不进链接文件夹：代码目录里有指回上层的链接（或 Windows 目录联接）时不会绕圈
        for d, subdirs, files in os.walk(root):
            subdirs[:] = sorted(s for s in subdirs if s not in CODE_SKIP and not s.startswith("."))
            for f in sorted(files):
                p = Path(d) / f
                if p.suffix.lower() not in CODE_EXT or f.startswith(".") or SECRET_NAME.search(f):
                    continue
                rel = f"{root.name}/{p.relative_to(root).as_posix()}"
                if glob and not (fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(rel, f"{root.name}/{glob}")):
                    continue
                try:
                    if p.stat().st_size <= 512 * 1024:
                        yield rel, p
                except OSError:
                    continue


def source_grep(roots: list[Path], query: str, glob: str = "", max_hits: int = 60) -> str:
    q = query.strip().lower()
    if not q:
        return "要写关键词。"
    hits, files, scanned = [], set(), 0
    for rel, p in code_files(roots, glob):
        scanned += 1
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if q not in text.lower():
            continue
        for no, line in enumerate(text.splitlines(), 1):
            if q in line.lower():
                hits.append(f"{rel}:{no}: {line.strip()[:200]}")
                files.add(rel)
                if len(hits) >= max_hits:
                    break
        if len(hits) >= max_hits:
            hits.append(f"……只列前 {max_hits} 处；加 glob 缩小范围（比如 *.ts）")
            break
    if not hits:
        return f"代码里没找到“{query}”（搜了 {scanned} 个文件）。换个写法，或者搜字段名、函数名。"
    return f"在 {len(files)} 个文件里找到：\n" + "\n".join(hits)


def source_read(roots: list[Path], path: str, start: int = 1, lines: int = 200) -> str:
    rel = path.replace("\\", "/").strip().lstrip("/")
    p = None
    for root in roots:  # 路径可以带代码文件夹名（source_grep 返回的写法），也可以不带
        root = root.resolve()  # macOS 的 /var 其实是 /private/var：两边都解析成真实路径再比
        for cand in (root.parent / rel, root / rel):
            c = cand.resolve()
            if (root == c or root in c.parents) and c.is_file():
                p = c
                break
        if p:
            break
    if p is None or ".." in Path(rel).parts:
        return f"代码里没有这个文件：{path}（只能读 source_paths 里的文件，路径照 source_grep 返回的写）"
    if any(x.startswith(".") for x in Path(rel).parts) or SECRET_NAME.search(p.name):
        return f"{path} 是隐藏文件或可能放密钥的文件，不给读。"
    all_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    start, lines = max(1, int(start or 1)), max(1, min(int(lines or 200), 400))
    part = all_lines[start - 1:start - 1 + lines]
    head = f"{rel}（共 {len(all_lines)} 行，显示第 {start}～{start + len(part) - 1} 行）"
    return head + "\n" + "\n".join(f"{start + i:>5}  {x}" for i, x in enumerate(part))


PAGE_CHARS = 100000  # read_file 读知识页（wiki/）最多给多少字：一般的页都整页给（以前和别的工具一样截到 1.2 万字，耦合关系表读不全）
PROMPT_DUP_MIN = 2000  # 这么长以上的文件，全文已经原样在提示词里时不再重复给


def tool_runner(ws: Ws, limit: int, hide: str | None = None, page_limit: int = PAGE_CHARS, prompt: str = ""):
    """工具都是只读的：直接复用 search / cfg / history / index show 命令，输出给模型看。
    hide：出测试点时这个需求自己的文件夹名。它以前的测试点、定稿和审核表不给模型看，免得照抄旧答案（重新生成、bench 对比时尤其要紧）。
    page_limit：read_file 读 wiki/ 下的知识页最多给多少字（本地小模型按它的 tool_chars，别的不截）。
    prompt：这次的提示词。要读的文件全文已经原样在提示词里时，告诉模型去用那份，不再重复给（以前模型去读整份耦合关系表，被截断后不敢写）。"""
    from .cli import main  # noqa: E402  上层模块，在函数里导入免得循环

    roots = source_roots(ws)
    asked: dict[str, int] = {}
    hidden = f"这次就是在给 {hide} 出测试点：它以前的测试点和审核结果不给看（免得照抄），需求原文已经在提示词里了。"

    def cli(*argv: str) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                main(["--ws", str(ws.root), *argv])
            except SystemExit:  # 参数不对时 argparse 会退出
                pass
        return buf.getvalue()

    def run_tool(name: str, a: dict) -> str:
        key = name + json.dumps(a, ensure_ascii=False, sort_keys=True)
        asked[key] = asked.get(key, 0) + 1
        if asked[key] > 1:  # 同一个查询反复调：不再给一遍结果，提醒它换个查法或直接写，免得把查资料的轮数耗在原地
            return f"这个查询前面已经查过（第 {asked[key]} 次），结果见前面。换个关键词、换张表，或者用已经查到的资料直接写结果。"
        if name == "search":
            text = cli("search", str(a.get("query", "")), "--kind", a.get("kind") or "doc", "-n", "6", "--chars", "900",
                       *(["--exclude", hide] if hide else []))
        elif name == "cfg_find":
            text = cli("cfg", "find", str(a.get("query", "")), "-n", "5")
        elif name == "cfg_show":
            argv = ["cfg", "show", str(a.get("table", ""))]
            for w in a.get("where") or []:
                argv += ["--where", str(w)]
            if a.get("cols"):
                argv += ["--cols", str(a["cols"])]
            if a.get("expand"):
                argv += ["--expand", str(max(1, min(int(a["expand"]), 2)))]
            text = cli(*argv, "--limit", str(max(1, min(int(a.get("limit") or 30), 200))))
        elif name == "cfg_links":
            text = cli("cfg", "links", str(a.get("table", "")))
        elif name == "source_grep" and roots:
            text = redact_text(source_grep(roots, str(a.get("query", "")), str(a.get("glob") or "")))
        elif name == "source_read" and roots:
            text = redact_text(source_read(roots, str(a.get("path", "")), a.get("start") or 1, a.get("lines") or 200))
        elif name == "history_find":
            text = cli("history", "find", str(a.get("query", "")), "-n", "6")
        elif name == "read_doc":
            text = cli("index", "show", str(a.get("name", "")))
            m = re.match(r"(?:.*\n)?===== (.+?) =====", text)
            if hide and m and in_req_dir(m.group(1), hide):
                return hidden
        elif name == "read_file":
            rel = str(a.get("path", "")).replace("\\", "/").lstrip("/")
            root = ws.root.resolve()
            p = (root / rel).resolve()
            inside = p == root or root in p.parents
            if not inside or rel.startswith((".qa/", ".git/")) or ".." in Path(rel).parts:
                return "只能读工作区里的文件（不含 .qa/、.git/）。"
            changes = p.name == coverage.CHANGE_FILE or p.parent.name == coverage.CHANGE_DIR  # 按单测试的代码改动：就是要给它看的
            if hide and hide in Path(rel).parts and p.name != "需求.md" and not changes:
                return hidden
            if not p.exists():
                return f"没有这个文件：{rel}"
            if p.is_dir():
                return "这是文件夹，里面有：" + "、".join(sorted(x.name for x in p.iterdir())[:100])
            text = read(p)
            if prompt and len(text.strip()) >= PROMPT_DUP_MIN and text.strip() in prompt:
                return (f"{rel} 现在的全文已经原样放在提示词里了（找“{rel}”那一段，一字不差），不再重复给，直接用那份。" +
                        ("要加行、改行用“改表”块，只输出要加和要改的行，不用整份重写。" if rel in SHARED_TABLES else ""))
            # 知识页、用例代码整份给：改已有的用例文件要输出整个文件，只读到前一截就会把后面截掉（运行记录除外，很长）
            if rel.startswith("wiki/") or changes or (rel.startswith("autotest/") and not rel.startswith("autotest/runs/")):
                return clip(text or "（空文件）", max(limit, page_limit))
        else:
            return f"没有这个工具：{name}"
        return clip(text or "（没有结果）", limit)
    return run_tool


# ───────────────────────── 每一步的资料 ─────────────────────────

def corpus_overview(ws: Ws, chars: int = 30000) -> str:
    """资料概况：有哪些文档（带一二级标题）、哪些配置表、缺陷系统里有哪些模块名。建模块清单时要用。"""
    idx = open_index(ws, must=False)
    if idx is None:
        return "（没有建资料索引）"
    try:
        heads: dict[str, list[str]] = {}
        for path, title in idx.con.execute("SELECT path, title FROM chunks WHERE kind='doc' ORDER BY id"):
            h = " > ".join(title.split(" > ")[1:3])
            lst = heads.setdefault(Path(path).name, [])
            if h and h not in lst and len(lst) < 12:
                lst.append(h)
        tables = [r[0] for r in idx.con.execute("SELECT name FROM tables ORDER BY name")]
        mods = idx.defect_stats()["module"] if idx.stats()["defects"] else []
    finally:
        idx.close()
    lines = ["### 文档（文件名：主要章节）"] + [f"- {n}：{'；'.join(h)}" for n, h in heads.items()]
    if tables:
        lines += ["", f"### 配置表（{len(tables)} 张）", "、".join(tables)]
    if mods:
        lines += ["", "### 缺陷系统里的模块名（缺陷条数）", "、".join(f"{k}（{n}）" for k, n in mods)]
    return clip("\n".join(lines), chars)


def config_links_context(ws: Ws, query: str, n: int = 6) -> str:
    """按模块名找最相关的几张配置表，列出字段和自动认出的关联（引用了谁、被谁引用）。具体数值让模型用 cfg_show 查。"""
    idx = open_index(ws, must=False)
    if idx is None:
        return "（没有建资料索引）"
    try:
        hits = idx.search(query, ("config",), k=n, emb=ws.cfg.get("embedding"))
        if not hits:
            return "（没找到相关的配置表：用 cfg_find 换几种说法再找）"
        links = all_links(ws, idx)
        lines = []
        for h in hits:
            t = idx.table(h["title"])
            if not t:
                continue
            lines.append(f"- {t['name']}（{t['nrows']} 行）字段：{'、'.join(t['columns'][:25])}{'…' if len(t['columns']) > 25 else ''}")
            for l in [l for l in links if l["from"] == t["name"]][:8]:
                kind = {"键值行": "（参数）", "字段名": "（字段名里的编号）"}.get(l.get("kind", ""), "")
                lines.append(f"  - 引用 [{l['level']}] {l['col']}{kind} → {l['to']}.{l['key']}：{l['why']}")
            for l in [l for l in links if l["to"] == t["name"]][:8]:
                lines.append(f"  - 被引用 [{l['level']}] {l['from']}.{l['col']} → {l['key']}")
        lines.append("（关联是框架按取值算的：A 表这一列的值全都能在 B 表的编号列里找到。高 = 名字也对得上；中 = 要核对。"
                     "编号写成表名、用行号当编号、跨系统的引用（存档字段、埋点）认不出来，要靠文档和代码补）")
        return "\n".join(lines)
    finally:
        idx.close()


XREF_HEAD = re.compile(r"依赖|耦合|关联|共用|配置|联动|影响|上下游|数据流|流转|和其他模块")


def xref_context(ws: Ws) -> str:
    """交叉补全的资料：几张共用表整份，加上每个模块页里讲依赖、耦合、配置的小节（不放整页，一页最多 2500 字）。"""
    shared = []
    for rel in ("模块清单.md", "耦合关系.md", "过时资料.md", "配置关联.md"):
        p = ws.wiki / rel
        if p.exists():
            shared.append(f"===== wiki/{rel} =====\n{read(p).strip()}\n")
    for p in sorted((ws.wiki / "risks").glob("*.md")) if (ws.wiki / "risks").exists() else []:
        shared.append(f"===== wiki/{p.relative_to(ws.wiki).as_posix()} =====\n{read(p).strip()}\n")
    secs = []
    for p in sorted((ws.wiki / "modules").glob("*.md")) if (ws.wiki / "modules").exists() else []:
        text = read(p)
        picked, cur, keep = [], [], False
        for line in text.splitlines():
            if re.match(r"^#{2,3}\s", line):
                if keep and cur:
                    picked.append("\n".join(cur))
                cur, keep = [line], bool(XREF_HEAD.search(line))
            elif keep:
                cur.append(line)
        if keep and cur:
            picked.append("\n".join(cur))
        body = "\n\n".join(picked).strip()
        secs.append(f"===== wiki/modules/{p.name}（只摘了讲依赖、耦合、配置的小节，全文用 read_file） =====\n" +
                    (clip(body, 2500) if body else "（这页没有讲依赖、耦合、配置的小节）") + "\n")
    return PART.join(["## 几张共用表（整份）\n\n" + "\n".join(shared), "## 各模块页里讲依赖、耦合、配置的小节\n\n" + "\n".join(secs)])


API_INFRA = re.compile(r"造|夹具|准备|重置|清档|调时钟|拨钟|时钟|debug|前置|限制|坑|约定|鉴权|账号|openid|通用|错误码|幂等")


def doc_digest(ws: Ws, p: Path, query: str, budget: int) -> str:
    """长文档（接口文档动辄几万字）放进提示词的办法：全部小节的目录 + 测试脚手架类小节（造数据、重置、调时钟、前置限制）
    + 和这次内容最相关的小节，按原来的顺序拼，放到 budget 为止；没放进来的小节在目录里标出来，要看用 read_file 读。"""
    text = read(p)
    rel = ws.rel(p)
    if len(text) <= budget:
        return f"===== {rel} =====\n{text.strip()}\n"
    secs, cur, head = [], [], "（开头）"
    for line in text.splitlines():
        if re.match(r"^#{1,4}\s", line) and cur:
            secs.append((head, "\n".join(cur)))
            cur, head = [], line.strip()
        elif re.match(r"^#{1,4}\s", line):
            head = line.strip()
        cur.append(line)
    if cur:
        secs.append((head, "\n".join(cur)))
    q = bigrams(query)
    toc = "\n".join(f"- {h}" for h, _ in secs)
    room = max(0, budget - len(toc) - 400)
    infra = [i for i, (h, _) in enumerate(secs) if i == 0 or API_INFRA.search(h)]
    rest = sorted((i for i in range(len(secs)) if i not in infra), key=lambda i: -len(q & bigrams(secs[i][1])))
    keep, used = set(), 0
    for i in infra + rest:
        n = len(secs[i][1])
        if used + n <= room:
            keep.add(i)
            used += n
    body = "\n\n".join(secs[i][1] for i in sorted(keep))
    left = [secs[i][0] for i in range(len(secs)) if i not in keep]
    return (f"===== {rel}（共 {len(text)} 字，太长：先列全部小节，再放造数据、调时钟这类脚手架小节和与这次用例最相关的小节；"
            f"没放进来的 {len(left)} 节要看用 read_file 读这个文件） =====\n### 全部小节\n{toc}\n\n" + body +
            (f"\n\n（没放进来的小节：{'；'.join(left[:40])}{'…' if len(left) > 40 else ''}）" if left else "") + "\n")


def api_section(ws: Ws, target: str, query: str, budget: int = 60000, skip: tuple[str, ...] = ()) -> str:
    files = [p for p in ws.api_files(target) if p.name not in skip]
    if not files:
        return "（没有）"
    each = max(15000, budget // len(files))
    return "\n".join(doc_digest(ws, p, query, each) for p in files)


def final_point_ids(ws: Ws) -> set[str]:
    """所有已定稿需求的测试点编号（R001-T03 这种），检查用例文档字符串里写的编号是不是真的。"""
    ids = set()
    for d in ws.req_dirs():
        f = d / "最终测试点.md"
        if f.exists():
            rid = d.name.split("-")[0]
            ids |= {f"{rid}-{p['no'].strip()}" for p in parse_points(f) if p.get("no")}
    return ids


def check_test_files(ws: Ws, files: list[Path]) -> tuple[list[str], list[str]]:
    """写完用例的静态检查：返回 (要发回去改的问题, 只提醒人的话)。
    - 文档字符串里引用的测试点编号必须在定稿测试点里真的有（以前模型照抄提示词里的例子“R002-T03”，结果全对不上）
    - 跳过、预期失败要写原因；预期失败只给“需求定了、代码还没改”的（原因里写需求编号和“等实现”）或已登记的缺陷（写 D 编号）
    - 接口文档在、却写“等接口”的，提醒人看看是不是没读完整接口文档"""
    import ast
    probs, notes = [], []
    known = final_point_ids(ws)
    has_api = any(True for t in ws.cfg.get("targets", {}) for _ in ws.api_files(t))
    for p in files:
        if p.suffix != ".py" or not p.name.startswith("test_"):
            continue
        try:
            tree = ast.parse(read(p))
        except SyntaxError:
            continue  # 语法错误另有检查
        bad_ids, no_reason, bad_xfail, wait_api = [], [], [], []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            doc = ast.get_docstring(node) or ""
            refs = re.findall(r"\bR\d{3,}-T\d+\b", doc)
            bad_ids += [r for r in refs if known and r not in known]
            for dec in node.decorator_list:
                src = ast.unparse(dec) if hasattr(ast, "unparse") else ""
                if not re.search(r"mark\.(skip|xfail)", src):
                    continue
                reason = re.search(r"reason\s*=\s*(['\"])(.*?)\1", src, re.S)
                why = reason.group(2) if reason else (re.search(r"\((['\"])(.*?)\1", src).group(2) if re.search(r"\((['\"])(.*?)\1", src) else "")
                if not why.strip():
                    no_reason.append(node.name)
                elif "xfail" in src and not (re.search(r"等实现", why) and re.search(r"R\d{3,}", why)) and not re.search(r"\bD\d{3,}\b", why):
                    bad_xfail.append(node.name)
                elif "skip" in src and "等接口" in why and has_api:
                    wait_api.append(node.name)
        rel = ws.rel(p)
        if bad_ids:
            probs.append(f"{rel}：文档字符串里的测试点编号在定稿测试点里找不到：{'、'.join(sorted(set(bad_ids))[:10])}。"
                         f"要写用例对应的真实编号（需求编号-最终测试点编号，例如 {sorted(known)[0] if known else 'R001-T03'}）")
        if no_reason:
            probs.append(f"{rel}：这些用例标了 skip / xfail 却没写 reason：{'、'.join(no_reason[:10])}")
        if bad_xfail:
            probs.append(f"{rel}：这些用例标了 xfail，但原因里没写“等实现”和需求编号、也没写缺陷编号：{'、'.join(bad_xfail[:10])}。"
                         "xfail 只给“需求定了、代码或配置还没改”的（reason 写“等实现：R001 …”）和已登记的缺陷（写 D 编号）；新发现的问题不要标 xfail，让它失败")
        if wait_api:
            notes.append(f"{rel}：{len(wait_api)} 个用例写着“等接口”（{'、'.join(wait_api[:5])}…），可接口文档是有的：人审时看看是不是没读完整接口文档（造数据、调时钟的办法常在后面几节）")
    return probs, notes


def last_results(ws: Ws) -> dict[tuple[str, str], dict]:
    """每个被测服务最近一次运行里各用例的结果，按（文件名去掉 .py, 函数名）查。"""
    from .autotest import junit_results  # noqa: E402
    res = {}
    for tname in ws.cfg.get("targets", {}):
        lr = next((x for x in reversed(ws.state["autotest"]["runs"]) if x.get("target", "default") == tname), None)
        for r in junit_results(ws.root / lr["dir"] / "junit.xml") if lr else []:
            mod, _, name = r["id"].partition("::")
            res.setdefault((mod.split(".")[-1], name), {**r, "run": lr["dir"]})
    return res


def test_names(ws: Ws, with_status: bool = False) -> str:
    """已有的用例。with_status：带上最近一次运行的结果——用例自己出错、跳过的不算已经测到了（以前出清单时把它们当“已覆盖、不重复写”，错的用例一直没人管）。"""
    names = []
    last = last_results(ws) if with_status else {}
    dirs = {ws.auto / t.get("tests", "tests") for t in ws.cfg.get("targets", {}).values()}
    for p in sorted(x for d in dirs if d.exists() for x in d.rglob("test_*.py")):
        for m in re.findall(r"^\s*def (test_\w+)", read(p), re.M):
            r = last.get((p.stem, m))
            tag = ""
            if r and r["status"] == "失败":
                tag = (f"（上次运行：{r['kind']}，用例自己的问题，没测到；由 {qa_cmd()} gen tests-fix 修）" if r["kind"] in FIXABLE
                       else f"（上次运行：{r['kind']}，等归因）")
            elif r and r["status"] == "跳过":
                tag = f"（上次运行：跳过，没测到——{r['first'][:80]}）"
            elif r:
                tag = f"（上次运行：{r['status']}）"
            names.append(f"{ws.rel(p)}::{m}{tag}")
    return "\n".join(f"- {n}" for n in names[:300]) or "（还没有用例）"


WIKI_TODO_REF = re.compile(r"(wiki/[^\s`，。；、（）()|“”\"]+?\.md)\s*的?\s*待确认\s*(?:第\s*(\d+)\s*条|[“\"]([^”\"\n]{4,80})[”\"])")


def bad_wiki_refs(ws: Ws, text: str) -> list[str]:
    """给人看的清单里引用知识页的待确认条目（“wiki/modules/爆护.md 待确认第 5 条”“……待确认“原话””），核对是不是真在那一页：
    页面要在；写了第 N 条的，那页的待确认要有 N 条；引了原话的，那页里要真有这句（引错页的人看了找不到）。"""
    from .wiki import _snippet_re  # noqa: E402  比对不管空白、引号、全半角
    probs = []
    for m in WIKI_TODO_REF.finditer(text):
        rel, nth, quote = m.group(1), m.group(2), m.group(3)
        p = ws.root / rel
        if not p.exists():
            probs.append(f"引用的 {rel} 不存在（“{m.group(0)[:60]}”）：引用要写真实的页面")
            continue
        page = read(p)
        if quote and not _snippet_re(quote).search(page):
            probs.append(f"{rel} 里没有待确认“{quote}”：可能在别的页，引用要写对页面（用 read_file 看一眼再写）")
        if nth:
            body = re.split(r"^#+[^\n]*待确认[^\n]*$", page, maxsplit=1, flags=re.M)
            items = len(re.findall(r"^(?:[-*]|\d+[.、])\s", re.split(r"^#+\s", body[1], maxsplit=1, flags=re.M)[0], re.M)) if len(body) > 1 else 0
            if items < int(nth):
                probs.append(f"{rel} 的待确认只有 {items} 条，没有第 {nth} 条：引用要写对页面和条目")
    return probs


def existing_cases(ws: Ws, tests_dir: str, req: str | None = None) -> dict[str, str]:
    """已有用例：文档字符串第一行开头的用例编号（TC-04）→ 用例函数。指定了需求的，只算引用了这个需求测试点（R001-T05）的。"""
    from .autotest import test_docs  # noqa: E402
    res: dict[str, str] = {}
    for tid, doc in test_docs(ws, {"tests": tests_dir.split("/", 1)[1]}).items():
        m = re.match(r"\s*(TC-\d+)\b", doc)
        if m and (not req or re.search(rf"\b{re.escape(req)}-T\d+", doc)):
            res.setdefault(m.group(1), tid.split("::")[-1])
    return res


def shared_modules(files: list[Path]) -> list[Path]:
    """被别的用例文件导入的本地模块（共用的造数据函数）。写用例的每一轮都要看到它们的全文，不然各写各的、用错函数。"""
    import ast
    stems = {p.stem: p for p in files}
    used: set[Path] = set()
    for p in files:
        try:
            tree = ast.parse(read(p))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                names = [n.module or ""] + [a.name for a in n.names]
            else:
                continue
            for nm in names:
                s = (nm or "").split(".")[-1]
                if s in stems and stems[s] != p:
                    used.add(stems[s])
    return sorted(used)


def _signature(n) -> str:
    import ast
    deco = "".join(f"@{ast.unparse(d)[:120]}\n" for d in n.decorator_list)
    head = f"{deco}def {n.name}({ast.unparse(n.args)})" + (f" -> {ast.unparse(n.returns)}" if n.returns else "")
    doc = " ".join(x.strip() for x in (ast.get_docstring(n) or "").splitlines()[:6] if x.strip())
    return head + (f"\n    \"\"\"{doc[:400]}\"\"\"" if doc else "")


def code_outline(ws: Ws, files: list[Path], budget: int = 30000) -> str:
    """Python 文件的函数清单：模块说明第一行、大写常量、函数和类的签名 + 文档字符串。
    用例代码一多，整份放不下（以前单个文件只给前 12000 字，共用函数的后半截被截掉，后写的用例就用错了函数）；清单每个文件都能放全。"""
    import ast
    parts = []
    for p in files:
        src = read(p)
        try:
            tree = ast.parse(src)
        except SyntaxError:
            parts.append(f"===== {ws.rel(p)}（有语法错误，用 read_file 读全文） =====")
            continue
        lines = [f"===== {ws.rel(p)}（函数清单；全文 {len(src)} 字，要改这个文件先用 read_file 读全文，输出整个文件） ====="]
        doc = ast.get_docstring(tree)
        if doc:
            lines.append(doc.strip().splitlines()[0])
        for n in tree.body:
            if isinstance(n, ast.Assign) and all(isinstance(t, ast.Name) and t.id.isupper() for t in n.targets):
                lines.append(ast.unparse(n)[:200])
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.append(_signature(n))
            elif isinstance(n, ast.ClassDef):
                cdoc = (ast.get_docstring(n) or "").strip().splitlines()[:1]
                lines.append(f"class {n.name}:" + (f"  # {cdoc[0][:150]}" if cdoc else ""))
                lines += ["  " + _signature(m).replace("\n", "\n  ") for m in n.body
                          if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and (not m.name.startswith("_") or m.name == "__init__")]
        parts.append("\n".join(lines))
    return clip("\n\n".join(parts), budget) if parts else "（没有）"


def assert_lines(src: str) -> dict[str, list[str]]:
    """每个用例函数里的业务断言（消息以“前置”开头的复核不算）：函数名 → 断言条件的源码。"""
    import ast
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return {}
    res = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            items = []
            for a in ast.walk(node):
                if isinstance(a, ast.Assert):
                    msg = ast.unparse(a.msg) if a.msg is not None else ""
                    if not re.match(r"""^[fbrFBR]*['"][\s【\[（(“]*前置""", msg):
                        items.append(ast.unparse(a.test))
            res[node.name] = items
    return res


def assert_changes(old: str, new: str) -> list[str]:
    """改已有用例时，哪些用例的业务断言变了（去掉了什么、加了什么）。不拦，列给人看：不许为了通过而改断言。"""
    a, b = assert_lines(old), assert_lines(new)
    res = []
    for name, before in a.items():
        if name not in b:
            res.append(f"{name}：整个用例删了")
            continue
        gone = [x for x in before if x not in b[name]]
        came = [x for x in b[name] if x not in before]
        if gone or came:
            res.append(f"{name}：" + "；".join([f"去掉 `{x[:150]}`" for x in gone[:3]] + [f"加了 `{x[:150]}`" for x in came[:3]]))
    return res


def clip_tail(text: str, n: int) -> str:
    """报错只留最后一截：断言和出错的那几行在最后。"""
    text = text.strip()
    return text if len(text) <= n else "…（前面省略）\n" + text[-n:]


def build_context(ws: Ws, step: str, v: dict) -> str:
    """把这一步要用的资料放进提示词。模型能调工具时还可以自己再查。"""
    mods = [m for m in re.split(r"[、,，]", v.get("modules", "")) if m and "没标模块" not in m]
    if step == "compare":
        from .wiki import suggest_modules  # noqa: E402
        query = v["diffs"] + "\n" + v["commits"][:4000]
        reqs = []
        for d in reversed(ws.req_dirs()):  # 新的需求在前：这版要改什么，多半写在最近的需求里
            m = ws.req_meta(d.name.split("-")[0])
            if not req_excluded(m):
                f = next((d / n for n in ("最终测试点.md", "需求.md") if (d / n).exists()), None)
                reqs.append(f"### {d.name}" + (f"（{'、'.join(m.get('modules') or [])}）" if m.get("modules") else "") + (f"\n\n{clip(read(f), 3000)}" if f else ""))
        wiki, _ = wiki_context(ws, query, [m for m, _, _ in suggest_modules(ws, query)][:4], budget=40000)
        return PART.join([f"## 两版之间的提交\n\n{v['commits']}", f"## 需求（新的在前）\n\n{clip(chr(10).join(reqs), 40000) or '（没有）'}", f"## 知识库\n\n{wiki}"])
    if step in ("wiki-build", "wiki-update", "wiki-merge", "feedback", "wiki-lint"):
        if step == "wiki-build":
            if v.get("xref"):
                return xref_context(ws)
            query = " ".join(v.get("scope_modules") or []) or "模块"
            # 顺序有讲究：每批都一样的（资料概况）放最前面，模型服务的提示词缓存能命中（按 1/10 计价）；
            # 每批都变的（现在的知识库、这批模块的检索结果）放后面
            parts = [f"## 资料概况\n\n{corpus_overview(ws)}"]
            raws = ws.raw_files()
            if raws and index_path(ws).exists():  # 建了索引的：原文靠检索和工具查，这里只列文件名
                parts.append("## raw/ 里的原始资料（要看全文用 read_file）\n\n" + "\n".join(f"- {ws.rel(p)}" for p in raws))
            elif raws:
                parts.append(f"## raw/ 里的原始资料\n\n{file_section(ws, raws, 80000)}")
            # 已有知识库：共用表整份放（要改它们就得看到现有内容），本批模块已有的页整页放；别的模块页只放一点、其余列目录（要看用 read_file）
            wiki, _ = wiki_context(ws, query, v.get("scope_modules") or [], budget=15000, shared=True)
            parts.append(f"## 现在的知识库（共用的几张表、这次范围里已有的页；别的模块页列了目录）\n\n{wiki}")
            for m in (v.get("scope_modules") or [])[:5]:
                alias = next((x["aliases"] for x in module_catalog(ws) if x["name"] == m), [])
                parts.append(f"## 检索到的和“{m}”相关的资料\n\n{retrieved_context(ws, ' '.join([m] + alias), budget=25000)}")
                parts.append(f"## 可能和“{m}”有关的配置表，以及框架自动认出的表间关联\n\n{config_links_context(ws, ' '.join([m] + alias))}")
            return PART.join(parts)
        if step == "wiki-update":
            parts = [f"## 变化的资料\n\n{v['changes']}"]
            raws = [ws.root / x for x in v.get("changed_raw") or []]
            if raws:
                parts.append(f"## raw/ 里新增和改动的资料全文\n\n{file_section(ws, raws, 60000)}")
            docs = v.get("changed_corpus") or []
            if docs:
                idx = open_index(ws, must=False)
                texts = []
                if idx is not None:
                    try:
                        for d in docs[:10]:
                            rows = idx.con.execute("SELECT title, text FROM chunks WHERE path=? ORDER BY id", (d,)).fetchall()
                            texts.append(f"===== {Path(d).name} =====\n" + clip("\n\n".join(f"【{t}】\n{x}" for t, x in rows), 20000))
                    finally:
                        idx.close()
                parts.append("## 资料文件夹里新增和改动的文档（索引里转好的文字）\n\n" + ("\n".join(texts) or "（读不到，用 read_doc 按文件名读）"))
            wiki, _ = wiki_context(ws, v["changes"], [], shared=True)
            parts.append(f"## 现在的知识库\n\n{wiki}")
            return PART.join(parts)
        if step == "wiki-merge":
            d = ws.root / v["req_dir"]
            req_text = read(d / "需求.md")
            q = read(d / "测试点.md") if (d / "测试点.md").exists() else ""
            ask = q[q.find("需要和策划确认的问题"):] if "需要和策划确认的问题" in q else "（没有）"
            wiki, _ = wiki_context(ws, req_text, mods, shared=True)
            return PART.join([f"## 需求原文\n\n{clip(req_text, 30000)}\n\n### 需求澄清的结论（人答的，和需求原文同等效力）\n\n{v.get('clarified') or clarify.conclusions(ws, v['req'])}",
                                f"## 最终测试点\n\n{clip(read(d / '最终测试点.md'), 40000)}",
                                f"## 出测试点时列的“需要和策划确认的问题”\n\n{clip(ask, 8000)}",
                                f"## 资料里可能被这个需求替代的旧规则（检索）\n\n{retrieved_context(ws, req_text[:3000], budget=20000, exclude=d)}",
                                f"## 现在的知识库\n\n{wiki}"])
        if step == "feedback":
            wiki, _ = wiki_context(ws, v["items"], [], shared=True)
            return f"## 现在的知识库\n\n{wiki}"
        wiki, _ = wiki_context(ws, "", [])
        return f"## 现在的知识库\n\n{wiki}" + PART + "## raw/ 里的资料\n\n" + ("\n".join(f"- {ws.rel(p)}" for p in ws.raw_files()) or "（没有）")
    if step == "req-change":
        d, cdir = ws.root / v["req_dir"], ws.root / v["change_dir"]
        change = read(cdir / "需求改动.md")
        wiki, _ = wiki_context(ws, change, mods)
        return PART.join([f"## 需求改动（新旧对比）\n\n{clip(change, 30000)}",
                            f"## 新的需求原文\n\n{clip(read(d / '需求.md'), 30000)}\n\n### 以前澄清的结论（需求改了以后可能要重新确认）\n\n{clarify.conclusions(ws, v['req'])}",
                            f"## 本需求的最终测试点\n\n{clip(read(d / '最终测试点.md'), 40000)}",
                            f"## 其他需求的最终测试点、相关资料、历史缺陷（检索）\n\n{retrieved_context(ws, change[:3000], budget=25000, exclude=d)}",
                            f"## 已有的自动化用例\n\n{test_names(ws)}", f"## 现在的知识库\n\n{wiki}"])
    if step == "cfg-check":
        d = ws.root / v["req_dir"]
        rid = v["req"]
        refs = list((ws.req_meta(rid).get("cfg_refs") or {}).keys())
        tables = []
        if refs:
            run_tool = tool_runner(ws, 15000)
            tables = [f"===== {t} =====\n{run_tool('cfg_show', {'table': t, 'limit': 60})}" for t in refs[:8]]
        pyfiles = sorted(p for p in ws.auto.rglob("*.py") if p.name != "conftest.py" and "runs" not in p.parts)
        return PART.join([f"## 最终测试点\n\n{clip(read(d / '最终测试点.md'), 40000)}",
                            "## 测试点引用的配置表（现在的数值）\n\n" + ("\n".join(tables) or "（测试点里没写表名：用 cfg_find 找）"),
                            f"## 现有的用例代码和不变量\n\n{file_section(ws, pyfiles, 50000, 15000)}"])
    if step == "api-doc":
        roots = source_roots(ws)
        hints = []
        for q in ("/debug", "debug", "/api/", "router", "app.get(", "app.post(", "route(", "handlers", "export async function", "@Get", "@Post"):
            r = source_grep(roots, q, max_hits=25)
            if not r.startswith("代码里没找到"):
                hints.append(f"### 搜“{q}”\n{r}")
        # 上一版 AI 补充（接口补充_AI.md）不放进来：重新补全要按代码重新查，不能照抄上一版的结论（以前照抄过“脚本不在仓库里”）
        return PART.join([f"## 现有的接口文档（项目自己的，不含上一版 AI 补充）\n\n{api_section(ws, v['target'], '接口 调试 造数据', 60000, skip=('接口补充_AI.md',))}",
                          "## 框架先在代码里搜了几种常见写法（只是线索，用 source_grep / source_read 自己再查）\n\n" +
                          (clip("\n\n".join(hints), 20000) if hints else "（没搜到，自己换关键词查）")])
    if step in ("tests-plan", "tests-write"):
        tdir = ws.root / v["tests_dir"]
        plan = read(ws.auto / "用例清单.md") if (ws.auto / "用例清单.md").exists() else ""
        if step == "tests-plan":
            final = ""
            if v.get("req_dir") and (ws.root / v["req_dir"] / "最终测试点.md").exists():
                final = f"## 最终测试点\n\n{clip(read(ws.root / v['req_dir'] / '最终测试点.md'), 40000)}" + PART
            api = api_section(ws, v["target"], final or "接口")
            wiki, _ = wiki_context(ws, final or "接口", mods)
            existing = sorted(tdir.glob("test_*.py")) if tdir.exists() else []
            return final + PART.join([f"## 接口文档\n\n{api}", f"## 已有的用例（带最近一次运行的结果）\n\n{test_names(ws, with_status=True)}",
                                      "## 已有用例代码的函数清单（每个用例的编号、说明在文档字符串里；断言细节用 read_file 读全文）\n\n" +
                                      code_outline(ws, existing, 25000),
                                      f"## 上一版用例清单（已有用例的说明从这里抄，再按规则复核；不是同一个需求的只当参考）\n\n{clip(plan, 30000) if plan else '（还没有）'}",
                                      f"## 和其他模块共用的数值（谁会改它：算预期时要算进去或避开）\n\n{coupling_text(ws, [m for m in ws.modules()])}",
                                      f"## 知识库\n\n{wiki}"])
        if step == "tests-write":
            api = api_section(ws, v["target"], plan or "接口")
            mods = [m for m in ws.modules() if m in plan]
            wiki = wiki_for_tests(ws, plan[:4000] or "接口", mods, 25000)
            return PART.join([f"## 确认后的用例清单\n\n{clip(plan, 40000) if plan else '（没有 autotest/用例清单.md：先做 tests-plan）'}",
                              f"## 接口文档\n\n{api}", f"## autotest/conftest.py（框架提供的夹具）\n\n{clip(read(ws.auto / 'conftest.py'), 8000) if (ws.auto / 'conftest.py').exists() else '（没有）'}",
                              tests_code_section(ws, tdir),
                              f"## 和其他模块共用的数值（谁会改它：对账断言要把这些来源算进去或在造数据时避开）\n\n{coupling_text(ws, mods or ws.modules())}",
                              f"## 知识库（和清单相关的页；规则、特殊情况、顺带发生的事都在这里查）\n\n{wiki}"])
    if step == "tests-fix":
        tdir = ws.root / v["tests_dir"]
        items = v["fix_items"]
        files = []
        for it in items:
            p = ws.auto / (it["id"].split("::")[0].replace(".", "/") + ".py")
            if p.exists() and p not in files:
                files.append(p)
        errs = "\n\n".join(f"### {it['id']}（{it['kind']}）\n\n{it['first'][:300]}\n\n```\n{clip_tail(it['text'], 4000)}\n```" for it in items)
        query = " ".join([it["first"][:200] for it in items] + [it["id"].split("::")[-1] for it in items])[:4000]
        tri = ws.root / v["fix_run"] / "归因.md"
        wiki = wiki_for_tests(ws, query, [], 15000)
        parts = [f"## 要修的用例和报错（运行 {v['fix_run']}）\n\n{clip(errs, 50000)}",
                 tests_code_section(ws, tdir, full=files)]
        if tri.exists():
            parts.append(f"## 这次运行的归因（人确认过；结论是“用例写错”的照它改）\n\n{clip(read(tri), 20000)}")
        parts += [f"## 和其他模块共用的数值（谁会改它）\n\n{coupling_text(ws, ws.modules())}",
                  f"## 接口文档（和报错相关的部分）\n\n{api_section(ws, v['target'], query, 30000)}",
                  f"## 知识库（和报错相关的页）\n\n{wiki}"]
        return PART.join(parts)
    return ""


def wiki_for_tests(ws: Ws, query: str, modules: list[str], budget: int) -> str:
    """写用例、修用例用的知识页：只放模块页（清单涉及的模块排前面，其余按相关度），按预算放，放不下的列目录。
    不放整张耦合关系表和风险清单：耦合已经按“谁会改它”压成几行放在前面，整张表和风险清单加起来几万字，还重复。"""
    from .gen import assemble_wiki, wiki_parts  # noqa: E402
    from .wiki import COUPLING  # noqa: E402
    parts = [(rel, text, False) for rel, text, _ in wiki_parts(ws, query, modules)
             if rel not in ("index.md", COUPLING) and not rel.startswith("risks/")]
    return assemble_wiki(parts, budget)[0]


def tests_code_section(ws: Ws, tdir: Path, full: list[Path] | None = None) -> str:
    """现有的用例代码：要改的文件、共用的造数据模块、不变量放全文；其余的只放函数清单（签名 + 文档字符串），每个文件都放得下。"""
    files = sorted(tdir.glob("*.py")) if tdir.exists() else []
    tools = sorted((ws.auto / "tools").rglob("*.py")) if (ws.auto / "tools").exists() else []
    inv = [ws.auto / "invariants.py"] if (ws.auto / "invariants.py").exists() else []
    whole = list(full or []) + [p for p in shared_modules(files) + inv if p not in (full or [])]
    rest = [p for p in files + tools if p not in whole]
    return (f"## 现有的用例代码\n\n### 全文（{'要修的用例所在的文件、' if full else ''}共用的造数据模块、不变量）\n\n"
            f"{file_section(ws, whole, 120000, 60000) if whole else '（没有）'}\n\n"
            f"### 其余文件的函数清单（签名和文档字符串：共用函数返回的是什么、会不会顺带改状态，看这里）\n\n{code_outline(ws, rest)}")


# ───────────────────────── 收结果、检查 ─────────────────────────

def allowed(ws: Ws, spec: dict, v: dict) -> tuple[list[str], list[str]]:
    a = spec.get("allow") or []
    return (a(v) if callable(a) else list(a)), list(spec.get("deny") or [])


def block_path(ws: Ws, raw: str, allow: list[str], deny: list[str]) -> tuple[str, str]:
    """文件块里写的路径 → (相对工作区的路径, 问题)。问题为空才能写。"""
    rel = raw.strip().strip("`").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    root = ws.root.resolve()
    p = (root / rel).resolve()
    if ".." in Path(rel).parts or not (root in p.parents):
        return rel, f"不能写工作区以外的文件：{rel}"
    if any(fnmatch.fnmatch(rel, d) for d in deny) or not any(fnmatch.fnmatch(rel, a) for a in allow):
        return rel, f"这一步不能写 {rel}（只能写：{'、'.join(allow)}" + (f"；不能写：{'、'.join(deny)}" if deny else "") + "）"
    return rel, ""


def _row_key(cells: list[str], n: int) -> tuple[str, ...]:
    return tuple(re.sub(r"\s+", " ", c.replace("**", "")).strip() for c in (cells + [""] * n)[:n])


def merge_rows(base: str, body: str, key_n: int, rel: str) -> tuple[str, list[str], list[str], list[str]]:
    """改表块并进共用表：前 key_n 格一样的行替换掉，没有的加到表尾；别的行、表格外的文字原样不动。
    返回 (新的全文, 加了哪些行, 改了哪些行, 问题)。"""
    lines = base.splitlines()
    start = next((i for i, x in enumerate(lines) if md_cells(x)), None)
    if start is None:
        return base, [], [], [f"{rel} 里没有表格：第一次要用“===== 文件：{rel} =====”写完整内容"]
    end = start
    while end + 1 < len(lines) and md_cells(lines[end + 1]):
        end += 1
    head = md_cells(lines[start])
    have: dict[tuple[str, ...], int] = {}
    for i in range(start + 1, end + 1):
        c = md_cells(lines[i])
        if not md_sep(c):
            have.setdefault(_row_key(c, key_n), i)
    added, changed, probs, new_rows = [], [], [], []
    rows = [(x, md_cells(x)) for x in body.splitlines() if md_cells(x)]
    if not rows:
        return base, [], [], [f"改表：{rel} 的块里没有表格行（每行用 | 开头，格数和表头一样）"]
    for line, c in rows:
        if md_sep(c) or _row_key(c, len(head)) == _row_key(head, len(head)):
            continue  # 模型照抄了表头、分隔行
        key = _row_key(c, key_n)
        name = " / ".join(k for k in key if k)[:40]
        if len(c) != len(head):
            probs.append(f"改表：{rel} 的“{name}”这行有 {len(c)} 格，表头有 {len(head)} 格（{' | '.join(head)}）")
            continue
        if not any(key):
            probs.append(f"改表：{rel} 有一行前 {key_n} 格是空的，框架认不出是哪一行")
            continue
        line = line.strip()
        if key in have:
            i = have[key]
            if _row_key(md_cells(lines[i]), len(head)) != _row_key(c, len(head)):
                lines[i] = line
                changed.append(name)
        elif key in {k for k, _ in new_rows}:
            new_rows = [(k, x) if k != key else (k, line) for k, x in new_rows]  # 同一个块里写了两遍：用后面那遍
        else:
            new_rows.append((key, line))
            added.append(name)
    lines[end + 1:end + 1] = [x for _, x in new_rows]
    return "\n".join(lines).rstrip() + "\n", added, changed, probs


def parse_blocks(ws: Ws, text: str, allow: list[str], deny: list[str]) -> tuple[list[tuple[str, str]], list[str], str]:
    """从模型输出里拆出文件块和改表块。返回 (要写的文件, 问题, 文件块之外的说明)。
    改表块（共用表只写要加、要改的行）在这里就和现有内容合成整份，后面照文件块写、照样检查。"""
    blocks, problems = [], []
    rest = ROWS_RE.sub("", text)
    for m in BLOCK_RE.finditer(rest):
        rel, prob = block_path(ws, m.group(1), allow, deny)
        if prob:
            problems.append(prob)
        else:
            blocks.append((rel, m.group(2).rstrip() + "\n"))
    row_blocks = list(ROWS_RE.finditer(text))
    for m in row_blocks:
        rel, prob = block_path(ws, m.group(1), allow, deny)
        if not prob and rel not in SHARED_TABLES:
            prob = f"改表块只能用在这几张共用表：{'、'.join(SHARED_TABLES)}；{rel} 要用“===== 文件：{rel} =====”写完整内容"
        old = next((b for r, b in reversed(blocks) if r == rel), None)  # 同一次输出里先整份写了这张表：在那份上改
        if not prob and old is None:
            p = ws.root / rel
            if not p.exists():
                prob = f"还没有 {rel}：第一次要用“===== 文件：{rel} =====”写完整内容"
            else:
                old = read(p)
        if prob:
            problems.append(prob)
            continue
        new, added, changed, probs = merge_rows(old, m.group(2), SHARED_TABLES[rel], rel)
        problems += probs
        if added or changed:
            blocks = [(r, b) for r, b in blocks if r != rel] + [(rel, new)]
            out(f"  改表 {rel}：" + "；".join(x for x in (f"加了 {len(added)} 行（{'、'.join(added[:5])}{'…' if len(added) > 5 else ''}）" if added else "",
                                                       f"改了 {len(changed)} 行（{'、'.join(changed[:5])}{'…' if len(changed) > 5 else ''}）" if changed else "") if x))
    if not blocks and not problems and not row_blocks:
        problems.append("没找到文件块：每个文件要用“===== 文件：路径 =====”开头、“===== 文件结束 =====”结尾，中间写完整内容")
    note = re.sub(r"^#+\s*给人看的说明\s*\n?", "", BLOCK_RE.sub("", rest).strip()).strip()
    note = re.sub(r"(\n[ \t]*){3,}", "\n\n", note)  # 拿掉文件块后留下的一串空行
    # 输出被截断时最后一个文件没写完（没有结束行）：那半截文件不算说明（以前整段文件内容显示成了“模型的说明”）
    note = re.split(r"^=====\s*(?:文件|改表)[：:]", note, maxsplit=1, flags=re.M)[0].strip()
    return blocks, problems, note


def check_step(ws: Ws, step: str, v: dict, written: list[Path], before: dict) -> list[str]:
    """写完以后的检查；返回的问题会发回给模型改。"""
    probs = []
    if step == "testpoints":
        if not parse_points(written[0]):
            probs.append("没解析出测试点表格：表头要照模板（编号 | 测试点 | 风险等级 | 类型 | 依据 | 怎么验证），每行一条")
        probs += bad_wiki_refs(ws, read(written[0]))
        probs += coverage_problems(ws, v["req"], written[0])
    elif step == "compare":
        from .compare import verdict_problems  # noqa: E402  上层模块，在函数里导入免得循环
        probs += verdict_problems(read(written[0]), v["data"])
    elif step == "clarify":
        probs += clarify.problems(read(written[0]))
    elif step in ("wiki-build", "wiki-update", "wiki-merge", "feedback"):
        probs += drop_bad_new_rows(ws, before)
        now, _ = wiki_check(ws)
        # wiki/log.md 是框架在检查通过以后才写的：这里不算它（以前新工作区第一次整理会为它白白返工两轮）
        probs += [f"知识库格式检查：{p}" for p in now if p not in before.get("wiki", []) and "wiki/log.md" not in p]
        old = before.get("links", {})
        for rel, old in (before.get("rows") or {}).items():
            gone = [k for k in old if k not in shared_rows(ws).get(rel, set())]
            if len(gone) >= 3:
                probs.append(f"wiki/{rel} 比原来少了 {len(gone)} 行（例如：{'、'.join(gone[:3])}）。这张表是各批共用的：只能追加、修改，"
                             "不要删别的模块写的行（用“改表”块只写要加、要改的行，就不会丢行）；确实要删（重复、过时）的在“给人看的说明”里写清为什么，并把其余的行原样保留")
        for r in link_page_rows(ws):  # 关联的结论只有人能下：AI 新写或改动的行只能是“待确认”
            k = (r["from"], r["col"], r["to"])
            if r["verdict"] in ("确认", "否决") and old.get(k) != r["verdict"]:
                probs.append(f"wiki/{LINK_PAGE}：{r['from']}.{r['col']} → {r['to']} 的结论写成了“{r['verdict']}”；"
                             f"确认 / 否决只能由人审时改，你只能写“待确认”（人已经下过结论的行保持原样）")
    elif step == "req-change":
        rows = parse_points(written[0]) if written else []
        if not rows:
            probs.append("没解析出测试点变更表格：表头照抄任务说明里的那一行")
        for r in rows:
            if r["change"] not in ("新增", "修改", "作废", "回归"):
                probs.append(f"第 {r['no']} 条的“变更”只能是 新增 / 修改 / 作废 / 回归，现在是“{r['change']}”")
            elif r["change"] in ("修改", "作废") and not r["orig"]:
                probs.append(f"第 {r['no']} 条是{r['change']}，要写原编号（如 T03）")
        if rows:
            probs += coverage_problems(ws, v["req"], written[0])
    elif step == "cfg-check":
        final = ws.root / v["req_dir"] / "最终测试点.md"
        n = len(parse_points(final))
        if n < before.get("final_points", 0):
            probs.append(f"最终测试点从 {before['final_points']} 条变成了 {n} 条：校对只改数值，不能删测试点、也不能改坏表格")
    elif step == "tests-plan":
        if not (ws.auto / "用例清单.md").exists():
            probs.append("没写 autotest/用例清单.md")
        elif not all(k in read(ws.auto / "用例清单.md") for k in ("对应测试点", "前置条件", "操作步骤", "预期结果")):
            probs.append("用例清单要按格式写成给人审的表：| 用例编号 | 对应测试点 | 用例名称 | 前置条件（要准备的数据） | 操作步骤 | 预期结果 | 怎么测 |，"
                         "技术细节放到最后“## 给写代码的技术说明”")
        elif v.get("req_dir") and (ws.root / v["req_dir"] / "最终测试点.md").exists():
            # 每条定稿测试点都要有着落：有用例，或者写明为什么不做接口用例（以前漏了 7 条，连清单里都没出现）
            plan = read(ws.auto / "用例清单.md")
            nos = [p["no"].strip() for p in parse_points(ws.root / v["req_dir"] / "最终测试点.md") if p.get("no")]
            rid = v["req"]
            missing = [f"{rid}-{n}" for n in nos if not re.search(rf"{re.escape(rid)}-{re.escape(n)}(?!\d)", plan)]
            if missing:
                probs.append(f"这些定稿测试点在用例清单里没出现：{'、'.join(missing[:20])}。"
                             "每条要么有对应的用例（新写的、已有的都列在“## 用例”表里，写上编号），要么写进清单里“## 不做接口用例的测试点”一节，"
                             "说明原因（手工测、要改配置、看埋点后台……）；已有用例覆盖的不要放进“不做接口用例”")
        if (ws.auto / "用例清单.md").exists():
            # 已有的用例也要列在表里、按新规则复核：以前清单只写新用例，已有用例的说明从清单里消失，写错的预期没人再看
            plan = read(ws.auto / "用例清单.md")
            probs += bad_wiki_refs(ws, plan)
            gone = [f"{k}（{fn}）" for k, fn in existing_cases(ws, v["tests_dir"], v.get("req")).items()
                    if not re.search(rf"^\|\s*\**{re.escape(k)}\**\s*\|", plan, re.M)]
            if gone:
                probs.append(f"这些已有用例没列在“## 用例”表里：{'、'.join(gone[:20])}。已有用例也要列（编号不变，说明照上一版清单或用例代码写），"
                             "并按规则复核预期；写错的改正，再在“## 已有用例要改的地方”里写清改什么、为什么")
    if step in ("cfg-check", "tests-write", "tests-fix"):
        for p in written:
            if p.suffix == ".py":
                try:
                    py_compile.compile(str(p), doraise=True, cfile=str(ws.root / ".qa" / "pyc_check.pyc"))
                except py_compile.PyCompileError as e:
                    probs.append(f"{ws.rel(p)} 有语法错误：{str(e.msg)[-600:]}")
        if step in ("tests-write", "tests-fix"):
            p2, notes = check_test_files(ws, written)
            probs += p2
            for n in notes:
                out("  提醒：" + n)
        if step in ("tests-write", "tests-fix") and not probs:
            r = run([sys.executable, "-m", "pytest", v["tests_dir"].split("/", 1)[1], "--collect-only", "-q", "-p", "no:cacheprovider"],
                    cwd=ws.auto, env=sub_env({"PYTHONDONTWRITEBYTECODE": "1", "QA_TARGET_URL": "http://127.0.0.1:9"}), timeout=300)
            if r.returncode not in (0, 5):  # 5 = 一个用例都没有
                probs.append("pytest 收集用例失败（导入错误、夹具名不对等）：\n" + (r.stdout + r.stderr).strip()[-3000:])
        (ws.root / ".qa" / "pyc_check.pyc").unlink(missing_ok=True)
    return probs


def shared_rows(ws: Ws) -> dict[str, set[str]]:
    """几张共用表现在各有哪些行（按第一格认）：整理知识库前后对比，防止整份覆盖时把别人写的行弄丢。"""
    from .common import md_tables  # noqa: E402
    res = {}
    for rel in ("模块清单.md", "耦合关系.md", "过时资料.md", "配置关联.md"):
        p = ws.wiki / rel
        if p.exists():
            res[rel] = {r[0].strip()[:40] for t in md_tables(read(p)) for r in t[1:] if r and r[0].strip()}
    return res


def shared_keys(ws: Ws) -> dict[str, set[tuple[str, ...]]]:
    """几张共用表现在各有哪些行（按改表块认行的那几格）：跑一步前记下，不在里面的就是这一步新加的。"""
    from .common import md_tables  # noqa: E402
    return {rel: {_row_key(c, n) for t in md_tables(read(ws.root / rel)) for c in t[1:]} if (ws.root / rel).exists() else set()
            for rel, n in SHARED_TABLES.items()}


def drop_bad_new_rows(ws: Ws, before: dict) -> list[str]:
    """这一步新加的过时登记对不上原文：从表里撤掉，问题照样发回去让模型改好重新加。
    不撤的话，模型改的正好是认行的那几格（抄错的原文），改好的行会加成新行，错的那行一直留在表里，检查永远不过。
    这一步以前就有的行（人审过的）不动。"""
    rel = f"wiki/{OBSOLETE}"
    old, n = (before.get("keys") or {}).get(rel), SHARED_TABLES[rel]
    if old is None:
        return []
    bad = [(r, m) for r, m in obsolete_bad_rows(ws) if _row_key(r["cells"], n) not in old]
    if not bad:
        return []
    drop = {_row_key(r["cells"], n) for r, _ in bad}
    p = ws.root / rel
    keep = [x for x in read(p).splitlines() if not ((c := md_cells(x)) and not md_sep(c) and _row_key(c, n) in drop)]
    write(p, "\n".join(keep).rstrip() + "\n")
    out(f"  {rel}：这一步新加的 {len(bad)} 行对不上原文，先从表里撤掉了（{'、'.join(' / '.join(k for k in key if k)[:40] for key in drop)}）")
    return [f"{m}。这一行是这一步新加的，多半是原文没抄对，框架已经把它从表里撤掉了（撤掉的行：{('| ' + ' | '.join(r['cells']) + ' |')[:300]}）；"
            "要登记就用 read_doc 读原文、照原样抄“过时的原文”，再用“改表”块重新加这一行" for r, m in bad]


def shared_in(allow: list[str], deny: list[str]) -> list[str]:
    return [t for t in SHARED_TABLES if any(fnmatch.fnmatch(t, a) for a in allow) and not any(fnmatch.fnmatch(t, d) for d in deny)]


def output_rules(allow: list[str], deny: list[str]) -> str:
    shared = shared_in(allow, deny)
    rows = ("\n\n共用表（" + "、".join(shared) + "）要加行、改行时**不用整份重写**，用“改表”块只写要加和要改的行（表头不用写）：\n\n"
            "===== 改表：wiki/耦合关系.md =====\n| 新的共用数值 | …（每行格数和表头一样） |\n| 原来就有的那行（第一格照原样抄） | …改过以后的整行 |\n===== 改表结束 =====\n\n"
            "框架按第一格认行（过时资料.md、配置关联.md 按前三格）：和现有的哪一行一字不差就替换那一行，没有的加到表尾；"
            "所以改已有的行时，这几格要照原样抄。只有要删行时才用“===== 文件：…”整份输出这张表，并在说明里讲清删了哪几行、为什么。"
            if shared else "")
    return ("## 输出格式（框架按这个格式写文件，必须照做）\n\n"
            "要新建或修改的每个文件写一段，写**完整的文件内容**（不是只写改动的地方），没改的文件不要输出：\n\n"
            "===== 文件：wiki/modules/示例.md =====\n（这个文件的完整内容）\n===== 文件结束 =====" + rows + "\n\n"
            f"只能写这些文件：{'、'.join(allow)}" + (f"；不能写：{'、'.join(deny)}（框架自己记）" if deny else "") + "。\n"
            "全部文件写完后，可以再写一节“## 给人看的说明”：这次改了什么、拿不准的地方、需要人确认的问题。")


def build_prompt(ws: Ws, step: str, v: dict, tools_ok: bool, limit: int = 0) -> tuple[str, str]:
    """limit：这个模型提示词最多多少字（模型清单的 max_input_chars，本地小模型用）。超过时按优先级舍资料（排在后面的先舍），
    任务说明、需求、输出要求不动；这些本身就装不下时停下来报错，不悄悄截断。"""
    if step in ("testpoints", "clarify"):
        system, user, skipped = build_req_prompt(ws, v["req"], step, limit=max(0, limit - 400), tools_ok=tools_ok)
        if skipped:
            out(f"（知识库放不下的页 {len(skipped)} 个，提示词里列了目录" + ("、模型可以自己读" if tools_ok else "") +
                f"：{'、'.join(skipped[:5])}{'…' if len(skipped) > 5 else ''}）")
    elif step == "triage":
        system, user = build_triage_prompt(ws, v["run"])
    else:
        parts = build_context(ws, step, v).split(PART)
        vals = {**v, "context": ""}
        vals["wiki_rules"] = render(ws.prompt_text("api/wiki-rules.md"), vals).strip()
        system = render(ws.prompt_text("api/system.md"), vals).strip()
        spec = STEPS[step]
        rules = "\n\n" + output_rules(*allowed(ws, spec, v)) if spec["mode"] == "files" else ""
        if limit:
            fixed = len(system) + len(render(ws.prompt_text(f"api/{step}.md"), vals)) + len(rules) + 400
            raw = sum(len(p) for p in parts)
            parts = fit_parts(parts, limit - fixed)
            if sum(len(p) for p in parts) < raw:
                out(f"  资料 {raw} 字，这个模型装不下（max_input_chars {limit}），排在后面的资料舍掉或压短到 {sum(len(p) for p in parts)} 字（提示词里注明了舍掉什么）。")
        vals["context"] = "\n\n".join(parts)
        tpl = ws.prompt_text(f"api/{step}.md")
        user = render(coverage.with_items(tpl) if "items" in vals else tpl, vals).strip() + rules
    if v.get("more"):
        user += f"\n\n## 接着写\n\n上一轮说还没写：{v['more']}。这次接着写这些（已经写好的文件不要再输出）；还写不完的，照样在说明里写“还没写：…”。"
    system += f"\n\n（任务代号：{step}）"
    if tools_ok:
        system += ("\n\n资料不够时可以调用工具自己查（检索文档、找表查表、查历史缺陷、读工作区文件），查清楚再写；不要凭印象写数值和规则。"
                   "查完给出最终结果时，只输出要求的内容。")
    return system, user


# ───────────────────────── 调模型（重试、换模型、检查不过让模型改） ─────────────────────────

EMPTY_HINTS = ("（没有结果）", "没找到", "没有这个", "代码里没找到", "这个查询前面已经查过", "不给读", "只能读", "（资料索引里没找到")


def call_models(ws: Ws, step: str, models: list[tuple[str, dict]], system: str, user: str, extra: dict,
                hide: str | None = None, deadline: float | None = None, log: list | None = None) -> tuple[str, qa_models.Result]:
    g = {**gen_cfg(ws), **{k: v for k, v in model_limits(models, gen_cfg(ws)).items() if k != "max_input_chars"}}
    tools = tool_list(ws)
    # 知识页整页给；模型清单里给某个模型单独配了 tool_chars / max_input_chars 的（本地小模型，上下文短）还按 tool_chars 截
    small = any(m.get("tool_chars") or m.get("max_input_chars") for _, m in models)
    base = tool_runner(ws, int(g["tool_chars"]), hide, page_limit=int(g["tool_chars"]) if small else PAGE_CHARS, prompt=system + "\n" + user)

    def runner(name: str, a: dict) -> str:  # 每次查了什么、查到没有都记下来：经常查空说明缺资料或缺工具
        res = base(name, a)
        if log is not None:
            first = next((x for x in res.strip().splitlines() if x.strip()), "")
            log.append({"name": name, "args": a, "chars": len(res), "empty": any(h in first[:80] for h in EMPTY_HINTS), "first": first[:150]})
        return res
    last = (models[0][0], qa_models.Result(ok=False, error="没调用"))
    for i, (label, m) in enumerate(models):
        for attempt in range(int(g["retries"]) + 1):
            r = qa_models.call(m, system, user, cwd=ws.root, tools=tools, run_tool=runner, max_turns=int(g["max_tool_turns"]), deadline=deadline)
            log_call(ws, step, label, r, attempt=attempt + 1, **extra)
            last = (label, r)
            if r.ok:
                return last
            if not r.extra.get("transient") or attempt == int(g["retries"]) or (deadline and time.monotonic() >= deadline):
                break
            wait = float(g["retry_wait"]) * (2 ** attempt)
            out(f"  {label} 临时故障：{r.error[:200]}。{wait:g} 秒后重试（第 {attempt + 1} 次）……")
            time.sleep(wait)
        if i + 1 < len(models):
            out(f"  {label} 失败：{r.error[:300]}。换下一个模型 {models[i + 1][0]}。")
    return last


def write_single(ws: Ws, step: str, v: dict, label: str, r: qa_models.Result) -> Path:
    body = strip_fence(r.text).strip() + "\n"
    if step == "testpoints":
        p = ws.root / v["req_dir"] / "测试点.md"
        body, n = normalize_point_ids(body)
        if n:
            out(f"  测试点编号统一成了 TP-01～TP-{n:02d}（模型写的是别的格式）")
        meta = ws.req_meta(v["req"])
        note = "" if not meta.get("no_clarify") else "\n> 注意：这个需求没做需求澄清（--no-clarify），需求里没写清的地方以“需要和策划确认的问题”为准。\n"
        write(p, f"<!-- 生成：{label}（{r.model_id}），{now_iso()}，{usage_line(r)} -->\n" + note + "\n" + body)
        meta["model"] = label
        meta["items_sha"] = coverage.req_sha(ws, v["req"])
        ws.save()
    elif step == "clarify":
        p = clarify.path_of(ws, v["req"])
        rows, carried = clarify.save(ws, v["req"], body, f"<!-- 生成：{label}（{r.model_id}），{now_iso()}，{usage_line(r)}。“结论”列由人填 -->")
        if carried:
            out(f"  以前答过的 {carried} 个问题，结论已经带回来了")
    elif step == "triage":
        p = ws.root / v["run_dir"] / "归因.md"
        write(p, f"<!-- 生成：{label}（{r.model_id}），{now_iso()}，{usage_line(r)}。要人确认 -->\n\n" + body)
    elif step == "compare":
        p = ws.root / v["run_dir"] / "差异归因.md"
        write(p, f"<!-- 生成：{label}（{r.model_id}），{now_iso()}，{usage_line(r)}。要人确认 -->\n\n" + body)
    else:  # wiki-lint
        p = ws.root / "metrics" / f"知识库检查_{stamp()}.md"
        write(p, f"<!-- 生成：{label}（{r.model_id}），{now_iso()}。只列清单，改哪些由人定 -->\n\n" + body)
    return p


def run_step(ws: Ws, step: str, v: dict, models: list[tuple[str, dict]], args) -> tuple[bool, list[Path], list[str]]:
    """跑一步：返回 (检查是否通过, 写了哪些文件, 剩下的问题)。"""
    g = gen_cfg(ws)
    spec = STEPS[step]
    tools_ok = bool(tool_list(ws)) and any(m.get("provider") in qa_models.TOOL_PROVIDERS and not m.get("no_tools") for _, m in models) \
        and not getattr(args, "no_tools", False)
    if getattr(args, "no_tools", False):
        models = [(n, {**m, "no_tools": True}) for n, m in models]
    limit = model_limits(models, g)["max_input_chars"]
    system, user = build_prompt(ws, step, v, tools_ok, limit)
    rec = ws.root / ".qa" / "gen" / (f"{stamp()}-{step}" + (f"-{v['req']}" if v.get("req") else ""))
    n = 2
    while True:  # 同一秒里连着跑、几个需求同时跑：建文件夹建不成就加序号，别把别人的提示词盖掉
        try:
            rec.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            rec = rec.with_name(f"{rec.name.rsplit('-n', 1)[0]}-n{n}")
            n += 1
    gi = ws.root / ".gitignore"
    if ".qa/gen/" not in (read(gi) if gi.exists() else ""):  # 每次的提示词和输出留着查问题，但很大，不进 git
        write(gi, (read(gi).rstrip("\n") + "\n" if gi.exists() else "") + ".qa/gen/\n")
    write(rec / "提示词.md", f"# system\n\n{system}\n\n# user\n\n{user}\n")
    if getattr(args, "dry_run", False):
        n = len(system) + len(user)
        out(f"只拼提示词、没调模型：{n} 字（中文大约 {n * 2 // 3}～{n} token），" + ("模型还可以自己查资料。" if tools_ok else "不带查资料工具。") +
            f"\n提示词存在 {ws.rel(rec / '提示词.md')}")
        return True, [], []
    before = {"wiki": wiki_check(ws)[0] if step.startswith("wiki-") or step == "feedback" else [],
              "links": {(r["from"], r["col"], r["to"]): r["verdict"] for r in link_page_rows(ws)},
              "rows": shared_rows(ws) if step.startswith("wiki-") or step == "feedback" else {},
              "keys": shared_keys(ws) if step.startswith("wiki-") or step == "feedback" else {}}
    if step == "cfg-check":
        before["final_points"] = len(parse_points(ws.root / v["req_dir"] / "最终测试点.md"))
    extra = {"req": v.get("req")} if v.get("req") else ({"run": v["run_dir"]} if v.get("run_dir") else {})
    written: list[Path] = []
    probs: list[str] = []
    prompt = user
    # 出测试点、列待确认问题时不给看这个需求以前的测试点和审核结果（免得照抄；重新生成、bench 对比、稳定性测试时尤其要紧）
    hide = Path(v["req_dir"]).name if step in ("testpoints", "clarify") else None
    tool_log: list[dict] = []
    deadline = time.monotonic() + float(g["step_timeout"])  # 一步的总时限：查资料、返工、重试都算在里面
    for rnd in range(int(g["repair_rounds"]) + 1):
        if rnd and time.monotonic() >= deadline:
            out(f"  这一步已经用了 {int(float(g['step_timeout']))} 秒（gen.step_timeout），不再返工，剩下的问题留给人看。")
            break
        before_n = len(tool_log)
        v.pop("_truncated", None)  # 只看最后一轮有没有被截断
        label, r = call_models(ws, step, models, system, prompt, {**extra, "round": rnd + 1}, hide, deadline, tool_log)
        write(rec / f"输出_{rnd + 1}.md", r.text or f"（失败：{r.error}）")
        calls = r.extra.get("tool_calls") or []
        empty = sum(1 for c in tool_log[before_n:] if c["empty"])
        if tool_log:
            write(rec / "查资料记录.md", tool_log_text(tool_log))
        out(f"{'调用' if rnd == 0 else '让模型修改，调用'} {label}：" + (usage_line(r) if r.ok else f"失败：{r.error[:300]}") +
            (f"；查了 {len(calls)} 次资料（{'、'.join(sorted({c['name'] for c in calls}))}）" + (f"，其中 {empty} 次没查到" if empty else "") if calls else ""))
        if not r.ok:
            return False, written, [f"模型调用失败：{r.error}"]
        if r.extra.get("truncated"):
            out("  ⚠️ 输出被截断了：调大这个模型的 max_tokens，或把这一步拆小（比如 wiki-build --module 少几个模块）" +
                ("；写用例会自动分批接着写" if step == "tests-write" else ""))
            v["_truncated"] = True
        if spec["mode"] == "single":
            written = [write_single(ws, step, v, label, r)]
            probs = check_step(ws, step, v, written, before)
            fix_text = r.text
        else:
            a, d = allowed(ws, spec, v)
            blocks, probs, note = parse_blocks(ws, r.text, a, d)
            if note:
                write(rec / "给人看的说明.md", note + "\n")
                shown = note if len(note) <= 1500 else note[:1500] + f"\n…（还有 {len(note) - 1500} 字，全文见 {ws.rel(rec / '给人看的说明.md')}）"
                out("模型的说明：" + shown.replace("\n", "\n  "))
            v["_note"] = note
            if not blocks and spec.get("may_be_empty") and note and all(p.startswith("没找到文件块") for p in probs):
                return True, written, []  # 模型判断没有要改的
            if blocks:
                for rel, body in blocks:
                    p = ws.root / rel
                    write(p, body)
                    if p not in written:
                        written.append(p)
                if any(rel.startswith("wiki/") for rel, _ in blocks):
                    from .wiki import ensure_index  # noqa: E402
                    added = ensure_index(ws)
                    if added:
                        out(f"  目录 wiki/index.md 漏了 {len(added)} 页，框架自己补上了：{'、'.join(added)}")
                        if ws.wiki / "index.md" not in written:
                            written.append(ws.wiki / "index.md")
                probs += check_step(ws, step, v, [ws.root / rel for rel, _ in blocks], before)
            fix_text = r.text
        if not probs:
            return True, written, []
        if rnd < int(g["repair_rounds"]):
            out(f"  检查发现 {len(probs)} 个问题，发回去让模型改：" + "；".join(x.splitlines()[0][:120] for x in probs[:3]))
            fix = ("\n\n## 你上一次的输出\n\n" + clip(fix_text, max(3000, limit // 3) if limit else 60000) + "\n\n## 框架检查发现的问题（改好后重新输出"
                   + ("完整的测试点" if spec["mode"] == "single" else "需要改的文件，每个都写完整内容" +
                      ("；共用表照样用“改表”块，只写要加、要改的行" if shared_in(a, d) else "")) + "）\n\n" +
                   "\n".join(f"- {x}" for x in probs))
            base = user
            if limit and len(system) + len(user) + len(fix) > limit:  # 小模型装不下：资料再压短一些，给上一次的输出和问题腾地方
                base = build_prompt(ws, step, v, tools_ok, max(4000, limit - len(fix)))[1]
            prompt = base + fix
    return False, written, probs


def tool_log_text(log: list[dict]) -> str:
    """查资料记录：模型每次调了什么工具、查什么、结果多长、查到没有。经常查空 = 资料里没有，或者缺这类工具。"""
    rows = [f"| {i} | {c['name']} | {json.dumps(c['args'], ensure_ascii=False)[:160].replace('|', '/')} | {c['chars']} | "
            f"{'没查到' if c['empty'] else '查到'} | {c['first'].replace('|', '/')} |" for i, c in enumerate(log, 1)]
    empty = sum(1 for c in log if c["empty"])
    by = {}
    for c in log:
        by[c["name"]] = by.get(c["name"], 0) + 1
    return (f"# 查资料记录\n\n共 {len(log)} 次，没查到 {empty} 次；按工具：{'、'.join(f'{k} {n} 次' for k, n in by.items())}\n\n"
            "| # | 工具 | 查什么 | 结果字数 | 查到没有 | 结果第一行 |\n|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")


TP_ID = re.compile(r"TP-\d+")


def normalize_point_ids(body: str) -> tuple[str, int]:
    """测试点编号统一成 TP-01、TP-02……（模型偶尔写成 A01、1、T1）；正文里引用到的旧编号一起换掉。返回 (新正文, 改了几个)。"""
    from .common import md_tables  # noqa: E402
    for table in md_tables(body):
        head = table[0]
        if not any("测试点" in h for h in head) or not any("编号" in h for h in head):
            continue
        i = next(i for i, h in enumerate(head) if "编号" in h)
        ids = [r[i].strip() for r in table[1:] if i < len(r) and r[i].strip()]
        if not ids or all(TP_ID.fullmatch(x) for x in ids) or len(set(ids)) != len(ids):
            return body, 0
        mapping = {old: f"TP-{n:02d}" for n, old in enumerate(ids, 1)}
        lettered = all(re.search(r"[A-Za-z]", x) for x in ids)  # 纯数字编号（1、2…）不去替换正文，免得把“10 斤”换掉
        pat = re.compile(r"(?<![A-Za-z0-9-])(" + "|".join(re.escape(x) for x in sorted(mapping, key=len, reverse=True)) + r")(?![A-Za-z0-9])")
        lines = []
        for line in body.splitlines():
            cells = line.split("|")
            if line.strip().startswith("|") and len(cells) > i + 1 and cells[i + 1].strip() in mapping:  # 表格里这一行的编号格
                cells[i + 1] = f" {mapping[cells[i + 1].strip()]} "
                rest = "|".join(cells[i + 2:])
                line = "|".join(cells[:i + 2]) + "|" + (pat.sub(lambda m: mapping[m.group(1)], rest) if lettered else rest)
            elif line.strip().startswith("|") and len(cells) > 3 and re.match(r"\s*\**[NQC]\d+", cells[1]):  # 需求条目对照表的“测试点”格
                cells[2] = pat.sub(lambda m: mapping[m.group(1)], cells[2])
                line = "|".join(cells)
            elif lettered and not line.strip().startswith("|"):
                line = pat.sub(lambda m: mapping[m.group(1)], line)
            lines.append(line)
        return "\n".join(lines) + ("\n" if body.endswith("\n") else ""), len(mapping)
    return body, 0


# ───────────────────────── 每一步做完以后 ─────────────────────────

def after_step(ws: Ws, step: str, v: dict, ok: bool, written: list[Path], args) -> None:
    rels = [ws.rel(p) for p in written]
    if step == "clarify" and written:
        rows = clarify.load(ws, v["req"])
        if not rows:
            out(f"AI 认为需求 {v['req']} 没有需要确认的问题（理由见 {rels[0]}）。可以出测试点：{qa_cmd()} gen testpoints {v['req']}")
        else:
            st = clarify.state(ws, v["req"])
            nb = sum(1 for c in rows if clarify.blocking(c))
            kinds = {}
            for c in rows:
                kinds[c["type"]] = kinds.get(c["type"], 0) + 1
            out(f"列了 {len(rows)} 个待确认问题（{'、'.join(f'{k} {n}' for k, n in kinds.items())}；阻塞 {nb} 个）：{rels[0]}")
            for c in rows[:20]:
                out(f"  {c['no']}【{c['type']}{'·阻塞' if clarify.blocking(c) else ''}】{c['q'][:80]}" + (f" → 已答：{c['answer'][:30]}" if clarify.answered(c) else ""))
            if st["state"] == "done":
                out(f"阻塞问题都答过了，可以出测试点：{qa_cmd()} gen testpoints {v['req']}")
            else:
                out(f"下一步：人在“结论”列填答案（写选项字母或自己的话），阻塞的答完再 {qa_cmd()} gen testpoints {v['req']}")
        run_hook(ws, "after_clarify_ready", {"QA_REQ": v["req"], "QA_CLARIFY": str(written[0])})
    elif step == "testpoints" and written:
        pts = parse_points(written[0])
        out(f"已生成 {rels[0]}（{len(pts)} 条）。")
        for g in coupling_gaps(ws, v["req"], pts):
            out(f"  ⚠️ 耦合提醒：{g}")
        if ok and getattr(args, "review", False):
            d = ws.root / v["req_dir"]
            n = make_review(ws, written[0], d / "审核.md", d.name)
            out(f"审核表已生成：{ws.rel(d / '审核.md')}（{n} 条），等人审。")
            run_hook(ws, "after_review_ready", {"QA_REQ": v["req"], "QA_REVIEW": str(d / "审核.md")})
        else:
            out(f"下一步：{qa_cmd()} review {v['req']}，请人审核。")
    elif step == "triage" and written:
        out(f"已写 {rels[0]}。请人确认，真缺陷用 {qa_cmd()} defect new 登记。")
    elif step == "compare" and written:
        from .compare import verdict_rows  # noqa: E402  上层模块，在函数里导入免得循环
        cnt = {}
        for k, (x, _) in verdict_rows(read(written[0])).items():
            cnt.setdefault(x, []).append(k)
        out(f"已写 {rels[0]}：" + "；".join(f"{k} {len(x)} 处（{'、'.join(x[:12])}{'…' if len(x) > 12 else ''}）" for k, x in cnt.items()))
        out(f"请人确认：“没人提过”的是重点怀疑的回归缺陷，确认是改坏了的用 {qa_cmd()} defect new 登记；“这版要改的”也看一眼依据对不对。")
    elif step == "wiki-lint" and written:
        out(f"检查清单：{rels[0]}。改哪些由人定。")
    elif step in ("wiki-build", "wiki-update", "wiki-merge", "feedback") and written:
        log = ws.wiki / "log.md"
        line = f"- {today()} 直接调模型{STEPS[step]['title']}" + (f"（需求 {v['req']}）" if v.get("req") else "") + \
               f"：改了 {'、'.join(r.replace('wiki/', '') for r in rels)}（待人审）"
        write(log, (read(log).rstrip("\n") + "\n" if log.exists() else "# 知识库变更记录\n\n") + line + "\n")
        out(f"改了 {len(rels)} 页：{'、'.join(rels)}。知识库改动没有提交，请人审（打开 wiki/ 看，或 git diff）。")
        commit = {"wiki-merge": f' --merged {v.get("req")}', "feedback": f' --feedback {v.get("ids")}'}.get(step, "")
        out(f"人审通过后：{qa_cmd()} wiki commit -m \"{STEPS[step]['title']}：……\"{commit}")
    elif step == "wiki-merge" and ok and not written:
        out(f"模型判断需求 {v['req']} 没有要写进知识库的新规则（理由见上面的说明）。人同意后运行 {qa_cmd()} req merged {v['req']}")
    elif step == "req-change" and written and ok:
        ch = pending_change(ws, v["req"])
        cdir = ws.root / v["change_dir"]
        n = make_review(ws, written[0], cdir / "审核.md", f"{ws.req_dir(v['req']).name}（需求变更 {cdir.name.replace('变更_', '')}）")
        if ch:
            ch["status"] = "待审核"
            ws.save()
        out(f"测试点变更：{rels[0]}；变更审核表已生成：{ws.rel(cdir / '审核.md')}（{n} 条，只有变动和回归项）。人填完运行 {qa_cmd()} accept {v['req']}")
        run_hook(ws, "after_review_ready", {"QA_REQ": v["req"], "QA_REVIEW": str(cdir / "审核.md")})
    elif step == "cfg-check" and written:
        out(f"改了：{'、'.join(rels)}。人确认后运行 {qa_cmd()} req cfg-checked {v['req']}")
    elif step == "api-doc" and written:
        out(f"写了：{'、'.join(rels)}。请人核对（尤其是调试接口、造数据的办法），之后设计、写用例时会一起放进提示词。")
    elif step == "tests-plan" and written:
        fac = ws.auto / "组合因素.md"
        if fac.exists() and fac in written:
            from .wiki import cmd_combos  # noqa: E402
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_combos(type("A", (), {"file": str(fac), "ws": str(ws.root)})())
            out(f"已按 {ws.rel(fac)} 生成两两组合：autotest/组合因素_两两组合.md")
        out(f"用例清单：{'、'.join(rels)}。请人审清单，确认后运行 {qa_cmd()} gen tests-write{v.get('target_opt', '')}")
    elif step == "tests-write" and written:
        out(f"写了：{'、'.join(rels)}。请人看断言，然后 {qa_cmd()} autotest run{v.get('target_opt', '')}（服务没在跑加 --start）。"
            f"跑完用例自己出错（{'、'.join(FIXABLE)}）的，{qa_cmd()} gen tests-fix 让 AI 照报错修")
    elif step == "tests-fix" and written:
        # 根因和改法记进那次运行的文件夹：之后重跑通过时，人能查到为什么改了用例（不用再另写归因）
        rec = ws.root / v["fix_run"] / "修用例记录.md"
        write(rec, (read(rec).rstrip() + "\n\n" if rec.exists() else "# 修用例记录（gen tests-fix）\n\n") +
              f"## {now_iso()[:16].replace('T', ' ')}\n\n修的用例：\n{v['fix_list']}\n\n改的文件：{'、'.join(rels)}\n\n{v.get('_note') or '（模型没写说明）'}\n")
        out(f"改了：{'、'.join(rels)}。根因和改法记在 {ws.rel(rec)}。请人看改动（git diff），然后只重跑上次没过的："
            f"{qa_cmd()} autotest run --rerun{v.get('target_opt', '')}（服务没在跑加 --start）")
    if step in ("tests-write", "tests-fix") and written:
        changed = []
        for p in written:
            old = (v.get("_old_src") or {}).get(str(p))
            if old is not None and p.exists():
                changed += [f"{ws.rel(p)} {x}" for x in assert_changes(old, read(p))]
        if changed:
            out(f"⚠️ 这次改了已有用例的业务断言（{len(changed)} 个用例），请人逐条看该不该改——不许为了让用例通过去改断言；"
                "期望写错了才改，依据要写在说明或注释里：")
            for c in changed[:30]:
                out("  · " + c)


def wiki_build_rest(ws: Ws, args) -> int:
    """模块清单里还没整理的模块，按清单顺序每批 --batch 个整理完。一批失败不停：记下来接着做下一批，最后汇总。"""
    cat = module_catalog(ws)
    if not any(m["listed"] for m in cat):
        out(f"还没有模块清单：先 {qa_cmd()} gen wiki-build（建清单），人审过再整理全部模块。")
        return 1
    batch = max(1, int(getattr(args, "batch", 3) or 3))
    tried: set[str] = set()
    failed: list[str] = []
    rounds, total = 0, len([m for m in cat if m["listed"] and m["name"] not in set(ws.modules())])
    while True:
        built = set(ws.modules())
        todo = [m["name"] for m in module_catalog(ws) if m["listed"] and m["name"] not in built and m["name"] not in tried]
        if not todo:
            break
        rounds += 1
        part = todo[:batch]
        tried.update(part)
        out(f"\n===== 第 {rounds} 批（还剩 {len(todo)} 个没整理，共 {total} 个）：{'、'.join(part)} =====")
        args.module = ",".join(part)
        code = run_one(ws, "wiki-build", args)
        miss = [m for m in part if m not in set(ws.modules())]
        if code or miss:
            failed += miss or part
    left = [m["name"] for m in module_catalog(ws) if m["listed"] and m["name"] not in set(ws.modules())]
    if rounds and not getattr(args, "no_xref", False):
        # 每批只看得到当时已有的页：第一批写耦合、风险时别的模块还没整理。全部写完再从头核一遍共用表
        out("\n===== 交叉补全：全部模块页写完了，从头核一遍耦合关系、风险清单、配置关联、过时资料 =====")
        args.module, args.xref = None, True
        run_one(ws, "wiki-build", args)
        args.xref = False
    out(f"\n全部整理完：跑了 {rounds} 批。" + (f"⚠️ 还没有页的模块：{'、'.join(left)}（看上面每批的问题；模块名带斜杠的要先在清单里改名）" if left else "清单里的模块都有页了。") +
        f"知识库改动没有提交：人审后 {qa_cmd()} wiki check、{qa_cmd()} wiki commit -m \"整理全部模块页\"")
    return 1 if left else 0


def cmd_gen(args) -> int:
    ws = ws_from_args(args)
    step = args.what
    if step not in STEPS:
        out("没有这一步。可选：" + "、".join(STEPS))
        return 1
    if step == "wiki-build" and getattr(args, "rest", False) and not getattr(args, "dry_run", False):
        return wiki_build_rest(ws, args)
    reqs = [x.strip() for x in (getattr(args, "req", None) or "").replace("，", ",").split(",") if x.strip()]
    if len(reqs) > 1 or getattr(args, "parallel", 0):
        return run_parallel(ws, step, reqs, args)
    return run_one(ws, step, args)


PARALLEL_STEPS = ("clarify", "testpoints", "req-change", "cfg-check")


def run_parallel(ws: Ws, step: str, reqs: list[str], args) -> int:
    """几个需求同时跑同一步：每个需求一个子进程，最多同时 --parallel 个。只给只写自己需求文件夹的步骤用；
    改共用文件的步骤（整理知识库、并进知识库、写用例……）要排队，不能并行。每个需求的输出存一个日志。"""
    import subprocess  # noqa: E402
    if step not in PARALLEL_STEPS:
        out(f"{step} 会改共用的文件（知识库、用例目录），不能几个需求同时跑。能并行的：{'、'.join(PARALLEL_STEPS)}")
        return 1
    if not reqs:
        out(f"要写需求编号，逗号分隔：{qa_cmd()} gen {step} R001,R002,R003 --parallel 3")
        return 1
    n = max(1, int(getattr(args, "parallel", 0) or len(reqs)))
    logs = ws.root / ".qa" / "gen" / f"{stamp()}-并行-{step}"
    logs.mkdir(parents=True, exist_ok=True)
    flags = []
    for name in ("model",):
        if getattr(args, name, None):
            flags += [f"--{name}", str(getattr(args, name))]
    for name in ("review", "no_clarify", "force", "no_tools"):
        if getattr(args, name, False):
            flags.append("--" + name.replace("_", "-"))
    out(f"{len(reqs)} 个需求同时跑 {STEPS[step]['title']}（最多同时 {n} 个）：{'、'.join(reqs)}；每个的输出在 {ws.rel(logs)}")
    t0, procs, pending, results = time.monotonic(), {}, list(reqs), {}
    while pending or procs:
        while pending and len(procs) < n:
            rid = pending.pop(0)
            f = (logs / f"{rid}.log").open("w", encoding="utf-8")
            procs[rid] = (subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent.parent / "qa.py"), "--ws", str(ws.root),
                                            "gen", step, rid, *flags], stdout=f, stderr=subprocess.STDOUT, env=sub_env()), f, time.monotonic())
        for rid, (p, f, st) in list(procs.items()):
            if p.poll() is not None:
                f.close()
                results[rid] = (p.returncode, round(time.monotonic() - st))
                del procs[rid]
                last = [x for x in read(logs / f"{rid}.log").splitlines() if x.strip()][-1:] or [""]
                out(f"  {rid}：{'完成' if p.returncode == 0 else '没成功（退出码 ' + str(p.returncode) + '）'}，{results[rid][1]} 秒；{last[0][:150]}")
        time.sleep(0.5)
    bad = [r for r, (c, _) in results.items() if c != 0]
    out(f"全部跑完：{len(reqs)} 个需求，用时 {round(time.monotonic() - t0)} 秒（一个一个跑要 {sum(s for _, s in results.values())} 秒）" +
        (f"；没成功的：{'、'.join(bad)}，看各自的日志" if bad else ""))
    return 1 if bad else 0


def run_one(ws: Ws, step: str, args) -> int:
    try:
        v = prompt_values(ws, step, args)
    except StepSkip as e:
        out(str(e))
        return e.code
    models = pick_models(ws, getattr(args, "model", None), step)
    if step in ("tests-write", "tests-fix"):  # 记下改之前的用例代码：改了已有用例的业务断言要列给人看
        roots = [ws.root / v["tests_dir"], ws.auto / "tools"]
        v["_old_src"] = {str(p): read(p) for d in roots if d.exists() for p in d.rglob("*.py")}
        if (ws.auto / "invariants.py").exists():
            v["_old_src"][str(ws.auto / "invariants.py")] = read(ws.auto / "invariants.py")
    out(f"直接调模型：{STEPS[step]['title']}" + (f"（{v['req']}）" if v.get("req") else "") + f"，模型 {'、'.join(n for n, _ in models)}……")
    ok, written, probs = run_step(ws, step, v, models, args)
    more = 0
    # 写文件的步骤输出被截断时，最后一个没写完的文件会被丢掉：自动让模型接着写（写用例还认模型自己说的“还没写：…”）
    while STEPS[step]["mode"] == "files" and (ok or v.get("_truncated")) and more < 4 and not getattr(args, "dry_run", False):
        # 模型常给它加粗、加标题（“**还没写**：…”“### 还没写：…”），记号要容忍
        m = re.search(r"还没写[*_`\s]*[：:][*_`\s]*(.+)", v.get("_note") or "") if step == "tests-write" else None
        left = m.group(1).strip() if m and m.group(1).strip() and not re.match(r"^[（(]?(无|没有)", m.group(1).strip()) else ""
        cut = v.pop("_truncated", False)
        if not left and not cut:
            break
        # 输出被截断时模型来不及写“还没写：”那行：只要截断了就接着写，免得用例悄悄变少
        more += 1
        reason = f"上一批说还没写：{left[:120]}" if left else "上一批输出被截断了，后面的没写完"
        out(f"  {'用例多，' if step == 'tests-write' else ''}分批写：第 {more + 1} 批（{reason}）")
        v["more"] = left or ("上一轮输出被截断了：用例清单里还没有对应用例的条目、没输出完整的文件，接着写（已经完整写好的文件不要重复输出）"
                             if step == "tests-write" else
                             "上一轮输出被截断了：最后那个没输出完整的文件、还没输出的文件接着输出（已经完整写进去的不要重复输出）")
        v["_note"] = ""
        ok, w2, probs = run_step(ws, step, v, models, args)
        written += [p for p in w2 if p not in written]
    if getattr(args, "dry_run", False):
        return 0
    after_step(ws, step, v, ok, written, args)
    if probs:
        out(f"⚠️ 还有 {len(probs)} 个问题没解决，要人看：")
        for p in probs:
            out("  · " + p.replace("\n", "\n    ")[:1500])
    run_hook(ws, "after_gen", {"QA_STEP": step, "QA_OK": int(ok), "QA_REQ": v.get("req") or "",
                               "QA_FILES": json.dumps([ws.rel(p) for p in written], ensure_ascii=False)})
    return 0 if ok else 1
