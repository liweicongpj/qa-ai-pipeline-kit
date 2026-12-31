"""按单测试：补丁解析、从 Git / SVN 取改动、Excel 按行比、依据要指回改动。
Git 用临时仓库真跑；SVN 这里是按 svn 命令的输出格式写的替身（本机不一定装了 svn）。"""
import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from qakit import coverage, ticket
from qakit.common import QaError

GIT_DIFF = """diff --git a/src/pay.ts b/src/pay.ts
index 1..2 100644
--- a/src/pay.ts
+++ b/src/pay.ts
@@ -10,3 +10,4 @@ export function buyStamina(st) {
-  st.gold -= 1;
--- 这是删掉的 SQL 注释
+  st.gold -= price;
+  st.n += 1;
diff --git a/配置/鱼 种.csv b/配置/鱼 种.csv
new file mode 100644
--- /dev/null
+++ b/配置/鱼 种.csv
@@ -0,0 +1 @@
+1,鲫鱼
diff --git a/b/a/old.ts b/b/a/old.ts
deleted file mode 100644
--- a/b/a/old.ts
+++ /dev/null
@@ -1 +0,0 @@
-x
diff --git a/a.png b/a.png
index 1..2 100644
Binary files a/a.png and b/a.png differ
diff --git a/x.ts b/y.ts
similarity index 100%
rename from x.ts
rename to y.ts
"""

SVN_DIFF = """Index: src/pay.lua
===================================================================
--- src/pay.lua\t(版本 4)
+++ src/pay.lua\t(版本 5)
@@ -1,2 +1,2 @@
-gold = 1
+gold = 2
Index: cfg/item.xlsx
===================================================================
无法显示: 文件标记为二进制类型。
svn:mime-type = application/octet-stream
"""


def test_parse_git_diff():
    f = {x["path"]: x for x in ticket.parse_diff(GIT_DIFF)}
    assert list(f) == ["src/pay.ts", "配置/鱼 种.csv", "b/a/old.ts", "a.png", "y.ts"]
    assert [x["status"] for x in f.values()] == ["改", "加", "删", "改", "改名"]
    assert (f["src/pay.ts"]["add"], f["src/pay.ts"]["del"]) == (2, 2) and f["src/pay.ts"]["funcs"] == ["export function buyStamina(st) {"]
    assert f["a.png"]["binary"] and not f["y.ts"]["binary"]


def test_parse_svn_and_plain_patch():
    a, b = ticket.parse_diff(SVN_DIFF.replace("\n", "\r\n"))
    assert (a["path"], a["add"], a["del"], a["binary"]) == ("src/pay.lua", 1, 1, False)
    assert (b["path"], b["binary"]) == ("cfg/item.xlsx", True)
    p = ticket.parse_diff("--- a/x.py\t2026\n+++ b/x.py\t2026\n@@ -1 +1 @@\n-1\n+2\n--- old/y.py\n+++ new/y.py\n@@ -1 +1 @@\n-1\n+2\n")
    assert [x["path"] for x in p] == ["x.py", "new/y.py"]


def test_decode_mixed_encodings():
    assert ticket.decode("-名字=鲫鱼\n".encode("gbk") + "+名字=鲤鱼\n".encode()) == "-名字=鲫鱼\n+名字=鲤鱼\n"


@pytest.mark.parametrize("text, tid, hit", [
    ("修复 #123 扣错金币", "#123", True), ("修复 #1234", "#123", False), ("BUG-12: x", "bug-12", True), ("DEBUG-12", "BUG-12", False),
    ("单子123修好", "123", True), ("改成 5123 金", "123", False)])
def test_has_id(text, tid, hit):
    assert ticket.has_id(text, tid) is hit


def test_rev_list_and_svn_span():
    assert ticket.rev_list("r12，v1.2..v1.3 HEAD~1") == ["r12", "v1.2..v1.3", "HEAD~1"]
    for bad in ("--output=x", "a;b", "-1"):
        with pytest.raises(QaError):
            ticket.rev_list(bad)
    assert (ticket.svn_span("r120"), ticket.svn_span("120:r125"), ticket.svn_span("abc")) == ((119, 120), (120, 125), None)


def xlsx(rows, extra=None) -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    wb.active.title = "道具"
    for r in rows:
        wb.active.append(r)
    if extra:
        wb.create_sheet(extra).append(["新表"])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_sheet_diff_lists_changed_rows():
    text = ticket.sheet_diff(xlsx([["id", "price"], [1, 100], [2, 200], [2, 200]]), xlsx([["id", "price"], [1, 150], [2, 200]], "活动"), ".xlsx")
    lines = text.splitlines()
    assert "-| 1 | 100 |" in lines and "+| 1 | 150 |" in lines and " | id | price |" in lines
    assert lines.count("-| 2 | 200 |") == 1                    # 重复的行删掉一条也看得出来
    assert "Sheet 活动（新加的 Sheet）" in text


