"""客户端执行：AI 写用例步骤（client/cases/*.json），脚本打开客户端真的去点、截图、读数、判对错。

- 点的是屏幕上的位置，和玩家点一样：被弹窗挡住、按钮没反应，都会照实反映出来
- 判定只由脚本按“检查”那几步做；没有检查的用例不让跑，步骤没走完的不算通过
- 每一步都记下时间、点了哪里、看到什么，没过的当场截图"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path

from .browser import Browser, Serve, find_browser
from .common import KIT, QaError, now_iso, out, qa_cmd, read, safe_name, stamp, write
from .reqs import parse_points
from .workspace import ws_from_args

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .workspace import Ws

ENGINES = {"cocos": "Cocos Creator 3.x 网页包", "dom": "普通网页"}
PASS, FAIL, BLOCK, SHAKY = "通过", "没过", "没走完", "时过时不过"
RESULTS = (FAIL, SHAKY, BLOCK, PASS)
LOOKS_UI = re.compile(r"界面|截屏|截图|录屏|屏幕|弹窗|按钮|点一|点击|动画")
STEPS = {  # 每种步骤：必填字段（几个里至少一个用 | 隔开）、可选字段
    "goto": (("until", "tap"), ("within", "gap", "idle")),
    "tap": (("text|name|at",), ("within", "times", "gap")),
    "drag": (("from", "to"), ("seconds",)),
    "wait": (("seconds|see",), ("within",)),
    "read": (("as",), ("number",)),
    "setup": (("call",), ("args",)),
    "shot": (("name",), ()),
    "check": (("why", "see|never|value"), ("within", "for", "is", "at_least", "at_most", "since", "changed_by", "changed_at_least", "changed_at_most")),
}
COMPARE = ("is", "at_least", "at_most", "changed_by", "changed_at_least", "changed_at_most")


def pattern(s: str) -> re.Pattern:
    """屏幕上的字怎么写：要写全；会变的部分用 *，要读出来的数用 #。"""
    p = re.escape(s).replace(r"\*", ".*").replace(r"\#", "#").replace("#", r"(-?[\d,]+(?:\.\d+)?)")
    return re.compile(p + r"\Z", re.S)


def hits(items: list[dict], s: str, key: str = "text") -> list[dict]:
    p = pattern(s)
    return [i for i in items if i[key] and p.match(i[key])]


def texts(items: list[dict], n: int = 18) -> str:
    seen = list(dict.fromkeys(i["text"] for i in items if i["text"]))
    return " | ".join(seen[:n]) + (f" ……（共 {len(seen)} 处字）" if len(seen) > n else "") if seen else "（画面上没读到字）"


# ---------- 用例 ----------

def cases_dir(ws: Ws) -> Path:
    return ws.root / "client" / "cases"


def point_refs(case: dict) -> list[tuple[str, str]]:
    return [(m[0].upper(), m[1].upper()) for p in case.get("points") or [] for m in re.findall(r"\b(R\d+)[\s/-]+([A-Z]*-?\d+)\b", str(p), re.I)]


def req_points(ws: Ws, rid: str) -> tuple[list[dict], bool]:
    d = ws.req_dir(rid)
    final = d / "最终测试点.md"
    f = final if final.exists() else d / "测试点.md"
    return (parse_points(f) if f.exists() else []), final.exists()


def refs_in(step: dict) -> list[str]:
    vals = [step[k] for k in COMPARE if k in step]
    flat = [x for v in vals for x in (v if isinstance(v, list) else [v])]
    return [x.split(".", 1)[0] for x in flat if isinstance(x, str) and "." in x] + ([step["since"]] if "since" in step else [])


