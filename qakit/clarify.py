"""需求澄清：出测试点之前，先让 AI 把需求里没说清、和现行规则冲突的地方列成问题，人答完再出测试点。

待确认.md 是一张表：| 编号 | 类型 | 问题 | 为什么要问 | 依据 | 可选答案 | AI 建议 | 阻塞 | 结论 |
- 类型：冲突（和现行规则、配置、代码打架）/ 缺口（没写、不定就没法判对错）/ 口径（一个词几种理解）/ 范围（要不要一起改）
- 阻塞：是 = 不定下来就写不出对的测试点；否 = 可以先按建议写
- 结论：人填（可以写选项字母，也可以写自己的话）。人答的结论和需求原文同等效力，出测试点、并进知识库时都会用上

阻塞问题没答完、或者答完以后需求原文又改了，就不让出测试点（gen/prompt testpoints 会停下来说明原因）。
工作区配置写 "clarify": false 可以关掉这一步（老项目、小改动）。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .common import bigrams, md_tables, now_iso, read, sha256, write

if TYPE_CHECKING:
    from .workspace import Ws

FILE = "待确认.md"
TYPES = ("冲突", "缺口", "口径", "范围")
COLS = (("no", "编号"), ("type", "类型"), ("q", "问题"), ("why", "为什么要问"), ("basis", "依据"), ("options", "可选答案"),
        ("advice", "AI 建议"), ("block", "阻塞"), ("answer", "结论"))
NONE_MARK = "没有需要确认的问题"
EMPTY_ANSWERS = {"", "-", "—", "待填", "（待填）", "(待填)", "待确认", "（人填）", "人填"}


def enabled(ws: Ws) -> bool:
    return ws.cfg.get("clarify", True) is not False


def path_of(ws: Ws, rid: str) -> Path:
    return ws.req_dir(rid) / FILE


def _norm(s: str) -> str:
    return re.sub(r"[\s*`“”\"'，,。；;：:？?！!（）()、]", "", s)


def _similar(a: str, b: str) -> bool:
    ga, gb = bigrams(_norm(a)), bigrams(_norm(b))
    return bool(ga and gb) and len(ga & gb) / min(len(ga), len(gb)) >= 0.6


def parse(text: str) -> list[dict]:
    """拆出问题表：认表头里的“问题”和“结论”两列，其他列按名字找，找不到就空着。"""
    for table in md_tables(text):
        head = [h.replace("*", "").strip() for h in table[0]]
        if not any(h == "问题" or h.startswith("问题") for h in head) or not any("结论" in h for h in head):
            continue
        def find(key: str, exact: bool = False):
            for i, h in enumerate(head):
                if (h == key) if exact else (key in h):
                    return i
            return None
        idx = {"no": find("编号"), "type": find("类型"), "q": find("问题", True) if find("问题", True) is not None else find("问题"),
               "why": find("为什么"), "basis": find("依据"), "options": find("可选"), "advice": find("建议"),
               "block": find("阻塞"), "answer": find("结论")}
        rows = []
        for r in table[1:]:
            c = {k: (r[i].strip() if i is not None and i < len(r) else "") for k, i in idx.items()}
            if c["q"]:
                rows.append(c)
        return rows
    return []


def load(ws: Ws, rid: str) -> list[dict]:
    p = path_of(ws, rid)
    return parse(read(p)) if p.exists() else []


def answered(c: dict) -> bool:
    return c["answer"].strip() not in EMPTY_ANSWERS


def blocking(c: dict) -> bool:
    return c["block"].strip().startswith(("是", "Y", "y"))


def _cell(s: str) -> str:
    return s.replace("|", "／").replace("\n", " ").strip()


def render_table(rows: list[dict]) -> str:
    lines = ["| " + " | ".join(t for _, t in COLS) + " |", "|" + "---|" * len(COLS)]
    for c in rows:
        lines.append("| " + " | ".join(_cell(c.get(k, "")) for k, _ in COLS) + " |")
    return "\n".join(lines)


def normalize(text: str, old: list[dict]) -> tuple[str, list[dict], int]:
    """整理模型输出：表格换成标准表头；人以前答过的结论按编号或问题原文带回来；模型自己填的结论清空（结论只能人填）。
    返回 (整理后的全文, 问题行, 带回了几条以前的结论)。"""
    rows = parse(text)
    by_no = {o["no"]: o for o in old if answered(o) and o["no"]}
    by_q = {_norm(o["q"]): o for o in old if answered(o)}
    carried = 0
    for i, c in enumerate(rows, 1):
        if not re.fullmatch(r"Q\d+", c["no"] or ""):
            c["no"] = f"Q{i:02d}"
        prev = by_no.get(c["no"])
        if prev and not _similar(prev["q"], c["q"]):  # 编号对上但问的已经是别的事：不带
            prev = None
        prev = prev or by_q.get(_norm(c["q"]))
        if prev:
            c["answer"] = prev["answer"]
            carried += 1
        else:
            c["answer"] = ""
    if not rows:
        return text.strip() + "\n", rows, 0
    # 把原来的表换成标准表：表前表后的文字（说明）原样留着
    lines, out, in_table, done = text.splitlines(), [], False, False
    for line in lines:
        is_row = line.strip().startswith("|")
        if is_row and not done:
            if not in_table:
                in_table = True
                out.append(render_table(rows))
            continue
        if in_table and not is_row:
            in_table, done = False, True
        out.append(line)
    return "\n".join(out).strip() + "\n", rows, carried


def problems(text: str) -> list[str]:
    """检查模型输出的格式：发回去让它改。"""
    rows = parse(text)
    if not rows:
        return [] if NONE_MARK in text else [
            "没解析出问题表：表头照抄（编号 | 类型 | 问题 | 为什么要问 | 依据 | 可选答案 | AI 建议 | 阻塞 | 结论），"
            f"真的没有要问的就只写“{NONE_MARK}”并说明为什么"]
    probs = []
    for c in rows:
        name = c["no"] or c["q"][:20]
        if c["type"] not in TYPES:
            probs.append(f"{name} 的“类型”只能是 {' / '.join(TYPES)}，现在是“{c['type']}”")
        if c["block"] not in ("是", "否"):
            probs.append(f"{name} 的“阻塞”只能写 是 / 否，现在是“{c['block']}”")
        if not c["options"]:
            probs.append(f"{name} 没写可选答案（A. … B. …）")
    return probs


def save(ws: Ws, rid: str, body: str, header: str) -> tuple[list[dict], int]:
    """写 待确认.md，带回人以前答过的结论，并记下这次澄清对应的需求原文版本（原文再改就要重新澄清）。"""
    p = path_of(ws, rid)
    text, rows, carried = normalize(body, load(ws, rid))
    write(p, header + "\n\n" + text)
    meta = ws.req_meta(rid)
    meta["clarify"] = {"time": now_iso(), "req_sha": sha256(ws.req_dir(rid) / "需求.md"), "questions": len(rows),
                       "blocking": sum(1 for c in rows if blocking(c))}
    ws.save()
    return rows, carried


def state(ws: Ws, rid: str) -> dict:
    """这个需求澄清到哪了：none 没做 / stale 需求原文改过、要重新澄清 / open 还有阻塞问题没答 / done 可以出测试点。"""
    p = path_of(ws, rid)
    rec = ws.req_meta(rid).get("clarify") or {}
    if not p.exists():
        return {"state": "none", "rows": []}
    rows = load(ws, rid)
    req = ws.req_dir(rid) / "需求.md"
    if rec.get("req_sha") and req.exists() and sha256(req) != rec["req_sha"]:
        return {"state": "stale", "rows": rows}
    open_block = [c for c in rows if blocking(c) and not answered(c)]
    return {"state": "open" if open_block else "done", "rows": rows, "open_block": open_block,
            "open": [c for c in rows if not answered(c)]}


def gate(ws: Ws, rid: str, qa: str) -> str | None:
    """出测试点前的关口：返回拦下来的原因；None = 可以出。"""
    if not enabled(ws):
        return None
    st = state(ws, rid)
    rel = ws.rel(path_of(ws, rid))
    if st["state"] == "none" and ws.req_meta(rid).get("ticket"):  # 按单测试是小改动，默认不做澄清；做过的照样要答完
        return None
    if st["state"] == "none":
        return (f"需求 {rid} 还没做澄清：先让 AI 列出需求里没说清、和现行规则冲突的地方 → {qa} gen clarify {rid}"
                f"（或 {qa} prompt clarify {rid}），人在 {rel} 的“结论”列答完阻塞问题再出测试点。"
                f"确实不需要澄清的小改动加 --no-clarify。")
    if st["state"] == "stale":
        return (f"需求 {rid} 的原文在上次澄清之后改过了：重新运行 {qa} gen clarify {rid}（已经答过的问题会保留），"
                f"看有没有新问题，答完再出测试点。")
    if st["state"] == "open":
        items = "；".join(f"{c['no']} {c['q'][:40]}" for c in st["open_block"][:5])
        return (f"需求 {rid} 还有 {len(st['open_block'])} 个阻塞问题没答（{items}{'…' if len(st['open_block']) > 5 else ''}）。"
                f"在 {rel} 的“结论”列填上答案（写选项字母或自己的话），再出测试点。")
    return None


def conclusions(ws: Ws, rid: str) -> str:
    """出测试点、并进知识库时放进提示词的澄清结论。"""
    p = path_of(ws, rid)
    if not p.exists():
        return "（这个需求没做澄清：需求里没写清的，写进“需要和策划确认的问题”，不要自己定）"
    rows = load(ws, rid)
    if not rows:
        return "（澄清时 AI 认为没有需要确认的问题）"
    done = [c for c in rows if answered(c)]
    todo = [c for c in rows if not answered(c)]
    lines = []
    if done:
        lines.append("人已经回答的（和需求原文同等效力，测试点按这些结论写）：")
        for c in done:
            ans = c["answer"].strip()
            opt = _pick_option(c["options"], ans)
            lines.append(f"- {c['no']}【{c['type']}】{c['q']} → 结论：{ans}" + (f"（即 {opt}）" if opt else ""))
    if todo:
        lines.append("还没回答、不阻塞的（先按 AI 建议写，相关测试点在“依据”里注明“待确认 " + "、".join(c["no"] for c in todo) + "”）：")
        for c in todo:
            lines.append(f"- {c['no']}【{c['type']}】{c['q']}；AI 建议：{c['advice'] or '（没写）'}")
    return "\n".join(lines)


def _pick_option(options: str, ans: str) -> str:
    """结论只写了选项字母（如“B”）时，把那个选项的原文找出来一起放进提示词。"""
    m = re.fullmatch(r"\s*([A-Ha-h])[\s.。、）)]*", ans)
    if not m:
        return ""
    letter = m.group(1).upper()
    hit = re.search(rf"(?:^|\s|；|;){letter}[.．、)）:：]\s*(.+?)(?=\s*(?:；|;)?\s*[A-H][.．、)）:：]|$)", options)
    return hit.group(1).strip() if hit else ""


def answered_text(ws: Ws, rid: str) -> str:
    """重新澄清时告诉模型：以前已经回答过的问题（照抄保留，不要重复问）。"""
    rows = [c for c in load(ws, rid) if answered(c)]
    if not rows:
        return "（没有）"
    return render_table(rows)
