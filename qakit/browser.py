"""开一个没有窗口的浏览器：打开页面、点、截图、读页面里的数。只用标准库，直接说浏览器的调试协议（CDP）。

客户端执行（client.py）只用到 Browser 的这几个方法：open / eval / tap / drag / shot / errors。
以后接 Unity 之类的客户端，写一个有同样方法的类就行，用例和判定不用改。"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .common import QaError, out, run

_PLACES = [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe", r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
           r"%LocalAppData%\Google\Chrome\Application\chrome.exe", r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
           r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
           "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]


def find_browser(given: str = "") -> str:
    given = given or os.environ.get("QA_BROWSER", "")
    if given:
        if not Path(given).is_file():
            raise QaError(f"没有这个浏览器：{given}")
        return given
    for p in _PLACES:
        p = os.path.expandvars(p)
        if Path(p).is_file():
            return p
    for n in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        if shutil.which(n):
            return shutil.which(n)
    return ""


class _Files(SimpleHTTPRequestHandler):
    # Windows 会按注册表猜类型，.js 可能被当成纯文本、模块加载不了：自己写死
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
                      ".wasm": "application/wasm", ".css": "text/css", ".html": "text/html; charset=utf-8", "": "application/octet-stream"}

    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")  # 换一版网页包再跑，不能用到上一版的缓存
        super().end_headers()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):  # 标准库这里会反查本机域名，macOS 上一次要等好几秒，用不着
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):  # 浏览器关掉时断开的连接，不用打一屏报错
        pass


class Serve:
    """把一个网页包文件夹开成本机网页（只读、只听本机、端口随机），用完就关。"""

    def __init__(self, folder: Path):
        if not (Path(folder) / "index.html").is_file():
            raise QaError(f"这个文件夹里没有 index.html，不是网页包：{folder}")
        self.srv = _Server(("127.0.0.1", 0), partial(_Files, directory=str(folder)))
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/"

    def __enter__(self):
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()


class _WebSocket:
    """够连浏览器用的 WebSocket 客户端。"""

    def __init__(self, url: str):
        host, path = url.removeprefix("ws://").split("/", 1)
        name, port = host.rsplit(":", 1)
        self.sock = socket.create_connection((name, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            self._more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise QaError("连不上浏览器的调试端口：" + head.decode("latin-1")[:200])

    def _more(self) -> None:
        data = self.sock.recv(1 << 16)
        if not data:
            raise ConnectionError("浏览器断开了")
        self.buf += data

    def _take(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._more()
        got, self.buf = self.buf[:n], self.buf[n:]
        return got

    def send(self, text: str, op: int = 1) -> None:
        data, mask = text.encode(), os.urandom(4)
        n = len(data)
        size = bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack("!H", n) if n < 65536 else bytes([0x80 | 127]) + struct.pack("!Q", n)
        self.sock.sendall(bytes([0x80 | op]) + size + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))

    def recv(self) -> str:
        whole = b""
        while True:
            a, b = self._take(2)
            n = b & 0x7F
            if n >= 126:
                n = struct.unpack("!H" if n == 126 else "!Q", self._take(2 if n == 126 else 8))[0]
            data, op = self._take(n), a & 0x0F
            if op == 8:
                raise ConnectionError("浏览器断开了")
            if op == 9:
                self.send(data.decode("latin-1"), 10)
            if op in (0, 1, 2):
                whole += data
                if a & 0x80:
                    return whole.decode("utf-8", "replace")

    def close(self) -> None:
        self.sock.close()


class Browser:
    def __init__(self, exe: str, size: tuple[int, int] = (1280, 720), args: list[str] | None = None, inject: str = ""):
        self.exe, self.size, self.args, self.inject = exe, size, args or [], inject
        self.errors: list[str] = []
        self.proc = self.ws = self.dir = None
        self.n = 0

    def __enter__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="qa-client-"))  # 每条用例一个干净的浏览器：没有上一条留下的本地存储
        cmd = [self.exe, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={self.dir}", f"--window-size={self.size[0]},{self.size[1]}",
               "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-component-update", "--disable-extensions",
               "--mute-audio", "--autoplay-policy=no-user-gesture-required", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", *self.args, "about:blank"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            pf, port = self.dir / "DevToolsActivePort", 0
            for _ in range(150):
                if self.proc.poll() is not None:
                    raise QaError(f"浏览器没起来（退出码 {self.proc.returncode}）：{self.exe}")
                try:
                    port = int(pf.read_text().split()[0])
                    pages = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
                    page = next(p for p in pages if p["type"] == "page")
                    break
                except (OSError, ValueError, IndexError, StopIteration):
                    time.sleep(0.2)
            else:
                raise QaError("浏览器 30 秒内没准备好")
            self.ws = _WebSocket(page["webSocketDebuggerUrl"])
            for m in ("Runtime.enable", "Page.enable"):
                self.cmd(m)
            self.cmd("Emulation.setDeviceMetricsOverride", width=self.size[0], height=self.size[1], deviceScaleFactor=1, mobile=False)
            if self.inject:
                self.cmd("Page.addScriptToEvaluateOnNewDocument", source=self.inject)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        if self.ws:
            try:
                self.cmd("Browser.close")
            except (OSError, QaError):
                pass
            self.ws.close()
        for wait in (10, 30, 30) if self.proc else ():  # 自己开的浏览器自己关干净，连子进程一起；内存紧张时关得很慢，多等等
            try:
                self.proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                try:
                    run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], timeout=30) if os.name == "nt" else self.proc.kill()
                except subprocess.TimeoutExpired:
                    pass
        else:
            if self.proc:  # 关不掉也不能让后面的用例跟着不跑：说一声，接着走
                out(f"      有个浏览器没关掉（进程号 {self.proc.pid}），内存可能不够了；跑完在任务管理器里关掉它")
        for _ in range(10):
            shutil.rmtree(self.dir, ignore_errors=True)
            if not self.dir.exists():
                break
            time.sleep(0.3)

    def cmd(self, method: str, **params) -> dict:
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            d = json.loads(self.ws.recv())
            if d.get("method") == "Runtime.exceptionThrown":
                e = d["params"]["exceptionDetails"]
                self.errors.append("抛错：" + str((e.get("exception") or {}).get("description") or e.get("text"))[:400])
            elif d.get("method") == "Runtime.consoleAPICalled" and d["params"]["type"] == "error":
                self.errors.append("控制台报错：" + " ".join(str(a.get("value", a.get("description", ""))) for a in d["params"]["args"])[:400])
            elif d.get("method") == "Inspector.targetCrashed":
                raise ConnectionError("页面崩了")
            if d.get("id") == self.n:
                if "error" in d:
                    raise QaError(f"浏览器不认 {method}：{d['error'].get('message')}")
                return d["result"]

    def open(self, url: str) -> None:
        r = self.cmd("Page.navigate", url=url)
        if r.get("errorText"):
            raise QaError(f"打不开 {url}：{r['errorText']}")

    def eval(self, js: str):
        r = self.cmd("Runtime.evaluate", expression=js, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            e = r["exceptionDetails"]
            raise QaError("页面里的脚本出错：" + str((e.get("exception") or {}).get("description") or e.get("text"))[:400])
        return r["result"].get("value")

    def mouse(self, kind: str, x: float, y: float) -> None:
        self.cmd("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", buttons=0 if kind == "mouseReleased" else 1, clickCount=1)

    def tap(self, x: float, y: float) -> None:
        self.mouse("mousePressed", x, y)
        time.sleep(0.07)  # 真人按下到抬手有间隔；同一帧里按下又抬起，有的引擎收不到
        self.mouse("mouseReleased", x, y)

    def drag(self, a: tuple[float, float], b: tuple[float, float], seconds: float = 0.5) -> None:
        self.mouse("mousePressed", *a)
        for i in range(1, 11):
            time.sleep(seconds / 10)
            self.mouse("mouseMoved", a[0] + (b[0] - a[0]) * i / 10, a[1] + (b[1] - a[1]) * i / 10)
        self.mouse("mouseReleased", *b)

    def shot(self, path: Path) -> None:
        data = self.cmd("Page.captureScreenshot", format="jpeg", quality=80)["data"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))