def case_problems(ws: Ws, case: dict) -> list[str]:
    probs = [f"缺 {k}" for k in ("title", "steps") if not case.get(k)]
    refs = point_refs(case)
    if not refs:
        probs.append("points 没写对应哪条测试点（写法：\"R002 TP-01\"）")
    for rid, no in refs:
        try:
            if no not in {p["no"].upper() for p in req_points(ws, rid)[0]}:
                probs.append(f"{rid} 里没有测试点 {no}")
        except QaError as e:
            probs.append(str(e))
    steps, reads = case.get("steps") or [], set()
    for i, s in enumerate(steps, 1):
        do = s.get("do")
        if do not in STEPS:
            probs.append(f"第 {i} 步的 do 写的是 {do}，只能是 {' / '.join(STEPS)}")
            continue
        need, may = STEPS[do]
        for k in need:
            if not any(s.get(x) not in (None, "", []) for x in k.split("|")):
                probs.append(f"第 {i} 步（{do}）缺 {k.replace('|', ' 或 ')}")
        known = {"do", "note", *may, *(x for k in need for x in k.split("|"))}
        if extra := [k for k in s if k not in known]:
            probs.append(f"第 {i} 步（{do}）有不认识的字段：{'、'.join(extra)}")
        if do == "check" and "value" in s and not any(k in s for k in COMPARE):
            probs.append(f"第 {i} 步检查 {s['value']}，没写该是多少（{' / '.join(COMPARE)}）")
        if do == "check" and any(k.startswith("changed") for k in s) and "since" not in s:
            probs.append(f"第 {i} 步写了变化多少，没写 since（和哪次 read 比）")
        if miss := [r for r in refs_in(s) if r not in reads]:
            probs.append(f"第 {i} 步用到的 {'、'.join(miss)} 前面没有 read 过")
        if do == "read":
            reads.add(s.get("as"))
    if steps and not any(s.get("do") == "check" for s in steps):
        probs.append("一个检查都没有：点完不核对，不算测过")
    return probs


def load_cases(ws: Ws, names: list[str]) -> list[dict]:
    files = sorted(cases_dir(ws).glob("*.json"))
    cases = []
    for f in files:
        try:
            c = json.loads(read(f))
        except ValueError as e:
            raise QaError(f"{ws.rel(f)} 不是合法的 JSON：{e}")
        c["id"] = f.stem.split("-")[0].split("_")[0].upper()
        c["hash"] = hashlib.sha256(json.dumps([c.get("steps"), c.get("query")], sort_keys=True).encode()).hexdigest()[:12]
        cases.append(c)
    ids = [c["id"] for c in cases]
    if dup := {i for i in ids if ids.count(i) > 1}:
        raise QaError(f"用例编号重了：{'、'.join(sorted(dup))}（编号是文件名里第一个 - 前面那段）")
    want = [n.upper() for n in names]
    if miss := [n for n in want if n not in ids]:
        raise QaError(f"没有用例 {'、'.join(miss)}。现有：{'、'.join(ids) or '无'}")
    return [c for c in cases if not want or c["id"] in want]


# ---------- 走一条用例 ----------

class Blocked(Exception):
    """这一步做不下去（找不到要点的东西、等的画面没出现）：不是判定没过，是没测到。"""


