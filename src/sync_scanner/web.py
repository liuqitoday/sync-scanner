"""Small authenticated HTTP server using only the Python standard library."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from http.cookies import SimpleCookie
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import stat
import time
from urllib.parse import parse_qs, urlsplit

from .errors import LockBusy, ScannerError
from .web_data import Dashboard, WebError, check_web_path, read_file


STATIC = Path(__file__).with_name("web_static")
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}


def access_token(path, config, config_path=None):
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    resolved = str(path.resolve())
    try:
        check_web_path(path, config)
    except WebError as exc:
        raise ScannerError(str(exc))
    if config_path and resolved in (str(Path(config_path).resolve()), str(Path(str(config_path) + ".web-backup").resolve())):
        raise ScannerError("页面口令文件不能使用配置文件或其备份文件")
    try:
        descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        descriptor = None
    if descriptor is not None:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    metadata = os.lstat(str(path))
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ScannerError("页面口令文件必须是权限 600 的普通文件")
    try:
        token = read_file(path, 4096).decode("ascii").strip()
    except (UnicodeError, WebError):
        raise ScannerError("页面口令文件需要 32 到 4096 个 ASCII 字符")
    if len(token) < 32:
        raise ScannerError("页面口令至少需要 32 个字符")
    return token


class DashboardServer(HTTPServer):
    # Single request worker bounds memory and CPU. HTTP/1.0 closes connections;
    # the socket timeout bounds an incomplete request, with no worker pool.
    allow_reuse_address = True
    request_queue_size = 8
    request_timeout = 3

    def __init__(self, address, dashboard, token):
        self.dashboard = dashboard
        self.token = token
        self.sessions = {}
        self.login_after = 0
        super().__init__(address, Handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(self.request_timeout)
        return connection, address


class RequestReader(io.RawIOBase):
    """Bound total request input time, including fragmented headers and body."""

    def __init__(self, connection, timeout):
        super().__init__()
        self.connection = connection
        self.deadline = time.monotonic() + timeout

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("request input deadline exceeded")
        self.connection.settimeout(remaining)
        return self.connection.recv_into(buffer)


class Handler(BaseHTTPRequestHandler):
    server_version = "sync-scanner"
    sys_version = ""

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(RequestReader(self.connection, self.server.request_timeout))

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, *args):
        # Access tokens, file paths and recurring polls need no access log.
        pass

    def respond(self, status, value, content_type="application/json; charset=utf-8", cookie=None):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        # The input deadline must not constrain database computation or the
        # response. sendall applies this timeout to the complete write.
        self.connection.settimeout(self.server.request_timeout)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            self.close_connection = True

    def origin(self):
        host = self.headers.get("Host", "")
        try:
            parsed = urlsplit("http://" + host)
            if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
                raise ValueError()
            if parsed.hostname != "localhost":
                ipaddress.IPv4Address(parsed.hostname)
            if (parsed.port or 80) != self.server.server_port:
                raise ValueError()
        except (ValueError, TypeError):
            raise WebError("请使用 NAS 的 IP 地址及本服务端口访问", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise WebError("不允许跨站访问", 403)
        return "http://" + host

    def authorized(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            value = cookie.get("scanner_session")
            token = value.value if value else ""
        except Exception:
            token = ""
        expiry = self.server.sessions.get(token, 0)
        return expiry > time.time()

    def body(self):
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json" or self.headers.get("Transfer-Encoding"):
            raise WebError("需要 JSON 请求")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise WebError("无效的请求长度")
        if not 0 < length <= 128 * 1024:
            raise WebError("请求过大或为空", 413)
        try:
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError()
            return json.loads(data.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeError, RecursionError):
            raise WebError("请求不是有效 JSON")

    def handle_route(self, post=False):
        try:
            origin = self.origin()
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if not post and path in ASSETS:
                name, content_type = ASSETS[path]
                self.respond(200, (STATIC / name).read_bytes(), content_type)
                return
            if post and (self.headers.get("Origin") != origin or self.headers.get("X-Scanner-Request") != "1"):
                raise WebError("请求来源校验失败，请重新打开页面", 403)
            if post and path == "/api/login":
                if time.monotonic() < self.server.login_after:
                    raise WebError("请稍后再试", 429)
                payload = self.body()
                token = payload.get("token") if isinstance(payload, dict) else None
                if not isinstance(token, str) or not secrets.compare_digest(token.encode("utf-8"), self.server.token.encode("utf-8")):
                    self.server.login_after = time.monotonic() + 2
                    raise WebError("访问口令不正确", 401)
                self.server.sessions = {k: v for k, v in self.server.sessions.items() if v > time.time()}
                if len(self.server.sessions) >= 16:
                    self.server.sessions.pop(next(iter(self.server.sessions)))
                session = secrets.token_urlsafe(32)
                self.server.sessions[session] = time.time() + 8 * 3600
                self.respond(200, {"ok": True}, cookie="scanner_session=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800" % session)
                return
            if not self.authorized():
                raise WebError("请先输入访问口令", 401)
            if not post and path == "/api/session":
                self.respond(200, {"authenticated": True})
            elif post and path == "/api/logout":
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                if cookie.get("scanner_session"):
                    self.server.sessions.pop(cookie["scanner_session"].value, None)
                self.respond(200, {"ok": True}, cookie="scanner_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            elif not post and path == "/api/status":
                self.respond(200, self.server.dashboard.snapshot())
            elif not post and path == "/api/config":
                self.respond(200, self.server.dashboard.config_view())
            elif post and path == "/api/config":
                self.respond(200, self.server.dashboard.save_config(self.body()))
            elif not post and path == "/api/config/deletion-policy":
                destinations = query.get("destination", [])
                if len(destinations) != 1:
                    raise WebError("请选择一个目的地")
                self.respond(200, self.server.dashboard.deletion_policy_view(destinations[0]))
            elif post and path == "/api/config/deletion-policy":
                self.respond(200, self.server.dashboard.save_deletion_policy(self.body()))
            elif not post and path == "/api/config/rollback":
                self.respond(200, self.server.dashboard.rollback_view())
            elif post and path == "/api/config/rollback":
                self.respond(200, self.server.dashboard.rollback_config(self.body()))
            elif not post and path.startswith("/api/runs/"):
                raw_page = query.get("event_page", ["1"])[0]
                try:
                    event_page = int(raw_page)
                except (TypeError, ValueError):
                    raise WebError("事件页码必须是正整数")
                if event_page < 1:
                    raise WebError("事件页码必须是正整数")
                self.respond(200, self.server.dashboard.run_detail(
                    path[len("/api/runs/"):], event_page=event_page,
                    event_kind=query.get("event_kind", ["all"])[0], event_path=query.get("event_path", [""])[0]))
            else:
                raise WebError("页面或接口不存在", 404)
        except WebError as exc:
            payload = {"error": str(exc)}
            if exc.code:
                payload["code"] = exc.code
            if exc.field:
                payload["field"] = exc.field
            self.respond(exc.status, payload)
        except (TimeoutError, socket.timeout):
            self.close_connection = True
            self.respond(408, {"error": "请求接收超时，请重新打开页面"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except LockBusy:
            self.respond(409, {"error": "备份或维护任务正在运行，请等待结束后保存配置", "code": "TASK_BUSY"})
        except (ScannerError, OSError, ValueError, sqlite3.DatabaseError):
            self.respond(503, {"error": "暂时无法读取或保存，请检查本地配置、文件权限及账本状态"})

    def do_GET(self):
        self.handle_route()

    def do_POST(self):
        self.handle_route(post=True)


def serve(args, config):
    try:
        ipaddress.IPv4Address(args.host)
    except ValueError:
        raise ScannerError("--host 必须是 IPv4 地址，例如 127.0.0.1 或 0.0.0.0")
    if args.port > 65535:
        raise ScannerError("端口必须在 1 到 65535 之间")
    token_path = os.path.abspath(os.path.expanduser(args.token_file or (args.config + ".web-token")))
    if Path(token_path).resolve() == Path(args.config).resolve():
        raise ScannerError("页面口令文件不能使用配置文件本身")
    token = access_token(token_path, config, args.config)
    server = DashboardServer((args.host, args.port), Dashboard(args.config, args.read_only), token)
    print("状态页面已启动：http://%s:%d" % (args.host, args.port), flush=True)
    print("首次访问请输入口令文件中的内容：%s" % token_path, flush=True)
    try:
        server.serve_forever(poll_interval=1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return {"command": "web", "exit_code": 0, "note": "状态页面服务已停止，计划备份任务不受影响"}
