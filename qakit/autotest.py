"""接口自动化：被测服务健康检查和启停、跑 pytest、和上次对比。"""
from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from .common import QaError, now_iso, out, qa_cmd, read, run, stamp, sub_env, write
from .workspace import git_commit, run_hook, ws_from_args

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .workspace import Ws


def healthy(t: dict) -> bool:
    url = os.environ.get("QA_TARGET_URL_OVERRIDE") or t.get("base_url") or ""
    if not url:
        return False
    path = t.get("health_path") or ""
    if path and url.startswith(("http://", "https://")):
        try:
            with urllib.request.urlopen(url.rstrip("/") + path, timeout=2) as r:
                return 200 <= r.status < 500
        except urllib.error.HTTPError as e:
            return e.code < 500
        except Exception:
            return False
    # 非 HTTP 协议（tcp://、ws:// 等）或没配健康检查路径：只看端口能不能连上
    return port_open(url)


def port_open(url: str) -> bool:
    m = re.match(r"(\w+)://\[?([^/\]]+?)\]?(?::(\d+))?(?:/|$)", url)
    if not m:
        return False
    port = int(m.group(3) or {"https": 443, "wss": 443}.get(m.group(1), 80))
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((m.group(2), port)) == 0


class Target:
    """按被测服务的 start_cmd 启动它，用完关掉（连子进程一起）。"""

    def __init__(self, ws: Ws, t: dict):
        self.ws, self.t, self.proc, self.log = ws, t, None, None

    def __enter__(self):
        if not self.t.get("start_cmd"):
            raise QaError("这个被测服务没配 start_cmd，不知道怎么启动。手动启动后去掉 --start 再跑。")
        self.log = tempfile.TemporaryFile()
        # 标准输入设为空：被测服务用不到它，免得和调用方抢输入
        kw = {"cwd": self.t.get("start_cwd") or str(self.ws.root), "env": sub_env(), "stdin": subprocess.DEVNULL,
              "stdout": self.log, "stderr": subprocess.STDOUT}
        self.proc = subprocess.Popen(self.t["start_cmd"], shell=True, **({} if os.name == "nt" else {"start_new_session": True}), **kw)
        for _ in range(240):
            if self.proc.poll() is not None:
                self.log.seek(0)
                raise QaError("被测服务没起来：" + self.log.read().decode("utf-8", "replace").strip()[-800:])
            if healthy(self.t):
                return self
            time.sleep(0.25)
        self.log.seek(0)
        tail = self.log.read().decode("utf-8", "replace").strip()[-800:]
        self.__exit__()
        raise QaError(f"被测服务 60 秒内没响应（检查 base_url {self.t.get('base_url')} 和 health_path {self.t.get('health_path')}）。服务输出：{tail or '（没有输出）'}")

    def wait_gone(self) -> None:
        """等端口真的空出来。start_cmd 经过一层外壳（shell）启动，外壳退了不等于服务停了：
        不等的话，接着再启动一次会撞上还没停的旧服务（macOS / Linux 上遇到过）。"""
        for i in range(100):
            if not port_open(self.t.get("base_url") or ""):
                return
            if i == 50 and os.name != "nt":  # 5 秒还不停：不再客气
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.1)

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            if os.name == "nt":
                run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)])
            else:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except Exception:
                    self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.wait_gone()
        if self.log:
            self.log.close()


# 没通过的用例按原因分几类：只看报错的类型和断言消息，不认具体项目
CODE_ERR, SETUP, ASSERT, INVAR, ENV = "用例代码错", "前置没造出来", "断言没过", "不变量被破坏", "环境问题"
FIXABLE = (CODE_ERR, SETUP)  # 用例自己的问题：照报错修（gen tests-fix），不用先归因
KIND_HINT = {
    ENV: "连不上被测服务、超时：看服务在不在跑、地址对不对，好了以后重跑",
    CODE_ERR: "用例自己的代码出错（读错字段、调错函数、变量名写错、夹具出错……），不是被测服务的问题",
    SETUP: "用例造数据没造出来（断言消息以“前置”开头的复核没过）：造数据的办法不对，或造好以后被别的调用改掉了",
    ASSERT: "业务断言没过：可能是缺陷、功能还没做，也可能是期望写错了，要先归因、人确认",
    INVAR: "每个用例结束后查的不变量（资产守恒之类）被破坏：要归因",
}
_ENV_RE = re.compile(r"ConnectError|ConnectTimeout|ReadTimeout|WriteTimeout|PoolTimeout|RemoteProtocolError|ConnectionRefused|ConnectionReset|"
                     r"Connection refused|actively refused|积极拒绝|NewConnectionError|Max retries exceeded")


