"""交给 AI 的任务说明：按步骤填好变量打印出来；回流、归因要用的清单。"""
from __future__ import annotations

import re
from pathlib import Path

import qa_index

from .common import out, qa_cmd, read, render, section
from .workspace import ws_from_args
from .ingest import raw_changes
from .corpus import corpus_changes, index_pending
from .wiki import coupling_text, module_catalog, normalize_modules
from .reqs import defect_info, parse_review, pending_change
from .corpus import req_excluded
from . import clarify, coverage, ticket

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .workspace import Ws


PROMPTS = ("wiki-build", "wiki-update", "wiki-merge", "wiki-lint", "clarify", "testpoints", "req-change", "cfg-check", "api-doc", "tests-plan", "tests-write",
           "tests-fix", "triage", "compare", "client", "feedback")
TOOL_ONLY = ("client",)  # 要打开客户端、看截图，边看边写：只给 AI 工具用，不能直接调模型（gen）


def req_values(ws: Ws, rid: str) -> dict:
    d = ws.req_dir(rid)
    rid = d.name.split("-")[0]
    mods = ws.req_meta(rid).get("modules") or []
    return {"req": rid, "req_dir": ws.rel(d), "modules": "、".join(mods) if mods else "（没标模块，按需求内容找相关页）",
            "coupling": coupling_text(ws, mods)}


def feedback_items(ws: Ws) -> tuple[list[str], list[str]]:
    pend = [d for d in (defect_info(p) for p in ws.defect_files()) if d["escaped"] and not d["fed_back"] and not d["problems"]]
    items, ids = [], []
    for d in pend:
        items.append(f"- 漏测缺陷 {d['id']}（{d['kind']}{'，模块 ' + d['module'] if d['module'] else ''}）：{d['title']}。现象：{d['phenomenon'][:200]}" +
                     (f"。原因：{d['cause'][:200]}" if d["cause"] else "") + (f"。以后怎么测：{d['howto'][:200]}" if d["howto"] else ""))
        ids.append(d["id"])
    for rid, m in ws.state["reqs"].items():
        if m.get("added") and not m.get("fed_back") and not req_excluded(m):  # 演练、作废的需求补的点不回流
            rv = ws.req_dir(rid) / "审核.md"
            if rv.exists():
                items += [f"- 需求 {rid} 审核时人工补充的测试点：{a}" for a in parse_review(rv)[1]["added"]]
                ids.append(rid)
    for run in ws.state["autotest"]["runs"]:  # 执行、归因时暴露出来的耦合（运行时发现）
        tri = ws.root / run["dir"] / "归因.md"
        if run.get("coupling_fed") or not tri.exists():
            continue
        sec = section(read(tri), "新发现的耦合")
        if sec:
            name = Path(run["dir"]).name
            items.append(f"- 运行 {name} 归因时发现的耦合（耦合方式写“运行时发现”，来源写这次运行）：\n{sec[:1500]}")
            ids.append(name)
    return items, ids


def last_run(ws: Ws) -> dict | None:
    runs = ws.state["autotest"]["runs"]
    return runs[-1] if runs else None


def need_triage(run: dict) -> list[str]:
    """这次运行里要归因的失败：用例自己的问题（用例代码错、前置没造出来）照报错修就行，不用归因。以前没分类的运行全都算。"""
    from .autotest import FIXABLE  # noqa: E402
    kinds = run.get("kinds") or {}
    return [x for x in run["failed"] if kinds.get(x) not in FIXABLE]


def untriaged_runs(ws: Ws) -> list[dict]:
    """有要归因的失败（或标了 xfail 的）、却没写归因（运行目录里没有 归因.md）的运行，旧的在前。"""
    return [r for r in ws.state["autotest"]["runs"] if (need_triage(r) or r.get("xfailed")) and not (ws.root / r["dir"] / "归因.md").exists()]


def triage_target(ws: Ws, which: str | None) -> dict | None:
    """要归因的那次运行：指定的；否则最近一次有失败、还没归因的。"""
    runs = ws.state["autotest"]["runs"]
    if which:
        return next((r for r in runs if which in r["dir"]), None)
    pend = untriaged_runs(ws)
    return pend[-1] if pend else None