class Player:
    def __init__(self, page, shots: Path, log: list[dict]):
        self.page, self.shots, self.log, self.reads, self.t0, self.taps = page, shots, log, {}, time.time(), 0

    def see(self) -> list[dict]:
        return self.page.eval("window.__qaSee ? window.__qaSee() : []") or []

    def values(self) -> dict:
        return self.page.eval("window.__qaValues ? window.__qaValues() : {}") or {}

    def shot(self, name: str) -> str:
        f = self.shots / f"{len(self.log) + 1:02d}_{safe_name(name)[:40]}.jpg"
        self.page.shot(f)
        return f.name

    def until(self, test, seconds: float, every: float = 0.12):
        """反复看，直到 test(画面) 有结果；到时间还没有就返回最后一次的画面。"""
        end = time.time() + seconds
        while True:
            items = self.see()
            got = test(items)
            if got or time.time() >= end:
                return got, items
            time.sleep(every)

    def click(self, it: dict) -> str:
        self.page.tap(it["x"], it["y"])
        self.taps += 1
        return f"点了“{it['text'] or it['name']}”（{it['x']:.0f}, {it['y']:.0f}）" + (f"，**点的时候上面盖着 {it['over']}，多半没点到它**" if it.get("over") else "")

    def num(self, v, now: dict):
        """要比的数：直接写的数，或 a.gold（名叫 a 的那次 read 里的 gold），写成一串就加起来。"""
        if isinstance(v, list):
            return sum(self.num(x, now) for x in v)
        if isinstance(v, str) and "." in v and v.split(".", 1)[0] in self.reads:
            a, k = v.split(".", 1)
            if self.reads[a].get(k) is None:
                raise Blocked(f"{a} 那次没读到 {k}")
            return self.reads[a][k]
        return v

    # 每个 do_ 方法返回一句“做了什么、看到什么”；检查没过返回 (False, 说明)

    def do_goto(self, s):
        """新手引导这类路：画面上有哪个就点哪个，直到出现要等的字。"""
        names = [n if isinstance(n, dict) else {"text": n} for n in s["tap"]]
        used, trail, items = {}, [], []
        t0, gap = time.time(), s.get("gap", 0.5)
        end, idle, last = t0 + s.get("within", 60), s.get("idle", 60), t0
        while time.time() < end and time.time() - last < idle:
            items = self.see()
            if hits(items, s["until"]):
                return f"出现了“{s['until']}”；一路点了：" + (" → ".join(trail) or "（没点）")
            for n in names:
                got = [i for i in hits(items, n["text"]) if not i.get("over")]  # 被弹窗盖着的不点：真人也点不到
                if got and used.get(n["text"], 0) < n.get("times", 10 ** 6):
                    self.click(got[-1])
                    last = time.time()
                    used[n["text"]] = used.get(n["text"], 0) + 1
                    if not trail or trail[-1] != got[-1]["text"]:
                        trail.append(got[-1]["text"])
                    time.sleep(gap)
                    break
            else:
                time.sleep(0.12)
        raise Blocked(f"{time.time() - t0:.0f} 秒没走到“{s['until']}”；一路点了：{' → '.join(trail[-12:]) or '（没点）'}。最后画面上是：{texts(items)}")

    def do_tap(self, s):
        if "at" in s:
            w, h = self.page.size
            it, more = {"text": "", "name": f"画面 {s['at'][0]:.0%}, {s['at'][1]:.0%} 处", "x": w * s["at"][0], "y": h * s["at"][1]}, 0
        else:
            key = "text" if "text" in s else "name"
            got, _ = self.until(lambda it: hits(it, s[key], key), s.get("within", 5))
            if not got:
                raise Blocked(f"{s.get('within', 5)} 秒内画面上没有“{s[key]}”，点不了")
            if got[-1].get("over"):  # 弹窗正在收起来之类：等一小会儿，还盖着就照点，和玩家一样
                clear, items = self.until(lambda it: [x for x in hits(it, s[key], key) if not x.get("over")], min(2, s.get("within", 5)))
                got = clear or hits(items, s[key], key) or got
            it, more = got[-1], len(got) - 1
        n = s.get("times", 1)
        for i in range(n):
            if i:
                time.sleep(s.get("gap", 0.1))
            said = self.click(it)
        return said + (f"，连点 {n} 次" if n > 1 else "") + (f"；画面上有 {more + 1} 处一样的字，点的是最后画出来的那个" if more else "")

    def do_drag(self, s):
        w, h = self.page.size
        a, b = [(w * p[0], h * p[1]) for p in (s["from"], s["to"])]
        self.page.drag(a, b, s.get("seconds", 0.5))
        return f"从（{a[0]:.0f}, {a[1]:.0f}）拖到（{b[0]:.0f}, {b[1]:.0f}）"

    def do_wait(self, s):
        if "see" not in s:
            time.sleep(s["seconds"])
            return f"等了 {s['seconds']} 秒"
        if not self.until(lambda it: hits(it, s["see"]), s.get("within", 10))[0]:
            raise Blocked(f"等了 {s.get('within', 10)} 秒，没出现“{s['see']}”")
        return f"出现了“{s['see']}”"

    def do_read(self, s):
        got = dict(self.values())
        items = self.see() if s.get("number") else []
        for name, pat in (s.get("number") or {}).items():
            m = [pattern(pat).match(i["text"]) for i in hits(items, pat)]
            if not m:
                raise Blocked(f"画面上没有“{pat}”，读不到 {name}")
            got[name] = float(m[-1].group(1).replace(",", ""))
        self.reads[s["as"]] = got
        return f"记为 {s['as']}：" + "，".join(f"{k}={v}" for k, v in got.items())

    def do_setup(self, s):
        r = self.page.eval(f"window.__qaSetup[{json.dumps(s['call'])}](...{json.dumps(s.get('args') or [])})")
        return f"造数据：{s['call']}（{json.dumps(s.get('args') or [], ensure_ascii=False)[1:-1]}）" + (f"，返回 {json.dumps(r, ensure_ascii=False)[:120]}" if r is not None else "")

    def do_shot(self, s):
        return "截了图"

    def do_check(self, s):
        if "see" in s:
            got, items = self.until(lambda it: hits(it, s["see"]), s.get("within", 3))
            return bool(got), f"看到“{got[-1]['text']}”" if got else f"{s.get('within', 3)} 秒内没看到“{s['see']}”。画面上是：{texts(items)}"
        if "never" in s:
            got, _ = self.until(lambda it: hits(it, s["never"]), s.get("for", 0))
            return not got, f"出现了不该有的“{got[-1]['text']}”" if got else f"{s.get('for', 0)} 秒内一直没出现“{s['never']}”"
        name, end = s["value"], time.time() + s.get("within", 3)  # 不少游戏先在本地显示、稍后服务端才入账：等几秒再说没过
        while True:
            now = self.values()
            if name not in now:
                raise Blocked(f"client/values.js 里没有 {name}（有：{'、'.join(now) or '无'}）")
            good, said = self.compare(s, name, now)
            if good or time.time() >= end:
                return good, said
            time.sleep(0.12)

    def compare(self, s: dict, name: str, now: dict) -> tuple[bool, str]:
        v, good, said = now[name], True, []
        if "since" in s:
            was = self.reads[s["since"]].get(name)
            if was is None:
                raise Blocked(f"{s['since']} 那次没读到 {name}")
        near = lambda a, b: a == b if not all(isinstance(x, (int, float)) for x in (a, b)) else abs(a - b) < 1e-6
        for k in COMPARE:
            if k not in s:
                continue
            want = self.num(s[k], now)
            if k != "is" and (v is None or want is None):
                return False, f"{name} 现在是 {v}，没法和 {want} 比"
            got = v - was if k.startswith("changed") else v
            good &= near(got, want) if k in ("is", "changed_by") else got >= want if k.endswith("at_least") else got <= want
            word = {"is": "该是", "at_least": "至少", "at_most": "最多", "changed_by": "该变", "changed_at_least": "至少变", "changed_at_most": "最多变"}[k]
            said.append(f"{name} {f'{was} → {v}（变了 {got:g}）' if k.startswith('changed') else f'是 {v}'}，{word} {want}")
        return good, "；".join(said)

    def play(self, steps: list[dict]) -> str:
        """一步步走。检查没过也接着走（后面的检查还能多说明一点问题），做不下去就停。"""
        result = PASS
        for i, s in enumerate(steps, 1):
            row = {"no": i, "do": s["do"], "say": say(s), "at": round(time.time() - self.t0, 1), "ok": True}
            try:
                r = getattr(self, "do_" + s["do"])(s)
                row["ok"], row["got"] = r if isinstance(r, tuple) else (True, r)
            except (Blocked, QaError) as e:
                row.update(ok=None, got=str(e))
            if not row["ok"] or s["do"] in ("shot", "check"):
                row["shot"] = self.shot(s.get("name") if s["do"] == "shot" else ("没过_" if row["ok"] is False else "停在_" if row["ok"] is None else "检查_") + str(i))
            self.log.append(row)
            if row["ok"] is None:
                return result if result == FAIL else BLOCK
            if row["ok"] is False:
                result = FAIL
        return result


