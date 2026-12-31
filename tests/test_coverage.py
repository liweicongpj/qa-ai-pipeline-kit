"""需求条目：拆条目不漏、对照表解析、没着落的查得出来；导入时没读到的图和文本框里的文字要留下痕迹。"""
import struct
import sys
import types
import zlib

import pytest

import qa_index
from qakit import coverage
from qakit.reqs import parse_points, parse_review
from qakit.steps import normalize_point_ids

REQ = """# 需求：买体力

<!-- 模板说明
不算条目 -->
> 来源：买体力.docx（从原文件转换导入；图片和流程图没有转进来，以原文件为准）

## 背景

## 玩法
- 每次买 1 点体力；过 0 点从第 1 次算（按服务器时间。不看手机时间）
- 价格规则：
  - 第 n 次 = 场费 × 1.5^n，
    向下取整
  - 1.5 倍封顶
- 每天最多 3 次，分别是：
  - 早上
## 每天零点清空购买次数

## 数值

| 档位 | 价格 |
|---|---|
| 1 | 100 |
| 2 | ![价格图](a.png) |

【图没读到：原文件第 1 个图】
【图没读到：原文件第 2 个图】
"""


def texts(items):
    return [x["text"] for x in items]


def test_split_items_keeps_every_rule():
    items = coverage.split_items(REQ)
    t = texts(items)
    assert [x["no"] for x in items] == [f"N{i:02d}" for i in range(1, len(items) + 1)]
    assert "每次买 1 点体力；" in t and "过 0 点从第 1 次算（按服务器时间。不看手机时间）" in t      # 一句一条，括号里不断
    assert "第 n 次 = 场费 × 1.5^n， 向下取整" in t                                            # 折行的接回来
    assert "1.5 倍封顶" in t                                                                 # 1.5 不是列表编号
    assert "价格规则：" not in t and any("价格规则" in x["where"] for x in items)                 # 引出下文的话放进位置
    assert "每天最多 3 次，分别是：" in t                                                      # 带数字的本身就是规则
    assert "每天零点清空购买次数" in t                                                         # 规则写在小标题里
    assert "背景" not in t and not any("模板说明" in x or "来源" in x for x in t)
    assert "档位=1；价格=100" in t and "档位=2" in t
    pics = coverage.unread(items)
    assert len(pics) == 1 and "价格图" in pics[0]["text"] and "第 2 个图" in pics[0]["text"]      # 同一节连着的图并成一条
    line = next(x["line"] for x in items if x["text"] == "1.5 倍封顶")
    assert REQ.splitlines()[line - 1].strip() == "- 1.5 倍封顶"                                # 行号对得上原文


def test_table_without_header_line_keeps_first_row():
    assert texts(coverage.split_items("# Sheet1\n| 规则 | 每天 3 次 |\n| 上限 | 5 |")) == ["规则 | 每天 3 次", "上限 | 5"]
    one = "| 只有一行的版式表 |\n|---|"
    assert texts(coverage.split_items(one)) == ["只有一行的版式表"]


def test_pdf_wrapped_lines_are_joined():
    t = "# 需求：x\n\n> 来源：x.pdf（从原文件转换导入）\n\n每天可以领取三次奖励，超过\n三次以后按钮置灰。\n12\n1、第二条\n"
    assert texts(coverage.split_items(t)) == ["每天可以领取三次奖励，超过三次以后按钮置灰。", "第二条"]


@pytest.mark.parametrize("cell, good, bad", [
    ("TP-01、TP-03", ["TP-01", "TP-03"], []),
    ("TP-01～TP-03", ["TP-01", "TP-02", "TP-03"], []),
    ("TP-02～03", ["TP-02", "TP-03"], []),
    ("TP-01-TP-02", ["TP-01", "TP-02"], []),
    ("1, 2", ["TP-01", "TP-02"], []),
    ("TP-01（上限 100 那条）", ["TP-01"], []),
    ("TP-09", [], ["TP-09"]),
    ("R001-T02", [], ["R001-T02"]),
    ("", [], []),
])
def test_refs(cell, good, bad):
    assert coverage.refs(cell, ["TP-01", "TP-02", "TP-03"]) == (good, bad)


POINTS = "| 编号 | 测试点 | 风险等级 |\n|---|---|---|\n| TP-01 | 甲 | 高 |\n| TP-02 | 乙 | 中 |\n\n"
ITEMS = [{"no": f"N{i:02d}", "line": i, "where": "玩法", "kind": "正文", "text": f"规则{i}"} for i in range(1, 5)]
PIC = {"no": "N05", "line": 9, "where": "界面", "kind": "图片", "text": "【图没读到：原文件第 1 个图】"}


def mapping(*rows):
    return POINTS + "## 需求条目对照\n\n| 条目 | 测试点 | 不测的原因 |\n|---|---|---|\n" + "".join(f"| {r} |\n" for r in rows)


