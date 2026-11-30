"""2026-11 加的几样：需求澄清（待确认表）、长需求分段检索、配置表名识别、测试点编号统一、否定说法、模块名斜杠。"""
from qakit import clarify
from qakit.corpus import split_query, tables_in_text
from qakit.steps import normalize_point_ids
from qakit.wiki import split_negated

TABLE = """<!-- 生成 -->

| 编号 | 类型 | 问题 | 为什么要问 | 依据 | 可选答案 | AI 建议 | 阻塞 | 结论 |
|---|---|---|---|---|---|---|---|---|
| Q01 | 冲突 | 鱼护上限指哪一档？ | 不定就没法判爆护线对不对 | economy/gear.keepnet | A. 当前用的那档 B. 当级能买到的最高档 C. 含强化 | B | 是 |  |
| Q02 | 缺口 | 加时后爆护线怎么算 | 影响边界 | economy/burst | A. 按时长折算 B. 不变 | A | 否 | B |

## 说明
共 2 个问题。
"""


def test_parse_and_state_helpers():
    rows = clarify.parse(TABLE)
    assert [r["no"] for r in rows] == ["Q01", "Q02"]
    assert clarify.blocking(rows[0]) and not clarify.answered(rows[0])
    assert clarify.answered(rows[1]) and not clarify.blocking(rows[1])
    assert clarify.problems(TABLE) == []
    assert clarify.problems("没有需要确认的问题：需求写得很清楚") == []
    assert clarify.problems("随便写点什么") and clarify.problems(TABLE.replace("| 是 |", "| 可能 |"))


def test_normalize_carries_human_answers_and_clears_ai_answers():
    old = clarify.parse(TABLE.replace("| B | 是 |  |", "| B | 是 | B |"))     # 人以前答了 Q01
    new = TABLE.replace("鱼护上限指哪一档？", "鱼护上限指哪一档")                    # 模型重抄时标点变了
    text, rows, carried = clarify.normalize(new, old)
    assert rows[0]["answer"] == "B" and carried >= 1
    assert rows[1]["answer"] == "B"                                              # Q02 以前也答过
    text2, rows2, _ = clarify.normalize(TABLE, [])                               # 没有人答过：模型填的结论清空
    assert rows2[1]["answer"] == "" and "## 说明" in text2


def test_pick_option_expands_letter():
    opts = "A. 当前用的那档 B. 当级能买到的最高档 C. 含强化"
    assert clarify._pick_option(opts, "B") == "当级能买到的最高档"
    assert clarify._pick_option(opts, "按最高档，不算强化") == ""


def test_split_query_covers_long_requirements():
    short = "# 需求\n\n买鱼竿要口碑"
    assert split_query(short) == [short]
    long = "\n".join(f"# Sheet{i}\n" + f"规则{i}，" * 300 for i in range(6))         # 像多 Sheet 的 Excel
    parts = split_query(long)
    assert len(parts) >= 3 and all(len(p) <= 3000 for p in parts)
    assert any("规则5" in p for p in parts), "最后一个 Sheet 也要参与检索"


def test_tables_in_text_full_and_short_names():
    names = ["economy/gear.rod", "economy/gear.keepnet", "economy/burst", "gameplay/feel.classes"]
    text = "门槛放 gear.rod 的新字段；鱼护见 economy/gear.keepnet，爆护线 economy/burst"
    assert tables_in_text(names, text) == ["economy/gear.rod", "economy/gear.keepnet", "economy/burst"]


def test_normalize_point_ids():
    body = ("| 编号 | 测试点 | 风险等级 | 类型 | 依据 | 怎么验证 |\n|---|---|---|---|---|---|\n"
            "| A01 | 起拍价 10 斤 | 高 | 边界 | x | y |\n| A02 | 见 A01 的边界 | 中 | 异常 | x | y |\n\n"
            "## 需要和策划确认的问题\n- A02 要不要做\n")
    out, n = normalize_point_ids(body)
    assert n == 2 and "| TP-01 | 起拍价 10 斤" in out and "见 TP-01 的边界" in out and "- TP-02 要不要做" in out
    digits = body.replace("A01", "1").replace("A02", "2")
    out2, _ = normalize_point_ids(digits)
    assert "起拍价 10 斤" in out2 and "| TP-01 |" in out2                          # 纯数字编号不去碰正文里的数
    ok = body.replace("A01", "TP-01").replace("A02", "TP-02")
    assert normalize_point_ids(ok) == (ok, 0)


def test_split_negated():
    text = "# 需求\n\n## 规则\n- 只限制鱼竿，浮漂、饵料、鱼护不变\n- 名鱼不能上架\n\n## 不做的\n\n- 不做跨服\n- 拍卖行\n"
    keep, neg = split_negated(text)
    assert "鱼护" not in keep and "鱼护" in neg
    assert "名鱼不能上架" in keep                                                   # “不能”是规则本身，不算否定
    assert "拍卖行" in neg                                                          # “不做的”整节


def test_wiki_check_rejects_slash_module_names(tmp_path):
    from qakit import wiki

    class W:
        root = tmp_path
        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw"
        reqs = tmp_path / "reqs"
        cfg = {}

        def wiki_pages(self):
            return sorted(p for p in self.wiki.rglob("*.md"))

        def modules(self):
            d = self.wiki / "modules"
            return sorted(p.stem for p in d.glob("*.md"))

    w = W()
    (w.wiki / "modules" / "装备（竿").mkdir(parents=True)
    (w.wiki / "modules" / "装备（竿" / "漂).md").write_text("# x\n来源：a\n", encoding="utf-8")
    (w.wiki / "模块清单.md").write_text("| 模块 | 上级模块 | 别名 | 说明 |\n|---|---|---|---|\n| 装备（竿/漂） | 成长 |  |  |\n", encoding="utf-8")
    (w.wiki / "index.md").write_text("# 目录\n- 模块清单.md\n- modules/装备（竿/漂）.md\n", encoding="utf-8")
    probs, _ = wiki.wiki_check(w)
    assert any("带斜杠" in p for p in probs) and any("子文件夹" in p for p in probs)


