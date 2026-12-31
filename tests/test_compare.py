"""版本对比：值怎么算一样、哪些差异算数、录请求的插件、归因表检查、回归逐条比。"""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qakit import compare, regress

NOW = 1767000000.0


def call(body, path="/save", status=200, t=NOW, method="GET", **kw):
    return {"n": 1, "test": "t", "t": t, "method": method, "path": path, "req": "", "status": status, "body": json.dumps(body), **kw}


def test_same_values_and_times():
    s = compare.same
    assert s(1, 1.0) and s(0.1 + 0.2, 0.3) and not s(80, 81) and not s("80", 80) and not s(True, 1) and not s(None, compare.MISSING)
    assert s(0, 9.07e-06) and s(80, 80.0000091) and not s(0.05, 0.06) and not s(100000000, 100000001)  # 按秒攒的小数差一点不算；整数差 1 就算
    assert s("2026-12-30T12:00:01+08:00", "2026-12-30T12:00:03+08:00", NOW, NOW)          # 时钟固定的服务，差几秒是跑得快慢
    assert not s("2026-12-30T12:00:00+08:00", "2026-12-30T13:00:00+08:00", NOW, NOW + 60)
    assert s(NOW + 10, NOW + 86410, NOW, NOW + 86400)                                     # 隔一天录：离请求都是 10 秒
    assert not s(NOW + 10, NOW + 86400 + 3610, NOW, NOW + 86400)                          # 冷却时间多了一小时
    assert not s(1500000000, 1500000002, NOW, NOW)                                        # 大额金币差 2，不能当成时间放过
    assert s(1500000000, 1500000002, NOW, NOW, "openedAt") and s(1795665600187, 1795665600204, NOW, NOW)
    assert s("2025-12-29", "2025-12-31", NOW, NOW + 2 * 86400) and not s("2025-12-29", "2025-12-31", NOW, NOW)


def test_only_stable_differences_count():
    old = [[call({"gold": 100, "seq": "a1", "dice": 3, "x": 1})], [call({"gold": 100, "seq": "b2", "dice": 5, "x": 1})]]
    new = [[call({"gold": 180, "seq": "c3", "dice": 1, "tag": 9})], [call({"gold": 180, "seq": "d4", "dice": 2, "tag": 8})]]
    found, st = compare.compare_calls(old, new, [])
    assert {(f["path"], f["kind"]) for f in found} == {("gold", "值变了"), ("x", "少了字段"), ("tag", "多了字段")}
    assert st["noise"] == 2 and st["compared"] == 1
    assert not [f for f in compare.compare_calls(old, new, ["GOLD", "x", "ta*"])[0]]


def test_unstable_in_new_version_and_status():
    old = [[call({"gold": 1})], [call({"gold": 1})]]
    found, _ = compare.compare_calls(old, [[call({"gold": 1})], [call({"gold": 2})]], [])
    assert [f["kind"] for f in found] == ["新版变得不稳定"]
    found, _ = compare.compare_calls(old, [[call({"gold": 1}, status=500)]] * 2, [])
    assert [f["kind"] for f in found] == ["状态码变了"]


def test_lists_and_ids_group_by_endpoint():
    old = [[call([{"g": 1}, {"g": 1}], "/p/123/bag?x=1")]] * 2
    new = [[call([{"g": 2}, {"g": 2}, {"g": 2}], "/p/456/bag?x=2")]] * 2
    found, _ = compare.compare_calls(old, new, [])
    assert {f["where"] for f in found} == {"GET /p/{id}/bag"}
    assert {(f["path"], f["kind"]) for f in found} == {("个数", "值变了"), ("[].g", "值变了")}
    assert compare.endpoint({"method": "GET", "path": "/pond/collect"}) == "GET /pond/collect"
    one = {"method": "POST", "path": "/call/pond", "req": '{"openid": "a", "data": {"action": "collect"}}'}
    assert compare.endpoint(one) == "POST /call/pond action=collect"