def say(s: dict) -> str:
    """把一步写成人话，给审用例和看报告的人看。"""
    if s.get("do") == "check":
        return "检查：" + s.get("why", "")
    if s.get("note"):
        return s["note"]
    t = {"goto": lambda: f"一路点过去，直到出现“{s['until']}”", "tap": lambda: f"点“{s.get('text') or s.get('name') or s.get('at')}”" + (f"，连点 {s['times']} 次" if s.get("times", 1) > 1 else ""),
         "drag": lambda: f"从 {s['from']} 拖到 {s['to']}", "wait": lambda: f"等“{s['see']}”出现" if "see" in s else f"等 {s['seconds']} 秒",
         "read": lambda: f"记下现在的数（{s['as']}）", "setup": lambda: f"造数据：{s['call']}", "shot": lambda: f"截图：{s['name']}"}
    return t[s["do"]]()


def play_case(conf: dict, base: str, case: dict, shots: Path, steps: list[dict]) -> dict:
    r = {"id": case["id"], "title": case.get("title", ""), "hash": case["hash"], "points": [f"{a} {b}" for a, b in point_refs(case)],
         "steps": [], "total": len(steps), "errors": [], "result": BLOCK, "dir": shots.name}
    t0 = time.time()
    try:
        with Browser(conf["exe"], conf["size"], conf.get("browser_args"), conf["inject"]) as page:
            try:
                page.open(base + (case.get("query") or ""))
                p = Player(page, shots, r["steps"])
                for _ in range(300):  # 先等到读得到画面（引擎加载完）
                    if p.see():
                        break
                    time.sleep(0.2)
                else:
                    p.shot("没读到画面")
                    raise QaError(f"60 秒内没从画面上读到任何字：地址对不对、engine 选对没有（现在是 {conf['engine']}）")
                p.t0 = time.time()
                r["load"] = round(p.t0 - t0, 1)
                r["result"] = p.play(steps)
                r["last"] = p.see()
                if case.get("_look"):
                    r["values"], r["shot"] = p.values(), p.shot("现在的画面")
            finally:
                r["errors"] = list(dict.fromkeys(page.errors))[:20]
    except (OSError, QaError) as e:  # 浏览器没起来、页面崩了、读画面的脚本出错
        r["result"], r["stop"] = BLOCK, str(e)
    r["seconds"] = round(time.time() - t0, 1)
    return r


