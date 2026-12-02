"""Antigravity MCP entry point and local dashboard HTTP server."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

from usage import APP_DATA, ROOT, UUID, Usage, LaunchModelCatalog, quota_snapshot, report_options, retain_quota
from composer_status import desktop_launch, desktop_pages, sidebar_settings
from pricing import refresh_sources


ASSETS = {
    "": ("dashboard.html", "text/html"),
    "theme.css": ("theme.css", "text/css"),
    "dashboard.css": ("dashboard.css", "text/css"),
    "dashboard.js": ("dashboard.js", "text/javascript"),
}


class Dashboard(HTTPServer):
    def __init__(self, token, app_data=APP_DATA):
        super().__init__(("127.0.0.1", 0), Handler)
        self.prefix = "/" + token + "/"
        self.fx_executor = ThreadPoolExecutor(max_workers=1)
        self.usage = Usage(app_data, fx_executor=self.fx_executor)
        self.app_data = app_data
        self.timeout = 2
        self.last_used = time.monotonic()
        self.quota = None
        self.quota_checked = 0
        self.quota_scope = None
        self.catalogs = LaunchModelCatalog(app_data)
        self.catalog_port = None
        self.prices_due = 0
        self.prices_job = None

    def server_close(self):
        self.fx_executor.shutdown(wait=False, cancel_futures=True)
        super().server_close()

    def quotas(self, force=False):
        interval = 60 if self.quota and self.quota["available"] else 10
        if force or self.quota is None or time.monotonic() - self.quota_checked >= interval:
            port = self.window_port()
            try:
                launch = desktop_launch()[1] if self.app_data == APP_DATA else None
            except (OSError, ValueError, IndexError):
                launch = None
            scope = (launch, port)
            if scope != self.quota_scope:
                self.quota = None
                self.quota_scope = scope
            current = quota_snapshot(self.app_data, https_port=port, read_scope=True)
            self.quota = retain_quota(current, self.quota if port is not None else None)
            self.quota_checked = time.monotonic()
        elif self.quota.get("stale"):
            self.quota = retain_quota({"available": False, "groups": []}, self.quota)
        return self.quota

    def models(self):
        now = time.monotonic()
        if now >= self.prices_due and not (self.prices_job and self.prices_job.is_alive()):
            self.prices_due = now + 300
            self.prices_job = Thread(target=refresh_sources, args=(self.app_data,), daemon=True)
            self.prices_job.start()
        try:
            launch = desktop_launch()[1] if self.app_data == APP_DATA else None
        except (OSError, ValueError, IndexError):
            launch = None
        if launch != self.catalogs.launch or self.catalog_port is None:
            self.catalog_port = self.window_port()
        return self.catalogs.get(launch, self.catalog_port)

    def window_port(self):
        if self.app_data != APP_DATA:
            return None
        try:
            ports = {int(authority.rsplit(":", 1)[-1]) for _, authority in desktop_pages().values()}
            return next(iter(ports)) if len(ports) == 1 else None
        except (OSError, ValueError, IndexError):
            return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, data, media, status=200):
        self.send_response(status)
        self.send_header("Content-Type", media + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionError, OSError):
            pass

    def json(self, value, status=200):
        self.respond(json.dumps(value, ensure_ascii=False, allow_nan=False).encode(),
                     "application/json", status)

    def do_GET(self):
        url = urlsplit(self.path)
        if (self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                or not url.path.startswith(self.server.prefix)):
            self.json({"error": "页面不存在"}, 404)
            return
        self.server.last_used = time.monotonic()
        route = url.path[len(self.server.prefix):]
        if route in ASSETS:
            name, media = ASSETS[route]
            self.respond((ROOT / "web" / name).read_bytes(), media)
            return
        if route != "data":
            self.json({"error": "页面不存在"}, 404)
            return
        args = {key: values[-1] for key, values in parse_qs(url.query).items()}
        try:
            hours = args.get("hours", "")
            quota = self.server.quotas(force=args.get("refresh") == "1")
            report = self.server.usage.report(
                args.get("start", ""), args.get("end", ""), args.get("conversation", ""),
                args.get("fx") == "1", args.get("only") == "1", self.server.models(),
                int(hours) if hours.isdigit() else 0, args.get("day") == "1", health=True,
                health_window=args.get("health_window", "24h"), budgets=sidebar_settings()["budgets"],
                **report_options(args, quota, self.server.app_data),
            )
            report["quota"] = {key: value for key, value in quota.items() if not key.startswith("_")}
        except (ValueError, OSError) as error:
            self.json({"error": str(error) if isinstance(error, ValueError) else "暂时无法读取本地数据"}, 400)
            return
        self.json(report)


def launch(conversation=""):
    if conversation and not UUID.fullmatch(conversation):
        raise ValueError("请输入真实的 Antigravity 会话 UUID")
    with tempfile.TemporaryDirectory(prefix="agy-usage-") as folder:
        ready = Path(folder) / "ready"
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        child = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--serve", str(ready)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
        )
        for _ in range(60):
            if ready.is_file():
                url = ready.read_text(encoding="utf-8")
                return url + ("?" + urlencode({"conversation": conversation}) if conversation else "")
            if child.poll() is not None:
                break
            time.sleep(0.05)
        if child.poll() is None:
            child.terminate()
        raise RuntimeError("本地看板未能启动")


def serve(ready):
    with Dashboard(secrets.token_urlsafe(24)) as server:
        temporary = ready.with_suffix(".tmp")
        temporary.write_text(f"http://127.0.0.1:{server.server_port}{server.prefix}", encoding="utf-8")
        temporary.replace(ready)
        while time.monotonic() - server.last_used < 600:
            server.handle_request()


TOOL = {
    "name": "open_dashboard",
    "description": "打开 Antigravity 本地用量看板。只返回一个本机浏览器链接。",
    "inputSchema": {"type": "object", "properties": {
        "conversation_id": {"type": "string", "description": "可选。已知的真实 Antigravity 会话 UUID。"}
    }, "additionalProperties": False},
}


def mcp():
    for line in sys.stdin.buffer:
        request = {}
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                continue
            method = request.get("method")
            if "id" not in request:
                continue
            params = request.get("params") or {}
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"} else "2025-06-18"
                result = {"protocolVersion": version, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "agy-usage", "version": "1.0.0"}}
            elif method == "tools/list":
                result = {"tools": [TOOL]}
            elif method == "tools/call" and params.get("name") == TOOL["name"]:
                arguments = params.get("arguments") or {}
                try:
                    url = launch(arguments.get("conversation_id", ""))
                    result = {"content": [{"type": "text", "text": f"[打开 Antigravity 用量看板]({url})"}]}
                except (OSError, ValueError, RuntimeError, TypeError):
                    result = {"isError": True, "content": [{"type": "text", "text": "看板未启动。请检查本机 Python 和会话 ID。"}]}
            elif method == "ping":
                result = {}
            else:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                  "error": {"code": -32601, "message": "Method not found"}}), flush=True)
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
        except (ValueError, AttributeError, TypeError):
            identifier = request.get("id") if isinstance(request, dict) else None
            print(json.dumps({"jsonrpc": "2.0", "id": identifier,
                              "error": {"code": -32600, "message": "Invalid request"}}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcp", action="store_true")
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--start", default="")
    args = parser.parse_args()
    if args.mcp:
        mcp()
    elif args.serve:
        serve(args.serve)
    else:
        webbrowser.open(launch(args.start))
