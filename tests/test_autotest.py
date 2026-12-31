"""接口用例写得能跑起来：跑完按报错分类、归因结论里认“用例写错”、写用例时给的函数清单、改了业务断言要列出来。

这些都不认具体项目：只看 Python 报错类型、断言消息开头的“前置”、归因里“结论：”那一行、代码的语法树。
"""
import xml.etree.ElementTree as ET
from pathlib import Path

from qakit import autotest, prompts, steps


def _case(inner: str) -> ET.Element:
    return ET.fromstring(f'<testcase classname="tests.test_x" name="test_y">{inner}</testcase>')


def test_failure_kind_by_exception_and_message():
    k = lambda inner: autotest.failure_kind(_case(inner))[0]
    assert k('<failure message="KeyError: \'stats\'">Traceback ... KeyError</failure>') == autotest.CODE_ERR
    assert k('<failure message="AttributeError: \'dict\' object has no attribute \'x\'"/>') == autotest.CODE_ERR
    assert k('<failure message="AssertionError: 前置：待挑鱼获应该还在&#10;assert None">...</failure>') == autotest.SETUP
    assert k('<failure message="AssertionError: （前置）金币应 ≥ 77">...</failure>') == autotest.SETUP
    assert k('<failure message="AssertionError: 限带塘结算金币净增应只有 15，实际 -62&#10;assert -62 == 15"/>') == autotest.ASSERT
    assert k('<failure message="assert 150 == 0"/>') == autotest.ASSERT
    assert k('<failure message="Failed: 名气超过上限"/>') == autotest.ASSERT
    # 断言消息里提到“前置”但不在开头：照样是业务断言
    assert k('<failure message="AssertionError: 开场后金币应扣 77（前置已复核）"/>') == autotest.ASSERT
    assert k('<error message="failed on teardown with &quot;Failed: 不变量被破坏：金币为负&quot;"/>') == autotest.INVAR
    assert k('<error message="failed on setup with &quot;httpx.ConnectError: [WinError 10061]&quot;"/>') == autotest.ENV
    assert k('<failure message="httpx.ReadTimeout: timed out"/>') == autotest.ENV
    assert k('<error message="failed on setup with &quot;fixture \'api\' not found&quot;"/>') == autotest.CODE_ERR
    assert autotest.failure_kind(_case("")) == ("", "")


def test_junit_results_and_testability(tmp_path):
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite>'
        '<testcase classname="tests.test_a" name="test_ok"/>'
        '<testcase classname="tests.test_a" name="test_code"><failure message="KeyError: \'stats\'">tb</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_skip"><skipped type="pytest.skip" message="等接口：需要能固定随机结果"/></testcase>'
        '<testcase classname="tests.test_a" name="test_xf"><skipped type="pytest.xfail" message="等实现：R001"/></testcase>'
        '</testsuite></testsuites>', encoding="utf-8")
    res = {r["id"].split("::")[-1]: r for r in autotest.junit_results(junit)}
    assert res["test_ok"]["status"] == "通过" and res["test_code"]["kind"] == autotest.CODE_ERR and res["test_code"]["text"] == "tb"
    assert res["test_skip"]["status"] == "跳过" and res["test_skip"]["first"] == "等接口：需要能固定随机结果"
    assert res["test_xf"]["status"] == "预期失败"
    assert autotest.junit_results(tmp_path / "没有.xml") == []


def test_triage_wrong_reads_only_conclusion_lines():
    text = ("# 归因\n\n## test_tc24_keep_limit\n\n**结论**：用例写错（快照取在开场前，漏算了场费 77）\n\n依据：……\n\n"
            "## test_tc31_gate\n\n结论：功能还没实现\n\n用例写错的可能性已排除\n\n"
            "### test_tc06_claim\n\n- 结论：服务缺陷（不是用例写错）\n\n"
            "## test_tc18_twice\n\n结论: 断言写错了，字段在 state 下面\n\n"
            "## 需要人确认的地方\n\n结论（服务缺陷 / 用例写错 / 环境问题）照模板抄的一行不算\n")
    assert prompts.triage_wrong(text) == {"test_tc24_keep_limit", "test_tc18_twice"}