# ---------- 配置、报告 ----------

def conf_of(ws: Ws, args) -> dict:
    c = {"engine": "cocos", "serve": "", "url": "", "size": [1280, 720], "browser": "", "browser_args": [], **(ws.cfg.get("client") or {})}
    if getattr(args, "serve", None):
        c["serve"], c["url"] = args.serve, ""
    if getattr(args, "url", None):
        c["url"], c["serve"] = args.url, ""
    if not (c["serve"] or c["url"]):
        raise QaError(f"还没说客户端在哪：{qa_cmd()} client set --engine cocos --serve <网页包文件夹>（或 --url 地址）")
    if c["engine"] not in ENGINES:
        raise QaError(f"engine 只能是 {'、'.join(ENGINES)}")
    c["exe"] = find_browser(c["browser"])
    if not c["exe"]:
        raise QaError("没找到 Chrome 或 Edge：装一个，或在 qa.config.json 的 client.browser 里写浏览器程序的位置")
    own = ws.root / "client" / "values.js"
    c["inject"] = read(KIT / "qakit" / "plugins" / f"see_{c['engine']}.js") + (f"\n;\n{read(own)}" if own.exists() else "")
    return c


def merge(rs: list[dict]) -> str:
    kinds = {r["result"] for r in rs}
    return kinds.pop() if len(kinds) == 1 else SHAKY


