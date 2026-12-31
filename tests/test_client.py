"""客户端执行：字怎么匹配、用例写法检查、走步骤和判定；有浏览器时真的开一次网页。"""
import json
from types import SimpleNamespace

import pytest

from qakit import browser, client
from qakit.common import QaError


def item(text, over=None, **kw):
    return {"text": text, "name": "n", "x": 1, "y": 1, "w": 10, "h": 10, "tap": True, **({"over": over} if over else {}), **kw}


class Page:
    """假客户端：screens 里是每次看到的画面，点了 taps 记下来。"""
    size = [100, 100]

    def __init__(self, *screens, values=None):
        self.screens, self.vals, self.taps, self.i = list(screens), values or [{}], [], 0

    def eval(self, js):
        if "__qaValues" in js:
            return self.vals[min(len(self.taps), len(self.vals) - 1)]
        self.i += 1
        return self.screens[min(len(self.taps), len(self.screens) - 1)]

    def tap(self, x, y):
        self.taps.append((x, y))

    def shot(self, path):
        pass


def play(page, steps, tmp_path):
    log = []
    return client.Player(page, tmp_path, log).play(steps), log


def test_text_patterns():
    m = lambda p, s: client.pattern(p).match(s)
    assert m("放鱼", "放鱼") and not m("放鱼", "放鱼上限") and m("放进塘 *", "放进塘 2 条（3.22 斤）")
    assert m("领了营业款 +#", "领了营业款 +1,081").group(1) == "1,081" and not m("领了营业款 +#", "领了营业款 +")
    assert m("*收钱！*", "老周：收钱！/自己来领") and not m("a.c", "abc")


def test_case_must_be_checkable(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "req_points", lambda ws, rid: ([{"no": "TP-01"}], True))
    p = lambda **c: "；".join(client.case_problems(None, {"title": "t", "points": ["R001 TP-01"], **c}))
    tap = {"do": "tap", "text": "领"}
    assert "一个检查都没有" in p(steps=[tap])
    assert "没有测试点 TP-09" in p(points=["R001 TP-09"], steps=[tap]) and "没写对应哪条" in p(points=[], steps=[tap])
    assert "do 写的是 click" in p(steps=[{"do": "click"}]) and "不认识的字段：txt" in p(steps=[{"do": "tap", "txt": "领"}])
    assert "缺 why" in p(steps=[{"do": "check", "see": "x"}]) and "没写该是多少" in p(steps=[{"do": "check", "why": "w", "value": "gold"}])
    assert "前面没有 read 过" in p(steps=[{"do": "check", "why": "w", "value": "gold", "changed_by": "a.n", "since": "a"}])
    assert client.point_refs({"points": ["R001 TP-01", "R002-T03", "R003 / 7"]}) == [("R001", "TP-01"), ("R002", "T03"), ("R003", "7")]
    assert not p(steps=[{"do": "read", "as": "a"}, tap, {"do": "check", "why": "w", "value": "gold", "since": "a", "changed_by": 0}])


def test_pass_fail_and_not_finished(tmp_path):
    check = {"do": "check", "why": "到账 80", "value": "gold", "since": "a", "changed_by": 80, "within": 0}
    steps = [{"do": "read", "as": "a"}, {"do": "tap", "text": "领取"}, check]
    r, log = play(Page([item("领取")], values=[{"gold": 1}, {"gold": 81}]), steps, tmp_path)
    assert r == client.PASS and "1 → 81" in log[-1]["got"]
    r, log = play(Page([item("领取")], values=[{"gold": 1}]), steps, tmp_path)
    assert r == client.FAIL and log[-1]["ok"] is False
    r, log = play(Page([item("别的")]), [{"do": "tap", "text": "领取", "within": 0}, check], tmp_path)
    assert r == client.BLOCK and len(log) == 1  # 点不到就停：没测到，不能算通过
    # 前面已经有检查没过，后面又走不下去：还是没过
    r, _ = play(Page([item("x")]), [{"do": "check", "why": "w", "see": "y", "within": 0}, {"do": "tap", "text": "y", "within": 0}], tmp_path)
    assert r == client.FAIL


def test_never_and_screen_numbers(tmp_path):
    page = Page([item("领取")], [item("领了 +80")], values=[{"gold": 0}, {"gold": 80}])
    steps = [{"do": "read", "as": "a"}, {"do": "tap", "text": "领取"}, {"do": "read", "as": "b", "number": {"写的": "领了 +#"}},
             {"do": "check", "why": "没报错", "never": "*还没攒下*", "for": 0},
             {"do": "check", "why": "写多少到多少", "value": "gold", "since": "a", "changed_by": "b.写的"}]
    assert play(page, steps, tmp_path)[0] == client.PASS
    r, log = play(Page([item("还没攒下营业款")]), [steps[3]], tmp_path)
    assert r == client.FAIL and "不该有的" in log[0]["got"]