@pytest.fixture
def repo(tmp_path):
    top = tmp_path / "game"
    top.mkdir()

    def g(*a):
        return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *a], cwd=top, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def commit(msg, files):
        for name, data in files.items():
            p = top / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data if isinstance(data, bytes) else data.encode())
        g("add", "-A")
        g("commit", "-q", "-m", msg)
        return g("rev-parse", "--short", "HEAD")
    g("init", "-q", "-b", "main")
    commit("初始", {"server/pay.ts": "a\n", "cfg/item.xlsx": xlsx([["id"], [1]]), "docs/x.md": "1\n"})
    return SimpleNamespace(top=top, g=g, commit=commit)


def ws_for(*paths):
    return SimpleNamespace(access="source", cfg={"source_paths": [str(p) for p in paths]})


def test_git_collect(repo):
    c1 = repo.commit("BUG-7 扣错金币\n\nCo-Authored-By: x <x@y>", {"server/pay.ts": "b\n", "docs/x.md": "2\n"})
    repo.commit("BUG-77 别的单子", {"server/other.ts": "x\n"})
    c3 = repo.commit("补修 bug-7", {"server/pay.ts": "b\nc\n", "cfg/item.xlsx": xlsx([["id"], [2]])})
    got = ticket.collect(ws_for(repo.top), [], "BUG-7")
    assert [r["rev"] for r in got["revs"]] == [c1, c3] and got["revs"][0]["msg"] == "BUG-7 扣错金币"
    f = {x["path"]: x for x in got["files"]}
    assert set(f) == {"server/pay.ts", "docs/x.md", "cfg/item.xlsx"} and not got["warn"]
    assert f["server/pay.ts"]["revs"] == [c1, c3] and f["server/pay.ts"]["add"] == 2          # 两次提交改同一个文件：合成一条
    assert "+| 2 |" in f["cfg/item.xlsx"]["body"] and not f["cfg/item.xlsx"]["binary"]
    # 只登记了子文件夹：路径相对它写，外面改了几个要说
    got = ticket.collect(ws_for(repo.top / "server"), [c1])
    assert [x["path"] for x in got["files"]] == ["pay.ts"] and "1 个改动的文件不在" in got["warn"][0]
    got = ticket.collect(ws_for(repo.top / "server", repo.top / "docs"), [c1])
    assert sorted(x["path"] for x in got["files"]) == ["docs/x.md", "server/pay.ts"] and not got["warn"]
    # 一段范围
    got = ticket.collect(ws_for(repo.top), [f"{c1}..{c3}"])
    assert len(got["revs"]) == 2 and {x["path"] for x in got["files"]} == {"server/pay.ts", "server/other.ts", "cfg/item.xlsx"}
    with pytest.raises(QaError, match="找不到修订"):
        ticket.collect(ws_for(repo.top), ["deadbeef"])
    with pytest.raises(QaError, match="没找到单号"):
        ticket.collect(ws_for(repo.top), [], "BUG-9")


def test_git_change_not_in_checked_out_code_warns(repo):
    repo.g("checkout", "-q", "-b", "fix")
    c = repo.commit("修", {"server/pay.ts": "z\n"})
    repo.g("checkout", "-q", "main")
    assert "没有" in ticket.collect(ws_for(repo.top), [c])["warn"][0]


def test_git_merge_and_root_commit(repo):
    root = repo.g("rev-list", "--max-parents=0", "HEAD")
    assert len(ticket.collect(ws_for(repo.top), [root])["files"]) == 3
    repo.g("checkout", "-q", "-b", "fix")
    repo.commit("修", {"server/pay.ts": "z\n"})
    repo.g("checkout", "-q", "main")
    repo.commit("别的", {"docs/x.md": "9\n"})
    repo.g("merge", "-q", "--no-ff", "fix", "-m", "合并")
    assert [x["path"] for x in ticket.collect(ws_for(repo.top), ["HEAD"])["files"]] == ["server/pay.ts"]