def test_problems_reports_silent_gaps():
    ids = ["TP-01", "TP-02"]
    assert coverage.problems(mapping("N01～N03 | TP-01 | ", "N04 |  | 背景说明"), ITEMS + [PIC], ids) == []   # 图不算 AI 的问题
    assert "没写" in coverage.problems(POINTS, ITEMS, ids)[0]
    p = coverage.problems(mapping("N01 | TP-01 | ", "N02 |  | 无", "N03 | TP-09 | "), ITEMS, ids)
    assert "3 条" in p[0] and all(n in p[0] for n in ("N02", "N03", "N04")) and "TP-09" in p[1]           # 原因写“无”不算
    assert "N44" in coverage.problems(mapping("N01～N04 | TP-01 | ", "N44 | TP-01 | "), ITEMS, ids)[0]


def test_mapping_table_is_not_mistaken_for_points(tmp_path):
    f = tmp_path / "测试点.md"
    f.write_text("| 条目 | 测试点 | 不测的原因 |\n|---|---|---|\n| N01 | TP-01 |  |\n\n" + POINTS, encoding="utf-8")
    assert [p["no"] for p in parse_points(f)] == ["TP-01", "TP-02"]


def review(rows, added=""):
    sec = coverage.review_section(ITEMS + [PIC], mapping("N01 | TP-01 | ", "N02 | TP-01、TP-02 | ", "N03 |  | 背景 | ", "N05 |  | AI 猜的原因"), ["TP-01", "TP-02"])
    return ("| 编号 | 测试点 | 结论 | 否决原因 | 修改后的内容 |\n|---|---|---|---|---|\n" + "".join(f"| {r} |\n" for r in rows) +
            f"\n{sec}\n\n## 审核时补充的测试点\n- {added}\n")


def gaps(text, tmp_path, **kw):
    f = tmp_path / "审核.md"
    f.write_text(text, encoding="utf-8")
    rows, meta = parse_review(f)
    return coverage.review_gaps(text, rows, meta["added"], **kw)


def test_review_section_puts_open_items_first_and_needs_human_for_pictures():
    lines = [x for x in review([]).splitlines() if x.startswith("| N")]
    assert [x[2:5] for x in lines] == ["N04", "N05", "N01", "N02", "N03"]
    assert "AI 猜的原因" not in review([])


def test_review_gaps(tmp_path):
    both = ["TP-01 | 甲 | 采纳 |  | ", "TP-02 | 乙 | 采纳 |  | "]
    assert gaps(review(both), tmp_path) == ["N04", "N05"]
    assert gaps(review(both, "补一条规则 4 的（N04）"), tmp_path) == ["N05"]
    assert gaps(review(both, "补一条（N040）"), tmp_path) == ["N04", "N05"]
    filled = review(both, "补（N04）").replace("第 1 个图】 |  |  |", "第 1 个图】 |  | 示意图 |")
    assert gaps(filled, tmp_path) == []
    rejected = ["TP-01 | 甲 | 否决 | 太笼统 | ", "TP-02 | 乙 | 采纳 |  | "]
    assert any(g.startswith("N01（对应的测试点 TP-01") for g in gaps(review(rejected), tmp_path))         # 唯一的测试点被否决
    assert not any(g.startswith(("N01", "N02")) for g in gaps(review([rejected[0].replace("太笼统", "重复"), rejected[1]]), tmp_path))
    assert gaps(POINTS, tmp_path) is None                                                          # 以前的审核表没有对照：没法查，不拦


def test_thin_items_flags_items_that_lost_some_points(tmp_path):
    def thin(*rows):
        f = tmp_path / "审核.md"
        f.write_text(review(rows), encoding="utf-8")
        return coverage.thin_items(f.read_text(encoding="utf-8"), parse_review(f)[0])
    keep = "TP-01 | 甲 | 采纳 |  | "
    assert thin(keep, "TP-02 | 乙 | 否决 | 太笼统 | ") == ["N02：否决了 TP-02，只剩 TP-01"]
    assert thin(keep, "TP-02 | 乙 | 否决 | 重复 | ") == [] and thin(keep, "TP-02 | 乙 | 采纳 |  | ") == []


def test_change_can_point_to_existing_final_points(tmp_path):
    text = review(["1 | 甲 | 采纳 |  | "]).replace("规则4 |  |  |", "规则4 | T03 |  |").replace("第 1 个图】 |  |  |", "第 1 个图】 | T04 |  |")
    left = gaps(text, tmp_path, change=True, voided={"T04"})
    assert "N05" in left and "N04" not in left                                                     # T04 这次作废了，不算测到


def test_change_items(tmp_path):
    class W:
        def req_dir(self, rid):
            return tmp_path
    (tmp_path / "旧需求.md").write_text("- 每天 3 次\n- 上限 5 个\n- 不变的\n", encoding="utf-8")
    (tmp_path / "需求.md").write_text("- 不变的\n- 每天 4 次\n", encoding="utf-8")
    got = [(x["no"], x["text"]) for x in coverage.change_items(W(), "R001", tmp_path)]
    assert got == [("N02", "每天 4 次"), ("D01", "（原文删掉了）每天 3 次"), ("D02", "（原文删掉了）上限 5 个")]


