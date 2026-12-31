"""版本对比：同一套接口用例对两个版本各跑几遍，录下每次返回，由脚本找出不一样的地方（用例没断言到的变化也能看出来）。"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import time
from datetime import date, datetime, timezone
from pathlib import Path

from .common import QaError, md_tables, now_iso, out, qa_cmd, read, run, safe_name, sub_env, write
from .workspace import Ws, git_commit, ws_from_args
from .ingest import redact_text
from .autotest import Target, healthy, junit_results, run_pytest, test_docs

REC, META, CALLS = "录制", "录制.json", "调用.jsonl"
REPORT, DATA, VERDICT = "差异.md", "差异.json", "差异归因.md"
VERDICTS = ("这版要改的", "没人提过", "拿不准", "环境或数据")
GOOD, BAD = ("通过", "等实现的做好了"), ("失败", "预期失败")
TIME_TOL = 5  # 秒：两遍之间服务自己走的时间，差这么点不算变化
MAX_LEAVES = 20000
PLUGINS = Path(__file__).resolve().parent / "plugins"


def rec_dir(ws: Ws, version: str) -> Path:
    return ws.root / "regress" / safe_name(version) / REC


def diff_dir(ws: Ws, old: str, new: str) -> Path:
    return ws.root / "regress" / safe_name(new) / f"版本对比_{safe_name(old)}"


# ───────────────────────── 录 ─────────────────────────

def test_hashes(ws: Ws, tests_dir: str) -> tuple[dict[str, str], dict[str, str]]:
    """（每个用例函数的指纹，共用代码的指纹）。两版要用同一套用例跑才能比：用例改过就不是同一件事了。
    只看语法树，改注释、空行、文档字符串不算改。"""
    tests, shared = {}, {}
    sha = lambda nodes: hashlib.sha256("\n".join(ast.dump(n) for n in nodes).encode()).hexdigest()[:16]

    def bare(fn):
        if ast.get_docstring(fn) is not None:
            fn.body = fn.body[1:]
        return fn
    is_test = lambda n: isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
    for p in sorted(ws.auto.rglob("*.py")):
        rel = p.relative_to(ws.auto)
        if rel.parts[0] in ("runs", "__pycache__"):
            continue
        in_tests = p.is_relative_to(ws.auto / tests_dir) and p.name.startswith("test_")
        if not in_tests and p.name.startswith("test_"):
            continue  # 别的被测服务的用例
        try:
            body = ast.parse(read(p)).body
        except SyntaxError:
            continue
        rest = []
        mod = ".".join(rel.with_suffix("").parts)
        for n in body:
            if in_tests and is_test(n):
                tests[f"{mod}::{n.name}"] = sha([bare(n)])
            elif in_tests and isinstance(n, ast.ClassDef):
                for m in [x for x in n.body if is_test(x)]:
                    tests[f"{mod}.{n.name}::{m.name}"] = sha([bare(m)])
                rest += [x for x in n.body if not is_test(x)]
            elif not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)):
                rest.append(n)
        shared[rel.as_posix()] = sha(rest)
    return tests, shared


def code_rev(cwd: str) -> dict:
    """启动命令所在文件夹是哪个修订（Git / SVN）。只读，用来核对录的是不是真的两个版本。"""
    if not cwd or not Path(cwd).exists():
        return {}
    try:
        r = run(["git", "rev-parse", "--short=10", "HEAD"], cwd=Path(cwd), timeout=20)
        if r.returncode == 0:
            dirty = bool(run(["git", "status", "--porcelain", "--untracked-files=no", "--", "."], cwd=Path(cwd), timeout=60).stdout.strip())
            return {"rev": r.stdout.strip(), "dirty": dirty}
        r = run(["svn", "info", "--non-interactive", "--show-item", "revision", "."], cwd=Path(cwd), timeout=20)
        if r.returncode == 0:
            return {"rev": "r" + r.stdout.strip(), "dirty": bool(run(["svn", "status", "-q"], cwd=Path(cwd), timeout=60).stdout.strip())}
    except (OSError, ValueError, TimeoutError):
        pass
    except Exception:  # noqa: BLE001  取不到修订不影响录
        pass
    return {}


def ignore_recordings(ws: Ws) -> None:
    """录下的返回可能有账号、令牌，也很大：不进工作区的 git。"""
    gi = ws.root / ".gitignore"
    text = read(gi) if gi.exists() else ""
    if f"regress/*/{REC}/" not in text:
        write(gi, text.rstrip("\n") + f"\nregress/*/{REC}/\n")


def record(ws: Ws, version: str, args) -> int:
    tname, t = ws.target(args.target)
    for key, val in (("base_url", args.url), ("start_cmd", args.cmdline), ("start_cwd", args.cwd)):
        if val:
            t[key] = val
    start = bool(args.start or args.cmdline or args.cwd)
    if not t["base_url"]:
        raise QaError(f"被测服务 {tname} 的地址没配：{qa_cmd()} target set {tname} --url http://…，或加 --url")
    if not list((ws.auto / t["tests"]).rglob("test_*.py")):
        raise QaError(f"autotest/{t['tests']}/ 里还没有用例：先写接口用例（{qa_cmd()} prompt tests-plan）")
    d = rec_dir(ws, version)
    if (d / META).exists() and not args.force:
        raise QaError(f"{version} 已经录过了（{ws.rel(d)}）。要重录加 --force（旧的录制会删掉；那个版本的服务要是已经没了，就录不回来了）。")
    if start and healthy(t):
        raise QaError(f"{t['base_url']} 上已经有服务在跑，不知道它是哪个版本，录下来会张冠李戴。先把它停掉再录；"
                      f"确定它就是 {version} 的话，去掉 --start / --cmd / --cwd 直接录。")
    if not start and not healthy(t):
        raise QaError(f"被测服务没在跑（{t['base_url']}）。先启动 {version}，或加 --start 让框架启动（旧版代码在别的文件夹时用 --cwd / --cmd 指过去）。")
    http = t["base_url"].startswith(("http://", "https://"))
    if d.exists():
        shutil.rmtree(d)
    ignore_recordings(ws)
    tests, shared = test_hashes(ws, t["tests"])
    meta = {"version": version, "time": now_iso(), "target": tname, "url": t["base_url"], "started": start, "http": http, "k": args.k,
            "code": ({"rev": args.rev, "dirty": False} if args.rev else code_rev(t.get("start_cwd") or "") if start else {}),
            "tests": tests, "shared": shared, "runs": []}
    out(f"录 {version}：{tname}（{t['base_url']}）" + (f"，代码修订 {meta['code']['rev']}{'（有没提交的改动）' if meta['code'].get('dirty') else ''}" if meta["code"] else "") +
        f"，同一套用例跑 {args.repeat} 遍（两遍自己都不一样的地方，对比时不算变化）")
    env = {"PYTHONPATH": os.pathsep.join(x for x in (str(PLUGINS), os.environ.get("PYTHONPATH")) if x)}
    for i in range(1, args.repeat + 1):
        rd = d / f"第{i}次"
        rd.mkdir(parents=True)
        env["QA_RECORD_FILE"] = str(rd / CALLS) if http else ""
        t0, svc = time.monotonic(), None
        if start:  # 每遍都重新启动：两遍、两版都从同样的状态开始
            svc = Target(ws, t)
            svc.__enter__()
        try:
            res = run_pytest(ws, tname, t, rd / "junit.xml", args.k, env=env, extra=["-p", "qa_record"])
        finally:
            if svc:
                svc.__exit__()
        write(rd / "pytest输出.txt", res["output"])
        calls = load_calls(rd / CALLS)
        lost = [c for c in calls if str(c.get("error", "")).startswith("连不上被测服务")]
        if not res["tests"]:
            raise QaError(f"第 {i} 遍没跑出任何用例，看 {rd / 'pytest输出.txt'}")
        if lost:
            raise QaError(f"第 {i} 遍有 {len(lost)} 次请求连不上被测服务（{lost[0]['error']}）：服务中途停了，这次不算录好。")
        meta["runs"].append({"dir": rd.name, "total": len(res["tests"]), "failed": len(res["failed"]), "calls": len(calls), "seconds": round(time.monotonic() - t0, 1)})
        out(f"  第 {i} 遍：用例 {len(res['tests'])} 个，失败 {len(res['failed'])} 个，录到 {len(calls)} 次请求，{meta['runs'][-1]['seconds']} 秒")
    write(d / META, json.dumps(meta, ensure_ascii=False, indent=2))
    if not http:
        out("这个地址不是 HTTP，没录返回内容：对比时只比每条用例通过没有。")
    elif not any(r["calls"] for r in meta["runs"]):
        out("⚠️ 一次请求都没录到：用例可能把地址写死了，没用 base_url 夹具（或环境变量 QA_TARGET_URL）。这样只能比每条用例通过没有。")
    others = recorded(ws, exclude=version)
    out(f"录好了：{ws.rel(d)}（不进 git，要留底就自己备份）。" +
        (f"对比（旧版本写前面）：{qa_cmd()} compare diff <旧> <新>，已录的还有 {'、'.join(m['version'] for m in others)}" if others else f"再录另一个版本：{qa_cmd()} compare record <版本>"))
    return 0


def recorded(ws: Ws, exclude: str = "") -> list[dict]:
    ms = [json.loads(read(p)) for p in (ws.root / "regress").glob(f"*/{REC}/{META}")] if (ws.root / "regress").exists() else []
    return sorted((m for m in ms if m["version"] != exclude), key=lambda m: m["time"])


def load_calls(p: Path) -> list[dict]:
    rows = [json.loads(x) for x in read(p).splitlines() if x.strip()] if p.exists() else []
    return sorted(rows, key=lambda r: r["n"])


def order_calls(rows: list[dict]) -> list[dict]:
    """时间上有重叠的请求（并发抢购、没等返回就重试）谁先谁后不固定：这几个按接口、请求、返回排好再比，
    免得“甲成功乙失败”换成“乙成功甲失败”被当成变化。"""
    res, group, end = [], [], 0.0

    def flush():
        if len(group) > 1:
            group.sort(key=_call_key)
            for c in group:
                c["concurrent"] = True
                c["span"] = (len(res), len(res) + len(group))  # 这一段在整个用例里的位置
        res.extend(group)
        group.clear()
    for c in rows:
        if group and c["t"] >= end and not (c.get("par") and group[-1].get("par")):
            flush()
            end = 0.0
        group.append(c)
        end = max(end, c.get("t2") or c["t"])
    flush()
    return res


def _call_key(c: dict) -> tuple:
    return endpoint(c), str(c.get("status")), c.get("body") or "", c.get("req") or ""


def line_up(runs: list[list[dict]]) -> list[list[dict]]:
    """哪一遍里有重叠，另外几遍的同一段也按同样的办法排：并发的请求在电脑忙时会恰好错开，只排其中几遍就配错对了。"""
    spans = []
    for a, b in sorted({c["span"] for r in runs for c in r if "span" in c}):
        if spans and a < spans[-1][1]:
            spans[-1][1] = max(b, spans[-1][1])
        else:
            spans.append([a, b])
    runs = [list(r) for r in runs]
    for r in runs:
        for a, b in spans:
            r[a:b] = sorted(r[a:b], key=_call_key)
    return runs


def load(ws: Ws, version: str) -> dict:
    d = rec_dir(ws, version)
    if not (d / META).exists():
        raise QaError(f"{version} 还没录过：{qa_cmd()} compare record {version}。录过的：{'、'.join(m['version'] for m in recorded(ws)) or '（没有）'}")
    m = json.loads(read(d / META))
    m["data"] = []
    for r in m["runs"]:
        by = {}
        for c in load_calls(d / r["dir"] / CALLS):
            by.setdefault(c["test"], []).append(c)
        m["data"].append({"results": {x["id"]: x for x in junit_results(d / r["dir"] / "junit.xml")}, "calls": {k: order_calls(v) for k, v in by.items()}})
    return m


# ───────────────────────── 比 ─────────────────────────

class _Missing:
    def __repr__(self):
        return "（没有）"


MISSING = _Missing()
_DT = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?\s*(Z|[+-]\d\d:?\d\d)?")
_ID = re.compile(r"\d+|[0-9a-fA-F]{8,}|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|(?=[^/]*\d)[\w\-]{16,}")


def _stamp(v) -> float | None:
    """像时间的值换成秒：1700000000（秒）、1700000000000（毫秒）、2026-12-30T12:00:00+08:00。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if 1.4e9 <= v < 2.3e9 else v / 1000 if 1.4e12 <= v < 2.3e12 else None
    if isinstance(v, str) and _DT.fullmatch(v):
        try:
            x = datetime.fromisoformat(v.replace(" ", "T", 1).replace("Z", "+00:00"))
            return (x if x.tzinfo else x.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            return None
    return None


_TIME_NAME = re.compile(r"(time|date|stamp|ts|until|expires?|start|end|At|_at|To)$|^(at|now|t)$")


def same(a, b, ta: float = 0, tb: float = 0, name: str = "") -> bool:
    """两个值算不算一样。时间：直接比差几秒以内，或者离各自请求的时刻差不多远（两版隔几天录，“创建时间”自然不同）。"""
    if a is MISSING or b is MISSING:
        return a is b
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    if num(a) and num(b):
        # 整数要一模一样；小数放过极小的差（按秒攒的营业款，两遍差几毫秒就差十万分之一）
        if a == b or (float in (type(a), type(b)) and math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-4)):
            return True
    elif type(a) is not type(b):
        return False
    elif a == b:
        return True
    sa, sb = _stamp(a), _stamp(b)
    if sa is not None and sb is not None:
        # 秒级的数字和大额金币分不清，差几秒算一样只用在名字像时间的字段上；毫秒级的数那么大，不会是金币
        if (isinstance(a, str) or min(a, b) > 1e12 or _TIME_NAME.search(name)) and abs(sa - sb) <= TIME_TOL:
            return True
        near = abs(sa - ta) < 400 * 86400 and abs(sb - tb) < 400 * 86400
        return near and abs(ta - tb) > TIME_TOL and abs((sa - ta) - (sb - tb)) <= TIME_TOL
    if isinstance(a, str) and isinstance(b, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", a) and re.fullmatch(r"\d{4}-\d\d-\d\d", b):
        try:
            off = lambda s, t: (date.fromisoformat(s) - date.fromtimestamp(t)).days
            return date.fromtimestamp(ta) != date.fromtimestamp(tb) and off(a, ta) == off(b, tb)
        except (ValueError, OSError):
            return False
    return False


def flatten(v, path: str = "", res: dict | None = None) -> dict:
    """返回内容拆成“路径 → 值”。列表另记长度（路径末尾 .个数），按位置比。"""
    res = {} if res is None else res
    if len(res) >= MAX_LEAVES:
        return res
    if isinstance(v, dict) and v:
        for k, x in v.items():
            flatten(x, f"{path}.{k}" if path else str(k), res)
    elif isinstance(v, list):
        res[f"{path}.个数" if path else "个数"] = len(v)
        for i, x in enumerate(v):
            flatten(x, f"{path}[{i}]", res)
    else:
        res[path or "返回内容"] = v
    return res


def around(c: dict, path: str, limit: int = 500) -> str:
    """返回内容里变的那个字段和它旁边的字段。存档动辄几万字，从头截看不到变的地方。"""
    try:
        v = json.loads(c.get("body") or "")
    except ValueError:
        return (c.get("body") or f"（{c.get('error') or c.get('note') or '没有内容'}）")[:limit]
    head, rest = "", path if path != "状态码" else ""
    while rest:
        rest = rest.lstrip(".")
        m = re.match(r"\[(\d+)\]", rest)
        if isinstance(v, list) and m and int(m.group(1)) < len(v):
            k, step, rest = int(m.group(1)), m.group(0), rest[m.end():]
        elif isinstance(v, dict) and (k := max((x for x in v if rest == x or rest.startswith((x + ".", x + "["))), key=len, default=None)) is not None:
            step, rest = f".{k}", rest[len(k):]
        else:
            break
        if not rest or not isinstance(v[k], (dict, list)):
            if isinstance(v, dict):  # 变的字段放最前面，旁边的跟在后面
                v = {k: v[k], **{x: y for x, y in v.items() if x != k}}
            break
        v, head = v[k], head + step
    text = json.dumps(v, ensure_ascii=False)
    return (f"{head.lstrip('.')} 里：" if head else "") + (text if len(text) <= limit else text[:limit] + "…")


def leaves(c: dict) -> dict:
    res = {"状态码": c.get("status")}
    if c.get("error"):
        res["状态码"] = "连接断开"
        return res
    if "body" not in c:
        return res  # 二进制、流式、太大：只比状态码
    try:
        body = json.loads(c["body"])
    except ValueError:
        body = c["body"][:20000]
    if body != "":
        flatten(body, "", res)
    return res


def shape(path: str) -> str:
    return re.sub(r"\[\d+\]", "[]", path)


def endpoint(c: dict) -> str:
    """接口：去掉参数，路径里的编号换成 {id}，同一个接口归到一起。所有功能走一个地址、靠请求里的 action 区分的，把 action 带上。"""
    segs = [("{id}" if _ID.fullmatch(s) else s) for s in c["path"].split("?", 1)[0].split("/")]
    act = ""
    try:
        req = json.loads(c.get("req") or "null")
    except ValueError:
        req = None
    for box in (req, req.get("data") if isinstance(req, dict) else None):
        for k in ("action", "cmd", "method", "api"):
            v = box.get(k) if isinstance(box, dict) else None
            if not act and isinstance(v, str) and re.fullmatch(r"[A-Za-z][\w.\-]{0,40}", v) and not _ID.fullmatch(v):
                act = f" {k}={v}"
    return f"{c['method']} {'/'.join(segs)}{act}"


def ignored(path: str, rules: list[str]) -> bool:
    p = shape(path).lower()
    names = re.split(r"[.\[\]]+", p)
    return any(r.lower() in names or fnmatch.fnmatchcase(p, r.lower()) for r in rules)


def _all_same(vals: list, ts: list[float], name: str) -> bool:
    return all(same(vals[0], v, ts[0], t, name) for v, t in zip(vals[1:], ts[1:]))


def _beyond(path: str, a: dict, b: dict) -> bool:
    """这个路径是不是在列表多出来（少掉）的那几项里。"""
    for m in re.finditer(r"\[(\d+)\]", path):
        n = f"{path[:m.start()]}.个数" if m.start() else "个数"
        if n in a and n in b and int(m.group(1)) >= min(a[n], b[n]):
            return True
    return False


def compare_calls(olds: list[list[dict]], news: list[list[dict]], rules: list[str]) -> tuple[list[dict], dict]:
    """同一个用例在两版里的请求按先后一次次比。olds / news：每一遍录到的请求。
    只有旧版几遍都一样、新版几遍也都一样、两边却不同的才算变化；自己跑两遍都不一样的（随机数、流水号）不算。"""
    found, stat = [], {"compared": 0, "noise": 0, "stopped": "", "opaque": 0, "shaky": set()}
    runs = line_up(olds + news)
    k = len(olds)
    olds, news = runs[:k], runs[k:]
    n = min(map(len, runs))
    for i in range(n):
        cs = [r[i] for r in runs]
        eps = [endpoint(c) for c in cs]
        if len(set(eps)) > 1:
            if len(set(eps[:k])) == 1 and len(set(eps[k:])) == 1:
                found.append({"i": i, "where": eps[0], "path": "", "kind": "调的接口变了", "old": eps[0], "new": eps[k], "call": cs[0], "call_new": cs[k]})
            stat["stopped"] = "两版调的接口从这里开始不一样" if found and found[-1]["kind"] == "调的接口变了" else "同一版跑两遍，调接口的先后就不一样（并发、轮询）"
            return found, stat
        stat["compared"] += 1
        if any("body" not in c and not c.get("error") for c in cs):
            stat["opaque"] += 1
        fl, ts = [leaves(c) for c in cs], [c["t"] for c in cs]
        for path in dict.fromkeys(p for f in fl for p in f):
            if ignored(path, rules):
                continue
            vals = [f.get(path, MISSING) for f in fl]
            ov, nv, ot, nt = vals[:k], vals[k:], ts[:k], ts[k:]
            name = re.split(r"[.\[]", shape(path).rstrip("[]"))[-1]
            if not _all_same(ov, ot, name):
                stat["noise"] += 1
                stat["shaky"].add((eps[0], shape(path)))
                continue
            if ov[0] is MISSING:
                kind = "" if any(v is MISSING for v in nv) else "多了字段"
            elif not _all_same(nv, nt, name):
                kind = "新版变得不稳定"
            elif nv[0] is MISSING:
                kind = "少了字段"
            elif same(ov[0], nv[0], ot[0], nt[0], name):
                kind = ""
            elif path == "状态码":
                kind = "状态码变了"
            elif type(ov[0]) is not type(nv[0]) and not (isinstance(ov[0], (int, float)) and isinstance(nv[0], (int, float)) and bool not in (type(ov[0]), type(nv[0]))):
                kind = "类型变了"
            else:
                kind = "值变了"
            if kind in ("多了字段", "少了字段") and _beyond(path, fl[0], fl[k]):
                continue  # 列表变长变短了：“个数”那条已经说了，不再逐个字段报
            if kind:
                found.append({"i": i, "where": eps[0], "path": shape(path), "at": path, "kind": kind, "old": ov[0],
                              "new": nv[0] if kind != "新版变得不稳定" else " / ".join(map(show, nv)), "call": cs[0], "call_new": cs[k]})
            elif ov[0] is MISSING:
                stat["noise"] += 1
    if len({len(r) for r in runs}) > 1:
        lo, ln = {len(r) for r in olds}, {len(r) for r in news}
        if len(lo) == 1 and len(ln) == 1:
            a, b = lo.pop(), ln.pop()
            longer = (olds if a > b else news)[0]
            found.append({"i": n, "where": endpoint(longer[n]), "path": "", "kind": "请求次数变了", "old": f"{a} 次", "new": f"{b} 次",
                          "call": longer[n], "call_new": longer[n]})
        else:
            stat["stopped"] = "同一版跑两遍，请求次数就不一样（并发、轮询）"
    return found, stat


def show(v) -> str:
    if isinstance(v, float) and math.isfinite(v):
        v = round(v, 4)
        v = int(v) if v == int(v) else v
    s = repr(v) if v is MISSING else v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 120 else s[:120] + "…"


ORDER = ("上版好、这版坏", "这版时好时坏", "上版测了、这版没测到", "状态码变了", "少了字段", "类型变了", "值变了", "新版变得不稳定", "调的接口变了", "请求次数变了", "多了字段")


def diff_versions(old: dict, new: dict, docs: dict[str, str], rules: list[str]) -> dict:
    """两版录制 → 差异清单。old / new 是 load() 的结果。"""
    base = lambda tid: re.sub(r"\[.*\]$", "", tid, flags=re.S)
    ids = lambda m: set().union(*(set(d["results"]) for d in m["data"]))
    oi, ni = ids(old), ids(new)
    both = sorted(oi & ni)
    edited = [t for t in both if old["tests"].get(base(t)) != new["tests"].get(base(t))]
    items, groups, cnt = [], {}, {"compared": 0, "noise": 0, "opaque": 0}
    stopped, silent, fixed, bad_both, flaky_old = {}, [], [], [], []
    eps_old, eps_new, shaky = set(), set(), set()
    for m, eps in ((old, eps_old), (new, eps_new)):
        for d in m["data"]:
            eps |= {endpoint(c) for cs in d["calls"].values() for c in cs}
    for tid in [t for t in both if t not in edited]:
        sts = [[d["results"].get(tid, {}).get("status", "没跑到") for d in m["data"]] for m in (old, new)]
        a, b = (("好" if all(s in GOOD for s in x) else "坏" if all(s in BAD for s in x) else "没测" if all(s not in GOOD + BAD for s in x) else "不稳") for x in sts)
        kind = {("好", "坏"): ORDER[0], ("好", "不稳"): ORDER[1], ("好", "没测"): ORDER[2], ("坏", "没测"): ORDER[2]}.get((a, b))
        if kind:
            f = next((d["results"][tid] for d in new["data"] if d["results"].get(tid, {}).get("status") not in GOOD and tid in d["results"]), {})
            items.append({"kind": kind, "where": tid.split("::")[-1], "path": "", "old": sts[0][0], "new": " / ".join(dict.fromkeys(sts[1])),
                          "tests": [tid], "count": 1, "why": f"{f.get('kind', '')} {f.get('first', '')}".strip(), "follow": False})
        elif (a, b) == ("坏", "好"):
            fixed.append(tid)
        elif (a, b) == ("坏", "坏"):
            bad_both.append(tid)
        elif a == "不稳":
            flaky_old.append(tid)
        oc, nc = ([d["calls"].get(tid, []) for d in m["data"]] for m in (old, new))
        if not any(oc) and not any(nc):
            silent.append(tid)
            continue
        found, st = compare_calls(oc, nc, rules)
        shaky |= st["shaky"]
        for k in cnt:
            cnt[k] += st[k]
        if st["stopped"]:
            stopped[tid] = f"{st['stopped']}，只比了前 {st['compared']} 次请求"
        first = min((x["i"] for x in found), default=0)
        for x in found:
            g = groups.setdefault((x["where"], x["path"], x["kind"]), {**{k: x.get(k, "") for k in ("where", "path", "at", "kind", "old", "new", "call", "call_new")},
                                                                      "tests": [], "count": 0, "follow": True, "vals": []})
            g["count"] += 1
            if tid not in g["tests"]:
                g["tests"].append(tid)
            g["concurrent"] = g.get("concurrent", True) and bool(x["call"].get("concurrent"))
            pair = f"{show(x['old'])} → {show(x['new'])}"
            if pair not in g["vals"] and len(g["vals"]) < 5:
                g["vals"].append(pair)
            if x["i"] == first and g["follow"]:  # 这个用例里最先出现的不一样：多半是源头，拿它当例子
                g.update(follow=False, old=x["old"], new=x["new"], call=x["call"], call_new=x["call_new"], at=x.get("at", ""), lead=tid)
    # 上版里这个字段本来就会变（别的用例里两遍不一样），这条用例里只是碰巧两遍相同：不算“新版变得不稳定”
    items += [g for k, g in groups.items() if not (g["kind"] == "新版变得不稳定" and k[:2] in shaky)]
    rank = lambda g: (ORDER.index(g["kind"]) > 2, g["follow"], ORDER.index(g["kind"]), -len(g["tests"]))
    seen: dict[tuple, dict] = {}
    for g in sorted(items, key=rank):  # 同一个字段、同样的变化从好几个接口、好几处返回里都看得到：只留一条在前面，其余跟着它
        sig = (re.split(r"[.\[\]]+", g["path"].rstrip("[]"))[-1], g["kind"], show(g["old"]), show(g["new"]))
        if not g["path"] or g["path"] == "状态码" or g["follow"]:
            continue
        if sig in seen:
            g.update(follow=True, same=seen[sig])
        else:
            seen[sig] = g
    items.sort(key=rank)
    for n, g in enumerate(items, 1):
        g["no"] = f"V{n:02d}"
    for g in items:
        if g.get("same"):
            g["same"] = g["same"]["no"]
        g["lead"] = g.get("lead") or g["tests"][0]
        g["doc"] = docs.get(base(g["lead"]), "")
        for k in ("old", "new"):
            t = _stamp(g[k]) if isinstance(g[k], (int, float)) and (g[k] > 1e12 or _TIME_NAME.search(g["path"])) else None
            g[k] = redact_text(show(g[k])) + (f"（{datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}）" if t else "")
        g["vals"] = [redact_text(x) for x in g.get("vals", [])]
        a, b, at = g.pop("call", None), g.pop("call_new", None), g.pop("at", "")
        if a and b:
            g.update(req=redact_text(f"{a['method']} {a['path']} {a.get('req', '')}".strip()[:400]), resp_old=redact_text(around(a, at)), resp_new=redact_text(around(b, at)))
    return {"items": items, "both": len(both), "edited": edited, "only_old": sorted(oi - ni), "only_new": sorted(ni - oi), "fixed": fixed, "bad_both": bad_both,
            "flaky_old": flaky_old, "silent": silent, "stopped": stopped, "endpoints": sorted(eps_old & eps_new), "ep_old": sorted(eps_old - eps_new),
            "ep_new": sorted(eps_new - eps_old), "shared": sorted(f for f in set(old["shared"]) | set(new["shared"]) if old["shared"].get(f) != new["shared"].get(f)), **cnt}


def warnings(old: dict, new: dict, r: dict) -> list[str]:
    w = []
    a, b = old.get("code") or {}, new.get("code") or {}
    if a.get("rev") and a.get("rev") == b.get("rev"):
        w.append(f"两版录制时代码修订都是 {a['rev']}" + ("（其中有没提交的改动）" if a.get("dirty") or b.get("dirty") else "，很可能录的是同一个版本") + "：核对旧版服务是不是真的从旧代码启动的")
    if len(old["runs"]) < 2 or len(new["runs"]) < 2:
        w.append("有一版只跑了一遍：随机数、流水号会被当成变化，也看不出时好时坏。建议至少两遍")
    if r["bad_both"]:
        w.append(f"{len(r['bad_both'])} 个用例两版都没过。用例断言没过就停在那一步，后面的请求没跑到、没比；先把它们归因、修好，再把两版重录，比得才全")
    if r["shared"]:
        w.append(f"两次录制之间改过共用代码：{'、'.join(r['shared'][:8])}{'…' if len(r['shared']) > 8 else ''}。差异可能是它带来的，不是版本带来的；最好用现在这套用例把两版都重录")
    if old["target"] != new["target"] or old.get("k") != new.get("k"):
        w.append("两次录制的被测服务名字或 -k 筛选不一样，只比了两边都有的用例")
    if not old.get("started") or not new.get("started"):
        w.append("有一版不是框架启动的（服务一直开着）：存档、时间不一定从同样的状态开始，数值不同先想想是不是数据不同")
    return w


def report_md(old: dict, new: dict, r: dict, rules: list[str]) -> str:
    cell = lambda s: re.sub(r"\s+", " ", str(s)).replace("|", "／").strip()
    items, lead = r["items"], [g for g in r["items"] if not g["follow"]]
    follow = [g for g in r["items"] if g["follow"]]
    rev = lambda m: f"{m['version']}（{m['time'][:16].replace('T', ' ')} 录，{len(m['runs'])} 遍" + (f"，修订 {m['code']['rev']}" if m.get("code") else "") + "）"

    def table(gs):
        rows = ["| 编号 | 怎么变 | 哪里 | 上版 → 这版 | 涉及用例 | 例子 |", "|---|---|---|---|---|---|"]
        for g in gs:
            where = g["where"] + (f"　{g['path']}" if g["path"] else "")
            ex = g["lead"].split("::")[-1] + (f"（{g['doc']}）" if g["doc"] else "")
            rows.append(f"| {g['no']} | {g['kind']} | {cell(where)} | {cell(g['old'])} → {cell(g['new'])}{'；原因：' + cell(g['why'])[:200] if g.get('why') else ''}{'（并发的请求，先后可能不固定）' if g.get('concurrent') else ''}{'（和 ' + g['same'] + ' 一样的变化）' if g.get('same') else ''} | {len(g['tests'])} 个 | {cell(ex)[:160]} |")
        return rows
    lines = [f"# 版本对比：{old['version']} → {new['version']}", "", f"上版 {rev(old)}；这版 {rev(new)}。比出时间：{now_iso()}", "",
             f"两版都跑了的用例 {r['both'] - len(r['edited'])} 个，比了 {r['compared']} 次请求、{len(r['endpoints'])} 个接口；不一样的地方 {len(items)} 处"
             f"（多半是源头的 {len(lead)} 处，可能是跟着变的 {len(follow)} 处）。", ""]
    lines += [f"> ⚠️ {w}" + "\n" for w in warnings(old, new, r)]
    if not items:
        lines += ["没有发现不一样的地方。只说明这些用例跑到的地方两版一样；先确认录的真是两个版本。", ""]
    if lead:
        lines += ["## 先看这些", "", "脚本只负责找出不一样，不判断对错：可能是这版本来就要改的，也可能是改坏了。", "", *table(lead), ""]
    if follow:
        lines += ["## 可能是跟着上面变的", "", "同一个变化在别的接口里也看得到，或者在每个用例里都不是最先出现的，多半是上面某一处带出来的；上面的弄清楚以后再看。", "", *table(follow), ""]
    det = [g for g in lead if g.get("req")][:40]
    if det:
        lines += ["## 例子的请求和返回", ""]
        for g in det:
            vals = [x for x in g["vals"]][:5]
            lines += [f"### {g['no']} {g['where']}{'　' + g['path'] if g['path'] else ''}", "", f"用例 `{g['lead']}`" + (f"；出现过的变化：{'；'.join(vals)}" if len(vals) > 1 else ""), "",
                      "```text", f"请求  {g['req']}", f"上版  {g['resp_old']}", f"这版  {g['resp_new']}", "```", ""]
    lines += ["## 没比到的、要知道的", ""]
    short = lambda xs: "、".join(x.split("::")[-1] for x in xs[:12]) + ("…" if len(xs) > 12 else "")
    note = [(r["edited"], "用例代码改过，两版跑的不是同一件事，没比（要比就用现在的用例把旧版重录）"), (r["only_new"], "只有这版跑了（新加的用例），没有上版结果可比"),
            (r["only_old"], "只有上版跑了，这版没有这条用例"), (r["silent"], "没录到请求（没走 HTTP 或地址写死了），只比了通过没有"),
            (r["bad_both"], "两版都没过：不是这版改坏的，但问题还在"), (r["flaky_old"], "上版自己就时过时不过，没法判断"), (r["fixed"], "上版没过、这版过了")]
    lines += [f"- {len(xs)} 个用例{why}：{short(xs)}" for xs, why in note if xs]
    for why in dict.fromkeys(r["stopped"].values()):
        xs = [t for t, w in r["stopped"].items() if w == why]
        lines.append(f"- {len(xs)} 个用例{why}：{short(xs)}")
    if r["noise"]:
        lines.append(f"- {r['noise']} 处同一版跑两遍自己就不一样（随机数、流水号之类），没算变化")
    if r["opaque"]:
        lines.append(f"- {r['opaque']} 次请求的返回不是文本、太大或是流式的，只比了状态码")
    if rules:
        lines.append(f"- 设了不比的字段：{'、'.join(rules)}（qa.config.json 里被测服务的 compare_ignore）")
    for xs, why in ((r["ep_old"], "只有上版调到的接口"), (r["ep_new"], "只有这版调到的接口")):
        if xs:
            lines.append(f"- {why}：{'、'.join(xs[:12])}{'…' if len(xs) > 12 else ''}")
    lines += [f"- 比到的接口：{'、'.join(r['endpoints'][:60]) or '（没有）'}{'…' if len(r['endpoints']) > 60 else ''}",
              "- 用例没调到的接口、没走到的分支，两版差多少这里看不出来；客户端画面也不在内", ""]
    return "\n".join(lines)


def diff(ws: Ws, old_v: str, new_v: str, args) -> int:
    if safe_name(old_v) == safe_name(new_v):
        raise QaError("要比两个不同的版本")
    old, new = load(ws, old_v), load(ws, new_v)
    tname = new["target"]
    t = ws.cfg["targets"].get(tname, {})
    rules = list(t.get("compare_ignore") or [])
    extra = [x.strip() for x in (args.ignore or "").replace("，", ",").split(",") if x.strip() and x.strip() not in rules]
    if extra and tname in ws.cfg["targets"]:
        rules += extra
        t["compare_ignore"] = rules
        ws.save_cfg()
    r = diff_versions(old, new, test_docs(ws, ws.target(tname)[1]) if tname in ws.cfg["targets"] else {}, rules)
    d = diff_dir(ws, old_v, new_v)
    if (d / VERDICT).exists():  # 重新比过，编号会变：旧的归因对不上了，改名留着
        (d / VERDICT).replace(d / f"差异归因_旧_{datetime.now():%Y%m%d-%H%M%S}.md")
    write(d / REPORT, report_md(old, new, r, rules))
    codes = [m.get("code") or {} for m in (old, new)]
    write(d / DATA, json.dumps({"old": old_v, "new": new_v, "time": now_iso(), "target": tname, "rev": [c.get("rev", "") for c in codes], "items": r["items"]},
                               ensure_ascii=False, indent=1))
    items = r["items"]
    lead = [g for g in items if not g["follow"]]
    broke = [g for g in items if g["kind"] == ORDER[0]]
    ws.state.setdefault("compare", {})[f"{safe_name(old_v)}|{safe_name(new_v)}"] = {"old": old_v, "new": new_v, "dir": ws.rel(d), "time": now_iso(), "items": len(items), "broke": len(broke)}
    ws.save()
    out(f"{old_v} → {new_v}：两版都跑了的用例 {r['both'] - len(r['edited'])} 个，比了 {r['compared']} 次请求；不一样的 {len(items)} 处，其中上版好这版坏的用例 {len(broke)} 个")
    for w in warnings(old, new, r):
        out(f"  ⚠️ {w}")
    for g in lead[:12]:
        out(f"  {g['no']}【{g['kind']}】{g['where']}{'　' + g['path'] if g['path'] else ''}：{g['old']} → {g['new']}（{len(g['tests'])} 个用例）")
    if len(items) > min(len(lead), 12):
        out(f"  ……其余 {len(items) - min(len(lead), 12)} 处看报告")
    if r["edited"]:
        out(f"  {len(r['edited'])} 个用例两次录制之间改过代码，没比：要比就把旧版重录")
    out(f"报告：{ws.rel(d / REPORT)}")
    if items:
        out(f"下一步：{qa_cmd()} prompt compare（或 gen compare --model <模型>）让 AI 对照需求和提交，分出“这版要改的”和“没人提过的”；人确认是改坏了的再 defect new 登记。"
            "每次都会变、不用管的字段加 --ignore 字段名。")
    git_commit(ws, f"版本对比 {old_v} → {new_v}：{len(items)} 处不一样")
    return 1 if broke and getattr(args, "exit_code", False) else 0


# ───────────────────────── 归因（AI 写，人确认） ─────────────────────────

def pending(ws: Ws) -> list[dict]:
    """比出了差异、还没写归因的，旧的在前。"""
    return sorted((c for c in ws.state.get("compare", {}).values() if c["items"] and (ws.root / c["dir"] / DATA).exists() and not (ws.root / c["dir"] / VERDICT).exists()),
                  key=lambda c: c["time"])


def pick(ws: Ws, which: str | None) -> dict | None:
    if which:
        parts = [safe_name(x) for x in re.split(r"\.\.|→", which) if x.strip()]
        return next((c for c in reversed(list(ws.state.get("compare", {}).values())) if
                     (parts == [safe_name(c["old"]), safe_name(c["new"])] if len(parts) == 2 else safe_name(which) == safe_name(c["new"]))), None)
    p = pending(ws)
    return p[-1] if p else None


MAX_ITEMS = 120


def items_text(data: dict) -> str:
    lines = []
    for g in data["items"][:MAX_ITEMS]:
        lines.append(f"- {g['no']}［{g['kind']}{'，和 ' + g['same'] + ' 一样的变化' if g.get('same') else '，可能是跟着别处变的' if g['follow'] else ''}］{g['where']}{'　' + g['path'] if g['path'] else ''}：{g['old']} → {g['new']}"
                     f"（{len(g['tests'])} 个用例，例子 {g['lead'].split('::')[-1]}{'：' + g['doc'] if g['doc'] else ''}）" + (f"；失败原因：{g['why'][:200]}" if g.get("why") else ""))
        if g.get("req") and not g["follow"]:
            lines += [f"  - 请求 {g['req'][:300]}", f"  - 上版返回 {g['resp_old'][:400]}", f"  - 这版返回 {g['resp_new'][:400]}"]
    if len(data["items"]) > MAX_ITEMS:
        lines.append(f"（只列了前 {MAX_ITEMS} 处，还有 {len(data['items']) - MAX_ITEMS} 处见 {REPORT}）")
    return "\n".join(lines)


def commits_text(ws: Ws, data: dict, limit: int = 12000) -> str:
    """两版之间的提交说明和改动的文件（能读代码、录制时记下了修订才有）。"""
    a, b = data.get("rev") or ["", ""]
    if ws.access != "source":
        return "（没有代码权限，看不到提交）"
    if not a or not b or a == b:
        return "（录制时没记下两版的修订：可以重录时加 --rev，或按需求判断）"
    for root in ws.cfg.get("source_paths") or []:
        if not Path(root).exists():
            continue
        try:
            if a.startswith("r") and b.startswith("r") and a[1:].isdigit() and b[1:].isdigit():
                r = run(["svn", "log", "-v", "--non-interactive", "-r", f"{int(a[1:]) + 1}:{b[1:]}", root], timeout=120)
            else:
                if a.startswith("-") or b.startswith("-"):
                    return "（修订写法不对）"
                r = run(["git", "log", "--no-merges", "--date=short", "--format=### %h（%ad）%s%n%b", "--name-only", f"{a}..{b}", "--"], cwd=Path(root), env=sub_env(), timeout=120)
        except Exception:  # noqa: BLE001
            continue
        if r.returncode == 0 and r.stdout.strip():
            s = redact_text(re.sub(r"\n{3,}", "\n\n", r.stdout.strip()))
            return s if len(s) <= limit else s[:limit] + f"\n…（太长，还有 {len(s) - limit} 字没放：自己按文件查代码）"
    return f"（按修订 {a}..{b} 没取到提交）"


def expand_ids(cell: str) -> list[str]:
    res = []
    for m in re.finditer(r"V(\d+)(?:\s*[~～\-—至到]\s*V?(\d+))?", cell):
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        res += [f"V{n:02d}" for n in range(a, min(b, a + 500) + 1)]
    return res


REF = re.compile(r"R\d{3}|wiki/|raw/|reqs/|\b[0-9a-f]{7,40}\b|\br\d+\b|\.(?:ts|js|py|cs|lua|go|java|cpp|h|json|xlsx|md|csv|proto)\b")


def verdict_rows(text: str) -> dict[str, tuple[str, str]]:
    """差异归因.md 的表：编号 → (结论, 依据)。"""
    res = {}
    for table in md_tables(text):
        head = table[0]
        if "编号" not in head or "结论" not in head:
            continue
        get = lambda row, k: row[head.index(k)] if k in head and head.index(k) < len(row) else ""
        for row in table[1:]:
            for no in expand_ids(get(row, "编号")):
                res[no] = (get(row, "结论").strip(" *`"), get(row, "依据"))
    return res


def verdict_problems(text: str, data: dict) -> list[str]:
    rows = verdict_rows(text)
    want = [g["no"] for g in data["items"][:MAX_ITEMS]]
    if not rows:
        return ["没找到归因表：表头要是 | 编号 | 结论 | 依据 | 建议下一步 |"]
    probs = []
    miss = [x for x in want if x not in rows]
    if miss:
        probs.append(f"这些差异没给结论：{'、'.join(miss[:30])}")
    odd = [f"{k}（{v[0]}）" for k, v in rows.items() if v[0] not in VERDICTS]
    if odd:
        probs.append(f"结论只能写 {' / '.join(VERDICTS)}：{'、'.join(odd[:20])}")
    bare = [k for k, v in rows.items() if v[0] == "这版要改的" and not REF.search(v[1])]
    if bare:
        probs.append(f"结论是“这版要改的”，依据里要写出是哪个需求、哪次提交或哪一页说要改（R001、提交号、wiki/……），找不到就写“没人提过”：{'、'.join(bare[:20])}")
    fake = [x for x in rows if x not in {g["no"] for g in data["items"]}]
    if fake:
        probs.append(f"差异清单里没有这些编号：{'、'.join(fake[:20])}")
    return probs


def cmd_compare(args) -> int:
    ws = ws_from_args(args)
    if args.action == "list":
        for m in recorded(ws):
            out(f"  录制 {m['version']}：{m['time'][:16].replace('T', ' ')}，{m['target']}，{len(m['runs'])} 遍，用例 {m['runs'][0]['total']} 个" + (f"，修订 {m['code']['rev']}" if m.get("code") else ""))
        for c in ws.state.get("compare", {}).values():
            out(f"  对比 {c['old']} → {c['new']}：{c['items']} 处不一样，{'已归因' if (ws.root / c['dir'] / VERDICT).exists() else '没归因' if c['items'] else '不用归因'}（{c['dir']}/{REPORT}）")
        if not recorded(ws):
            out(f"还没录过。上版还在的时候先录：{qa_cmd()} compare record v1.2 --start，发了新版再录一次、compare diff v1.2 v1.3")
        return 0
    vs = args.versions
    if args.action == "record":
        if len(vs) != 1:
            raise QaError(f"要写版本名：{qa_cmd()} compare record v1.2")
        if not 1 <= args.repeat <= 5:
            raise QaError("--repeat 只能是 1～5")
        return record(ws, vs[0], args)
    if len(vs) != 2:
        raise QaError(f"要写两个版本，旧的在前：{qa_cmd()} compare diff v1.2 v1.3")
    return diff(ws, vs[0], vs[1], args)