def failure_kind(tc: ET.Element) -> tuple[str, str]:
    """一个没通过的用例（junit 里的 testcase）属于哪一类，和报错的第一句。
    - 断言消息以“前置”开头（造完数据、执行被测操作前的复核）→ 前置没造出来
    - 别的断言（AssertionError、裸 assert、pytest.fail）→ 断言没过
    - conftest 在用例结束后查不变量报的 → 不变量被破坏
    - 连不上服务、超时 → 环境问题
    - 其余 Python 报错（KeyError、TypeError、AttributeError、夹具出错……）→ 用例代码错"""
    node = tc.find("failure")
    if node is None:
        node = tc.find("error")
    if node is None:
        return "", ""
    msg = (node.get("message") or "").strip()
    text = node.text or ""
    first = (msg.splitlines() or [""])[0] or ((text.strip().splitlines() or [""])[-1])
    if "不变量被破坏" in msg + text:
        return INVAR, first
    m = re.match(r"(?:[\w]+\.)*(\w+)(?::|\s|$)", msg)
    exc = m.group(1) if m else ""
    if exc == "AssertionError" or msg.startswith("assert ") or exc == "Failed":
        body = re.sub(r"^(AssertionError|Failed):\s*", "", msg)
        return (SETUP if re.match(r"[\s【\[（(“\"']*前置", body) else ASSERT), first
    if _ENV_RE.search(msg) or _ENV_RE.search(text[-3000:]):
        return ENV, first
    return CODE_ERR, first


def junit_results(junit: Path) -> list[dict]:
    """junit 里每个用例的结果：id（tests.test_x::test_y）、status（通过 / 失败 / 跳过 / 预期失败 / 等实现的做好了）、
    kind（失败的分类）、first（报错或跳过原因的第一句）、text（完整报错）。以前没分类的运行也能按它重新分。"""
    res = []
    if not junit.exists():
        return res
    for tc in ET.parse(junit).getroot().iter("testcase"):
        tid = f"{tc.get('classname')}::{tc.get('name')}"
        fail, err, sk = tc.find("failure"), tc.find("error"), tc.find("skipped")
        r = {"id": tid, "status": "通过", "kind": "", "first": "", "text": ""}
        if fail is not None and "XPASS(strict)" in (fail.get("message") or "") + (fail.text or ""):
            r["status"] = "等实现的做好了"
        elif fail is not None or err is not None:
            r["kind"], r["first"] = failure_kind(tc)
            r.update(status="失败", text=(fail if fail is not None else err).text or "")
        elif sk is not None:
            r["status"] = "预期失败" if sk.get("type") == "pytest.xfail" else "跳过"
            r["first"] = re.sub(r"^Skipped:\s*", "", (sk.get("message") or "").strip())
        res.append(r)
    return res


def run_failures(ws: Ws, run: dict) -> list[dict]:
    """某次运行没通过的用例（带分类和完整报错）。"""
    return [r for r in junit_results(ws.root / run["dir"] / "junit.xml") if r["status"] == "失败"]