@pytest.mark.parametrize("a, b", [("1", "2"), ("A01", "A02")])
def test_normalize_point_ids_also_updates_mapping(a, b):
    body = mapping(f"N01 | {a}、{b} | ", f"N02 | {b} | 第 1 条").replace("TP-01 | 甲", f"{a} | 甲").replace("TP-02 | 乙", f"{b} | 乙")
    got, n = normalize_point_ids(body)
    assert n == 2 and "| N01 | TP-01、TP-02 |" in got.replace("  ", " ") and "第 1 条" in got


def png():
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\0")) + chunk(b"IEND", b"")


def test_docx_pictures_and_text_boxes(tmp_path):
    docx = pytest.importorskip("docx")
    from docx.oxml import parse_xml
    (tmp_path / "a.png").write_bytes(png())
    d = docx.Document()
    d.add_heading("玩法", 1)
    d.add_paragraph("每天 3 次")
    d.add_picture(str(tmp_path / "a.png"))
    ns = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:v="urn:schemas-microsoft-com:vml" '
          'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"')
    box = "<w:txbxContent><w:p><w:r><w:t>次数用完后</w:t></w:r><w:r><w:t>按钮置灰</w:t></w:r></w:p></w:txbxContent>"
    d.element.body.insert(2, parse_xml(f'<w:p {ns}><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>{box}</w:drawing></mc:Choice>'
                                       f'<mc:Fallback><w:pict><v:shape>{box}</v:shape></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>'))
    d.element.body.insert(3, parse_xml(f'<w:p {ns}><w:r><w:t>上限</w:t></w:r><w:ins w:id="1" w:author="a"><w:r><w:t>改成 5 个</w:t></w:r></w:ins></w:p>'))
    cell = d.add_table(1, 1).cell(0, 0)
    cell.text = "外层"
    cell.add_table(1, 1).cell(0, 0).text = "套在里面的规则"
    f = tmp_path / "a.docx"
    d.save(f)
    text = qa_index.doc_text(f, marks=True)
    assert text.count("【图没读到") == 2                                   # 图片一个、流程图一个（兼容副本不重复数）
    for s in ("次数用完后按钮置灰", "上限改成 5 个", "套在里面的规则"):
        assert text.count(s) == 1, s
    assert text.index("每天 3 次") < text.index("【图没读到")
    plain = qa_index.doc_text(f)                                         # 建索引用的输出不变
    assert "没读到" not in plain and "按钮置灰" not in plain


def test_xlsx_charts_comments_and_wps_pictures(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from openpyxl.chart import BarChart
    from openpyxl.comments import Comment
    wb = openpyxl.Workbook()
    sh = wb.active
    sh.title = "规则"
    sh.append(["每天 3 次", '_DISPIMG("ID_1",1)'])
    sh["A1"].comment = Comment("跨天按服务器时间", "策划")
    only = wb.create_sheet("流程图")                                       # 整张 Sheet 只有图：以前直接跳过，看不出来
    only.add_chart(BarChart(), "B5")
    f = tmp_path / "a.xlsx"
    wb.save(f)
    text = qa_index.doc_text(f, marks=True)
    assert "“规则”里有 1 个图，在第 1 行附近" in text and "DISPIMG" not in text
    assert "单元格 A1 的批注" in text and "跨天按服务器时间" in text
    assert "“流程图”里有 1 个图，在第 5 行附近" in text
    plain = qa_index.doc_text(f)
    assert "没读到" not in plain and "批注" not in plain and "流程图" not in plain


def test_html_pictures(tmp_path):
    f = tmp_path / "a.html"
    f.write_text('<p>规则一<img src="a.png" alt="流程"><img src="i.png" width="16" height="16"></p>', encoding="utf-8")
    assert qa_index.doc_text(f, marks=True).count("【图没读到") == 1 and "流程" in qa_index.doc_text(f, marks=True)
    assert "没读到" not in qa_index.doc_text(f)


def test_pdf_scanned_page_and_repeated_logo(tmp_path, monkeypatch):
    class Obj(dict):
        def __init__(self, idnum=None, **kw):
            super().__init__({"/" + k: v for k, v in kw.items()})
            self.idnum = idnum

        def get_object(self):
            return self

    logo = Obj(7, Subtype="/Image")

    class Page(Obj):
        def __init__(self, text, **pics):
            super().__init__(Resources=Obj(XObject=Obj(Logo=logo, **pics)))
            self.text = text

        def extract_text(self):
            return self.text

    pages = [Page("第一页的规则"), Page("第二页的规则"), Page("第三页的规则", Pic=Obj(9, Subtype="/Image")), Page(" ")]
    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=lambda p: types.SimpleNamespace(pages=pages)))
    text = qa_index.doc_text(tmp_path / "a.pdf", marks=True)
    assert "第 1 页有 1 个图" in text and "第 2 页有" not in text and "第 3 页有 1 个图" in text and "第 4 页没有读出文字" in text
    assert "没读到" not in qa_index.doc_text(tmp_path / "a.pdf")
