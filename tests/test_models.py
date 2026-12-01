"""模型接入和“每一步直接调模型”的细粒度测试：文件块拆分和越权拦截、工具调用的多轮消息格式、临时故障标记。

OpenAI 兼容接口用本机起的假服务测（不花钱、不联网）；Claude 用假的 SDK 测循环逻辑（真 SDK 没装时也能跑）。
"""
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import qa_models
from qakit import steps


# ── 文件块 ──

class RootOnly:
    def __init__(self, root: Path):
        self.root = root.resolve()


def test_parse_blocks_keeps_allowed_and_blocks_others(tmp_path):
    ws = RootOnly(tmp_path)
    text = ("前面的话\n===== 文件：wiki/modules/商城.md =====\n# 商城\n来源：x\n===== 文件结束 =====\n"
            "===== 文件：reqs/R001-x/需求.md =====\n偷改\n===== 文件结束 =====\n"
            "===== 文件：../外面.md =====\n越界\n===== 文件结束 =====\n"
            "===== 文件：wiki/log.md =====\n框架自己记\n===== 文件结束 =====\n## 给人看的说明\n改了商城")
    blocks, probs, note = steps.parse_blocks(ws, text, ["wiki/*.md"], ["wiki/log.md"])
    assert blocks == [("wiki/modules/商城.md", "# 商城\n来源：x\n")]
    assert len(probs) == 3 and any("reqs/R001-x" in p for p in probs) and any("工作区以外" in p for p in probs)
    assert "改了商城" in note and "===== 文件" not in note


def test_parse_blocks_reports_missing_format(tmp_path):
    blocks, probs, _ = steps.parse_blocks(RootOnly(tmp_path), "直接写了正文，没有文件块", ["wiki/*.md"], [])
    assert not blocks and probs and "没找到文件块" in probs[0]


# ── 改表块：共用表只写要加、要改的行 ──

COUPLING_PAGE = ("# 耦合关系\n\n来源：x\n\n| 共用的数值或状态 | 耦合方式 | 约束 |\n|---|---|---|\n"
                 "| 金币 | 共用数值 | 不能为负 |\n| 体力 | 共用数值 | 上限 100 |\n\n表后面的说明\n")


def test_rows_block_replaces_by_key_and_appends(tmp_path):
    (tmp_path / "wiki" / "modules").mkdir(parents=True)
    (tmp_path / "wiki" / "耦合关系.md").write_text(COUPLING_PAGE, encoding="utf-8")
    text = ("===== 文件：wiki/modules/商城.md =====\n# 商城\n===== 文件结束 =====\n"
            "===== 改表：wiki/耦合关系.md =====\n| 共用的数值或状态 | 耦合方式 | 约束 |\n|---|---|---|\n"
            "| **金币** | 共用数值 | 不能为负；R001 起还要封顶 |\n| 爆护线 | 共用数值 + 代码调用 | 严格小于鱼护 |\n| 体力 | 共用数值 | 上限 100 |\n"
            "===== 改表结束 =====\n## 给人看的说明\n补了爆护线")
    blocks, probs, note = steps.parse_blocks(RootOnly(tmp_path), text, ["wiki/*.md"], ["wiki/log.md"])
    assert not probs and note == "补了爆护线"
    page = dict(blocks)["wiki/耦合关系.md"]
    lines = page.splitlines()
    # 金币那行原地替换（加粗不影响认行），体力没变，爆护线加在表尾、表后面的说明原样保留
    assert lines[6] == "| **金币** | 共用数值 | 不能为负；R001 起还要封顶 |" and lines[7] == "| 体力 | 共用数值 | 上限 100 |"
    assert lines[8] == "| 爆护线 | 共用数值 + 代码调用 | 严格小于鱼护 |" and page.endswith("表后面的说明\n")
    assert page.count("| 共用的数值或状态 |") == 1 and "# 商城\n" in dict(blocks)["wiki/modules/商城.md"]