def test_shared_modules_and_outline(tmp_path):
    helpers = tmp_path / "helpers.py"
    helpers.write_text('"""造数据的共用函数。"""\nWAIT_SEC = 140\n\n\ndef play_until(api, tries: int = 8):\n'
                       '    """反复打直到成功，返回（开场前的存档, 开场回包, 结算回包）。\n\n    开场前的存档：金币里还没扣场费。"""\n    return None\n\n\n'
                       'class Api:\n    """一个玩家。"""\n\n    def get_save(self) -> dict:\n        """读档（会顺带结掉没挑的鱼）。"""\n\n    def _raw(self):\n        pass\n',
                       encoding="utf-8")
    a = tmp_path / "test_a.py"
    a.write_text("import helpers as h\n\n\ndef test_one(base_url):\n    \"\"\"TC-01 R001-T01 第一条\"\"\"\n    h.play_until(None)\n", encoding="utf-8")
    b = tmp_path / "test_b.py"
    b.write_text("from helpers import play_until\n", encoding="utf-8")
    alone = tmp_path / "test_c.py"
    alone.write_text("def test_c():\n    pass\n", encoding="utf-8")
    assert steps.shared_modules([a, b, alone, helpers]) == [helpers]

    class W:
        root = tmp_path

        def rel(self, p):
            return Path(p).relative_to(tmp_path).as_posix()
    outline = steps.code_outline(W(), [helpers, a])
    # 签名、文档字符串（返回的是什么时刻的数据、会不会顺带改状态）、大写常量都在；私有方法不列
    assert "def play_until(api, tries: int=8)" in outline and "开场前的存档：金币里还没扣场费" in outline
    assert "WAIT_SEC = 140" in outline and "def get_save(self) -> dict" in outline and "顺带结掉" in outline and "_raw" not in outline
    assert "TC-01 R001-T01 第一条" in outline


def test_existing_cases_by_docstring_and_requirement(tmp_path):
    tests = tmp_path / "autotest" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text(
        'def test_full(base_url):\n    """TC-04 R001-T05 鱼护带满进场"""\n\n\n'
        'def test_other_req(base_url):\n    """TC-02 R002-T01 别的需求"""\n\n\n'
        'def test_no_id(base_url):\n    """没写编号的老用例"""\n', encoding="utf-8")

    class W:
        auto = tmp_path / "autotest"
    assert steps.existing_cases(W(), "autotest/tests", "R001") == {"TC-04": "test_full"}
    assert steps.existing_cases(W(), "autotest/tests") == {"TC-04": "test_full", "TC-02": "test_other_req"}


def test_assert_changes_skip_precondition_checks():
    old = ('def test_a(api):\n    assert x == 1, "前置：造好了"\n    assert gold == 15\n\n'
           'def test_b(api):\n    assert save["stats"] == 1\n\ndef test_c():\n    assert ok\n')
    new = ('def test_a(api):\n    assert y == 1, "前置：换了个办法造"\n    assert gold == -62\n\n'
           'def test_b(api):\n    assert save["state"]["stats"] == 1\n')
    ch = steps.assert_changes(old, new)
    assert len(ch) == 3 and ch[0].startswith("test_a：去掉 `gold == 15`；加了 `gold == -62`")
    assert "前置" not in ch[0] and ch[1].startswith("test_b：") and ch[2] == "test_c：整个用例删了"
    assert steps.assert_changes(old, old) == [] and steps.assert_changes("def broken(", new) == []


def test_stop_waits_until_port_is_free(tmp_path):
    """服务收到停止信号后还要收一会儿尾：关掉以后端口必须真的空出来，马上再启动不能撞上旧的。"""
    import socket
    import sys
    from types import SimpleNamespace
    from qakit.autotest import Target, port_open
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    f = tmp_path / "svc.py"
    f.write_text("import signal, time, http.server\n"
                 "def slow(*a):\n    time.sleep(1)\n    raise SystemExit\n"
                 "signal.signal(signal.SIGTERM, slow)\n"
                 f"http.server.HTTPServer(('127.0.0.1', {port}), http.server.SimpleHTTPRequestHandler).serve_forever()\n", encoding="utf-8")
    t = {"base_url": f"http://127.0.0.1:{port}", "health_path": "/", "start_cmd": f'"{sys.executable}" "{f}"; true' if sys.platform != "win32" else f'"{sys.executable}" "{f}"'}
    for _ in range(2):
        with Target(SimpleNamespace(root=tmp_path), t):
            assert port_open(t["base_url"])
        assert not port_open(t["base_url"])