def past(ws: Ws, base: str | None = None) -> dict:
    """每条用例上一次的结果（--base 指定和哪次比）。"""
    res = {}
    for f in sorted((ws.root / "client" / "runs").glob("*/结果.json")):
        d = json.loads(read(f))
        if base and base not in (f.parent.name, d.get("version")):
            continue
        for c in d["cases"]:
            res[c["id"]] = {**c, "run": f.parent.name, "version": d.get("version")}
    if base and not res:
        raise QaError(f"没有叫 {base} 的客户端执行记录")
    return res


def coverage_lines(ws: Ws, cases: list[dict]) -> list[str]:
    """这些需求里看着要上界面测的测试点，哪些还没有客户端用例。"""
    lines, have = [], {r for c in load_cases(ws, []) for r in point_refs(c)}
    for rid in sorted({r for c in cases for r, _ in point_refs(c)}):
        pts, final = req_points(ws, rid)
        ui = [p for p in pts if LOOKS_UI.search(p["verify"] + p["point"])]
        miss = [p["no"] for p in ui if (rid, p["no"].upper()) not in have]
        lines.append(f"- {rid}：{len(pts)} 条测试点，验证方法里提到界面的 {len(ui)} 条，已有客户端用例 {len(ui) - len(miss)} 条" +
                     (f"；**还没有的：{'、'.join(miss)}**" if miss else "") + ("" if final else "（测试点还没定稿）"))
    return lines


def report(ws: Ws, d: Path, data: dict, cover: list[str]) -> str:
    icon = {PASS: "✅", FAIL: "❌", BLOCK: "⚠️", SHAKY: "⚠️"}
    cs = data["cases"]
    lines = [f"# 客户端执行报告{'：' + data['version'] if data['version'] else ''}", "", f"- 时间：{data['time']}　客户端：{data['client']}", f"- 画面 {data['size'][0]}×{data['size'][1]}，每条跑 {data['repeat']} 遍；" +
             "，".join(f"{k} {sum(c['result'] == k for c in cs)}" for k in RESULTS if any(c["result"] == k for c in cs)),
             "- 点击、截图、读数、判定都是脚本做的。“没走完”是没测到，不是通过；“没过”要人看过截图再登记缺陷", "",
             "| 用例 | 测试点 | 结果 | 步骤 | 用时 | 和上次比 |", "|---|---|---|---|---|---|"]
    for c in cs:
        steps = "、".join(f"{len(r['steps'])}/{r['total']}" for r in c["runs"])
        lines.append(f"| {c['id']} {c['title']} | {'、'.join(c['points'])} | {icon[c['result']]} {c['result']} | {steps} | {'、'.join(str(round(r['seconds'])) + ' 秒' for r in c['runs'])} | {c['diff']} |")
    lines += ["", "## 跑全了没有", "", *cover, ""]
    for c in cs:
        lines += [f"## {c['id']} {c['title']}", ""]
        for i, r in enumerate(c["runs"], 1):
            lines += [f"### 第 {i} 遍：{r['result']}", ""] if len(c["runs"]) > 1 else [f"结果：{r['result']}", ""]
            lines += ["| 步 | 第几秒 | 做什么 | 实际 | 截图 |", "|---|---|---|---|---|"]
            for s in r["steps"]:
                mark = {True: "✅ " if s["do"] == "check" else "", False: "❌ ", None: "⚠️ 停在这里："}[s["ok"]]
                shot = f"[看图]({r['dir']}/{s['shot']})" if s.get("shot") else ""
                lines.append(f"| {s['no']} | {s['at']} | {s['say'].replace('|', '/')} | {mark}{s['got'].replace('|', '/')} | {shot} |")
            if len(r["steps"]) < r["total"]:
                lines.append(f"\n还有 {r['total'] - len(r['steps'])} 步没走到。{r.get('stop', '')}")
            if r["errors"]:
                lines += ["", "过程中页面自己的报错（不影响判定，要人看一眼）：", *(f"- `{e[:200]}`" for e in r["errors"][:5])]
            lines.append("")
    write(d / "报告.md", "\n".join(lines) + "\n")
    return ws.rel(d / "报告.md")