def test_concurrent_calls_are_sorted():
    win, lose = (call({"ok": x}, "/buy", method="POST") for x in (True, False))
    at = lambda c, t, t2: {**c, "t": NOW + t, "t2": NOW + t2}
    a = compare.order_calls([at(win, 0, 2), at(lose, 1, 3), at(call({"z": 1}, "/a"), 4, 5)])
    b = compare.order_calls([at(lose, 0, 2), at(win, 1, 3), at(call({"z": 1}, "/a"), 4, 5)])
    assert [c["body"] for c in a] == [c["body"] for c in b] and a[0]["concurrent"] and "concurrent" not in a[2]
    # 电脑忙时两次请求恰好没重叠：别的几遍重叠过，或录到用例另开了线程，都按并发的排
    apart, over = compare.order_calls([at(win, 0, 1), at(lose, 2, 3)]), compare.order_calls([at(lose, 0, 2), at(win, 1, 3)])
    assert compare.compare_calls([apart, over], [over, apart], [])[0] == []
    par = compare.order_calls([{**at(win, 0, 1), "par": True}, {**at(lose, 2, 3), "par": True}, at(win, 4, 5)])
    assert [c["body"] for c in par] == [lose["body"], win["body"], win["body"]] and "concurrent" not in par[2]
    seq = compare.order_calls([at(win, 0, 1), at(lose, 2, 3)])
    assert [c["body"] for c in seq] == [win["body"], lose["body"]]                              # 一个个来的不动


def test_calls_diverge():
    a, b = call({}, "/a"), call({}, "/b")
    found, st = compare.compare_calls([[a, b], [a, b]], [[a, a], [a, a]], [])
    assert [f["kind"] for f in found] == ["调的接口变了"] and st["compared"] == 1
    found, st = compare.compare_calls([[a, b], [a, a]], [[a, a], [a, a]], [])
    assert not found and "并发" in st["stopped"]                     # 旧版自己两遍就不一样：不算变化
    found, _ = compare.compare_calls([[a], [a]], [[a, b], [a, b]], [])
    assert [(f["kind"], f["new"]) for f in found] == [("请求次数变了", "2 次")]


def _side(results, calls, tests=None, **kw):
    ids = results[0].keys()
    return {"version": "v", "time": "2026-12-30T12:00:00", "target": "default", "runs": [{}] * len(results), "tests": tests or {i: "h" for i in ids}, "shared": {},
            "started": True, "data": [{"results": {k: {"id": k, "status": v, "kind": "", "first": ""} for k, v in r.items()}, "calls": c} for r, c in zip(results, calls)], **kw}


def test_diff_versions_source_and_follow():
    def calls(gold):
        return {"m::test_a": [call({"gold": gold}, "/claim", method="POST"), call({"p": {"gold": gold}}, "/state")], "m::test_b": [call({"gold": gold}, "/claim", method="POST")]}
    old = _side([{"m::test_a": "通过", "m::test_b": "通过", "m::test_c": "通过", "m::test_d": "失败"}] * 2, [calls(100)] * 2)
    new = _side([{"m::test_a": "失败", "m::test_b": "通过", "m::test_c": "通过", "m::test_d": "通过"}] * 2, [calls(180)] * 2)
    new["tests"]["m::test_c"] = "改过"
    r = compare.diff_versions(old, new, {}, [])
    got = [(g["no"], g["kind"], g["where"], g["follow"], len(g["tests"])) for g in r["items"]]
    assert got == [("V01", "上版好、这版坏", "test_a", False, 1), ("V02", "值变了", "POST /claim", False, 2), ("V03", "值变了", "GET /state", True, 1)]
    assert r["edited"] == ["m::test_c"] and r["fixed"] == ["m::test_d"] and r["silent"] == ["m::test_d"]
    md = compare.report_md(old, new, r, [])
    assert "V02" in md and "100 → 180" in md and "用例代码改过" in md


def test_field_that_always_moves_is_not_new_instability():
    c = lambda v: [call({"pending": v}, "/save")]
    old = _side([{"m::a": "通过", "m::b": "通过"}] * 2, [{"m::a": c(1.0), "m::b": c(3.0)}, {"m::a": c(2.0), "m::b": c(3.0)}])
    new = _side([{"m::a": "通过", "m::b": "通过"}] * 2, [{"m::a": c(1.0), "m::b": c(3.0)}, {"m::a": c(2.0), "m::b": c(3.1)}])
    assert compare.diff_versions(old, new, {}, [])["items"] == []