def test_rows_block_problems_and_three_cell_key(tmp_path):
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "耦合关系.md").write_text(COUPLING_PAGE, encoding="utf-8")
    (tmp_path / "wiki" / "过时资料.md").write_text(
        "# 过时资料\n\n| 资料 | 章节 | 过时的原文 | 被什么替代 | 现行规则在哪 | 日期 |\n|---|---|---|---|---|---|\n"
        "| 设计.md | §2 | 鱼护 12 斤起 | R001 | 爆护.md | 11-28 |\n", encoding="utf-8")
    ws = RootOnly(tmp_path)
    text = ("===== 改表：wiki/耦合关系.md =====\n| 金币 | 少一格 |\n===== 改表结束 =====\n"
            "===== 改表：wiki/modules/商城.md =====\n| a | b |\n===== 改表结束 =====\n"
            "===== 改表：wiki/配置关联.md =====\n| a | b | c | d | 待确认 | x |\n===== 文件结束 =====\n"
            "===== 改表：wiki/过时资料.md =====\n| 设计.md | §2 | 鱼护 12 斤起 | R001、R002 | 爆护.md | 11-30 |\n"
            "| 设计.md | §2 | 爆护线 29 斤 | R001 | 爆护.md | 11-30 |\n===== 改表结束 =====\n")
    blocks, probs, _ = steps.parse_blocks(ws, text, ["wiki/*.md"], [])
    assert any("“金币”这行有 2 格，表头有 3 格" in p for p in probs)
    assert any("只能用在这几张共用表" in p for p in probs) and any("还没有 wiki/配置关联.md" in p for p in probs)
    old = dict(blocks)["wiki/过时资料.md"].splitlines()
    # 过时资料按前三格认行：同一节同一句替换，同一节另一句是新的一行
    assert old[-2] == "| 设计.md | §2 | 鱼护 12 斤起 | R001、R002 | 爆护.md | 11-30 |" and old[-1].startswith("| 设计.md | §2 | 爆护线 29 斤")
    assert "wiki/耦合关系.md" not in dict(blocks)


def test_rows_block_on_top_of_full_block_and_nothing_changed(tmp_path):
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "耦合关系.md").write_text(COUPLING_PAGE, encoding="utf-8")
    ws = RootOnly(tmp_path)
    full = COUPLING_PAGE.replace("| 体力 | 共用数值 | 上限 100 |\n", "")  # 整份写时删了体力
    text = (f"===== 文件：wiki/耦合关系.md =====\n{full}===== 文件结束 =====\n"
            "===== 改表：wiki/耦合关系.md =====\n| 鱼护 | 共用数值 | 基础 jin |\n===== 改表结束 =====\n")
    blocks, probs, _ = steps.parse_blocks(ws, text, ["wiki/*.md"], [])
    page = dict(blocks)["wiki/耦合关系.md"]
    assert not probs and "体力" not in page and "| 鱼护 | 共用数值 | 基础 jin |" in page and len(blocks) == 1
    # 改表块里的行和现有的一样：没有要写的文件，也不算“没找到文件块”
    same = "===== 改表：wiki/耦合关系.md =====\n| 金币 | 共用数值 | 不能为负 |\n===== 改表结束 =====\n"
    assert steps.parse_blocks(ws, same, ["wiki/*.md"], [])[:2] == ([], [])


