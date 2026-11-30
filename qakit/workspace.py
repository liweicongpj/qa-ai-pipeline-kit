"""工作区：找工作区、读写配置和进度（Ws）、钩子、git 提交和推送到项目仓库。"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .common import ACCESS, CONFIG, DEFAULT_RISKS, DEFAULT_TARGET, KIT, LOCAL, QaError, out, qa_cmd, read, run, sub_env, write


def load_local() -> dict:
    return json.loads(read(LOCAL)) if LOCAL.exists() else {"current": None, "workspaces": []}


def save_local(data: dict) -> None:
    write(LOCAL, json.dumps(data, ensure_ascii=False, indent=2))


class file_lock:
    """跨进程的简单文件锁：建锁文件成功就拿到锁；别人拿着就等（最多 120 秒）；锁文件放了超过 10 分钟当作没人用（上次进程崩了）。"""

    def __init__(self, path: Path, wait: float = 120):
        self.path, self.wait, self.fd = Path(path), wait, None

    def __enter__(self):
        import time  # noqa: E402
        self.path.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 600:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() - t0 > self.wait:
                    raise QaError(f"等了 {int(self.wait)} 秒还拿不到锁 {self.path}（另一个命令还在写？确定没有在跑的命令就删掉这个文件）")
                time.sleep(0.2)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.path.unlink(missing_ok=True)
        return False


def find_ws(args) -> Path | None:
    if getattr(args, "ws", None):
        return Path(args.ws).resolve()
    here = Path.cwd().resolve()
    for p in [here, *here.parents]:
        if (p / CONFIG).exists():
            return p
    cur = load_local().get("current")
    return Path(cur) if cur and (Path(cur) / CONFIG).exists() else None


class Ws:
    def __init__(self, root: Path):
        # 用真实路径：macOS 的 /var 其实是 /private/var，Windows 有 RUNNER~1 这种短路径名、也可能走 junction；
        # 不统一的话，拿文件的真实路径去比工作区路径会对不上（ws.rel 报错）
        root = Path(root).resolve()
        self.root = root
        if not (root / CONFIG).exists():
            raise QaError(f"{root} 不是工作区（没有 {CONFIG}）")
        self.cfg = json.loads(read(root / CONFIG))
        if "target" in self.cfg and "targets" not in self.cfg:  # 兼容早期只有一个被测服务的写法
            self.cfg["targets"] = {"default": {**DEFAULT_TARGET, **self.cfg.pop("target")}}
        self.cfg.setdefault("targets", {"default": dict(DEFAULT_TARGET)})
        self.state_path = root / ".qa" / "state.json"
        self.sources_path = root / ".qa" / "sources.json"
        self.state = json.loads(read(self.state_path)) if self.state_path.exists() else {}
        self.state.setdefault("wiki", {"commits": []})
        self.state.setdefault("reqs", {})
        self.state.setdefault("autotest", {"runs": []})
        self.sources = json.loads(read(self.sources_path)) if self.sources_path.exists() else {}
        self._loaded = json.loads(json.dumps(self.state))  # 读进来时的样子：保存时只把这次改了的部分合并回去
        self.raw, self.wiki, self.reqs = root / "raw", root / "wiki", root / "reqs"
        self.defects, self.auto = root / "defects", root / "autotest"

    def save(self) -> None:
        """几个命令同时跑（不同需求并行出测试点）时，各自只改自己那部分：加锁 → 重读磁盘上的最新状态 → 把这次改了的需求、改了的段落合并进去 → 写回。
        不这样的话，后保存的会把先保存的整份盖掉。"""
        # 就地合并、不换对象：调用的地方常常先拿着某个需求的状态（meta = ws.req_meta(rid)），存一次以后接着改，换了对象就会丢
        with file_lock(self.root / ".qa" / "state.lock"):
            disk = json.loads(read(self.state_path)) if self.state_path.exists() else {}
            loaded = self._loaded
            mine = self.state.setdefault("reqs", {})
            for rid, meta in (disk.get("reqs") or {}).items():
                ours, was = mine.get(rid), loaded.get("reqs", {}).get(rid)
                if ours == was and ours != meta:  # 这个需求我没动、别人改了：用磁盘上的
                    if isinstance(ours, dict):
                        ours.clear()
                        ours.update(meta)
                    else:
                        mine[rid] = meta
            if isinstance(disk.get("autotest"), dict):  # 运行记录：别人新加的运行合并进来
                at = self.state.setdefault("autotest", {"runs": []})
                have = {r["dir"] for r in at.get("runs", [])}
                extra = [r for r in disk["autotest"].get("runs", []) if r["dir"] not in have
                         and r["dir"] not in {x["dir"] for x in loaded.get("autotest", {}).get("runs", [])}]
                if extra:
                    at["runs"] = sorted(at.get("runs", []) + extra, key=lambda r: r.get("time", ""))[-100:]
            for k, val in disk.items():
                if k in ("reqs", "autotest"):
                    continue
                if self.state.get(k) == loaded.get(k) and self.state.get(k) != val:  # 这一段我没动、别人改了
                    self.state[k] = val
            write(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2))
            self._loaded = json.loads(json.dumps(self.state))
            write(self.sources_path, json.dumps(self.sources, ensure_ascii=False, indent=2))

    def save_cfg(self) -> None:
        write(self.root / CONFIG, json.dumps(self.cfg, ensure_ascii=False, indent=2))

    def rel(self, p: Path) -> str:
        return p.resolve().relative_to(self.root).as_posix()

    def raw_files(self) -> list[Path]:
        return sorted(p for p in self.raw.rglob("*") if p.is_file() and not p.name.startswith("."))

    def wiki_pages(self) -> list[Path]:
        return sorted(p for p in self.wiki.rglob("*.md") if p.is_file())

    def modules(self) -> list[str]:
        d = self.wiki / "modules"
        return sorted(p.stem for p in d.glob("*.md")) if d.exists() else []

    def req_dirs(self) -> list[Path]:
        return sorted(p for p in self.reqs.glob("R*") if p.is_dir()) if self.reqs.exists() else []

    def req_dir(self, rid: str) -> Path:
        rid = rid.upper()
        hit = [p for p in self.req_dirs() if p.name.split("-")[0] == rid]
        if not hit:
            raise QaError(f"没有需求 {rid}。现有：{', '.join(p.name for p in self.req_dirs()) or '无'}")
        return hit[0]

    def req_meta(self, rid: str) -> dict:
        return self.state["reqs"].setdefault(rid.upper(), {})

    def defect_files(self) -> list[Path]:
        return sorted(self.defects.glob("D*.md")) if self.defects.exists() else []

    def target(self, name: str | None = None) -> tuple[str, dict]:
        ts = self.cfg["targets"]
        if name is None:
            name = "default" if "default" in ts else (next(iter(ts)) if len(ts) == 1 else None)
        if name is None or name not in ts:
            raise QaError(f"要指定被测服务（--target），可选：{', '.join(ts)}")
        return name, {**DEFAULT_TARGET, **ts[name]}

    def api_files(self, tname: str | None = None) -> list[Path]:
        names = [tname] if tname else list(self.cfg["targets"])
        files = []
        for n in names:
            d = self.auto / self.target(n)[1]["api"]
            files += [p for p in d.rglob("*") if p.is_file() and p.name != ".gitkeep"] if d.exists() else []
        return files

    def template(self, name: str) -> str:
        p = self.root / "templates" / name
        return read(p if p.exists() else KIT / "templates" / name)

    def prompt_text(self, rel: str) -> str:
        p = self.root / "prompts" / rel
        return read(p if p.exists() else KIT / "prompts" / rel)

    @property
    def access(self) -> str:
        return self.cfg.get("access") if self.cfg.get("access") in ACCESS else "interface"

    def values(self) -> dict:
        name, note = ACCESS[self.access]
        return {"qa": qa_cmd(), "kit": str(KIT), "ws": str(self.root), "project": self.cfg.get("project", ""),
                "language": self.cfg.get("language") or "中文", "access_name": name, "access_note": note,
                "source_paths": "、".join(self.cfg.get("source_paths") or []) or "（没登记）",
                "risk_categories": "、".join(self.cfg.get("risk_categories") or DEFAULT_RISKS)}


def ws_from_args(args) -> Ws:
    root = find_ws(args)
    if root is None:
        raise QaError("找不到工作区。在工作区文件夹里运行，或加 --ws <文件夹>；还没有就先 python qa.py init <文件夹> --name <项目名>")
    return Ws(root)


HOOK_MAX_DEPTH = 2


def run_hook(ws: Ws, event: str, extra: dict | None = None) -> None:
    """跑 qa.config.json 里挂的钩子。钩子脚本里又调 qa.py（比如 after_gen 里再 gen 一步）时，
    那一步做完还会触发钩子：用环境变量 QA_HOOK_DEPTH 记层数，超过 2 层就不再触发，免得钩子之间来回调用转不停。"""
    cmd = (ws.cfg.get("hooks") or {}).get(event)
    if not cmd:
        return
    depth = int(os.environ.get("QA_HOOK_DEPTH", "0") or 0)
    if depth >= HOOK_MAX_DEPTH:
        out(f"（钩子 {event} 没触发：已经是钩子里套钩子的第 {depth} 层，再触发可能来回调用转不停。检查 qa.config.json 的 hooks）")
        return
    env = sub_env({"QA_EVENT": event, "QA_WS": str(ws.root), "QA_HOOK_DEPTH": str(depth + 1),
                   **{k: str(v) for k, v in (extra or {}).items()}})
    r = subprocess.run(cmd, shell=True, cwd=ws.root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out(f"（钩子 {event}：退出码 {r.returncode}{'，' + (r.stdout or r.stderr).strip()[-200:] if (r.stdout or r.stderr).strip() else ''}）")


def in_git_repo(path: Path) -> bool:
    return run(["git", "rev-parse", "--is-inside-work-tree"], cwd=path).stdout.strip() == "true"


def git(ws: Ws, *args: str, check: bool = True):
    r = run(["git", "-c", "core.quotepath=false", *args], cwd=ws.root)
    if check and r.returncode != 0:
        raise QaError(f"git {' '.join(args)} 失败：{(r.stderr or r.stdout).strip()}")
    return r


def wiki_pending(ws: Ws) -> list[str]:
    """wiki/ 里还没提交（等人审）的改动。"""
    r = run(["git", "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=all", "--", "wiki"], cwd=ws.root)
    return [x[3:].strip().strip('"') for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []


def git_commit(ws: Ws, msg: str, push_after: bool = True, wiki: bool = False) -> bool:
    """只提交工作区这个文件夹里的改动（工作区放在别的仓库里时也不会带上外面的改动）；开了自动推送就顺手推到项目仓库。
    几个命令同时跑时排队提交（git 同一时间只能有一个在改暂存区）。
    wiki=False（除了 wiki commit、建工作区以外都是）：不带 wiki/。知识库改动要人审过才由 wiki commit 提交，
    以前定稿、跑用例时 git add -A 把没审的知识页一起提交了，页面上就看不到要审的改动。"""
    gi = ws.root / ".gitignore"
    text = read(gi) if gi.exists() else ""
    if ".qa/*.lock" not in text:  # 排队用的锁文件不进 git（以前 git add -A 把正拿着的锁文件也提交了）
        write(gi, (text.rstrip("\n") + "\n" if text else "") + ".qa/*.lock\n")
        git(ws, "rm", "-q", "--cached", "--ignore-unmatch", ".qa/git.lock", ".qa/state.lock", ".qa/calls.lock", check=False)
    spec = ["--", "."] if wiki else ["--", ".", ":(exclude)wiki"]
    with file_lock(ws.root / ".qa" / "git.lock"):
        git(ws, "add", "-A", *spec)
        if not git(ws, "diff", "--cached", "--name-only", *spec).stdout.strip():
            committed = False
        else:
            # commit 带路径时只提交这些路径（工作区里的内容），暂存区里别的路径（比如人自己 git add 的 wiki/）不会被带上
            git(ws, "commit", "-q", "-m", msg, *spec)
            committed = True
    left = [] if wiki else wiki_pending(ws)
    if left:
        out(f"（知识库 wiki/ 有 {len(left)} 个没审的改动，这次没一起提交：人审后 {qa_cmd()} wiki commit -m \"…\"）")
    if not committed:
        return False
    if push_after and ws.cfg.get("auto_push") and own_repo(ws) and remote_url(ws):
        ok, why = push(ws, interactive=False)
        out("（已自动推送到项目仓库）" if ok else f"（自动推送没成功：{why}。在你自己的终端里运行 {qa_cmd()} sync，第一次会弹出登录）")
    return True


def own_repo(ws: Ws) -> bool:
    """工作区自己是一个 git 仓库（不是放在别的仓库里面）。"""
    top = run(["git", "rev-parse", "--show-toplevel"], cwd=ws.root).stdout.strip()
    return bool(top) and Path(top).resolve() == ws.root.resolve()


def remote_url(ws: Ws) -> str:
    r = run(["git", "remote", "get-url", "origin"], cwd=ws.root)
    return r.stdout.strip() if r.returncode == 0 else ""


def push(ws: Ws, interactive: bool) -> tuple[bool, str]:
    """推到 origin。自动推送时不弹登录（GIT_TERMINAL_PROMPT=0），没有保存过登录就直接失败，不卡住。"""
    if interactive:
        r = subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=ws.root)
        return r.returncode == 0, "" if r.returncode == 0 else f"git push 退出码 {r.returncode}"
    r = run(["git", "push", "-u", "origin", "HEAD"], cwd=ws.root, env=sub_env({"GIT_TERMINAL_PROMPT": "0"}), timeout=120)
    return r.returncode == 0, (r.stderr or r.stdout).strip().splitlines()[-1] if r.returncode else ""


def cmd_remote(args) -> int:
    ws = ws_from_args(args)
    if not own_repo(ws):
        out("这个工作区放在别的 git 仓库里面，跟着那个仓库提交和上传，不单独设项目仓库。")
        return 1
    if args.action == "show":
        out(f"项目仓库：{remote_url(ws) or '（没设，只在本地）'}；自动推送：{'开' if ws.cfg.get('auto_push') else '关'}")
        return 0
    if not args.url:
        out("要写项目仓库地址：qa.py remote set https://github.com/你的账号/项目-qa.git（建议建成私有仓库）")
        return 1
    git(ws, "remote", "set-url" if remote_url(ws) else "add", "origin", args.url)
    ws.cfg["auto_push"] = not args.no_auto
    ws.save_cfg()
    email = run(["git", "config", "user.email"], cwd=ws.root).stdout.strip()
    out(f"项目仓库已设为 {args.url}，自动推送{'关' if args.no_auto else '开'}。之后 accept、wiki commit 提交后会自动推送。")
    if "github.com" in args.url and email and not email.endswith("users.noreply.github.com"):
        out(f"⚠️ 提交作者邮箱是 {email}，推上去后看得到仓库的人都能看到。想隐藏就在工作区里设：git config user.email <GitHub 隐藏邮箱>（Settings → Emails 里找）")
    out(f"第一次推送要登录：在你自己的终端里运行 {qa_cmd()} sync")
    return 0


def cmd_sync(args) -> int:
    ws = ws_from_args(args)
    if not own_repo(ws) or not remote_url(ws):
        out("还没设项目仓库：qa.py remote set <仓库地址>")
        return 1
    git_commit(ws, "同步：提交未提交的改动", push_after=False)
    ok, why = push(ws, interactive=True)
    out(f"已推送到 {remote_url(ws)}" if ok else f"推送失败：{why}（看上面 git 的报错；没登录的话会弹出登录窗口）")
    return 0 if ok else 1