def test_section_ok_handles_parentheses_on_both_sides():
    from qakit.wiki import _section_ok
    title = "01_玩法 > 01 玩法与系统设计 > 2. 一场钓鱼（3 分钟）的操作"
    assert _section_ok("§2 一场钓鱼（3 分钟）的操作", title)
    assert _section_ok("一场钓鱼的操作", title)
    assert _section_ok("§4.5", "19_回村 > 4. 主城 > 4.5 气泡")
    assert not _section_ok("§3 钓场", title)


def test_ensure_index_adds_missing_pages(tmp_path):
    from qakit.wiki import ensure_index

    class W:
        wiki = tmp_path / "wiki"

        def wiki_pages(self):
            return sorted(self.wiki.rglob("*.md"))

    w = W()
    (w.wiki / "modules").mkdir(parents=True)
    (w.wiki / "index.md").write_text("# 目录\n- modules/甲.md：甲\n", encoding="utf-8")
    (w.wiki / "modules" / "甲.md").write_text("# 甲\n", encoding="utf-8")
    (w.wiki / "modules" / "乙.md").write_text("# 乙模块\n来源：x\n", encoding="utf-8")
    assert ensure_index(w) == ["modules/乙.md"]
    assert "modules/乙.md：乙模块" in (w.wiki / "index.md").read_text(encoding="utf-8")
    assert ensure_index(w) == []


def test_state_save_merges_concurrent_writers(tmp_path):
    """两个命令同时开着同一个工作区、各改各的需求：后保存的不能把先保存的盖掉；拿着的 meta 存过以后接着改也不丢。"""
    import json
    from qakit.workspace import Ws
    (tmp_path / "qa.config.json").write_text(json.dumps({"project": "x"}), encoding="utf-8")
    a, b = Ws(tmp_path), Ws(tmp_path)
    ma = a.req_meta("R001")
    ma["title"] = "甲"
    b.req_meta("R002")["title"] = "乙"
    a.save()
    b.save()
    ma["model"] = "m"          # 存过以后接着改同一个 meta
    a.save()
    s = json.loads((tmp_path / ".qa" / "state.json").read_text(encoding="utf-8"))
    assert s["reqs"]["R001"] == {"title": "甲", "model": "m"} and s["reqs"]["R002"]["title"] == "乙"
    b.state["autotest"]["runs"].append({"dir": "autotest/runs/2", "time": "2", "failed": []})
    b.save()
    a.state["autotest"]["runs"].append({"dir": "autotest/runs/1", "time": "1", "failed": []})
    a.save()
    s = json.loads((tmp_path / ".qa" / "state.json").read_text(encoding="utf-8"))
    assert [r["dir"] for r in s["autotest"]["runs"]] == ["autotest/runs/1", "autotest/runs/2"]


def test_doc_digest_keeps_toc_and_infra_sections(tmp_path):
    from qakit.steps import doc_digest

    class W:
        root = tmp_path

        def rel(self, p):
            return p.name

    text = "# 接口文档\n\n" + "".join(f"## {i}. 接口{i}\n" + "说明。" * 2000 + "\n" for i in range(1, 8)) + "## 6.4 造鱼获的办法\n用 gen_session_log。\n"
    p = tmp_path / "接口文档.md"
    p.write_text(text, encoding="utf-8")
    out = doc_digest(W(), p, "接口3 说明", 9000)
    assert "### 全部小节" in out and "6.4 造鱼获的办法" in out and "gen_session_log" in out
    assert len(out) < 12000 and "没放进来" in out


def test_check_test_files_flags_fake_ids_and_bad_xfail(tmp_path):
    from qakit.steps import check_test_files

    class W:
        root = tmp_path
        cfg = {"targets": {"default": {}}}

        def req_dirs(self):
            return [tmp_path / "reqs" / "R001-x"]

        def api_files(self, t):
            return [tmp_path / "api.md"]

        def rel(self, p):
            return p.name

    d = tmp_path / "reqs" / "R001-x"
    d.mkdir(parents=True)
    (d / "最终测试点.md").write_text("| 编号 | 测试点 |\n|---|---|\n| T01 | 甲 |\n| T02 | 乙 |\n", encoding="utf-8")
    f = tmp_path / "test_a.py"
    f.write_text('import pytest\n\ndef test_ok():\n    """R001-T01"""\n    assert 1\n\ndef test_fake():\n    """R002-T03"""\n    assert 1\n\n'
                 '@pytest.mark.xfail(strict=True, reason="已知缺陷 T11")\ndef test_x():\n    """R001-T02"""\n    assert 0\n\n'
                 '@pytest.mark.xfail(strict=True, reason="等实现：R001 Q03")\ndef test_y():\n    """R001-T02"""\n    assert 0\n\n'
                 '@pytest.mark.skip(reason="等接口")\ndef test_z():\n    """R001-T01"""\n', encoding="utf-8")
    probs, notes = check_test_files(W(), [f])
    assert any("R002-T03" in p for p in probs) and any("test_x" in p for p in probs)
    assert not any("test_y" in p for p in probs) and any("等接口" in n for n in notes)