def case_row(c: dict, rs: list[dict], was: dict | None) -> dict:
    """一条用例几遍合成一行，和上次的结果比。"""
    res = merge(rs)
    if not was:
        diff = "第一次跑"
    else:
        diff = "一样" if was["result"] == res else f"**上次{was['result']}，这次{res}**" if was["result"] == PASS else f"上次{was['result']}"
        diff += f"（{was['version'] or was['run']}）" + ("，用例改过" if was["hash"] != c["hash"] else "")
    return {"id": c["id"], "title": c["title"], "points": rs[0]["points"], "hash": c["hash"], "result": res, "diff": diff,
            "broke": bool(was and was["result"] == PASS and res != PASS), "runs": rs}


def run_cases(ws: Ws, args) -> int:
    conf, cases = conf_of(ws, args), load_cases(ws, args.cases)
    if not cases:
        raise QaError(f"还没有客户端用例：{qa_cmd()} prompt client <需求编号>，让 AI 写到 client/cases/")
    bad = {c["id"]: p for c in cases if (p := case_problems(ws, c))}
    if bad:
        raise QaError("用例写得不对，先改好再跑：\n" + "\n".join(f"  {k}：{x}" for k, ps in bad.items() for x in ps))
    before = past(ws, args.base)
    gi = ws.root / ".gitignore"
    text = read(gi) if gi.exists() else ""
    if "client/runs/*/*/" not in text:  # 截图又大又可能有账号信息：不进工作区的 git，报告照常进
        write(gi, text.rstrip("\n") + "\nclient/runs/*/*/\n")
    d = ws.root / "client" / "runs" / (stamp() + (f"_{safe_name(args.version)}" if args.version else ""))
    data = {"time": now_iso(), "version": args.version or "", "client": conf["serve"] or conf["url"], "engine": conf["engine"], "size": conf["size"], "repeat": args.repeat, "cases": []}
    server = Serve(Path(conf["serve"])) if conf["serve"] else None
    if server:
        server.__enter__()
    try:
        for c in cases:
            rs = []
            for i in range(1, args.repeat + 1):
                r = play_case(conf, server.url if server else conf["url"], c, d / f"{c['id']}_{i}", c["steps"])
                rs.append(r)
                out(f"  {c['id']} 第 {i} 遍：{r['result']}（{len(r['steps'])}/{r['total']} 步，{r['seconds']} 秒）{c['title']}")
                for s in r["steps"]:
                    if not s["ok"]:
                        out(f"      第 {s['no']} 步 {s['say']}：{s['got'][:300]}")
                if r.get("stop"):
                    out(f"      {r['stop'][:300]}")
                r.pop("last", None)
                # 跑一遍存一遍：中途断了，跑过的还在
                write(d / "结果.json", json.dumps({**data, "cases": data["cases"] + [case_row(c, rs, before.get(c["id"]))]}, ensure_ascii=False, indent=1))
            data["cases"].append(case_row(c, rs, before.get(c["id"])))
    finally:
        if server:
            server.__exit__()
    cover = coverage_lines(ws, cases)
    cs = data["cases"]
    out(f"客户端执行：{len(cs)} 条，" + "，".join(f"{k} {n}" for k in RESULTS if (n := sum(c["result"] == k for c in cs))) +
        (f"；上次好、这次坏：{'、'.join(c['id'] for c in cs if c['broke'])}" if any(c["broke"] for c in cs) else ""))
    out(f"报告：{report(ws, d, data, cover)}")
    for x in cover:
        out(x.replace("**", ""))
    return 1 if args.exit_code and any(c["result"] != PASS for c in cs) else 0