def run_pytest(ws: Ws, tname: str, t: dict, junit: Path, kexpr: str | None, nodes: list[str] | None = None,
               env: dict | None = None, extra: list[str] | None = None) -> dict:
    tests_dir = ws.auto / t["tests"]
    cmd = [sys.executable, "-m", "pytest", *(nodes or [str(tests_dir)]), "-q", "-p", "no:cacheprovider", "--rootdir", str(ws.auto), "--junitxml", str(junit), *(extra or [])]
    if kexpr:
        cmd += ["-k", kexpr]
    if tname == "default" and len(ws.cfg["targets"]) > 1:
        cmd += [f"--ignore={ws.auto / x['tests']}" for n, x in ws.cfg["targets"].items() if n != "default" and x.get("tests", "").startswith("tests/")]
    # 不写编译缓存：Python 只按“文件大小 + 修改时间（精确到秒）”判断缓存过没过期，
    # 一秒内改了用例或不变量、长度又刚好没变，就会跑到旧代码
    r = run(cmd, cwd=ws.auto, env=sub_env({"QA_TARGET_URL": t["base_url"], "QA_TARGET": tname, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}), timeout=3600)
    res = {"exit": r.returncode, "tests": [], "failed": [], "kinds": {}, "xfailed": [], "xpassed": [], "skipped": [],
           "output": (r.stdout or "") + (r.stderr or "")}
    if junit.exists():
        for tc in ET.parse(junit).getroot().iter("testcase"):
            tid = f"{tc.get('classname')}::{tc.get('name')}"
            res["tests"].append(tid)
            sk = tc.find("skipped")
            fail = tc.find("failure")
            if fail is not None and "XPASS(strict)" in (fail.get("message") or "") + (fail.text or ""):
                # 标了“等实现”的用例通过了：功能做好了，去掉 xfail 标记、对应缺陷可以验证关闭（不算普通失败）
                res["xpassed"].append({"id": tid, "reason": re.sub(r"^\[XPASS\(strict\)\]\s*", "", (fail.get("message") or "").strip())[:300]})
            elif fail is not None or tc.find("error") is not None:
                res["failed"].append(tid)
                res["kinds"][tid] = failure_kind(tc)[0]
            elif sk is not None and sk.get("type") == "pytest.xfail":
                # 标了 xfail 的用例失败了：pytest 不算失败，但它多半就是一个缺陷（用例自己说的“已知缺陷”）。单独列出来，归因时一起看
                res["xfailed"].append({"id": tid, "reason": (sk.get("message") or "").strip()[:300]})
            elif sk is not None:
                res["skipped"].append({"id": tid, "reason": (sk.get("message") or "").strip()[:300]})
    return res