def test_goto_skips_covered_and_gives_up(tmp_path):
    page = Page([item("出门", over="弹窗"), item("继续")], [item("到了")])
    r, log = play(page, [{"do": "goto", "tap": ["出门", "继续"], "until": "到了", "within": 3, "gap": 0}], tmp_path)
    assert r == client.PASS and "继续" in log[0]["got"] and "出门" not in log[0]["got"]
    r, log = play(Page([item("别的界面")]), [{"do": "goto", "tap": ["继续"], "until": "到了", "within": 30, "idle": 0.3}], tmp_path)
    assert r == client.BLOCK and "别的界面" in log[0]["got"]
    r, log = play(Page([item("领取", over="弹窗")]), [{"do": "tap", "text": "领取", "within": 0.1}], tmp_path)
    assert "盖着 弹窗" in log[0]["got"]


def test_stuck_browser_does_not_stop_the_run(tmp_path, monkeypatch, capsys):
    """内存紧张时浏览器关不掉：说一声就接着走，不能让整轮跟着断（真项目上断过一次）。"""
    import subprocess

    class Stuck:
        pid, returncode = 1, None

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("chrome", timeout)

        def kill(self):
            pass
    monkeypatch.setattr(browser, "run", lambda *a, **k: None)
    b = browser.Browser("chrome")
    b.proc, b.dir = Stuck(), tmp_path / "没有"
    b.__exit__()
    assert "没关掉" in capsys.readouterr().out


def test_repeat_and_last_time(tmp_path):
    rs = lambda *k: [{"result": x} for x in k]
    assert client.merge(rs("通过", "通过")) == "通过" and client.merge(rs("通过", "没过")) == client.SHAKY


PAGE = """<!doctype html><meta charset=utf-8><body style="margin:0">
<button id=go style="position:absolute;left:20px;top:20px;width:100px;height:40px">领取</button>
<button style="position:absolute;left:20px;top:100px;width:100px;height:40px">被挡住</button>
<div id=veil style="position:absolute;left:0;top:90px;width:300px;height:80px;background:#ccc"></div>
<p id=say style="position:absolute;left:200px;top:10px"></p><span style="opacity:0">看不见的</span>
<script>let gold=0; window.__game=()=>gold;
go.onclick=()=>{ say.textContent='领了 +80'; setTimeout(()=>{gold+=GOT},300) }</script>"""


@pytest.mark.skipif(not browser.find_browser(), reason="这台机器没有 Chrome 或 Edge")
def test_real_browser(tmp_path, monkeypatch, capsys):
    root = tmp_path / "ws"
    for v, got in (("好版", "80"), ("坏版", "0")):
        (tmp_path / v).mkdir()
        (tmp_path / v / "index.html").write_text(PAGE.replace("GOT", got), encoding="utf-8")
    (root / "client" / "cases").mkdir(parents=True)
    (root / "qa.config.json").write_text("{}", encoding="utf-8")
    d = root / "reqs" / "R001-领取"
    d.mkdir(parents=True)
    (d / "测试点.md").write_text("| 编号 | 测试点 | 怎么验证 |\n|---|---|---|\n| TP-01 | 点一次到账 | 界面 |\n| TP-02 | 弹窗文案 | 截图 |\n", encoding="utf-8")
    (root / "client" / "values.js").write_text("window.__qaValues = () => ({gold: window.__game()});", encoding="utf-8")
    (root / "client" / "cases" / "C01-领取.json").write_text(json.dumps({"title": "点一次到账", "points": ["R001 TP-01"], "steps": [
        {"do": "read", "as": "a"}, {"do": "tap", "text": "领取"}, {"do": "check", "why": "有提示", "see": "领了 +*"},
        {"do": "check", "why": "到账 80", "value": "gold", "since": "a", "changed_by": 80, "within": 1}]}), encoding="utf-8")
    args = lambda **kw: SimpleNamespace(**{"action": "run", "cases": [], "serve": None, "url": None, "engine": None, "size": None, "browser": None, "version": None,
                                           "repeat": 1, "base": None, "steps": None, "query": None, "wait": 0, "exit_code": True, "ws": str(root), **kw})
    assert client.cmd_client(args(action="set", serve=str(tmp_path / "好版"), engine="dom", size="400x300")) == 0
    assert client.cmd_client(args(version="v1")) == 0
    assert client.cmd_client(args(version="v2", serve=str(tmp_path / "坏版"))) == 1  # 提示照样弹，钱没到账
    text = capsys.readouterr().out
    assert "上次好、这次坏：C01" in text and "还没有的：TP-02" in text
    run = next((root / "client" / "runs").glob("*_v2"))
    rep = (run / "报告.md").read_text(encoding="utf-8")
    assert "上次通过，这次没过" in rep and "0 → 0（变了 0），该变 80" in rep
    assert list(run.glob("C01_1/*没过*.jpg"))[0].read_bytes()[:2] == b"\xff\xd8" and "client/runs/*/*/" in (root / ".gitignore").read_text(encoding="utf-8")
    assert client.cmd_client(args(action="look")) == 0
    text = capsys.readouterr().out
    assert "▷ 被挡住" in text and "盖着：veil" in text and "▶ 领取" in text and "看不见的" not in text


def test_not_a_web_build(tmp_path):
    with pytest.raises(QaError, match="index.html"):
        browser.Serve(tmp_path)