def test_new_obsolete_row_failing_check_is_dropped_and_old_rows_stay(tmp_path, monkeypatch):
    # 沙盒实测：模型把原文的直引号抄成弯引号，检查不过；它改的正是认行的“过时的原文”，改好的行加成新行，错行一直留着
    from qakit.common import md_tables
    (tmp_path / "wiki").mkdir()
    page = tmp_path / "wiki" / "过时资料.md"
    page.write_text("# 过时资料\n\n| 资料 | 章节 | 过时的原文 | 被什么替代 | 现行规则在哪 | 日期 |\n|---|---|---|---|---|---|\n"
                    "| 设计.md | §2 | 鱼护 12 斤起 | R001 | 爆护.md | 11-28 |\n\n表后面的说明\n", encoding="utf-8")
    ws = RootOnly(tmp_path)
    before = {"keys": steps.shared_keys(ws)}
    bad_row = "| 设计.md | §4.2 | 钓满即“爆护！” | R001 | 爆护.md | 11-30 |"
    blocks, probs, _ = steps.parse_blocks(ws, f"===== 改表：wiki/过时资料.md =====\n{bad_row}\n===== 改表结束 =====\n", ["wiki/*.md"], [])
    page.write_text(dict(blocks)["wiki/过时资料.md"], encoding="utf-8")
    # 假装两行都对不上原文：以前就有的（人审过的）那行不能撤，只撤这一步新加的
    fake = lambda _ws: [({"cells": c}, f"wiki/过时资料.md：找不到“{c[2]}”") for c in md_tables(page.read_text(encoding="utf-8"))[0][1:]]
    monkeypatch.setattr(steps, "obsolete_bad_rows", fake)
    probs = steps.drop_bad_new_rows(ws, before)
    text = page.read_text(encoding="utf-8")
    assert len(probs) == 1 and "撤掉" in probs[0] and "钓满即“爆护！”" in probs[0] and "改表" in probs[0]
    assert "钓满即“爆护！”" not in text and "| 设计.md | §2 | 鱼护 12 斤起 |" in text and text.endswith("表后面的说明\n")
    # 下一轮模型改好重新加：表里只有改好的那一行
    good = "| 设计.md | §4.2 | 钓满即\"爆护！\" | R001 | 爆护.md | 11-30 |"
    blocks, _, _ = steps.parse_blocks(ws, f"===== 改表：wiki/过时资料.md =====\n{good}\n===== 改表结束 =====\n", ["wiki/*.md"], [])
    assert dict(blocks)["wiki/过时资料.md"].count("§4.2") == 1
    # 文件不存在时（第一次整理）所有行都算新加的；没有 keys（不是整理知识库的步骤）就什么都不撤
    assert steps.shared_keys(RootOnly(tmp_path / "空"))["wiki/过时资料.md"] == set()
    assert steps.drop_bad_new_rows(ws, {}) == []


def test_wiki_todo_refs_must_point_to_the_right_page(tmp_path):
    # 沙盒实测：清单写“见 wiki/modules/放鱼与鱼护.md 待确认‘Q09 入护总重与代码现状的差异’”，那条其实在爆护页
    (tmp_path / "wiki" / "modules").mkdir(parents=True)
    (tmp_path / "wiki" / "modules" / "爆护.md").write_text(
        "# 爆护\n\n## 待确认\n\n- 至少留 1 斤怎么判？\n- Q09“入护总重”与代码现状的差异？只有 net2 场按入护判\n\n## 别的\n\n- 不算\n", encoding="utf-8")
    (tmp_path / "wiki" / "modules" / "放鱼与鱼护.md").write_text("# 放鱼与鱼护\n\n## 待确认\n\n- 跨天怎么处理\n", encoding="utf-8")
    ws = RootOnly(tmp_path)
    ok = ("见 wiki/modules/爆护.md 待确认第 2 条；wiki/modules/爆护.md 待确认“Q09 入护总重与代码现状的差异”；"
          "wiki/modules/爆护.md 的待确认第 1 条")
    assert steps.bad_wiki_refs(ws, ok) == []
    bad = ("见 wiki/modules/放鱼与鱼护.md 待确认“Q09 入护总重与代码现状的差异”；wiki/modules/爆护.md 待确认第 3 条；"
           "wiki/modules/没有这页.md 待确认第 1 条；只写“见待确认第 5 条”的不在这里查")
    probs = steps.bad_wiki_refs(ws, bad)
    assert len(probs) == 3 and "放鱼与鱼护.md 里没有待确认" in probs[0] and "只有 2 条，没有第 3 条" in probs[1] and "不存在" in probs[2]


def test_note_drops_unfinished_file_block(tmp_path):
    # 输出被截断：最后一个文件块没有结束行，那半截内容不该显示成“模型的说明”
    text = ("## 给人看的说明\n\n写了清单\n\n===== 文件：wiki/a.md =====\nx\n===== 文件结束 =====\n"
            "===== 文件：autotest/组合因素.md =====\n| 因素 | 取值 |\n| 钓场 | p0")
    blocks, _, note = steps.parse_blocks(RootOnly(tmp_path), text, ["wiki/*.md", "autotest/*.md"], [])
    assert [r for r, _ in blocks] == ["wiki/a.md"] and note == "写了清单"


def test_note_collapses_blank_lines_left_by_blocks(tmp_path):
    text = "核对完成。\n\n===== 文件：wiki/a.md =====\nx\n===== 文件结束 =====\n\n\n  \n\n## 给人看的说明\n\n改了 a"
    note = steps.parse_blocks(RootOnly(tmp_path), text, ["wiki/*.md"], [])[2]
    assert "\n\n\n" not in note and note.startswith("核对完成。\n\n")