def triage_note(ws: Ws, run: dict) -> str:
    later = [r for r in ws.state["autotest"]["runs"] if r["time"] > run["time"] and r.get("target") == run.get("target")]
    passed = sorted({x for r in later for x in r.get("fixed", [])} & set(run["failed"]))
    if not passed:
        return ""
    return ("注意：这些失败之后又跑通了（" + "、".join(x.split("::")[-1] for x in passed) +
            "）。要说明中间改了什么：是用例写错改对了，还是服务修好了；如果是改了断言，写清为什么原来的预期不对、依据哪条规则。")


def triage_wrong(text: str) -> set[str]:
    """归因.md 里结论是“用例（或断言）写错”的用例函数名。归因按“每个失败一节”写：这一节的标题或正文里有函数名，
    “结论”那一行冒号后面以“用例 / 断言”开头、说它写错了。人审归因时可以直接改结论。"""
    names: set[str] = set()
    for sec in re.split(r"\n(?=#{2,4}\s)", "\n" + text):
        for line in re.findall(r"^[\s>*_\-]*结论[^\n]*", sec, re.M):
            val = re.split(r"[：:]", line, 1)[1] if re.search(r"[：:]", line) else ""
            val = val.strip(" *_`")
            if re.match(r"(用例|断言)", val) and re.search(r"写错|错了|有误|不对", val[:16]):
                names |= set(re.findall(r"\btest_\w+", sec))
    return names


def last_target_run(ws: Ws, tname: str) -> dict | None:
    return next((x for x in reversed(ws.state["autotest"]["runs"]) if x.get("target", "default") == tname), None)


def fix_items(ws: Ws, tname: str) -> tuple[dict | None, list[dict]]:
    """gen tests-fix 要修的：这个被测服务最近一次运行里用例自己的问题（用例代码错、前置没造出来），
    加上归因里确认“用例写错”的。断言没过、还没归因的不在里面：那可能是缺陷，要先归因、人确认。"""
    from .autotest import FIXABLE, run_failures  # noqa: E402
    lr = last_target_run(ws, tname)
    if not lr:
        return None, []
    tri = ws.root / lr["dir"] / "归因.md"
    wrong = triage_wrong(read(tri)) if tri.exists() else set()
    items = []
    for f in run_failures(ws, lr):
        if f["kind"] in FIXABLE:
            items.append(f)
        elif f["id"].split("::")[-1] in wrong:
            items.append({**f, "kind": f"归因确认用例写错（原分类：{f['kind']}）"})
    return lr, items


class StepSkip(Exception):
    """这一步现在做不了或不用做：message 给人看，code 是命令的退出码（0 = 不用做，1 = 缺前提）。"""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def run_env(t: dict | None = None) -> str:
    """跑用例的机器：被测服务配了 run_os（比如 Jenkins 在 Linux 上跑）就按配的写，没配就按现在这台机器。
    不管哪个系统，都要求写跨平台的代码：用例常常在一台机器上写、在另一台（服务器、别人的电脑）上跑。"""
    import platform  # noqa: E402
    import sys  # noqa: E402
    here = {"win32": "Windows", "darwin": "macOS"}.get(sys.platform, "Linux")
    where = (t or {}).get("run_os") or f"{here}（现在这台机器；在别的机器上跑就用 qa.py target set 名字 --os 系统 写上）"
    return (f"{where}，Python {platform.python_version()}。写成跨平台的：调命令行工具（npx、node、npm 等）先用 shutil.which 找完整路径再调"
            "（Windows 上 npx 实际是 npx.cmd，直接写 \"npx\" 会报找不到文件），路径用 pathlib 拼，不要写死盘符、斜杠方向")


