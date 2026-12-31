"""按单测试：一张工单（或一次提交）→ 取出关联的代码改动 → 出只针对这次改动的测试点。

- 改动从登记的代码文件夹里取（Git、SVN 都行，只读，不更新、不提交）；没有代码权限的，用开发或 TortoiseSVN 导出的补丁文件（--diff）
- 单子按需求的流程走（R00X）：审核表、定稿、手工执行、接口用例都一样。多出来的是 改动.md（修订和文件清单）和 改动/C01.diff（每个文件的具体改动）
- 每个改动的文件是一条“条目”（C01……），和需求条目一样要有测试点或写明不测的原因；每条测试点的依据要能指回某个条目
- Excel 配置表版本库里是二进制，看不到改了什么：框架取出前后两版，按行比出加了、删了哪些行
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import quote, unquote

import qa_index

from .common import QaError, out, qa_cmd, read, render, sha256, write
from .workspace import Ws, ws_from_args
from .ingest import redact_text
from .wiki import normalize_modules, print_module_suggestions
from . import coverage
from .reqs import new_req, show_items

FILE, DIR = coverage.CHANGE_FILE, coverage.CHANGE_DIR
PROMPT_CHARS = 40000    # 提示词里最多放多少字的具体改动
MAX_FOUND = 20          # 按单号搜到的修订超过这么多，多半是单号太短撞上了别的
SVN_SEARCH = 5000       # 按单号搜 SVN 时往回看多少个修订
NOISE = re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Cargo\.lock|composer\.lock|go\.sum)$|\.(meta|map)$|\.min\.(js|css)$", re.I)
TRAILER = re.compile(r"^(co-authored-by|signed-off-by|reviewed-by|change-id|cc)\s*:.*$", re.I | re.M)


# ───────────────────────── 跑版本库命令 ─────────────────────────

def decode(data: bytes) -> str:
    """改动里可能混着几种编码（老项目的代码、配置常是 GBK）：一行一行认，先 UTF-8 再 GB18030。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    res = []
    for line in data.split(b"\n"):
        for enc in ("utf-8", "gb18030"):
            try:
                res.append(line.decode(enc))
                break
            except UnicodeDecodeError:
                continue
        else:
            res.append(line.decode("utf-8", errors="replace"))
    return "\n".join(res)


def execute(cmd: list[str], cwd: Path) -> tuple[int, bytes, str]:
    exe = shutil.which(cmd[0])
    if not exe:
        raise QaError("没找到 svn 命令。TortoiseSVN 要在安装时勾上 command line client tools；"
                      "不想装就让开发（或用 TortoiseSVN 的“创建补丁”）导出补丁文件，用 --diff 补丁文件 代替 --rev" if cmd[0] == "svn"
                      else f"没找到 {cmd[0]} 命令")
    try:
        r = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, timeout=180)
    except subprocess.TimeoutExpired as e:
        raise QaError(f"{cmd[0]} {cmd[1]} 等了 3 分钟没有结果（网络或服务器问题？）") from e
    return r.returncode, r.stdout, decode(r.stderr).strip()


# ───────────────────────── 补丁 → 每个文件的改动 ─────────────────────────

def _diff_path(line: str) -> str:
    """“+++ b/路径\\t(revision 5)” → 路径；/dev/null 返回空。"""
    p = line[4:].split("\t")[0].strip().strip('"')
    return "" if p == "/dev/null" else p