def test_same_change_seen_in_several_places():
    """存档里同一个字段从几处返回：只留一条在前面；例子要截到变的字段，不是从头截。"""
    big = {"pad": "x" * 3000}
    calls = lambda v: {"m::t": [call({**big, "state": {"pond": {"lv": 1, "pending": v}}, "pond": {"pending": v, "list": [{"a.b": v}]}}, "/save")]}
    old, new = (_side([{"m::t": "失败"}] * 2, [calls(v)] * 2) for v in (0, 80))
    r = compare.diff_versions(old, new, {}, [])
    got = [(g["path"], g["follow"], g.get("same")) for g in r["items"]]
    assert got == [("state.pond.pending", False, None), ("pond.list[].a.b", False, None), ("pond.pending", True, "V01")]
    assert r["items"][0]["resp_new"] == 'state.pond 里：{"pending": 80, "lv": 1}' and '"a.b": 80' in r["items"][1]["resp_new"]
    assert any("两版都没过" in w and "没比" in w for w in compare.warnings(old, new, r))


def test_timestamps_are_readable():
    old, new = (_side([{"m::t": "通过"}] * 2, [{"m::t": [call({"closesAt": v, "gold": 1500000000 + v % 7})]}] * 2) for v in (1795680000000, 1795676400000))
    r = compare.diff_versions(old, new, {}, [])
    assert [("（20" in g["old"], g["path"]) for g in r["items"]] == [(True, "closesAt"), (False, "gold")]


def test_same_revision_warns():
    old, new = (_side([{"m::t": "通过"}] * 2, [{}] * 2, code={"rev": "abc", "dirty": False}) for _ in "ab")
    assert any("同一个版本" in w for w in compare.warnings(old, new, compare.diff_versions(old, new, {}, [])))


def test_verdict_check():
    data = {"items": [{"no": f"V0{i}"} for i in (1, 2, 3, 4)]}
    head = "| 编号 | 结论 | 依据 | 建议下一步 |\n|---|---|---|---|\n"
    assert not compare.verdict_problems(head + "| V01～V03 | 没人提过 | 提交 abc1234 顺手改的 | 问开发 |\n| V04 | 这版要改的 | R002 | |\n", data)
    probs = "".join(compare.verdict_problems(head + "| V01、V02 | 这版要改的 | 新版就是这样 | |\n| V03 | 正常 | | |\n| V09 | 拿不准 | | |\n", data))
    assert "V04" in probs and "正常" in probs and "V01、V02" in probs and "V09" in probs
    assert compare.verdict_problems("没有表", data)


def test_rounds_item_by_item():
    row = lambda src, res, pt="p": {"来源": src, "测试点": pt, "结果": res}
    d = regress.compare_rounds([row("R001-T01", "通过"), row("R001-T02", "失败"), row("R001-T03", "通过"), row("R001-T04", "失败"), row("旧", "通过"), row("没测过", "")],
                               [row("R001-T01", "失败", "p2"), row("R001-T02", "通过"), row("R001-T03", ""), row("R001-T04", "阻塞"), row("R009-T01", "失败")])
    assert {k: [r["来源"] for r in v] for k, v in d.items()} == {
        "变坏": ["R001-T01"], "修好": ["R001-T02"], "两版都没过": ["R001-T04"], "上版测过这版没测": ["R001-T03"], "这版清单里没有": ["旧"]}
    text = "\n".join(regress.compare_lines("v1", d))
    assert "上版好、这版坏 1 条" in text and "测试点改过" in text


class _Svc(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, status, body, **head):
        self.send_response(status)
        for k, v in head.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/drop"):
            self.close_connection = True
            return
        if self.path.startswith("/api/jump"):
            return self._reply(302, b"", Location=f"http://127.0.0.1:{self.server.server_address[1]}/api/ok")
        self._reply(200, json.dumps({"path": self.path, "host": self.headers["Host"], "auth": self.headers.get("X-Auth")}).encode(), Content_Type="application/json", Set_Cookie="a=1")

    def do_PATCH(self):
        self._reply(418, self.rfile.read(int(self.headers["Content-Length"])))


@pytest.fixture
def svc():
    s = ThreadingHTTPServer(("127.0.0.1", 0), _Svc)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s.server_address[1]
    s.shutdown()