def test_docs(ws: Ws, t: dict) -> dict[str, str]:
    """每个用例文档字符串的第一行（“TC-03 R001-T03 正好等于爆护线时算爆护”），按“模块名::函数名”查。"""
    import ast  # noqa: E402
    docs = {}
    for p in sorted((ws.auto / t["tests"]).rglob("test_*.py")):
        try:
            tree = ast.parse(read(p))
        except SyntaxError:
            continue
        mod = ".".join(p.relative_to(ws.auto).with_suffix("").parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                first = next((x.strip() for x in (ast.get_docstring(node) or "").splitlines() if x.strip()), "")
                docs[f"{mod}::{node.name}"] = first
    return docs


def result_detail(ws: Ws, t: dict, junit: Path, st: str) -> str:
    """结果明细：一个用例一行——用例编号和名称（文档字符串第一行）、对应测试点、结果、原因。给人看哪条过了、哪条没过、为什么。"""
    docs = test_docs(ws, t)
    rows, cnt = [], {}
    if junit.exists():
        for tc in ET.parse(junit).getroot().iter("testcase"):
            tid = f"{tc.get('classname')}::{tc.get('name')}"
            fail, err, sk = tc.find("failure"), tc.find("error"), tc.find("skipped")
            if fail is not None and "XPASS(strict)" in (fail.get("message") or "") + (fail.text or ""):
                res, why = "等实现的做好了", "去掉 xfail 标记、关缺陷"
            elif fail is not None or err is not None:
                kind, why = failure_kind(tc)
                res = f"失败（{kind}）"
            elif sk is not None and sk.get("type") == "pytest.xfail":
                res, why = "预期失败（等实现）", sk.get("message") or ""
            elif sk is not None:
                res, why = "跳过（没测到）", sk.get("message") or ""
            else:
                res, why = "通过", ""
            cnt[res] = cnt.get(res, 0) + 1
            doc = docs.get(tid, "")
            pts = "、".join(dict.fromkeys(re.findall(r"R\d{3,}-T\d+", doc))) or "（没写）"
            name = re.sub(r"R\d{3,}-T\d+", "", doc).strip(" 　、,，") or tc.get("name")
            cell = lambda s: str(s).replace("|", "/").replace("\n", " ").strip()[:200]
            rows.append((0 if res.startswith("失败") else 1 if res.startswith("等实现") else 2 if res.startswith("预期") else 3 if res.startswith("跳过") else 4,
                         f"| {cell(name)} | {pts} | {res} | {cell(why)} | {cell(tc.get('name'))} |"))
    head = [f"# 结果明细：运行 {st}", "", "　".join(f"{k} {n} 个" for k, n in cnt.items()) or "没有结果", "",
            "失败的排在最前面，括号里是框架按报错分的类："
            f"{CODE_ERR}、{SETUP}是用例自己的问题（{qa_cmd()} gen tests-fix 让 AI 照报错修）；{ASSERT}、{INVAR}要先归因；{ENV}先看服务。"
            "“原因”是断言或报错的第一句；要看完整报错打开同目录的 pytest输出.txt，按用例函数名搜。", "",
            "| 用例 | 对应测试点 | 结果 | 原因 | 用例函数 |", "|---|---|---|---|---|"]
    return "\n".join(head + [r for _, r in sorted(rows, key=lambda x: x[0])]) + "\n"


TESTABILITY = "可测性需求.md"


def write_testability(ws: Ws) -> None:
    """跳过的用例缺什么，汇总成一份清单（每个被测服务按最近一次完整运行）：要开发加调试接口、要测试补工具、造不出数据……
    写用例的 AI 自己补不了这些（不能改被测项目），以前只能写在跳过原因里、没人收。都解决了就删掉这份清单。"""
    rows = []
    for tname in ws.cfg.get("targets", {}):
        lr = next((x for x in reversed(ws.state["autotest"]["runs"])
                   if x.get("target", "default") == tname and not x.get("rerun") and not x.get("k")), None)
        groups: dict[str, list[str]] = {}
        for x in (lr or {}).get("skips") or []:
            why = re.sub(r"^Skipped:\s*", "", x.get("reason") or "").strip() or "（没写原因）"
            groups.setdefault(why, []).append(x["id"].split("::")[-1])
        rows += [f"| {why.replace('|', '/')[:300]} | {'、'.join(ids[:8])}{'…' if len(ids) > 8 else ''} | {tname} | {lr['dir']} |"
                 for why, ids in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    p = ws.auto / TESTABILITY
    if not rows:
        if p.exists():
            p.unlink()
        return
    write(p, "# 可测性需求：这些用例没测到，缺什么\n\n"
             "框架按每个被测服务最近一次完整运行的跳过原因汇总（每次运行后重写）。写用例的 AI 不能改被测项目，"
             "缺调试接口、缺固定随机结果的办法、缺造数据工具的，只能先跳过；要测到就得有人补：\n\n"
             "- 被测项目要加的（调试接口、开关、能固定的随机种子）→ 提给开发\n"
             "- 测试自己能做的工具（造数据脚本、生成操作日志之类）→ 可以让 AI 写在 autotest/tools/ 下\n"
             "- 本来就该在逻辑层 / 单元测试里测的 → 交给开发的单元测试\n\n"
             "| 缺什么（用例写的跳过原因） | 用例 | 被测服务 | 哪次运行 |\n|---|---|---|---|\n" + "\n".join(rows) + "\n")


def node_path(ws: Ws, tid: str) -> str:
    """junit 里的用例名（tests.test_x::test_y）换成 pytest 认的路径（autotest/tests/test_x.py::test_y）。"""
    mod, _, name = tid.partition("::")
    return str(ws.auto / (mod.replace(".", "/") + ".py")) + (f"::{name}" if name else "")


def cmd_autotest(args) -> int:
    ws = ws_from_args(args)
    tname, t = ws.target(args.target)
    if args.action == "start":
        if not t.get("start_cmd"):
            out(f"被测服务 {tname} 没配 start_cmd。按你们项目平时的方式启动服务即可。")
            return 1
        if healthy(t):
            out(f"被测服务已经在跑：{t['base_url']}")
            return 0
        out(f"启动被测服务 {tname}：{t['start_cmd']}（地址 {t['base_url']}，按 Ctrl+C 停止）")
        try:
            return subprocess.call(t["start_cmd"], shell=True, cwd=t.get("start_cwd") or str(ws.root), env=sub_env())
        except KeyboardInterrupt:
            return 0
    tests = sorted((ws.auto / t["tests"]).rglob("test_*.py"))
    if not tests:
        out(f"autotest/{t['tests']}/ 里还没有 test_*.py。先让 AI 写：{qa_cmd()} prompt tests-plan")
        return 1
    if not t["base_url"]:
        out(f"被测服务 {tname} 的地址没配：{qa_cmd()} target set {tname} --url http://…")
        return 1
    st = stamp()
    run_dir = ws.auto / "runs" / st
    run_dir.mkdir(parents=True, exist_ok=True)
    started = None
    if not healthy(t):
        if not args.start:
            out(f"被测服务没在跑（{t['base_url']}）。先启动它（{qa_cmd()} autotest start，或项目平时的启动方式），或者加 --start 让我临时启动。")
            return 1
        started = Target(ws, t).__enter__()
    t0 = time.monotonic()
    nodes = None
    if getattr(args, "rerun", False):
        last = next((x for x in reversed(ws.state["autotest"]["runs"]) if x.get("target", "default") == tname), None)
        ids = (last["failed"] + [x["id"] for x in last.get("xfailed") or []]) if last else []
        if not ids:
            out("上次运行没有失败、也没有等实现（xfail）的用例，不用重跑。全部重跑：autotest run")
            return 0
        nodes = [node_path(ws, i) for i in ids]
        out(f"只重跑上次失败和等实现的 {len(ids)} 个用例（{last['dir']}）……")
    try:
        res = run_pytest(ws, tname, t, run_dir / "junit.xml", args.k, nodes)
    finally:
        if started:
            started.__exit__()
    write(run_dir / "pytest输出.txt", res["output"])
    runs = ws.state["autotest"]["runs"]
    prev = next((x for x in reversed(runs) if x.get("target", "default") == tname), None)
    failed, prev_failed = set(res["failed"]), set(prev["failed"]) if prev else set()
    fixed = sorted((prev_failed - failed) & set(res["tests"]))
    # 上次失败、这次通过，中间改过用例、上次又没写归因：可能是把断言改成迁就服务，要补记录。
    # 用例自己的问题（用例代码错、前置没造出来）照报错修好是正常流程（gen tests-fix 会把根因和改法记进那次运行的 修用例记录.md），不算
    untriaged_fix = []
    if fixed and not (ws.root / prev["dir"] / "归因.md").exists():
        prev_t = datetime.fromisoformat(prev["time"]).timestamp()
        if any(p.stat().st_mtime > prev_t for p in tests) or ((ws.auto / "invariants.py").exists() and (ws.auto / "invariants.py").stat().st_mtime > prev_t):
            untriaged_fix = [x for x in fixed if (prev.get("kinds") or {}).get(x) not in FIXABLE]
    summary = {"time": now_iso(), "target": tname, "dir": ws.rel(run_dir), "total": len(res["tests"]), "failed": sorted(failed),
               "kinds": res["kinds"], "skips": res["skipped"][:200],
               "new_failed": sorted(failed - prev_failed), "fixed": fixed, "untriaged_fix": untriaged_fix,
               "xfailed": res["xfailed"], "xpassed": res["xpassed"], "skipped": len(res["skipped"]), "rerun": bool(nodes),
               "seconds": round(time.monotonic() - t0, 1), "k": args.k}
    runs.append(summary)
    del runs[:-100]
    ws.save()
    xf, sk, xp = res["xfailed"], res["skipped"], res["xpassed"]
    lines = [f"# 接口自动化运行 {st}", "", f"被测服务：{tname}（{t['base_url']}）　用例 {summary['total']} 个，失败 {len(failed)} 个" +
             (f"，标了预期失败（xfail）的 {len(xf)} 个" if xf else "") + (f"，等实现的用例现在通过了 {len(xp)} 个" if xp else "") +
             (f"，跳过 {len(sk)} 个" if sk else "") + f"，用时 {summary['seconds']} 秒" + ("（只重跑了上次失败和等实现的）" if nodes else "") +
             (f"（筛选：-k {args.k}）" if args.k else ""), ""]
    if prev:
        lines += [f"和上次（{prev['time']}）比：新失败 {len(summary['new_failed'])} 个，修好 {len(summary['fixed'])} 个", ""]
    if untriaged_fix:
        lines += [f"⚠️ 上次失败的 {len(untriaged_fix)} 个用例，改了用例以后才通过，上次的失败却没写归因（{prev['dir']}/归因.md）。"
                  f"请补上：为什么失败、改了什么、原来的预期为什么不对 → {qa_cmd()} prompt triage", ""]
    if failed:
        lines += ["## 失败的用例（框架按报错分了类）", ""]
        for kind in (ENV, CODE_ERR, SETUP, ASSERT, INVAR):
            ids = sorted(x for x in failed if res["kinds"].get(x) == kind)
            if ids:
                lines += [f"### {kind} {len(ids)} 个：{KIND_HINT[kind]}", ""] + [f"- {x}" + ("（新）" if x in summary["new_failed"] else "") for x in ids] + [""]
    if xp:
        lines += ["## 等实现的用例现在通过了：功能做好了", "",
                  f"去掉这些用例的 xfail 标记；对应的缺陷可以验证关闭。之后照常 {qa_cmd()} autotest run。", ""]
        lines += [f"- {x['id']}：{x['reason']}" for x in xp] + [""]
    if xf:
        lines += ["## 标了预期失败（xfail）的用例：等实现的、已知缺陷", "",
                  "用例自己声明“这里现在还不对”（需求定了代码还没改、或缺陷已登记），pytest 不算失败；列在这里免得被忘掉。"
                  f"代码或配置改了以后全部用例重跑一遍（{qa_cmd()} autotest run），等实现的做好了会单独列出来、改坏了的会列成新失败；"
                  "没写“等实现”或缺陷编号的，归因时会一起判断。", ""]
        lines += [f"- {x['id']}：{x['reason'] or '（没写原因）'}" for x in xf] + [""]
    if sk:
        reasons = {}
        for x in sk:
            reasons.setdefault(x["reason"] or "（没写原因）", []).append(x["id"])
        lines += [f"## 跳过的用例（{len(sk)} 个，这部分没测到）", ""]
        lines += [f"- {r}：{len(ids)} 个（{'、'.join(i.split('::')[-1] for i in ids[:5])}{'…' if len(ids) > 5 else ''}）"
                  for r, ids in sorted(reasons.items(), key=lambda kv: -len(kv[1]))] + [""]
    if summary["total"] == 0:
        lines += ["没跑出任何用例，看 pytest输出.txt。", ""]
    lines.append(f"逐条结果（每个用例对应哪条测试点、通过没有、没通过的原因）：{ws.rel(run_dir / '结果明细.md')}")
    if sk:
        lines.append(f"跳过的用例缺什么（要开发或测试补的接口、工具、造数据办法）汇总在 {ws.rel(ws.auto / TESTABILITY)}，人决定提给谁。")
    write(run_dir / "摘要.md", "\n".join(lines))
    write(run_dir / "结果明细.md", result_detail(ws, t, run_dir / "junit.xml", st))
    write_testability(ws)
    out("\n".join(lines[2:]).strip())
    out("")
    own = [x for x in failed if res["kinds"].get(x) in FIXABLE]
    if own:
        out(f"下一步：{len(own)} 个是用例自己的问题（{CODE_ERR}、{SETUP}），先让 AI 照报错修：{qa_cmd()} gen tests-fix{'' if tname == 'default' else ' --target ' + tname}"
            f"（工作区里的 AI 用 {qa_cmd()} prompt tests-fix），修完 {qa_cmd()} autotest run --rerun 只重跑上次没过的。")
    if any(res["kinds"].get(x) == ENV for x in failed):
        out(f"有 {ENV}：先确认被测服务在跑、地址对，再重跑。")
    if [x for x in failed if res["kinds"].get(x) in (ASSERT, INVAR)] or xf:
        out(f"{'其余的' if own else '下一步：'}归因（工作区里的 AI 用 {qa_cmd()} prompt triage，或直接调模型 {qa_cmd()} gen triage --model <模型>），"
            f"人确认后，真缺陷用 {qa_cmd()} defect new 登记；确认是用例写错的，{qa_cmd()} gen tests-fix 会按归因结论改。")
    out(f"明细：{run_dir}")
    git_commit(ws, f"接口自动化：{tname} 运行 {st}，用例 {summary['total']} 个，失败 {len(failed)} 个")
    run_hook(ws, "after_autotest", {"QA_RUN_DIR": str(run_dir), "QA_FAILED": len(failed), "QA_TOTAL": summary["total"]})
    if not summary["total"]:
        return 1
    return 1 if (failed or xp) and getattr(args, "exit_code", False) else 0  # Jenkins 靠退出码判断：加 --exit-code 时有失败就返回 1
