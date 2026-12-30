"""Loopback dashboard. Each transfer runs in its own asyncio context."""

import asyncio
import json
import secrets
import socketserver
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .cli import dispatch
from .monitor import listener
from .transports import smb
from .transports.base import destination


def options(data):
    mode = data.get("command")
    if mode not in ("upload", "sync", "probe", "resume"):
        raise ValueError("请选择操作")
    if mode == "resume":
        return {"command": mode, "task": data["task"].strip(), "json": True}
    dest = data["dest"].strip()
    if dest.startswith("smb://"):
        smb.parse(dest)
    elif mode == "sync":
        raise ValueError("增量补传仅支持 SMB")
    else:
        destination(dest)
    opts = {"command": mode, "dest": dest, "json": True}
    if mode == "probe":
        return opts
    if not data["source"].strip():
        raise ValueError("请选择源目录")
    jobs = int(data.get("jobs") or 0)
    if jobs < 0:
        raise ValueError("并发上限须为正整数或留空")
    opts.update(
        source=str(Path(data["source"]).expanduser().absolute()),
        jobs=jobs or None,
        sha256=data.get("sha256") is True,
        dry_run=data.get("dry_run") is True,
    )
    if mode == "upload":
        strategy = data.get("strategy", "auto")
        if strategy not in ("auto", "tar", "rsync"):
            raise ValueError("不支持的传输方式")
        opts.update(strategy=strategy, _bench=None)
    return opts


class Dashboard:
    def __init__(self):
        self.lock = threading.RLock()
        self.current = {}
        self.history = []
        self.worker = None
        self.loop = None
        self.task = None
        self.stopping = False

    def start(self, data):
        opts = options(data)
        pair = (data.get("user", ""), data.get("password", ""))
        if not all(isinstance(s, str) for s in pair):
            raise ValueError("无效凭据")
        if any(pair) and not all(pair):
            raise ValueError("请填写完整的 SMB 用户名和密码")
        with self.lock:
            if self.current.get("active"):
                raise ValueError("已有任务正在执行")
            self.stopping = False
            self.current = {
                "active": True,
                "started": time.time(),
                "phase": "准备中",
                "command": opts["command"],
                "dest": opts.get("dest", ""),
                "source": opts.get("source", ""),
                "preview": opts.get("dry_run", False),
            }
            self.worker = threading.Thread(
                target=self.run, args=(opts, pair), daemon=False
            )
            self.worker.start()

    def update(self, event):
        with self.lock:
            if self.stopping and event.get("phase") == "发布文件":
                raise asyncio.CancelledError
            self.current.update(event)

    def run(self, opts, pair):
        async def execute():
            with self.lock:
                if self.stopping:
                    raise asyncio.CancelledError
                self.loop = asyncio.get_running_loop()
                self.task = asyncio.current_task()
            listener.set(self.update)
            smb.session_credentials.set(pair)
            if opts["command"] == "probe":
                self.update({"phase": "探测带宽"})
            return await dispatch(opts)

        try:
            result = asyncio.run(execute())
            details = {
                k: result[k]
                for k in (
                    "matched",
                    "missing_files",
                    "missing_bytes",
                    "missing_dirs",
                    "extra_entries",
                    "uploaded",
                    "task",
                    "latency_ms",
                    "bytes_per_second",
                    "files",
                    "bytes",
                    "peak_workers",
                    "retries",
                    "compare_seconds",
                )
                if k in result
            }
            if result.get("uploaded") and result.get("seconds"):
                details["bytes_per_second"] = (
                    result["missing_bytes"] / result["seconds"]
                )
            for k in ("conflicts", "skipped"):
                names = result.get(k, [])
                details[k] = len(names)
                if names:
                    details[k + "_sample"] = names[:20]
            final = {
                "phase": "已完成" if not details["conflicts"] else "完成 · 有冲突",
                "result": details,
            }
        except asyncio.CancelledError:
            final = {"phase": "已停止"}
        except Exception as exc:  # noqa: BLE001 - isolate failed jobs from the server
            msg = str(exc) or type(exc).__name__
            if pair[1]:
                msg = msg.replace(pair[1], "***")
            final = {"phase": "失败", "error": msg[:1000]}
        with self.lock:
            self.current.update(final, active=False, ended=time.time(), workers=0)
            self.history = [self.current.copy(), *self.history[:19]]
            self.loop = self.task = None

    def stop(self):
        with self.lock:
            if not self.current.get("active") or self.stopping:
                return
            if self.current["phase"] == "发布文件":
                raise ValueError("正在发布已校验的文件，请等待完成")
            self.stopping = True
            if self.loop and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.task.cancel)

    def snapshot(self):
        with self.lock:
            cur = self.current.copy()
            if self.stopping and cur.get("active"):
                cur["phase"] = "正在停止"
            return {
                "current": cur,
                "history": self.history,
                "picker": sys.platform == "darwin",
            }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200, mime="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; style-src 'self' 'unsafe-inline'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def valid(self):
        return self.headers.get(
            "Host"
        ) == self.server.address and secrets.compare_digest(
            self.headers.get("X-Flasher", "").encode(), self.server.token.encode()
        )

    def do_GET(self):
        assets = {
            "/": ("index.html", "text/html"),
            "/app.js": ("app.js", "text/javascript"),
            "/app.css": ("app.css", "text/css"),
        }
        if self.path in assets and self.headers.get("Host") == self.server.address:
            name, mime = assets[self.path]
            return self.reply(
                (Path(__file__).parent / "static" / name).read_bytes(), mime=mime
            )
        if self.path == "/api/state" and self.valid():
            return self.reply(self.server.dashboard.snapshot())
        self.reply({}, 403)

    def do_POST(self):
        if (
            not self.valid()
            or self.headers.get("Origin") != "http://" + self.server.address
            or self.headers.get_content_type() != "application/json"
        ):
            return self.reply({}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                return self.reply({}, 413)
            data = json.loads(self.rfile.read(length))
            if self.path == "/api/start":
                self.server.dashboard.start(data)
            elif self.path == "/api/stop":
                self.server.dashboard.stop()
            elif self.path == "/api/folder" and sys.platform == "darwin":
                proc = subprocess.run(
                    ["osascript", "-e", "POSIX path of (choose folder)"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                return self.reply(
                    {"path": proc.stdout.rstrip("\n") if not proc.returncode else ""}
                )
            else:
                return self.reply({}, 404)
            self.reply({"ok": True})
        except (ValueError, KeyError, AttributeError, TypeError, OSError) as exc:
            self.reply({"error": str(exc)}, 400)


class LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        # Avoid HTTPServer's reverse DNS lookup for the fixed numeric loopback IP.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


def server(port):
    if not 0 <= port <= 65535:
        raise ValueError("Invalid port")
    http = LoopbackServer(("127.0.0.1", port), Handler)
    http.address = "127.0.0.1:" + str(http.server_port)
    http.token = secrets.token_urlsafe(32)
    http.dashboard = Dashboard()
    return http


def serve(port, no_open):
    with server(port) as http:
        url = f"http://{http.address}/#{http.token}"
        print(
            f"Flasher · 本机控制台（请勿分享链接）\n{url}\nCtrl+C 关闭服务", flush=True
        )
        if not no_open:
            webbrowser.open(url)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            if http.dashboard.current.get("phase") != "发布文件":
                http.dashboard.stop()
            if http.dashboard.worker:
                http.dashboard.worker.join()
