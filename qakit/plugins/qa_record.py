"""pytest 插件：录下每个用例发的 HTTP 请求和收到的返回（qa.py compare record 用）。

在 pytest 进程里开一个本机转发服务，把 QA_TARGET_URL 换成它的地址：用例照常发请求，这里原样转给真的被测服务，
顺手记下“哪个用例、第几次、请求、返回”。用例用哪个 HTTP 库都行，不用改用例。
只录 HTTP；WebSocket 原样转过去、不录；TCP 之类的地址不开转发，只比用例结果。
单独放一个文件夹：pytest 靠 PYTHONPATH 找它，不能把整个框架目录带进去（会和工作区的 tests 撞名）。
"""
import gzip
import http.client
import json
import os
import socket
import socketserver
import ssl
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_BODY = 2_000_000  # 返回超过这么大只记长度，不记内容
HOP = {"connection", "keep-alive", "proxy-connection", "te", "trailer", "transfer-encoding", "content-length", "upgrade", "expect"}
_rec = None
OWN = "qa-record"  # 本插件自己开的线程都叫这个名字


def _text(raw: bytes, encoding: str = "") -> str | None:
    try:
        if encoding == "gzip":
            raw = gzip.decompress(raw)
        elif encoding == "deflate":
            raw = zlib.decompress(raw)
        return None if len(raw) > MAX_BODY else raw.decode("utf-8")
    except Exception:  # noqa: BLE001  二进制、没见过的压缩：只记长度
        return None