def look(ws: Ws, args) -> int:
    """写用例时用：打开客户端（带用例编号就先走完它的前几步），列出画面上的字、能点的、读到的数，截一张图。"""
    conf = conf_of(ws, args)
    case = load_cases(ws, args.cases[:1])[0] if args.cases else {"id": "看一眼", "title": "", "hash": "", "steps": []}
    case = {**case, "_look": True, "query": args.query if args.query is not None else case.get("query")}
    steps = case["steps"][:args.steps] if args.steps is not None else case["steps"]
    if not args.cases:
        steps = [{"do": "wait", "seconds": args.wait}]
    d = ws.root / ".qa" / "client" / stamp()
    server = Serve(Path(conf["serve"])) if conf["serve"] else None
    if server:
        server.__enter__()
    try:
        r = play_case(conf, server.url if server else conf["url"], case, d, steps)
    finally:
        if server:
            server.__exit__()
    for s in r["steps"]:
        out(f"  {s['at']:>6} 秒 {'' if s['ok'] else '⚠️ '}{s['say']}：{s['got'][:400]}")
    if r.get("stop"):
        out(f"停了：{r['stop']}")
    out("画面上（▶ 能点，▷ 能点但上面盖着别的；字 → 位置）：")
    for i in r.get("last") or []:
        out(f"  {'▶' if i['tap'] and not i.get('over') else '▷' if i['tap'] else ' '} {i['text'] or '（没有字，名字 ' + i['name'] + '）'} → {i['x']:.0f}, {i['y']:.0f}" + (f"　盖着：{i['over']}" if i.get("over") else ""))
    out("读到的数：" + (json.dumps(r.get("values"), ensure_ascii=False) if r.get("values") else "（client/values.js 没提供）"))
    for e in r["errors"][:5]:
        out(f"页面报错：{e[:200]}")
    if r.get("shot"):
        out(f"截图：{(d / r['shot']).as_posix()}")
    return 0


def cmd_client(args) -> int:
    ws = ws_from_args(args)
    if args.action == "set":
        c = ws.cfg.setdefault("client", {})
        if args.serve:
            c.update(serve=str(Path(args.serve).resolve()), url="")
        if args.url:
            c.update(url=args.url, serve="")
        if args.engine:
            c["engine"] = args.engine
        if args.browser:
            c["browser"] = args.browser
        if args.size:
            m = re.fullmatch(r"(\d+)[x×*](\d+)", args.size.lower())
            if not m:
                raise QaError("--size 写成 宽x高，例如 844x390")
            c["size"] = [int(m[1]), int(m[2])]
        conf = conf_of(ws, args)
        ws.save_cfg()
        out(f"客户端：{conf['serve'] or conf['url']}（{ENGINES[conf['engine']]}，{conf['size'][0]}×{conf['size'][1]}），浏览器 {conf['exe']}")
        return 0
    if args.action == "look":
        return look(ws, args)
    if args.action == "run":
        if args.repeat < 1:
            raise QaError("--repeat 至少 1")
        return run_cases(ws, args)
    cases, was = load_cases(ws, []), past(ws)
    for c in cases:
        p = case_problems(ws, c)
        out(f"  {c['id']} {c.get('title', '')}（{'、'.join(c.get('points') or [])}，{len(c.get('steps') or [])} 步）：" +
            ("；".join(p) if p else f"上次 {was[c['id']]['result']}（{was[c['id']]['run']}）" if c["id"] in was else "还没跑过"))
    out("\n".join(coverage_lines(ws, cases)).replace("**", "") if cases else f"还没有客户端用例：{qa_cmd()} prompt client <需求编号>")
    return 0
