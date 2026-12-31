"""需求条目：把需求原文拆成一条条编号的条目，查每一条有没有对应的测试点，漏了的不能悄悄过去。

- 拆条目由脚本做，不靠模型：每个列表项、段落里的每句话、表格每一行都算一条，宁可多拆不漏拆；带行号，能找回原文位置
- AI 出测试点时写一张“## 需求条目对照”：| 条目 | 测试点 | 不测的原因 |。每条要么有测试点，要么写明为什么不测，脚本反查
- 审核表里带上这张对照（配上原文）。条目对应的测试点全被否决了，也算没着落，定稿前要人补一条或写原因
- 原文件里没读到的图片、流程图也是条目（正文里标着“【图没读到：…】”）：AI 没看到图，只能由人处理
- 需求变更只查变动的条目：新加、改过的，和删掉的（D 开头）

工作区配置写 "coverage": false 可以关掉。以前生成的、没有对照表的测试点只提醒，不拦。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING

from . import clarify
from .common import md_cells, md_sep, md_tables, read

if TYPE_CHECKING:
    from .workspace import Ws

TITLE = "需求条目对照"
CHANGE_FILE, CHANGE_DIR = "改动.md", "改动"  # 按单测试（ticket）取出的代码改动：清单、每个文件的具体改动
HEAD = "| 条目 | 测试点 | 不测的原因 |"
REVIEW_HEAD = "| 条目 | 位置 | 需求原文 | 测试点 | 不测的原因 |"
UNREAD = re.compile(r"【图?没读到：[^】]*】|!\[[^\]]*\]\([^)]*\)|!\[\[[^\]]*\]\]|<img\b[^>]*>", re.I)
BULLET = re.compile(r"^(\s*)(?:[-*+]\s+|[•·●○◆■▪◦]\s*|\d+(?:[、．)）]|\.(?!\d))\s*|[（(]\d+[)）]\s*|[①-⑳]\s*|[a-zA-Z][.)）]\s+)(.*)$")
EMPTY = {"", "-", "—", "–", "/", "无", "（无）", "(无)", "没有", "待填", "（待填）", "同左"}
BLANK_SECTIONS = {"背景", "玩法", "功能", "玩法 / 功能", "规则", "规则和数值", "界面", "不做的", "不做的（范围外）", "目录"}


def enabled(ws: Ws) -> bool:
    return ws.cfg.get("coverage", True) is not False


# ───────────────────────── 拆条目 ─────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"[\s*`|／]+", "", s)


def _has_text(s: str) -> bool:
    return bool(re.search(r"\w", s)) and s.strip(" 。.") not in ("无", "暂无")


def sentences(text: str) -> list[str]:
    """按句号、分号、叹号、问号断句；括号里的不断，太短的碎片并进前一句。"""
    parts, cur, depth = [], "", 0
    for ch in text:
        cur += ch
        if ch in "（(《「“【[":
            depth += 1
        elif ch in "）)》」”】]":
            depth = max(0, depth - 1)
        elif ch in "。；;！？" and depth == 0:
            parts.append(cur)
            cur = ""
    parts.append(cur)
    res: list[str] = []
    for p in (x.strip() for x in parts):
        if not p:
            continue
        if res and len(_norm(p)) < 4:
            res[-1] += p
        else:
            res.append(p)
    return res


def _join_wrapped(lines: list[str]) -> list[str]:
    """PDF 读出来一行就是版面上的一行，一句话会断成几行：没到句末、下一行也不是新的一条，就接起来。行数不变（接走的那行留空）。"""
    res = list(lines)
    head = None
    for i, line in enumerate(res):
        s = line.strip()
        if re.fullmatch(r"[-—\s]*\d{1,4}[-—\s]*", s):  # 单独一行的页码
            res[i] = ""
            continue
        if not s or s.startswith((">", "#", "|", "【")):
            head = None
            continue
        if head is not None and not BULLET.match(line) and not re.search(r"[。；;！？!?：:]$", res[head].strip()):
            res[head] = res[head].rstrip() + s
            res[i] = ""
        else:
            head = i
    return res


def split_items(text: str) -> list[dict]:
    """需求原文 → [{no: N01, line: 行号, where: 所在小节, kind: 正文 / 图片, text}]。"""
    text = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    lines = text.splitlines()
    if re.search(r"^> 来源：.*\.pdf（", text, re.M | re.I):
        lines = _join_wrapped(lines)
    items: list[dict] = []
    path: list[tuple[int, str]] = []
    empty_head: tuple[int, int, str] | None = None  # 还没有正文的小标题：规则直接写在标题里的，不能漏
    lead: tuple[int, str] | None = None             # “价格规则如下：”这种引出下文的话：放进下面几条的位置里

    def add(ln: int, body: str, split: bool = True) -> None:
        nonlocal empty_head
        empty_head = None
        where = " > ".join([t for _, t in path] + ([lead[1].rstrip("：:")] if lead else []))
        marks = UNREAD.findall(body)
        body = UNREAD.sub(" ", body).replace("**", "").strip()
        for s in (sentences(body) if split else [body]):
            if _has_text(s):
                items.append({"line": ln, "where": where, "kind": "正文", "text": re.sub(r"\s+", " ", s)})
        for m in marks:
            last = items[-1] if items else None
            if last and last["kind"] == "图片" and last["where"] == where:  # 连着的几张图算一条，免得人一张张填
                last["text"] += m
            else:
                items.append({"line": ln, "where": where, "kind": "图片", "text": m})

    def flush_head() -> None:
        nonlocal empty_head
        if empty_head and empty_head[2] not in BLANK_SECTIONS and _has_text(empty_head[2]):
            ln, _, title = empty_head
            items.append({"line": ln, "where": " > ".join(t for _, t in path[:-1]), "kind": "正文", "text": title})
        empty_head = None

    i = 0
    while i < len(lines):
        raw, ln = lines[i], i + 1
        s = raw.strip()
        i += 1
        if not s or s.startswith("> 来源：") or re.fullmatch(r"[-*_=\s]{3,}", s):
            continue
        if s.startswith(("```", "~~~")):  # 代码块、流程图源码：整块算一条
            block = []
            while i < len(lines) and not lines[i].strip().startswith(s[:3]):
                block.append(lines[i].strip())
                i += 1
            i += 1
            add(ln, " ".join(block), split=False)
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            level, title = len(m.group(1)), UNREAD.sub("", m.group(2)).replace("**", "").strip(" #")
            if empty_head and level <= empty_head[1]:
                flush_head()
            empty_head = lead = None
            path = [(lv, t) for lv, t in path if lv < level]
            if not (level == 1 and title.startswith("需求：")):
                path.append((level, title))
                empty_head = (ln, level, title)
            if UNREAD.search(m.group(2)):
                add(ln, " ".join(UNREAD.findall(m.group(2))))
            continue
        if s.startswith(">"):
            s = raw = s.lstrip("> ")
        if md_cells(s):
            rows = [(ln, md_cells(s))]
            while i < len(lines) and md_cells(lines[i]):
                rows.append((i + 1, md_cells(lines[i])))
                i += 1
            head = rows[0][1] if len(rows) > 2 and md_sep(rows[1][1]) else None
            for k, (n, cells) in enumerate(rows):
                if md_sep(cells) or (head and k == 0):
                    if head and k == 0 and any(UNREAD.search(c) for c in cells):
                        add(n, " ".join(x for c in cells for x in UNREAD.findall(c)))
                    continue
                pics = " ".join(x for c in cells for x in UNREAD.findall(c))
                cells = [UNREAD.sub(" ", c).strip() for c in cells]
                named = [(head[j] if head and j < len(head) else "", c) for j, c in enumerate(cells) if c]
                body = "；".join(f"{h}={c}" if h and h != c else c for h, c in named) if head else " | ".join(c for _, c in named)
                add(n, f"{body} {pics}", split=len(body) > 120)
            lead = None
            continue
        b = BULLET.match(raw)
        indent = len(b.group(1).expandtabs(4)) if b else -1
        body = (b.group(2) if b else s).strip()
        if lead and indent <= lead[0]:
            lead = None
        while b and i < len(lines) and re.match(r"^\s{2,}\S", lines[i]) and not BULLET.match(lines[i]) and not md_cells(lines[i]) \
                and not lines[i].strip().startswith(("```", "~~~", "#")):  # 列表项折行写的后半截
            body += " " + lines[i].strip()
            i += 1
        nxt = next((x for x in lines[i:] if x.strip()), "")
        nb = BULLET.match(nxt)
        leads = body.endswith(("：", ":")) and (bool(md_cells(nxt)) or bool(nb and len(nb.group(1).expandtabs(4)) > indent))
        if leads and not re.search(r"\d", body) and not UNREAD.search(body):  # 带数字的可能本身就是规则，照样算一条
            lead = (indent, body.replace("**", ""))
            empty_head = None
            continue
        add(ln, body)
        if leads:
            lead = (indent, body.replace("**", ""))
    flush_head()
    for n, it in enumerate(items, 1):
        it["no"] = f"N{n:02d}"
    return items


def req_items(ws: Ws, rid: str) -> list[dict]:
    """这个需求要覆盖的条目：需求原文 + 澄清时人已经回答的（和原文同等效力）。"""
    p = ws.req_dir(rid) / "需求.md"
    items = split_items(read(p)) if p.exists() else []
    for c in clarify.load(ws, rid):
        if clarify.answered(c):
            ans = clarify._pick_option(c["options"], c["answer"]) or c["answer"].strip()
            items.append({"no": c["no"], "line": 0, "where": "需求澄清", "kind": "澄清", "text": f"{c['q']} → 结论：{ans}"})
    return items + ticket_items(ws.req_dir(rid))


def ticket_items(d: Path) -> list[dict]:
    """按单测试：改动.md 里每个改动的文件是一条（C01……）。普通需求没有这个文件。"""
    p = d / CHANGE_FILE
    table = next((t for t in md_tables(read(p)) if t[0][:2] == ["条目", "文件"]), None) if p.exists() else None
    return [{"no": r[0], "line": 0, "where": "代码改动", "kind": "改动",
             "text": f"{r[1]}（{r[2]}，{r[3]}{'：' + r[4] if r[4] else ''}）"} for r in (table or [])[1:]]


def basis_problems(rows: list[dict], items: list[dict]) -> list[str]:
    """按单测试的测试点，依据里都要有条目编号（C01、N03）：指不回这次改动的，多半是泛泛补的。"""
    if not any(x["kind"] == "改动" for x in items):
        return []
    known = {_canon(x["no"]) for x in items}
    bad = [r["no"] for r in rows if not known & {_canon(x) for x in re.findall(r"(?<![A-Za-z0-9])[CNQ]\d+(?!\d)", r.get("basis") or "")}]
    return [f"这些测试点的“依据”没写是哪个条目（C01、N03 这种编号）：{'、'.join(bad[:20])}。这是一张改动单，每条都要能指回这次的改动或单子原文；"
            "指不回去的删掉，或者放进“需要和策划确认的问题”"] if bad else []


def change_items(ws: Ws, rid: str, cdir: Path) -> list[dict]:
    """需求变更要覆盖的条目：新加、改过的（编号照新原文），和原文里删掉的（D01……）。"""
    old, new = split_items(read(cdir / "旧需求.md")), split_items(read(ws.req_dir(rid) / "需求.md"))
    was, now = {_norm(x["text"]) for x in old}, {_norm(x["text"]) for x in new}
    gone = [x for x in old if x["kind"] != "图片" and _norm(x["text"]) not in now]
    return ([x for x in new if _norm(x["text"]) not in was] +
            [{**x, "no": f"D{n:02d}", "kind": "删掉", "text": f"（原文删掉了）{x['text']}"} for n, x in enumerate(gone, 1)])


def req_sha(ws: Ws, rid: str) -> str:
    d = ws.req_dir(rid)
    if not (d / "需求.md").exists():
        return ""
    text = read(d / "需求.md")
    if (d / CHANGE_FILE).exists():  # 按单测试：又有新提交，文件清单和编号就变了。“提醒”一节不算（只是工作副本新旧）
        text += read(d / CHANGE_FILE).split("\n## 提醒\n")[0]
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def unread(items: list[dict]) -> list[dict]:
    return [x for x in items if x["kind"] == "图片"]


# ───────────────────────── 对照表 ─────────────────────────

_REF = re.compile(r"([A-Za-z]*)-?(\d+)(?:\s*(?:～|~|—|–|-|至|到)\s*([A-Za-z]*)-?(\d+))?")


def _canon(no: str) -> tuple[str, int] | None:
    m = re.fullmatch(r"\s*([A-Za-z]*)-?(\d+)\s*", no)
    return (m.group(1).upper(), int(m.group(2))) if m else None


def refs(cell: str, known: list[str]) -> tuple[list[str], list[str]]:
    """格子里写的编号 → (认得的, 不认得的)。认“TP-01、TP-03”“N05～N12”“TP-01～03”；括号里的说明不看。"""
    cell = re.sub(r"[（(][^（()）]*[)）]", " ", cell)
    index = {c: k for k in known if (c := _canon(k))}
    prefixes = {c[0] for c in index}
    good, bad = [], []
    for tok in re.split(r"[、,，;；\s]+(?![～~—–至到])", re.sub(r"\s*([～~—–至到])\s*", r"\1", cell)):
        tok = tok.strip("*`。.[]［］")
        if tok in known:
            good.append(tok)
            continue
        m = _REF.fullmatch(tok)
        if not m:
            continue
        p1, a, p2, b = m.group(1).upper(), int(m.group(2)), (m.group(3) or "").upper(), m.group(4)
        if b is not None and p2 and p2 != p1:  # R001-T05 这种：别的需求的测试点，不是一段
            bad.append(tok)
            continue
        for n in range(a, int(b) + 1) if b is not None and a <= int(b) <= a + 2000 else [a]:
            hit = index.get((p1, n))
            if hit is None and len(prefixes) == 1:  # 少写、写错前缀（1、T1 都指 TP-01）
                hit = index.get((next(iter(prefixes)), n)) if p1 in ("", "T", "TP") else None
            (good if hit else bad).append(hit or (f"{m.group(1)}{'-' if '-' in tok[:len(m.group(1)) + 1] else ''}{n:02d}"))
    return list(dict.fromkeys(good)), list(dict.fromkeys(bad))


def map_rows(text: str) -> list[dict] | None:
    """拆出对照表（测试点.md 里的，或审核表里的）；没有这张表返回 None。"""
    for table in md_tables(text):
        head = table[0]
        col = lambda key: next((i for i, h in enumerate(head) if key in h), None)
        c_item, c_point, c_why = col("条目"), next((i for i, h in enumerate(head) if h.strip("* ") == "测试点"), None), col("不测")
        if c_item is None or c_point is None or c_why is None:
            continue
        get = lambda r, i: r[i].strip() if i < len(r) else ""
        return [{"items": get(r, c_item), "points": get(r, c_point), "why": "" if get(r, c_why) in EMPTY else get(r, c_why)} for r in table[1:]]
    return None


def cover(items: list[dict], rows: list[dict], points: list[str]) -> tuple[dict[str, dict], list[str], list[str]]:
    """对照表按条目归拢：{条目编号: {points, why}}，和写错的测试点编号、不存在的条目编号。"""
    nos = [x["no"] for x in items]
    res: dict[str, dict] = {n: {"points": [], "why": ""} for n in nos}
    bad_points, bad_items = [], []
    for r in rows:
        who, wrong = refs(r["items"], nos)
        bad_items += wrong
        pts, wrong = refs(r["points"], points)
        bad_points += [f"{r['items']} → {x}" for x in wrong]
        for n in who:
            res[n]["points"] = list(dict.fromkeys(res[n]["points"] + pts))
            res[n]["why"] = res[n]["why"] or r["why"]
    return res, bad_points, bad_items


def _short(x: dict, n: int = 40) -> str:
    return f"{x['no']}（{x['text'][:n]}{'…' if len(x['text']) > n else ''}）"


def problems(text: str, items: list[dict], points: list[str]) -> list[str]:
    """检查 AI 写的对照表：发回去让它改。没读到的图不算 AI 的问题，留给人。"""
    need = [x for x in items if x["kind"] != "图片"]
    if not need:
        return []
    rows = map_rows(text)
    if rows is None:
        return [f"没写“## {TITLE}”：测试点表后面另起这一节，表头照抄 {HEAD}，需求条目（{need[0]['no']}～{need[-1]['no']}，见任务说明）每一条都要出现"]
    got, bad_points, bad_items = cover(items, rows, points)
    probs = []
    miss = [x for x in need if not got[x["no"]]["points"] and not got[x["no"]]["why"]]
    if miss:
        probs.append(f"这些需求条目没有着落（{len(miss)} 条）：{'、'.join(_short(x) for x in miss[:30])}{'……' if len(miss) > 30 else ''}。"
                     f"每条在“## {TITLE}”里要么写上对应的测试点（没有就补一条测试点），要么写明不测的原因")
    if bad_points:
        probs.append(f"“## {TITLE}”里写了不存在的测试点编号：{'；'.join(bad_points[:15])}")
    if bad_items:
        probs.append(f"“## {TITLE}”里写了不存在的需求条目编号：{'、'.join(bad_items[:15])}")
    return probs


# ───────────────────────── 任务说明里的条目清单 ─────────────────────────

def items_block(items: list[dict], change: bool = False) -> str:
    """放进提示词的那一节：条目清单 + 对照表怎么写。"""
    need = [x for x in items if x["kind"] != "图片"]
    if not items:
        return ""
    lines = [f"## 需求条目（脚本从{'这次改动' if change else '单子原文、澄清结论和代码改动' if any(x['kind'] == '改动' for x in items) else '需求原文和澄清结论'}里拆出来的，一条都不能漏）", ""]
    lines += [f"- {x['no']}［{x['where'] or '正文'}］{x['text'][:n]}{'…' if len(x['text']) > n else ''}" for x in need for n in [200 if x["kind"] == "改动" else 80]]
    pics = unread(items)
    if pics:
        lines += ["", f"原文件里有没读到内容的图（{'、'.join(x['no'] for x in pics)}，正文里标着“【图没读到：…】”）：不用写进对照表，由人处理。"
                      "不要猜图里画了什么；和规则有关、不看图就定不下来的，写进“需要和策划确认的问题”"]
    if need:
        lines += ["", f"测试点表后面另起一节“## {TITLE}”，表头照抄：", "", HEAD, "|---|---|---|", "",
                  "- 上面每个条目都要出现。测到的在“测试点”写编号（可以写几个，用顿号隔开）；确实不用测的把“测试点”空着，写明原因（例如：背景说明，没有规则）",
                  "- 几条连着的写法一样时可以并成一行，条目写成“N03～N06”",
                  "- 对照时发现哪条没测到，回去补测试点，只写真正会验证这一条的测试点，沾边的、顺带路过的不写（判断办法：这一条做错了，这个测试点会不会失败）；一条里有几个规则的，每个规则都要测到"]
        if change:
            lines += ["- “测试点”写变更表里的编号；原来的最终测试点已经测到、不用改的，写它的编号（如 T03）",
                      "- D 开头的是原文里删掉的：写对应的作废、修改的编号；本来就没有对应测试点的，写明原因"]
    return "\n".join(lines)


def with_items(template: str, *keys: str) -> str:
    """工作区自己改过的任务说明里没有 {{items}}（按单测试还有 {{changes}}）的，补在末尾：不然模型不知道有哪些条目。"""
    for key in keys or ("items",):
        if "{{" + key + "}}" not in template:
            template = template.rstrip() + "\n\n{{" + key + "}}\n"
    return template


# ───────────────────────── 审核表和定稿 ─────────────────────────

def review_section(items: list[dict], text: str, points: list[str]) -> str | None:
    """审核表里的对照：没着落的、没读到的图排在最前面，等人处理。测试点里没有对照表的返回 None。"""
    rows = map_rows(text)
    if rows is None or not items:
        return None
    got, _, _ = cover(items, rows, points)
    cell = lambda s: s.replace("|", "／").replace("\n", " ").strip()
    todo, done = [], []
    for x in items:
        g = got[x["no"]]
        why = "" if x["kind"] == "图片" else g["why"]  # 图只有人能说不用测：AI 没看到图里画了什么
        place = x["where"] + (f"（第 {x['line']} 行）" if x["line"] else "")
        (done if g["points"] or why else todo).append(
            f"| {x['no']} | {cell(place)} | {cell(x['text'])} | {'、'.join(g['points'])} | {cell(why)} |")
    note = (f"⚠️ 最前面 {len(todo)} 条还没着落（AI 漏了的，或者图没读到的），定稿前要处理：" if todo else "每一条都有着落。如果某条的测试点全被否决了，定稿前要处理：")
    return "\n".join([f"## {TITLE}", "", note + "写“不测的原因”；或者在“审核时补充的测试点”里补一条，末尾写上条目编号，如（N05）。", "",
                      REVIEW_HEAD, "|---|---|---|---|---|", *todo, *done])


def review_gaps(text: str, verdicts: list[dict], added: list[str], change: bool = False, voided: set[str] | None = None) -> list[str] | None:
    """审核填完以后还没着落的条目；审核表里没有对照表返回 None（没法查）。
    因为“重复”否决的不算没着落（有另一条测到了）；补充的测试点里写了条目编号的算有着落。"""
    rows = map_rows(text)
    if rows is None:
        return None
    nos = [r["no"] for r in verdicts]
    kept = {r["no"] for r in verdicts if r["verdict"] in ("采纳", "改后采纳") or r["reason"] == "重复"}
    void = {_canon(x) for x in voided or ()}
    extra = {c for a in added for w in re.findall(r"(?<![A-Za-z0-9])[NQDC]\d+(?!\d)", a) if (c := _canon(w))}
    gaps = []
    for r in rows:
        pts, other = refs(r["points"], nos)
        if change:  # 需求变更里可以写原来的最终测试点（T03），只要这次没作废
            other_ok = any((c := _canon(x)) and c[0] == "T" and c not in void for x in other)
        else:
            other_ok = False
        if r["why"] or other_ok or any(p in kept for p in pts) or _canon(r["items"]) in extra:
            continue
        gaps.append(f"{r['items']}（对应的测试点 {'、'.join(pts)} 都否决了）" if pts else r["items"])
    return gaps


def thin_items(text: str, verdicts: list[dict]) -> list[str]:
    """有测试点被否决、但还剩别的测试点的条目：剩下的可能只是沾边，脚本判断不了，列出来请人看一眼（“重复”否决的不算）。"""
    nos = [r["no"] for r in verdicts]
    kept = {r["no"] for r in verdicts if r["verdict"] in ("采纳", "改后采纳")}
    lost = {r["no"] for r in verdicts if r["verdict"] == "否决" and r["reason"] != "重复"}
    res = []
    for r in map_rows(text) or []:
        pts, _ = refs(r["points"], nos)
        if not r["why"] and any(p in lost for p in pts) and any(p in kept for p in pts):
            res.append(f"{r['items']}：否决了 {'、'.join(p for p in pts if p in lost)}，只剩 {'、'.join(p for p in pts if p in kept)}")
    return res


def gap_line(gaps: list[str]) -> str:
    return (f"有 {len(gaps)} 条需求条目没有着落：{'、'.join(gaps[:15])}{'……' if len(gaps) > 15 else ''}。在审核表“{TITLE}”里写“不测的原因”，"
            "或者在“审核时补充的测试点”里补一条、末尾写上条目编号，如（N05）")