class Recorder:
    def __init__(self, target: str, path: str):
        u = urlsplit(target)
        self.tls, self.host, self.port = u.scheme == "https", u.hostname, u.port or (443 if u.scheme == "https" else 80)
        self.netloc, self.origin = u.netloc.rsplit("@", 1)[-1], f"{u.scheme}://{u.netloc}"
        if self.host == "localhost":  # Windows 上 localhost 先试 IPv6，服务只听 IPv4 时每次连接白等两秒
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                self.host = "127.0.0.1"
            except OSError:
                pass
        self.file, self.lock = open(path, "w", encoding="utf-8"), threading.Lock()
        self.n, self.inflight, self.test, self.before = 0, 0, "", set(threading.enumerate())
        rec = self
        handler = type("Handler", (_Handler,), {"rec": rec})
        self.server = _Server(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}{u.path.rstrip('/')}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True, name=OWN).start()

    def begin(self, method: str, path: str) -> dict:
        # 用例自己另开了线程：这几次请求谁先谁后不固定。只看时间有没有重叠不够，服务回得快、电脑忙时两次会恰好错开
        par = any(t.name != OWN and t is not threading.main_thread() and t not in self.before for t in threading.enumerate())
        with self.lock:
            self.n += 1
            self.inflight += 1
            return {"n": self.n, "test": self.test, "t": round(time.time(), 6), "method": method, "path": path, **({"par": True} if par else {})}

    def end(self, row: dict) -> None:
        row["t2"] = round(time.time(), 6)
        with self.lock:
            self.inflight -= 1
            if not self.file.closed:
                self.file.write(json.dumps(row, ensure_ascii=False) + "\n")

    def close(self) -> None:
        t0 = time.monotonic()
        while self.inflight and time.monotonic() - t0 < 5:  # 用例不等返回就结束的（模拟回包丢失），等它回来再收
            time.sleep(0.05)
        self.server.shutdown()
        self.server.server_close()
        with self.lock:
            self.file.close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 128  # 并发用例一下子来几十个连接，默认 5 个会被拒

    def server_bind(self):  # 标准库这里会反查本机域名，macOS 上一次要等好几秒，用不着
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        threading.Thread(target=self.process_request_thread, args=(request, client_address), daemon=True, name=OWN).start()

    def handle_error(self, request, client_address):  # 用例提前断开很正常，不往屏幕上打一堆报错
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    rec: Recorder

    def log_message(self, *a):
        pass

    def __getattr__(self, name):  # 不管什么方法（GET、POST、PATCH、自定义的）都转
        if name.startswith("do_"):
            return self.forward
        raise AttributeError(name)

    def _body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if not size:
                    while self.rfile.readline().strip():
                        pass
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def forward(self):
        rec = self.rec
        row = rec.begin(self.command, self.path)
        try:
            if "upgrade" in (self.headers.get("Connection") or "").lower() and self.headers.get("Upgrade"):
                row["note"] = "WebSocket"
                self.tunnel()
                return
            body = self._body()
            row["req"] = (_text(body) or "")[:20000]
            cls = http.client.HTTPSConnection if rec.tls else http.client.HTTPConnection
            conn = cls(rec.host, rec.port, timeout=120)
            try:
                try:
                    conn.connect()
                except OSError as e:
                    row.update(status=0, error=f"连不上被测服务：{e}")
                    self.close_connection = True
                    return
                conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", rec.netloc)
                for k, v in self.headers.items():
                    if k.lower() not in HOP | {"host", "accept-encoding"}:
                        conn.putheader(k, v)
                conn.putheader("Accept-Encoding", "identity")
                if body or self.headers.get("Content-Length") is not None:
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders(body or None)
                resp = conn.getresponse()
                kind = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
                row.update(status=resp.status, type=kind)
                stream = kind == "text/event-stream"
                data = b"" if stream else resp.read()
                self.send_response_only(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() == "location" and v.startswith(rec.origin):
                        v = f"http://127.0.0.1:{rec.server.server_address[1]}" + v[len(rec.origin):]
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                if stream:  # 一直不结束的流：边收边转，不录
                    row["note"] = "流式返回"
                    self.close_connection = True
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while chunk := resp.read1(65536):
                        self.wfile.write(chunk)
                    return
                text = _text(data, (resp.getheader("Content-Encoding") or "").lower())
                row.update(size=len(data), **({"body": text} if text is not None else {}))
                if self.command == "HEAD":
                    if resp.getheader("Content-Length"):
                        self.send_header("Content-Length", resp.getheader("Content-Length"))
                elif resp.status not in (204, 304):
                    self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001  服务中途断开、用例提前断开：照样断给用例看
            row.setdefault("status", 0)
            row["error"] = f"{type(e).__name__}: {e}"[:300]
            self.close_connection = True
        finally:
            rec.end(row)

    def tunnel(self):
        rec = self.rec
        self.close_connection = True
        up = socket.create_connection((rec.host, rec.port), 30)
        if rec.tls:
            up = ssl.create_default_context().wrap_socket(up, server_hostname=rec.host)
        up.settimeout(None)
        head = f"{self.command} {self.path} HTTP/1.1\r\nHost: {rec.netloc}\r\n"
        head += "".join(f"{k}: {v}\r\n" for k, v in self.headers.items() if k.lower() != "host")
        up.sendall((head + "\r\n").encode("latin-1"))

        def pump(src, dst):
            try:
                while data := src.recv(65536):
                    dst.sendall(data)
            except OSError:
                pass
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        th = threading.Thread(target=pump, args=(up, self.connection), daemon=True, name=OWN)
        th.start()
        pump(self.connection, up)
        th.join(5)
        up.close()


def _test_id(nodeid: str) -> str:
    """和 junit.xml 里的写法一致：tests/test_x.py::test_y → tests.test_x::test_y。"""
    from _pytest.junitxml import mangle_test_address
    names = mangle_test_address(nodeid)
    return ".".join(names[:-1]) + "::" + names[-1]


def pytest_configure(config):
    global _rec
    url, path = os.environ.get("QA_TARGET_URL") or "", os.environ.get("QA_RECORD_FILE") or ""
    if path and url.startswith(("http://", "https://")):
        _rec = Recorder(url, path)
        os.environ["QA_TARGET_URL"] = _rec.url
        for k in ("NO_PROXY", "no_proxy"):  # 机器上设了代理时，发给本机转发服务的请求不能绕出去
            os.environ[k] = ",".join(x for x in (os.environ.get(k), "127.0.0.1") if x)


def pytest_runtest_logstart(nodeid, location):
    if _rec:
        _rec.test, _rec.before = _test_id(nodeid), set(threading.enumerate())  # 用例开始前就在跑的线程不算


def pytest_unconfigure(config):
    global _rec
    if _rec:
        _rec.close()
        _rec = None