def parse_diff(text: str) -> list[dict]:
    """git diff、svn diff、普通补丁 → [{path, status, add, del, binary, funcs, body}]，一个文件一条。"""
    text = text.replace("\r\n", "\n")
    kind = "git" if re.search(r"^diff --git ", text, re.M) else "svn" if re.search(r"^Index: ", text, re.M) else "plain"
    starts = {"git": r"^diff --git ", "svn": r"^Index: ", "plain": r"^--- [^\n]*\n\+\+\+ "}[kind]
    marks = [m.start() for m in re.finditer(starts, text, re.M)]
    files = []
    for a, b in zip(marks, marks[1:] + [len(text)]):
        body = text[a:b].rstrip("\n")
        head, _, rest = body.partition("\n@@")
        old = next((_diff_path(x) for x in head.splitlines() if x.startswith("--- ")), None)
        new = next((_diff_path(x) for x in head.splitlines() if x.startswith("+++ ")), None)
        status = "改"
        if kind == "svn":
            path = head.splitlines()[0][len("Index: "):].strip()
            if re.search(r"^--- .*\((nonexistent|不存在的|revision 0|版本 0|修订版 0)\)", head, re.M):
                status = "加"
            elif re.search(r"^\+\+\+ .*\((nonexistent|不存在的)\)", head, re.M):
                status = "删"
        elif kind == "git":
            first = head.splitlines()[0][len("diff --git "):]
            moved = re.search(r"^rename to (.+)$", head, re.M)
            half = first[:(len(first) - 1) // 2]  # 没有 +++ 行的（二进制、只改名）：“a/路径 b/路径”两半一样长
            path = (moved.group(1).strip().strip('"') if moved else new.removeprefix("b/") if new else (old or half.strip('"')).removeprefix("a/"))
            status = ("改名" if moved else "加" if re.search(r"^new file mode", head, re.M) else "删" if re.search(r"^deleted file mode", head, re.M) else "改")
        else:
            path = new or old or ""
            if re.match(r"a/", old or "a/") and re.match(r"b/", new or "b/"):
                path = path[2:]
            status = "加" if old == "" else "删" if new == "" else "改"
        hunks = ("@@" + rest).splitlines() if rest else []
        funcs = [m.group(1).strip() for x in hunks if (m := re.match(r"@@ [^@]*@@ ?(.*)$", x))]
        files.append({"path": path.replace("\\", "/"), "status": status, "binary": not hunks and status != "改名" and bool(re.search(r"[Bb]inary|二进制|mime-type", body)),
                      "add": sum(x.startswith("+") for x in hunks), "del": sum(x.startswith("-") for x in hunks),
                      "funcs": [f[:60] for f in dict.fromkeys(funcs) if f], "body": body})
    return files


def sheet_diff(old: bytes | None, new: bytes | None, ext: str) -> str:
    """两版 Excel 按行比：每个 Sheet 列出前三行（表头）和加了、删了的行。改一格 = 删旧行 + 加新行。"""
    def rows(data: bytes | None) -> dict[str, list[str]]:
        if not data:
            return {}
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / f"a{ext}"
            p.write_bytes(data)
            text = qa_index.xlsx_to_md(p)
        res: dict[str, list[str]] = {}
        name = ""
        for line in text.splitlines():
            if line.startswith("# "):
                name = line[2:]
                res[name] = []
            elif line.strip():
                res.setdefault(name, []).append(line)
        return res
    a, b = rows(old), rows(new)
    parts = []
    for name in dict.fromkeys([*b, *a]):
        x, y = a.get(name, []), b.get(name, [])
        gone, came = Counter(x) - Counter(y), Counter(y) - Counter(x)
        minus = [r for r in x if gone[r] > 0 and not gone.subtract([r])]
        plus = [r for r in y if came[r] > 0 and not came.subtract([r])]
        if minus or plus or (name in a) != (name in b):
            note = "（新加的 Sheet）" if name not in a else "（删掉的 Sheet）" if name not in b else ""
            parts.append("\n".join([f"@@ Sheet {name}{note} @@"] + [f" {r}" for r in (y or x)[:3]] + [f"-{r}" for r in minus] + [f"+{r}" for r in plus]))
    return "\n".join(parts)


def with_sheets(f: dict, get) -> dict:
    """二进制的 Excel：换成按行比出来的改动。get("old"/"new") 取那一版的内容，取不到返回 None。"""
    ext = Path(f["path"]).suffix.lower()
    if not f["binary"] or ext not in (".xlsx", ".xlsm"):
        return f
    try:
        old, new = get("old"), get("new")
        if old is None and new is None:
            return f
        text = sheet_diff(old, new, ext)
    except Exception as e:  # noqa: BLE001  没装 openpyxl、文件加密或损坏：照样列出这个文件，写明看不到
        return {**f, "body": f"{f['body']}\n（没能比出改了哪些行：{str(e)[:120]}）"}
    lines = text.splitlines()
    return {**f, "binary": False, "body": text or "（单元格内容没变，只改了格式、公式缓存或图片）", "add": sum(x.startswith("+") for x in lines),
            "del": sum(x.startswith("-") for x in lines), "funcs": [f"Sheet {m}" for m in re.findall(r"^@@ Sheet (.+?) @@$", text, re.M)]}


# ───────────────────────── Git ─────────────────────────

GIT = ["git", "-c", "core.quotepath=false"]
DIFF_OPTS = ["--no-color", "--no-ext-diff", "--no-textconv", "-M", "--src-prefix=a/", "--dst-prefix=b/"]


def git_out(top: Path, *args: str) -> str | None:
    rc, data, _ = execute([*GIT, *args], top)
    return decode(data) if rc == 0 else None


def git_has(repo: dict, rev: str) -> bool:
    ends = re.split(r"\.{2,3}", rev) if ".." in rev else [rev]
    return all(git_out(repo["top"], "rev-parse", "--verify", "-q", f"{e or 'HEAD'}^{{commit}}") is not None for e in ends)


def git_search(repo: dict, tid: str) -> list[str]:
    text = git_out(repo["top"], "log", "--branches", "--remotes", "--tags", "HEAD", "--reverse", "--fixed-strings", "-i", f"--grep={tid}",
                   "--format=%h%x00%B%x01") or ""
    found = []
    for rec in text.split("\x01"):
        h, _, msg = rec.strip().partition("\x00")
        if h and has_id(msg, tid):
            found.append(h)
    return found


def git_take(repo: dict, rev: str) -> dict:
    top, specs = repo["top"], repo["specs"]
    rng = ".." in rev
    log = git_out(top, "log", "-200" if rng else "-1", "--reverse" if rng else "--no-walk", "--format=%h%x00%as%x00%B%x01", rev, "--") or ""
    revs = []
    for rec in log.split("\x01"):
        h, _, more = rec.strip().partition("\x00")
        if h:
            day, _, msg = more.partition("\x00")
            revs.append({"rev": h, "date": day, "msg": clean_msg(msg)})
    base = ["diff", *DIFF_OPTS, rev] if rng else ["show", "--format=", "-m", "--first-parent", *DIFF_OPTS, rev]
    text = git_out(top, *base, "--", *specs)
    if text is None:
        raise QaError(f"{top}：取不到 {rev} 的改动")
    names = set((git_out(top, *base[:-1], "--name-only", rev, "--") or "").split("\n")) - {""}
    if rng:
        a, b = re.split(r"\.{2,3}", rev)
        ends = (a or "HEAD", b or "HEAD")
        if "..." in rev:
            ends = ((git_out(top, "merge-base", *ends) or "").strip(), ends[1])
    else:
        ends = (f"{rev}^", rev)

    def blob(f, which):
        rc, data, _ = execute([*GIT, "show", f"{ends[which == 'new']}:{f['path']}"], top)
        return data if rc == 0 else None
    files = [with_sheets(f, lambda w, f=f: blob(f, w)) for f in parse_diff(text)]
    warn = []
    tip = ends[1]
    if execute([*GIT, "merge-base", "--is-ancestor", tip, "HEAD"], top)[0] != 0:
        branch = (git_out(top, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
        warn.append(f"代码文件夹 {top.name} 现在的代码（{branch}）里没有 {rev} 这次改动：读到的代码是改动前的或别的分支的。先切到、更新到包含它的版本再出测试点")
    outside = len(names - {f["path"] for f in files})
    for f in files:
        f["path"] = shown_path(repo, f["path"])
    return {"revs": revs, "files": files, "warn": warn, "outside": outside}


def shown_path(repo: dict, path: str) -> str:
    """仓库里的路径 → 相对登记的代码文件夹的路径（和查代码工具用的写法一样）；登记了几个文件夹的带上文件夹名。"""
    full = (repo["top"] / path)
    for r in sorted(repo["roots"], key=lambda r: -len(r.parts)):
        if r == full or r in full.parents:
            rel = full.relative_to(r).as_posix()
            return f"{r.name}/{rel}" if repo["many"] else rel
    return path


# ───────────────────────── SVN ─────────────────────────

def svn_xml(repo_dir: Path, *args: str) -> ET.Element:
    rc, data, err = execute(["svn", *args[:1], "--xml", "--non-interactive", *args[1:]], repo_dir)
    if rc != 0:
        raise QaError(f"svn {args[0]} 失败：{err[:300]}" + ("。登录过期的话，先在你自己的终端里跑一次 svn log -l 1 登录" if re.search(r"E170001|E215004|uthoriz|uthentic|认证", err) else ""))
    return ET.fromstring(data)


def svn_entries(repo: dict, *args: str) -> list[dict]:
    res = []
    for e in svn_xml(repo["top"], "log", *args).iter("logentry"):
        res.append({"n": int(e.get("revision")), "date": (e.findtext("date") or "")[:10], "msg": clean_msg(e.findtext("msg") or ""),
                    "paths": [(p.text or "", p.get("action") or "M") for p in e.iter("path") if p.get("kind") != "dir"]})
    return res


def svn_search(repo: dict, tid: str) -> list[str]:
    hit = [e for e in svn_entries(repo, "-l", str(SVN_SEARCH), "--search", f"*{tid}*", f"{repo['url']}@HEAD") if has_id(e["msg"], tid)]
    return [f"r{e['n']}" for e in sorted(hit, key=lambda e: e["n"])]


def svn_span(rev: str) -> tuple[int, int] | None:
    """r120 → (119, 120)；120:125 → (120, 125)，和 svn diff -r 一样，是 120 以后到 125 的改动。"""
    m = re.fullmatch(r"r?(\d+)(?::r?(\d+))?", rev, re.I)
    if not m:
        return None
    a, b = int(m.group(1)), m.group(2)
    return (a, int(b)) if b else (a - 1, a)


def svn_log(repo: dict, rev: str) -> list[dict]:
    a, b = svn_span(rev)
    return sorted(svn_entries(repo, "-v", "-r", f"{a + 1}:{b}", f"{repo['url']}@{b}"), key=lambda e: e["n"])


def svn_has(repo: dict, rev: str) -> bool:
    if not svn_span(rev):
        return False
    try:
        return bool(svn_log(repo, rev))
    except QaError as e:
        if re.search(r"E160006|E195012|E160013|E200009|No such revision|没有(此|这个)?(版本|修订)", str(e)):  # 没有这个修订，或那时还没有这个文件夹
            return False
        raise


def svn_take(repo: dict, rev: str) -> dict:
    a, b = svn_span(rev)
    log = svn_log(repo, rev)
    rc, data, err = execute(["svn", "diff", "--non-interactive", "-r", f"{a}:{b}", f"{repo['url']}@{b}"], repo["top"])
    if rc != 0:
        raise QaError(f"svn diff 失败：{err[:300]}")
    files = parse_diff(decode(data))
    prefix = unquote(repo["url"][len(repo["root"]):]).rstrip("/") + "/"
    acts = {p[len(prefix):]: act for e in log for p, act in e["paths"] if p.startswith(prefix)}
    for f in files:  # 加、删以修订记录为准：svn diff 头里的说明跟着系统语言走
        f["status"] = {"A": "加", "D": "删"}.get(acts.get(f["path"], "M"), "改")
    have, outside = {f["path"] for f in files}, 0
    for e in log:  # 以修订记录里的文件清单为准补齐：svn diff 里没有的（比如只改了属性）也要列出来
        for p, act in e["paths"]:
            if not p.startswith(prefix):
                outside += 1
            elif p[len(prefix):] not in have and not any(h.startswith(p[len(prefix):] + "/") for h in have):  # 老服务器不标类型，文件夹跳过
                have.add(p[len(prefix):])
                files.append({"path": p[len(prefix):], "status": {"A": "加", "D": "删"}.get(act, "改"), "binary": False, "add": 0, "del": 0,
                              "funcs": [], "body": "（svn diff 里没有这个文件的内容改动：可能只改了属性，或者改完又改回去了）"})

    def blob(f, which):
        n = b if which == "new" else a
        rc, data, _ = execute(["svn", "cat", "--non-interactive", f"{repo['url']}/{quote(f['path'])}@{n}"], repo["top"])
        return data if rc == 0 else None
    files = [with_sheets(f, lambda w, f=f: blob(f, w)) for f in files]
    warn = []
    if repo["rev"] < b:
        warn.append(f"代码文件夹 {repo['top'].name} 的工作副本是 r{repo['rev']}，比改动 r{b} 旧：读到的代码不含这次改动。先自己 svn update 再出测试点")
    if repo["many"]:
        for f in files:
            f["path"] = f"{repo['top'].name}/{f['path']}"
    return {"revs": [{"rev": f"r{e['n']}", "date": e["date"], "msg": e["msg"]} for e in log], "files": files, "warn": warn, "outside": outside}


# ───────────────────────── 汇总 ─────────────────────────

def clean_msg(msg: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", TRAILER.sub("", msg)).strip()[:3000]


def has_id(text: str, tid: str) -> bool:
    """提交说明里有没有这个单号：#12 不能撞上 #123，BUG-12 不能撞上 DEBUG-12。"""
    left = r"(?<!\d)" if tid[:1].isdigit() else r"(?<![A-Za-z0-9])"
    return bool(re.search(left + re.escape(tid) + r"(?!\d)", text, re.I))


def repos(ws: Ws) -> list[dict]:
    if ws.access != "source" or not ws.cfg.get("source_paths"):
        raise QaError(f"从版本库取改动要有完整代码权限：{qa_cmd()} access source --source <代码文件夹>。没有代码的，让开发导出补丁文件，用 --diff 补丁文件")
    roots = [Path(p).resolve() for p in ws.cfg["source_paths"]]
    missing = [str(r) for r in roots if not r.is_dir()]
    if missing:
        raise QaError(f"登记的代码文件夹找不到：{'、'.join(missing)}")
    res: list[dict] = []
    for r in roots:
        top = next((d for d in [r, *r.parents] if (d / ".git").exists() or (d / ".svn").exists()), None)
        if top is None:
            continue
        if (top / ".git").exists():
            spec = r.relative_to(top).as_posix()
            old = next((x for x in res if x["kind"] == "git" and x["top"] == top), None)
            if old:
                old["roots"].append(r)
                old["specs"].append(spec)
            else:
                res.append({"kind": "git", "top": top, "roots": [r], "specs": [spec], "many": len(roots) > 1})
        else:
            info = svn_xml(r, "info", ".").find("entry")
            res.append({"kind": "svn", "top": r, "roots": [r], "many": len(roots) > 1, "rev": int(info.get("revision")),
                        "url": info.findtext("url").rstrip("/"), "root": info.findtext("repository/root").rstrip("/")})
    if not res:
        raise QaError(f"登记的代码文件夹不在 Git 或 SVN 版本库里：{'、'.join(map(str, roots))}")
    return res


def rev_list(text: str) -> list[str]:
    revs = [x for x in re.split(r"[,，、\s]+", text or "") if x]
    bad = [x for x in revs if not re.fullmatch(r"[A-Za-z0-9_][\w./~^@{}:-]*", x)]
    if bad:
        raise QaError(f"修订写法不对：{'、'.join(bad)}。Git 写提交号或 v1.2..v1.3，SVN 写 r120 或 120:125（120 以后到 125），几个用逗号隔开")
    return revs


def collect(ws: Ws, revs: list[str], tid: str = "") -> dict:
    """取改动。revs 为空就按单号在提交说明里搜。返回 {revs, files, warn}，同一个文件的几次改动合在一起。"""
    rs = repos(ws)
    take = {"git": git_take, "svn": svn_take}
    todo: list[tuple[dict, str]] = []
    if revs:
        for rev in revs:
            hit = [r for r in rs if (svn_has if r["kind"] == "svn" else git_has)(r, rev)]
            if not hit:
                raise QaError(f"登记的代码文件夹里找不到修订 {rev}（Git 的先 git fetch；SVN 的看改动是不是在登记的文件夹里）")
            todo += [(r, rev) for r in hit]
    else:
        todo = [(r, rev) for r in rs for rev in (svn_search if r["kind"] == "svn" else git_search)(r, tid)]
        if not todo:
            raise QaError(f"提交说明里没找到单号 {tid}。问开发是哪几个修订，用 --rev 写上（没有就用 --diff 补丁文件）")
        if len(todo) > MAX_FOUND:
            raise QaError(f"提交说明里提到 {tid} 的修订有 {len(todo)} 个，多半撞上了别的内容。用 --rev 写清是哪几个")
    res = {"revs": [], "files": [], "warn": []}
    outside = 0
    for r, rev in todo:
        got = take[r["kind"]](r, rev)
        res["revs"] += [x for x in got["revs"] if x not in res["revs"]]
        res["warn"] += [w for w in got["warn"] if w not in res["warn"]]
        outside += got["outside"]
        merge_files(res["files"], got["files"], rev)
    if outside:
        res["warn"].append(f"还有 {outside} 个改动的文件不在登记的代码文件夹里，没放进来（要测的话用 access source --source 把那个文件夹也登记上）")
    return res


def merge_files(have: list[dict], more: list[dict], rev: str) -> None:
    for f in more:
        old = next((x for x in have if x["path"] == f["path"]), None)
        body = (f"# {rev}\n" if rev else "") + f["body"]
        if old is None:
            have.append({**f, "revs": [rev] if rev else [], "body": body})
            continue
        old["revs"].append(rev)
        old["body"] += "\n\n" + body
        old["add"] += f["add"]
        old["del"] += f["del"]
        old["funcs"] = list(dict.fromkeys(old["funcs"] + f["funcs"]))
        old["binary"] = old["binary"] or f["binary"]
        old["status"] = "删" if f["status"] == "删" else "加" if old["status"] == "加" else "改"


def from_patch(p: Path) -> dict:
    if not p.is_file():
        raise QaError(f"找不到补丁文件 {p}")
    data = p.read_bytes()
    text = data.decode("utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else decode(data.removeprefix(b"\xef\xbb\xbf"))  # PowerShell 的 > 存成 UTF-16
    files = parse_diff(text)
    if not files:
        raise QaError(f"{p.name} 里没有认出改动：要 git diff、svn diff 或 TortoiseSVN“创建补丁”导出的内容")
    res = {"revs": [], "files": [], "warn": [f"改动来自补丁文件 {p.name}，框架没法核对它是不是这张单子的全部改动"]}
    merge_files(res["files"], files, "")
    return res


# ───────────────────────── 写进工作区 ─────────────────────────

def save_changes(ws: Ws, d: Path, tk: dict, got: dict) -> list[dict]:
    """写 改动.md 和 改动/C01.diff。具体改动是被测项目的代码：不进工作区的 git，要用随时可以重新取。"""
    from .steps import SECRET_NAME  # noqa: E402  上层模块，在函数里导入免得循环
    gi = ws.root / ".gitignore"
    text = read(gi) if gi.exists() else ""
    if f"reqs/*/{DIR}/" not in text:
        write(gi, text.rstrip("\n") + f"\nreqs/*/{DIR}/\n")
    for old in (d / DIR).glob("C*.diff"):
        old.unlink()
    noise = [f for f in got["files"] if NOISE.search(f["path"])]
    files = [f for f in got["files"] if f not in noise]
    cell = lambda s: re.sub(r"\s+", " ", s).replace("|", "／").strip()
    rows = []
    for n, f in enumerate(files, 1):
        f["no"] = f"C{n:02d}"
        name = f["path"].rsplit("/", 1)[-1]
        if name.startswith(".") or SECRET_NAME.search(name):
            f.update(body="（像是放密钥的文件，内容没取出来：要人自己看）", hidden=True)
        write(d / DIR / f"{f['no']}.diff", redact_text(f["body"]) + "\n")
        size = "内容没取" if f.get("hidden") else "二进制，看不到改了什么" if f["binary"] else f"+{f['add']} −{f['del']}"
        rows.append(f"| {f['no']} | {cell(f['path'])} | {f['status']} | {size} | {cell('、'.join(f['funcs'][:4]))} | {'、'.join(f['revs'])} |")
    lines = [f"# 改动：{d.name}", "", f"单号：{tk.get('id') or '（没写）'}", f"单子地址：{tk.get('url') or '（没写）'}", "",
             f"由 qa.py ticket 从版本库取出，不要手改；又有新提交就 `ticket refresh {d.name.split('-')[0]}`。", "", "## 修订", ""]
    lines += [f"- {r['rev']}（{r['date']}）{redact_text(cell(r['msg'].splitlines()[0] if r['msg'] else '（没写提交说明）'))}" for r in got["revs"]] or ["- （来自补丁文件，没有修订记录）"]
    lines += ["", "## 改动的文件", "", "| 条目 | 文件 | 怎么改 | 增删行数 | 改到的位置 | 修订 |", "|---|---|---|---|---|---|", *rows]
    if noise:
        lines += ["", f"不用逐个对照的（依赖锁定、资源描述、压缩文件）：{'、'.join(f['path'] for f in noise[:30])}{'……' if len(noise) > 30 else ''}"]
    if got["warn"]:
        lines += ["", "## 提醒", ""] + [f"- {w}" for w in got["warn"]]
    write(d / FILE, redact_text("\n".join(lines)) + "\n")
    return files


def commit_text(got: dict) -> str:
    return "\n\n".join(f"### {r['rev']}\n\n{redact_text(re.sub(r'^#+ ', '', r['msg'], flags=re.M))}" for r in got["revs"] if r["msg"])


def auto_req(title: str, got: dict) -> str:
    body = commit_text(got)
    return f"# 需求：{title}\n\n" + (f"## 提交说明（单子没附文字，用开发写的提交说明代替；说的和改的不一定一致）\n\n{body}\n" if body else "（单子没附文字）\n")


def query_text(ws: Ws, rid: str) -> str:
    """推荐模块、检索资料时除了单子原文还用得上的：提交说明的标题、改动的文件和函数名。"""
    p = ws.req_dir(rid) / FILE
    return re.sub(r"^\|---.*$|^由 qa\.py.*$", "", read(p), flags=re.M) if p.exists() else ""


def prompt_block(ws: Ws, rid: str, inline: bool, limit: int = 0) -> str:
    """任务说明里“这是一张改动单”的那一节。inline：把具体改动也放进来（直接调模型）；不放的让 AI 自己读文件。普通需求返回空。"""
    d = ws.req_dir(rid)
    if not (d / FILE).exists():
        return ""
    info = re.sub(r"^(# 改动：|由 qa\.py).*$", "", read(d / FILE), flags=re.M)
    where = f"具体改动一个文件一份，在 {ws.rel(d)}/{DIR}/C01.diff……（不在就先运行 {qa_cmd()} ticket refresh {rid}），逐个读完"
    if inline:
        budget = min(PROMPT_CHARS, limit // 3) if limit else PROMPT_CHARS
        diffs = [(p.stem, read(p).strip()) for p in sorted((d / DIR).glob("C*.diff"), key=lambda p: (len(p.stem), p.stem))]
        if not diffs:
            raise QaError(f"{ws.rel(d)}/{DIR}/ 里没有具体改动（不进 git，换了电脑要重新取）：{qa_cmd()} ticket refresh {rid}")
        share, left = {}, budget  # 小的先放全，剩下的字数大文件平分
        for i, (no, text) in enumerate(sorted(diffs, key=lambda x: len(x[1]))):
            share[no] = min(len(text), left // (len(diffs) - i))
            left -= share[no]
        cut = [no for no, text in diffs if share[no] < len(text)]
        if cut:
            out(f"  ⚠️ 改动太多，提示词里放不下：{'、'.join(cut)} 只放了前面一部分（模型能用工具读全文；不能用工具的看不到后面）。")
        where = "具体改动（条目编号和上面的清单对应）：\n\n" + "\n\n".join(
            f"### {no}\n\n````diff\n{text[:share[no]]}\n````" + (f"\n（只放了前 {share[no]} 字，共 {len(text)} 字；其余用 read_file 读 {ws.rel(d)}/{DIR}/{no}.diff）" if no in cut else "")
            for no, text in diffs)
    return render(ws.prompt_text("ticket.md"), {"info": re.sub(r"^## ", "### ", info, flags=re.M).strip(), "diff": where}).strip()


# ───────────────────────── 命令 ─────────────────────────

def report(ws: Ws, rid: str, tk: dict, title: str, got: dict, files: list[dict]) -> None:
    out(f"单子：{tk.get('id') or '（没写单号）'}  {title}" + (f"  {tk['url']}" if tk.get("url") else ""))
    for r in got["revs"][:15]:
        out(f"  修订 {r['rev']}（{r['date']}）{redact_text((r['msg'].splitlines() or ['（没写提交说明）'])[0])[:100]}")
    if len(got["revs"]) > 15:
        out(f"  ……共 {len(got['revs'])} 个修订")
    out(f"  改动的文件 {len(files)} 个：" + "、".join(f"{f['no']} {f['path']}" for f in files[:12]) + ("……" if len(files) > 12 else ""))
    for w in got["warn"]:
        out(f"  ⚠️ {w}")
    blind = [f"{f['no']} {f['path']}" for f in files if f["binary"] or f.get("hidden")]
    if blind:
        out(f"  ⚠️ 看不到内容的文件，要人自己看改了什么：{'、'.join(blind[:10])}{'……' if len(blind) > 10 else ''}")
    if len(files) > 60:
        out("  ⚠️ 改动的文件很多，不像一张单子：整个版本的改动用 impact 推荐回归范围、用 regress 做版本回归更合适")
    if tk.get("id") and got["revs"] and not any(has_id(r["msg"], tk["id"]) for r in got["revs"]):
        out(f"  ⚠️ 这些修订的提交说明里都没提到单号 {tk['id']}：核对一下是不是这张单子的改动")


def cmd_ticket(args) -> int:
    ws = ws_from_args(args)
    if args.action in ("show", "refresh"):
        if not args.title:
            out(f"要写编号：{qa_cmd()} ticket {args.action} R002")
            return 1
        d = ws.req_dir(args.title)
        rid = d.name.split("-")[0]
        meta = ws.req_meta(rid)
        tk = meta.get("ticket")
        if not tk:
            out(f"{rid} 不是按单建的（没有关联代码改动）。")
            return 1
        if args.action == "show":
            out(re.sub(r"\n由 qa\.py[^\n]*\n", "", read(d / FILE)).strip())
            out("")
            return show_items(ws, d)
    else:
        tk = {}
    revs = rev_list(args.rev)
    if args.id:
        tk["id"] = args.id.strip()
    if args.url:
        tk["url"] = args.url.strip()  # 地址照原样记，不改写
    if revs or args.diff:
        tk["rev"], tk["diff"] = revs, str(Path(args.diff).resolve()) if args.diff else ""
    if tk.get("diff") and tk.get("rev"):
        out("--rev 和 --diff 只能用一个。")
        return 1
    if not (tk.get("rev") or tk.get("diff") or tk.get("id")):
        out(f"要说明是哪些改动：--rev 修订（Git 提交号，或 SVN 的 r120），或 --id 单号（在提交说明里搜），或 --diff 补丁文件。\n"
            f"例：{qa_cmd()} ticket new \"买体力扣错金币\" --id BUG-123 --from 单子.md")
        return 1
    got = from_patch(Path(tk["diff"])) if tk.get("diff") else collect(ws, tk.get("rev") or [], tk.get("id", ""))
    if not got["files"]:
        out("这些修订没有改到登记的代码文件夹里的文件，没有可测的改动。" + "".join(f"\n  ⚠️ {w}" for w in got["warn"]))
        return 1
    first = next((r["msg"].splitlines()[0] for r in got["revs"] if r["msg"]), "")
    if args.action == "refresh":
        title = meta["title"]
        before = coverage.req_sha(ws, rid)
        if meta.get("auto_sha") and sha256(d / "需求.md") == meta["auto_sha"]:  # 用提交说明代替单子的，人没改过就跟着更新
            write(d / "需求.md", auto_req(title, got))
            meta["auto_sha"] = sha256(d / "需求.md")
        files = save_changes(ws, d, tk, got)
        ws.save()
        report(ws, rid, tk, title, got, files)
        if coverage.req_sha(ws, rid) == before:
            out("改动和上次取的一样。")
        else:
            out("改动已更新" + (f"，以前出的测试点对不上了：{qa_cmd()} gen testpoints {rid} --force，再 review --force、accept" if (d / "测试点.md").exists() else "。"))
        return 0
    title = redact_text(args.title or first or (f"补丁 {Path(tk['diff']).stem}" if tk.get("diff") else tk.get("id") or "改动"))[:60]
    raw = [m.strip() for m in (args.module or "").replace("，", ",").split(",") if m.strip()]
    mods, hints, unknown = normalize_modules(ws, raw)
    d = new_req(ws, title, Path(args.src) if args.src else None, mods + unknown, quiet=True)
    rid = d.name.split("-")[0]
    meta = ws.req_meta(rid)
    meta["ticket"] = tk
    if not args.src:
        write(d / "需求.md", auto_req(title, got))
        meta["auto_sha"] = sha256(d / "需求.md")
    files = save_changes(ws, d, tk, got)
    out(f"已建 {rid}（按单测试）：{d}")
    report(ws, rid, tk, title, got, files)
    if args.src and tk.get("id") and not has_id(read(d / "需求.md") + " " + title, tk["id"]):
        out(f"  ⚠️ 单子文件里没有单号 {tk['id']}：核对一下是不是拿错了单子")
    if unknown:
        out(f"  ⚠️ 模块清单里没有：{'、'.join(unknown)}")
    if hints or not raw:
        print_module_suggestions(ws, rid)
    ws.save()
    out(f"先核对单号、标题、修订对不对得上。对不上就停：{qa_cmd()} req drop {rid}，弄清楚再重建。")
    out(f"对得上就出测试点：{qa_cmd()} gen testpoints {rid}（直接调模型接口），或 {qa_cmd()} prompt testpoints {rid}（让工作区里的 AI 做）。按单测试默认不做需求澄清。")
    return 0