def test_output_rules_mention_rows_block_only_for_shared_tables():
    assert "===== 改表：" in steps.output_rules(["wiki/*.md"], ["wiki/log.md"])
    assert "改表" not in steps.output_rules(["autotest/用例清单.md"], [])


# ── read_file：知识页不截断，全文已在提示词里的不重复给 ──

def test_read_file_gives_whole_wiki_page_and_skips_what_prompt_has(tmp_path):
    (tmp_path / "wiki").mkdir()
    (tmp_path / "reqs").mkdir()
    big = "| 行 | 约束 |\n" + "".join(f"| 第{i}行 | 约束{i} |\n" for i in range(600))
    (tmp_path / "wiki" / "耦合关系.md").write_text(big, encoding="utf-8")
    (tmp_path / "reqs" / "长.md").write_text("字" * 9000, encoding="utf-8")
    ws = type("W", (), {"root": tmp_path, "access": "blackbox", "cfg": {}})()
    run = steps.tool_runner(ws, 3000)
    assert run("read_file", {"path": "wiki/耦合关系.md"}).strip() == big.strip()  # 以前截到 tool_chars，耦合表读不全
    assert "后面还有" in run("read_file", {"path": "reqs/长.md"})  # 别的文件照旧按 tool_chars 截
    small = steps.tool_runner(ws, 3000, page_limit=3000)  # 本地小模型：知识页也按它的 tool_chars
    assert "后面还有" in small("read_file", {"path": "wiki/耦合关系.md"})
    dup = steps.tool_runner(ws, 3000, prompt=f"# 资料\n===== wiki/耦合关系.md =====\n{big}\n")
    r = dup("read_file", {"path": "wiki/耦合关系.md"})
    assert "已经原样放在提示词里" in r and "改表" in r and len(r) < 300


# ── OpenAI 兼容接口：本机假服务 ──