def prompt_values(ws: Ws, name: str, args) -> dict:
    """某一步任务说明要填的变量。打印任务说明（prompt）和直接调模型（gen）共用这一份。"""
    if name not in PROMPTS:
        raise StepSkip("没有这一步。可选：" + "、".join(PROMPTS))
    req = getattr(args, "req", None)
    force = getattr(args, "force", False)
    v = ws.values()
    v["step"] = name
    if name == "testpoints" or (name == "tests-plan" and req):
        if not req:
            raise StepSkip(f"要指定需求编号：python qa.py prompt {name} R001")
        v.update(req_values(ws, req))
        if name == "testpoints" and (ws.root / v["req_dir"] / "测试点.md").exists() and not force:
            raise StepSkip(f"{v['req_dir']}/测试点.md 已经有了。要重新生成就加 --force（之后审核表也要 --force 重建）。")
        if name == "testpoints":
            v["clarified"] = clarify.conclusions(ws, v["req"])
            v["items"] = coverage.items_block(coverage.req_items(ws, v["req"])) if coverage.enabled(ws) else ""
            v["changes"] = ticket.prompt_block(ws, v["req"], inline=False)
            if getattr(args, "no_clarify", False):
                ws.req_meta(v["req"])["no_clarify"] = True
            else:
                why = clarify.gate(ws, v["req"], qa_cmd())
                if why:
                    raise StepSkip(why)
    if name == "clarify":
        if not req:
            raise StepSkip(f"要指定需求编号：{qa_cmd()} prompt clarify R001")
        v.update(req_values(ws, req))
        v["answered"] = clarify.answered_text(ws, v["req"])
        v["clarify_file"] = f"{v['req_dir']}/{clarify.FILE}"
    if name in ("req-change", "cfg-check"):
        if not req:
            raise StepSkip(f"要指定需求编号：{qa_cmd()} prompt {name} R002")
        v.update(req_values(ws, req))
        rid = v["req"]
        if name == "req-change":
            ch = pending_change(ws, rid)
            if not ch:
                raise StepSkip(f"需求 {rid} 没有待处理的变更。原文件改了先运行 {qa_cmd()} req refresh {rid}")
            v["change_dir"] = ch["dir"]
            v["items"] = coverage.items_block(coverage.change_items(ws, rid, ws.root / ch["dir"]), change=True) if coverage.enabled(ws) else ""
            # 做过澄清的需求，原文改了要先重新澄清（答过的保留），阻塞问题答完再出测试点变更
            if clarify.path_of(ws, rid).exists() and not getattr(args, "no_clarify", False):
                why = clarify.gate(ws, rid, qa_cmd())
                if why:
                    raise StepSkip(why)
        else:
            m = ws.req_meta(rid)
            changed = [n for n, (path, sig) in (m.get("cfg_refs") or {}).items() if Path(path).exists() and qa_index.file_sig(Path(path)) != sig]
            v["cfg_changed"] = changed
            v["cfg_note"] = ((f"改过的配置表：{'、'.join(changed)}。" if changed else "") +
                             (f"最终测试点里还有 {m.get('cfg_pending')} 处“待配表”。" if m.get("cfg_pending") else "")) or "（框架没发现变化，按需要核对）"
    if name in ("tests-plan", "tests-write", "tests-fix", "api-doc"):
        tname, t = ws.target(getattr(args, "target", None))
        v.update({"target": tname, "api_dir": f"autotest/{t['api']}", "tests_dir": f"autotest/{t['tests']}",
                  "req_example": f"{v['req']}-T03" if v.get("req") else "R001-T03",
                  "req_title": ws.req_dir(v["req"]).name if v.get("req") else "（按知识库和接口文档）",
                  "run_env": run_env(t),
                  "target_opt": "" if tname == "default" else f" --target {tname}",
                  "focus": (f"重点覆盖 {v['req_dir']}/最终测试点.md 里能用接口验证的测试点；" if req else ""),
                  "api_note": ""})
        if name == "api-doc" and ws.access != "source":
            raise StepSkip("这一步要能读代码（完整代码权限）。没有代码的：接口文档靠抓包整理（ingest --har）或开发补。")
        v["has_source"] = "能读代码：" if ws.access == "source" else ""
        if not ws.api_files(tname) and name != "api-doc":  # 接口还没出：先出清单和用例骨架，不用等开发做完
            v["api_note"] = (f"注意：{v['api_dir']}/ 里还没有接口文档（开发还没做完）。先按需求和最终测试点设计：接口相关的步骤写“等接口”，"
                             "写代码时给这些用例加 @pytest.mark.skip(reason=\"等接口\")，只写好数据准备和断言思路；"
                             f"接口文档到了（{qa_cmd()} ingest <接口文档> --api{v['target_opt']}）status 会提醒补全。")
        if name == "tests-fix":
            lr, items = fix_items(ws, tname)
            if not lr:
                raise StepSkip(f"{tname} 还没跑过用例：先 {qa_cmd()} autotest run{v['target_opt']}")
            if not items:
                from .autotest import run_failures  # noqa: E402
                left = run_failures(ws, lr)
                raise StepSkip(f"最近一次运行（{lr['dir']}）没有要修的用例：" +
                               ("没通过的都是断言没过、不变量被破坏或环境问题，可能是缺陷，先归因（"
                                f"{qa_cmd()} prompt triage / gen triage），人确认是用例写错的（归因.md 里结论写“用例写错”）再修。" if left
                                else "全都通过了。"), 0 if not left else 1)
            v.update({"fix_run": lr["dir"], "fix_items": items,
                      "fix_list": "\n".join(f"- {f['id']}（{f['kind']}）：{f['first'][:200]}" for f in items)})
    if name == "wiki-update":
        ch = raw_changes(ws)
        if not ch["built"]:
            raise StepSkip("还没生成过知识库，用 wiki-build。")
        lines = [f"- 新增：{x}" for x in ch["new"]] + [f"- 有改动：{x}" for x in ch["changed"]] + [f"- 已删除：{x}" for x in ch["deleted"]]
        cc = corpus_changes(ws) or {"new": [], "changed": [], "deleted": []}
        lines += ([f"- 资料文件夹新增：{x}" for x in cc["new"]] + [f"- 资料文件夹有改动：{x}" for x in cc["changed"]] +
                  [f"- 资料文件夹已删除：{x}" for x in cc["deleted"]])
        if not lines:
            raise StepSkip("资料自上次提交知识库以来没有变化，不用更新。", 0)
        if cc["new"] or cc["changed"]:
            pend = index_pending(ws)
            if pend and (pend["new"] or pend["changed"]):
                raise StepSkip(f"资料索引还没更新，先运行 {qa_cmd()} index（任务说明里让 AI 用 index show 读新文档，读的是索引里的内容）。")
        v["changes"] = "\n".join(lines)
        v["changed_raw"] = ch["new"] + ch["changed"]
        v["changed_corpus"] = cc["new"] + cc["changed"]
    if name == "wiki-build":
        asked = [m.strip() for m in (getattr(args, "module", None) or "").replace("，", ",").split(",") if m.strip()]
        cat, built = module_catalog(ws), set(ws.modules())
        v["scope_modules"], v["catalog_only"], v["xref"] = [], False, bool(getattr(args, "xref", False))
        if v["xref"]:
            v["scope"] = ("交叉补全：模块页都整理完了，这次不写模块页，只核几张共用表。看下面每个模块页里讲依赖、耦合、配置的小节："
                          "1）两个模块页都提到、耦合关系表里却没有的共用数值、调用、事件，补进耦合关系表；"
                          "2）风险清单补跨模块的风险；3）配置关联、过时资料补漏；"
                          "4）模块页之间说法矛盾的（同一个数值、规则两页写得不一样），不要改模块页，写进“## 给人看的说明”，列清是哪两页、各怎么写的。"
                          "只能写耦合关系、风险清单、过时资料、配置关联这几张表；要看模块页全文用 read_file。")
        elif asked:
            norm, hints, unknown = normalize_modules(ws, asked)
            names = norm + unknown + [k for _, ks in hints for k in ks]
            v["scope_modules"] = names
            v["scope"] = f"这次只整理这些模块：{'、'.join(names)}（已有页的就核对、补全）。其他模块不动。"
        elif not any(m["listed"] for m in cat):
            v["catalog_only"] = True
            v["scope"] = "还没有模块清单：先做第 1 步，建好清单就停下来请用户审；用户确认后，再挑优先级最高的一批（不超过 5 个）整理"
        else:
            todo = [m["name"] for m in cat if m["name"] not in built]
            v["scope_modules"] = todo[:5]
            v["scope"] = (f"模块清单里还没整理的有 {len(todo)} 个：{'、'.join(todo[:40])}{'…' if len(todo) > 40 else ''}。"
                          "这次挑优先级最高的一批（不超过 5 个）整理，其余下次再做" if todo else
                          "模块清单里的模块都整理过了：检查有没有新出现的模块要加进清单，再核对已有页")
    if name == "wiki-merge":
        if not req:
            raise StepSkip(f"要指定需求编号：{qa_cmd()} prompt wiki-merge R002")
        v.update(req_values(ws, req))
        d = ws.root / v["req_dir"]
        why = req_excluded(ws.req_meta(v["req"]))
        if why:
            raise StepSkip(f"需求 {v['req']} 是{why}需求，不并进知识库（要并就先 {qa_cmd()} req restore {v['req']}）。")
        if not (d / "最终测试点.md").exists():
            raise StepSkip(f"需求 {v['req']} 还没定稿：先 review、accept，再把新规则并进知识库。")
        v["clarified"] = clarify.conclusions(ws, v["req"])
        rows, _ = parse_review(d / "审核.md") if (d / "审核.md").exists() else ([], {})
        wrong = [f"- {r['no']}：{r['point']}" for r in rows if r["verdict"] == "否决" and r["reason"] == "不符合规则"]
        v["wrong"] = "\n".join(wrong) or "（没有）"
    if name == "triage":
        run = getattr(args, "run", None)
        lr = triage_target(ws, run)
        if not lr or not (lr["failed"] or lr.get("xfailed")):
            raise StepSkip("没有要归因的失败（每次有失败的运行都写过 归因.md 了）。" if not run else f"找不到有失败的运行：{run}", 0)
        from .autotest import run_failures  # noqa: E402
        kinds = {f["id"]: f"（框架按报错分的类：{f['kind']}）" for f in run_failures(ws, lr)}
        v.update({"run_dir": lr["dir"], "failed": "\n".join(f"- {x}{kinds.get(x, '')}" for x in lr["failed"]), "target": lr.get("target", "default"),
                  "note": triage_note(ws, lr), "run": lr})
    if name == "compare":
        import json  # noqa: E402
        from . import compare  # noqa: E402  上层模块，在函数里导入免得循环
        which = getattr(args, "run", None)
        c = compare.pick(ws, which)
        if not c or not (ws.root / c["dir"] / compare.DATA).exists():
            raise StepSkip(f"找不到这次对比：{which}（写成 v1.2..v1.3）" if which else "没有要归因的版本对比（都归因过了，或还没比过："
                           f"{qa_cmd()} compare record / compare diff）。", 1 if which else 0)
        data = json.loads(read(ws.root / c["dir"] / compare.DATA))
        if not data["items"]:
            raise StepSkip(f"{c['old']} → {c['new']} 没有不一样的地方，不用归因。", 0)
        v.update({"run_dir": c["dir"], "old": c["old"], "new": c["new"], "diffs": compare.items_text(data), "data": data,
                  "commits": compare.commits_text(ws, data), "verdicts": " / ".join(compare.VERDICTS)})
    if name == "client":
        if not req:
            raise StepSkip(f"要指定需求编号：{qa_cmd()} prompt client R001")
        c = ws.cfg.get("client") or {}
        if not (c.get("serve") or c.get("url")):
            raise StepSkip(f"还没说客户端在哪：{qa_cmd()} client set --engine cocos --serve <网页包文件夹>（或 --url 地址）")
        d = ws.req_dir(req)
        if not any((d / f).exists() for f in ("最终测试点.md", "测试点.md")):
            raise StepSkip(f"{req} 还没有测试点，先 {qa_cmd()} prompt testpoints {req}")
        v.update(req_values(ws, req), client=c.get("serve") or c["url"])
    if name == "feedback":
        items, ids = feedback_items(ws)
        if not items:
            raise StepSkip("没有待回流的内容（漏测缺陷都回流过了，审核补充的点也回流过了）。", 0)
        v.update({"items": "\n".join(items), "ids": ",".join(ids)})
    return v


def cmd_prompt(args) -> int:
    ws = ws_from_args(args)
    try:
        v = prompt_values(ws, args.name, args)
    except StepSkip as e:
        out(str(e))
        return e.code
    out("【以下是这一步的任务说明：在工作区里工作的 AI 照着做；也可以整段复制给别的 AI 工具】")
    out("-" * 60)
    tpl = ws.prompt_text(f"{args.name}.md")
    if "items" in v:
        tpl = coverage.with_items(tpl, *(k for k in ("changes", "items") if k in v))
    if args.name == "testpoints":  # 记下条目是照哪一版原文编的号：出完测试点原文又改了，编号就对不上
        ws.req_meta(v["req"])["items_sha"] = coverage.req_sha(ws, v["req"])
        ws.save()
    out(render(tpl, v).strip())
    out("-" * 60)
    return 0