@pytest.fixture
def svn(tmp_path, monkeypatch):
    wc = tmp_path / "server"
    (wc / ".svn").mkdir(parents=True)
    calls = []
    log = ('<?xml version="1.0"?><log><logentry revision="5"><author>a</author><date>2026-12-01T00:00:00Z</date><paths>'
           '<path action="M" kind="file">/trunk/服务/src/pay.lua</path><path action="M" kind="file">/trunk/服务/cfg/item.xlsx</path>'
           '<path action="A" kind="file">/trunk/服务/only_prop.txt</path><path action="M" kind="dir">/trunk/服务/src</path>'
           '<path action="M" kind="file">/trunk/client/a.lua</path></paths><msg>#12 扣错金币</msg></logentry></log>').encode()

    def fake(cmd, cwd):
        calls.append(cmd)
        assert cmd[0] == "svn" and "--non-interactive" in cmd
        what = cmd[1]
        if what == "info":
            return 0, ('<info><entry kind="dir" path="." revision="4"><url>http://s/repo/trunk/%E6%9C%8D%E5%8A%A1</url>'
                       '<repository><root>http://s/repo</root></repository></entry></info>').encode(), ""
        if what == "log":
            if any(x.endswith("@99") for x in cmd):
                return 1, b"", "svn: E160006: No such revision 99"
            return 0, log if any(x in ("5:5", "--search") for x in cmd) else b"<log></log>", ""
        if what == "diff":
            return 0, SVN_DIFF.encode("gbk"), ""
        if what == "cat":
            return 0, xlsx([["id"], [1]]) if cmd[-1].endswith("@4") else xlsx([["id"], [3]]), ""
        raise AssertionError(cmd)
    monkeypatch.setattr(ticket, "execute", fake)
    return SimpleNamespace(wc=wc, calls=calls)


def test_svn_collect(svn):
    got = ticket.collect(ws_for(svn.wc), ["r5"])
    f = {x["path"]: x for x in got["files"]}
    assert list(f) == ["src/pay.lua", "cfg/item.xlsx", "only_prop.txt"] and f["only_prop.txt"]["status"] == "加"
    assert "+| 3 |" in f["cfg/item.xlsx"]["body"] and got["revs"][0]["msg"] == "#12 扣错金币"
    assert "工作副本是 r4" in got["warn"][0] and "1 个改动的文件不在" in got["warn"][1]
    assert not {c[1] for c in svn.calls} & {"update", "up", "commit", "ci", "checkout"}          # 只读
    assert [r["rev"] for r in ticket.collect(ws_for(svn.wc), [], "#12")["revs"]] == ["r5"]
    for rev in ("r3", "99"):                                                                   # 没改到这个文件夹的、还没有的修订
        with pytest.raises(QaError, match="找不到修订"):
            ticket.collect(ws_for(svn.wc), [rev])


def test_svn_missing_command_says_what_to_do(monkeypatch, tmp_path):
    monkeypatch.setattr(ticket.shutil, "which", lambda x: None)
    with pytest.raises(QaError, match="--diff"):
        ticket.execute(["svn", "info"], tmp_path)


def test_patch_file(tmp_path):
    p = tmp_path / "a.patch"
    p.write_bytes(SVN_DIFF.encode("utf-16"))                                                   # PowerShell 的 > 存成 UTF-16
    assert [x["path"] for x in ticket.from_patch(p)["files"]] == ["src/pay.lua", "cfg/item.xlsx"]
    p.write_text("随便写的", encoding="utf-8")
    with pytest.raises(QaError):
        ticket.from_patch(p)


def test_basis_must_point_to_change():
    items = [{"no": "C01", "kind": "改动", "text": "a", "where": "代码改动", "line": 0}, {"no": "N01", "kind": "正文", "text": "b", "where": "", "line": 1}]
    rows = [{"no": "TP-01", "basis": "C01 pay.ts"}, {"no": "TP-02", "basis": "wiki/x.md"}, {"no": "TP-03", "basis": "C09"}, {"no": "TP-04", "basis": "N01"}]
    assert "TP-02、TP-03" in coverage.basis_problems(rows, items)[0] and "TP-04" not in coverage.basis_problems(rows, items)[0]
    assert coverage.basis_problems(rows, items[1:]) == []                                      # 普通需求不查


def test_suggest_modules_knows_parts_of_joined_names(tmp_path):
    from qakit.wiki import suggest_modules
    from qakit.workspace import Ws
    (tmp_path / "qa.config.json").write_text("{}", encoding="utf-8")
    d = tmp_path / "wiki" / "modules"
    d.mkdir(parents=True)
    (d / "签到与营业款.md").write_text("# 签到与营业款\n每天签到\n", encoding="utf-8")
    (d / "广告领奖.md").write_text("# 广告领奖\n新手第一笔领取，看广告领\n", encoding="utf-8")
    (d / "结算与金币.md").write_text("# 结算与金币\n", encoding="utf-8")
    got = [m for m, _, _ in suggest_modules(Ws(tmp_path), "新手第一笔营业款领取，开局 80 金币")]
    assert got[0] == "签到与营业款" and "结算与金币" not in got