class FakeOpenAI(BaseHTTPRequestHandler):
    bodies: list = []
    mode = "once"  # once：第一次要求调工具，第二次给结果；always：一直要求调工具；down：服务端出错

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        FakeOpenAI.bodies.append(body)
        if FakeOpenAI.mode == "down":
            self.send_response(503)
            self.end_headers()
            self.wfile.write("忙".encode("utf-8"))
            return
        has_tool_result = any(m["role"] == "tool" for m in body["messages"])
        if FakeOpenAI.mode == "always" or not has_tool_result:
            msg = {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{len(FakeOpenAI.bodies)}", "type": "function", "function": {"name": "search", "arguments": json.dumps({"query": "鱼竿"}, ensure_ascii=False)}}]}
            finish = "tool_calls"
        else:
            tool_text = next(m["content"] for m in body["messages"] if m["role"] == "tool")
            msg, finish = {"role": "assistant", "content": f"最终结果，查到：{tool_text}"}, "stop"
        data = {"model": "假模型", "choices": [{"message": msg, "finish_reason": finish}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve(mode):
    FakeOpenAI.bodies, FakeOpenAI.mode = [], mode
    srv = HTTPServer(("127.0.0.1", 0), FakeOpenAI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, {"provider": "openai", "model": "假模型", "base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}


TOOL = [{"name": "search", "description": "检索", "schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}]


def test_openai_tool_round_trip():
    srv, m = serve("once")
    seen = []
    try:
        r = qa_models.call(m, "系统", "问题", tools=TOOL, run_tool=lambda n, a: seen.append((n, a)) or "鱼竿 3 档，价格见 gear.rod")
    finally:
        srv.shutdown()
    assert r.ok and "鱼竿 3 档" in r.text, r
    assert seen == [("search", {"query": "鱼竿"})]
    second = FakeOpenAI.bodies[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["id"] == "c1"
    assert second[-1] == {"role": "tool", "tool_call_id": "c1", "content": "鱼竿 3 档，价格见 gear.rod"}
    assert FakeOpenAI.bodies[0]["tools"][0]["function"]["name"] == "search"
    assert r.input_tokens == 200 and r.output_tokens == 20 and r.extra["tool_calls"][0]["name"] == "search"


def test_openai_stops_calling_tools_at_max_turns():
    srv, m = serve("always")
    try:
        r = qa_models.call(m, "系统", "问题", tools=TOOL, run_tool=lambda n, a: "结果", max_turns=2)
    finally:
        srv.shutdown()
    assert len(FakeOpenAI.bodies) == 3
    assert "tool_choice" not in FakeOpenAI.bodies[0] and FakeOpenAI.bodies[2]["tool_choice"] == "none"
    assert len(r.extra["tool_calls"]) == 2
    # 最后一轮前追加一句“别再查了，直接给结果”：DeepSeek 实测光禁止调工具会把工具调用当文字写进结果
    assert FakeOpenAI.bodies[2]["messages"][-1] == {"role": "user", "content": qa_models.LAST_TURN}
    assert all(m.get("content") != qa_models.LAST_TURN for m in FakeOpenAI.bodies[1]["messages"])


def test_server_error_is_transient():
    srv, m = serve("down")
    try:
        r = qa_models.call(m, "系统", "问题")
    finally:
        srv.shutdown()
    assert not r.ok and r.extra.get("transient") and "503" in r.error


def test_tool_error_goes_back_to_model():
    srv, m = serve("once")
    try:
        r = qa_models.call(m, "系统", "问题", tools=TOOL, run_tool=lambda n, a: 1 / 0)
    finally:
        srv.shutdown()
    assert r.ok and "工具出错：ZeroDivisionError" in r.text


# ── Claude：假的 SDK，测多轮循环 ──

def fake_anthropic(monkeypatch, replies):
    calls = []
    mod = types.ModuleType("anthropic")
    for name in ("AuthenticationError", "RateLimitError", "APIStatusError", "APIConnectionError"):
        setattr(mod, name, type(name, (Exception,), {}))

    class Stream:
        def __init__(self, kw):
            self.kw = kw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            calls.append(self.kw)
            return replies[len(calls) - 1]

    class Messages:
        def stream(self, **kw):
            return Stream({**kw, "messages": list(kw["messages"])})

    class Client:
        def __init__(self, **kw):
            self.messages = Messages()
            self.beta = types.SimpleNamespace(messages=Messages())

    mod.Anthropic = Client
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    return calls


def msg(stop, blocks):
    usage = types.SimpleNamespace(input_tokens=50, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return types.SimpleNamespace(stop_reason=stop, content=blocks, usage=usage, model="claude-假")


def test_anthropic_tool_round_trip(monkeypatch):
    use = types.SimpleNamespace(type="tool_use", id="tu1", name="cfg_show", input={"table": "物品表", "where": ["id=101"]})
    calls = fake_anthropic(monkeypatch, [msg("tool_use", [use]), msg("end_turn", [types.SimpleNamespace(type="text", text="品质：紫")])])
    r = qa_models.call({"provider": "anthropic", "model": "claude-假"}, "系统", "查商城物品的品质", tools=TOOL,
                       run_tool=lambda n, a: f"{n} {a['table']} 一行：quality=4")
    assert r.ok and r.text == "品质：紫" and r.input_tokens == 100
    assert calls[0]["tools"][0]["input_schema"]["required"] == ["query"] and "tool_choice" not in calls[0]
    second = calls[1]["messages"]
    assert second[1] == {"role": "assistant", "content": [use]}
    assert second[2]["content"][0] == {"type": "tool_result", "tool_use_id": "tu1", "content": "cfg_show 物品表 一行：quality=4"}


def test_anthropic_last_turn_forbids_tools(monkeypatch):
    use = types.SimpleNamespace(type="tool_use", id="t", name="search", input={"query": "x"})
    calls = fake_anthropic(monkeypatch, [msg("tool_use", [use]), msg("end_turn", [types.SimpleNamespace(type="text", text="好")])])
    r = qa_models.call({"provider": "anthropic"}, "系统", "问题", tools=TOOL, run_tool=lambda n, a: "结果", max_turns=1)
    assert r.ok and calls[1]["tool_choice"] == {"type": "none"}
    assert calls[1]["messages"][-1]["content"][-1] == {"type": "text", "text": qa_models.LAST_TURN}


# ── 假模型（自检用） ──

def test_mock_replies_errors_and_tools():
    m = {"provider": "mock", "seed": "单测", "errors": {"x-step": ["transient"]}, "replies": {"x-step": ["第一次：{{tool:0}}", "第二次"]},
         "tool_calls": {"x-step": [{"name": "search", "args": {"query": "q"}}]}}
    r1 = qa_models.call(m, "（任务代号：x-step）", "u", tools=TOOL, run_tool=lambda n, a: "命中一行\n第二行")
    r2 = qa_models.call(m, "（任务代号：x-step）", "u", tools=TOOL, run_tool=lambda n, a: "命中一行")
    r3 = qa_models.call(m, "（任务代号：x-step）", "u")
    assert not r1.ok and r1.extra["transient"]
    assert r2.ok and r2.text == "第一次：命中一行"
    assert r3.text == "第二次"


# ── 防止卡住、转圈 ──

def test_deadline_passed_makes_next_turn_final():
    import time as _t
    srv, m = serve("always")  # 模型一直要求调工具
    try:
        r = qa_models.call(m, "系统", "问题", tools=TOOL, run_tool=lambda n, a: "结果", max_turns=10, deadline=_t.monotonic() - 1)
    finally:
        srv.shutdown()
    # 时间已经过了：查一次以后马上提醒、下一轮不许再调工具，不会把 10 轮都用完
    assert len(FakeOpenAI.bodies) == 2 and FakeOpenAI.bodies[1]["tool_choice"] == "none"
    assert FakeOpenAI.bodies[1]["messages"][-1]["content"] == qa_models.LAST_TURN and len(r.extra["tool_calls"]) == 1


def test_same_tool_call_twice_gets_a_reminder(tmp_path):
    from qakit import steps
    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "a.md").write_text("内容", encoding="utf-8")
    ws = type("W", (), {"root": tmp_path, "access": "blackbox", "cfg": {}})()
    run = steps.tool_runner(ws, 5000)
    assert run("read_file", {"path": "wiki/a.md"}) == "内容"
    assert "前面已经查过" in run("read_file", {"path": "wiki/a.md"})


def test_hook_inside_hook_stops_after_two_levels(tmp_path, monkeypatch, capsys):
    from qakit import workspace
    ws = type("W", (), {"root": tmp_path, "cfg": {"hooks": {"after_gen": "echo 跑了"}}})()
    monkeypatch.setenv("QA_HOOK_DEPTH", "2")
    workspace.run_hook(ws, "after_gen")
    assert "没触发" in capsys.readouterr().out
    monkeypatch.setenv("QA_HOOK_DEPTH", "0")
    workspace.run_hook(ws, "after_gen")
    assert "退出码 0" in capsys.readouterr().out


# ── 提交时不带没审的知识库改动 ──

def test_git_commit_leaves_unreviewed_wiki_for_wiki_commit(tmp_path, capsys):
    import subprocess
    from qakit import workspace

    def git(*a):
        return subprocess.run(["git", "-c", "core.quotepath=false", *a], cwd=tmp_path, capture_output=True, text=True, encoding="utf-8")
    (tmp_path / "wiki").mkdir()
    (tmp_path / ".qa").mkdir()
    (tmp_path / "wiki" / "爆护.md").write_text("旧规则\n", encoding="utf-8")
    (tmp_path / "reqs.md").write_text("R001\n", encoding="utf-8")
    git("init", "-q")
    git("config", "user.email", "qa@localhost")
    git("config", "user.name", "qa")
    ws = type("W", (), {"root": tmp_path, "cfg": {}})()
    assert workspace.git_commit(ws, "建立", wiki=True)
    (tmp_path / "wiki" / "爆护.md").write_text("AI 改的新规则，还没审\n", encoding="utf-8")
    (tmp_path / "wiki" / "新页.md").write_text("新页\n", encoding="utf-8")
    (tmp_path / "reqs.md").write_text("R001 定稿\n", encoding="utf-8")
    git("add", "wiki/爆护.md")  # 人自己 git add 过也不带上
    assert workspace.git_commit(ws, "需求定稿")
    assert git("show", "--name-only", "--format=", "HEAD").stdout.split() == ["reqs.md"]
    assert "2 个没审的改动" in capsys.readouterr().out
    assert sorted(workspace.wiki_pending(ws)) == ["wiki/新页.md", "wiki/爆护.md"]
    assert not workspace.git_commit(ws, "什么都没改")  # 只有 wiki 改动：不提交，返回 False
    assert workspace.git_commit(ws, "知识库：并入 R001", wiki=True)
    assert not workspace.wiki_pending(ws) and "新规则" in git("show", "HEAD:wiki/爆护.md").stdout