def test_record_plugin_is_transparent(tmp_path, svc):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(textwrap.dedent(f"""
        import os, urllib.request, urllib.error, http.client
        import pytest
        U = lambda: os.environ["QA_TARGET_URL"]
        def test_get():
            r = urllib.request.urlopen(urllib.request.Request(U() + "/ok?q=%E9%B1%BC", headers={{"X-Auth": "k"}}))
            t = r.read().decode()
            assert "/api/ok?q=%E9%B1%BC" in t and "127.0.0.1:{svc}" in t and '"k"' in t and r.headers["Set-Cookie"] == "a=1"
        @pytest.mark.parametrize("n", [1, 2])
        def test_patch(n):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(U() + "/p", data="鱼".encode(), method="PATCH"))
            assert e.value.code == 418 and e.value.read().decode() == "鱼"
        def test_jump():
            assert "/api/ok" in urllib.request.urlopen(U() + "/jump").read().decode()
        def test_drop():
            with pytest.raises((http.client.HTTPException, OSError)):
                urllib.request.urlopen(U() + "/drop")
        def test_threads():
            import threading
            for _ in range(2):
                t = threading.Thread(target=lambda: urllib.request.urlopen(U() + "/ok").read())
                t.start()
                t.join()
    """), encoding="utf-8")
    rec = tmp_path / "调用.jsonl"
    env = {**os.environ, "PYTHONPATH": str(compare.PLUGINS), "QA_TARGET_URL": f"http://127.0.0.1:{svc}/api", "QA_RECORD_FILE": str(rec), "PYTHONUTF8": "1"}
    r = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider", "-p", "qa_record", "--rootdir", str(tmp_path), "--junitxml", str(tmp_path / "j.xml")],
                       cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = compare.load_calls(rec)
    from qakit.autotest import junit_results
    ids = [x["id"] for x in junit_results(tmp_path / "j.xml")]
    assert set(ids) == {c["test"] for c in calls} and "tests.test_x::test_patch[1]" in ids   # 和 junit 里的名字对得上
    by = {c["test"].split("::")[-1]: c for c in calls}
    assert by["test_patch[1]"]["req"] == "鱼" and by["test_patch[1]"]["status"] == 418 and by["test_drop"]["status"] == 0
    assert sum(c["test"].endswith("test_jump") for c in calls) == 2                            # 跳转后的请求也走转发、也录到
    assert [bool(c.get("par")) for c in calls if c["test"].endswith("test_threads")] == [True, True]  # 另开线程发的：先后不固定，时间没重叠也认得出来
    assert not any(c.get("par") for c in calls if not c["test"].endswith("test_threads"))


def test_record_waits_for_late_reply(tmp_path):
    """用例不等返回就结束（模拟回包丢失）：晚到的返回也要录到。"""
    class Slow(_Svc):
        def do_GET(self):
            time.sleep(0.6)
            self._reply(200, b'{"late": 1}')
    s = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    sys.path.insert(0, str(compare.PLUGINS))
    try:
        import qa_record
    finally:
        sys.path.remove(str(compare.PLUGINS))
    rec = qa_record.Recorder(f"http://127.0.0.1:{s.server_address[1]}", str(tmp_path / "c.jsonl"))
    import urllib.request
    with pytest.raises(OSError):
        urllib.request.urlopen(rec.url + "/x", timeout=0.1)
    rec.close()
    s.shutdown()
    assert json.loads(compare.load_calls(tmp_path / "c.jsonl")[0]["body"]) == {"late": 1}


def test_hashes_ignore_comments(tmp_path):
    from types import SimpleNamespace as NS
    f = tmp_path / "tests" / "test_a.py"
    f.parent.mkdir()
    f.write_text('N = 1\n\ndef test_a():\n    """说明"""\n    assert N\n\nclass TestB:\n    def test_c(self):\n        assert N\n', encoding="utf-8")
    ws = NS(auto=tmp_path)
    a = compare.test_hashes(ws, "tests")
    f.write_text('N = 1  # 注释\n\ndef test_a():\n    """说明改了"""\n    assert N\n\nclass TestB:\n    def test_c(self):\n        assert not N\n', encoding="utf-8")
    b = compare.test_hashes(ws, "tests")
    assert a[1] == b[1] and [k for k in a[0] if a[0][k] != b[0][k]] == ["tests.test_a.TestB::test_c"]
