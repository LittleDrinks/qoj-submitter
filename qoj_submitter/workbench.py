"""Use the signed-in QOJ VP browser via an ephemeral loopback connection."""

import base64
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Empty, Queue
import secrets
import shutil
import sys
from threading import Thread

import requests

from .browser import open_page
from .client import QojError


EXTENSION_ORIGIN = "chrome-extension://ckchbpflecnnhgdlnhcephoepkadfbfa"
MAX_SOURCE = 512 * 1024
MAX_REPLY = 8 * 1024 * 1024


class BridgeHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *_args):
        pass

    def reply(self, status, data=None):
        body = json.dumps(data).encode("utf-8") if data is not None else b""
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        bridge = self.server.bridge
        if (self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                or self.headers.get("Origin") != EXTENSION_ORIGIN
                or not compare_digest(self.headers.get("Authorization", "").encode(),
                                           bridge.authorization)):
            self.reply(403)
            return
        if self.path == "/next":
            try:
                job = bridge.jobs.get(timeout=1)
            except Empty:
                self.reply(204)
            else:
                self.reply(200, job)
        elif self.path == "/result":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_REPLY:
                    raise ValueError()
                result = json.loads(self.rfile.read(length))
                if not isinstance(result, dict):
                    raise ValueError()
            except (ValueError, OSError):
                self.reply(400)
                return
            pending = bridge.pending.get(result.get("id")) if isinstance(result.get("id"), str) else None
            if pending is not None:
                pending.put_nowait(result)
            self.reply(204)
        else:
            self.reply(404)


def chromium():
    executable = os.environ.get("QOJ_BROWSER")
    if executable:
        return executable
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        if executable := shutil.which(name):
            return executable
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if directory := os.environ.get(variable):
            path = Path(directory) / "Google/Chrome/Application/chrome.exe"
            if path.is_file():
                return str(path)
    path = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return str(path) if path.is_file() else None


class WorkbenchSession(requests.Session):
    def __init__(self, *, executable=None, manual=False, connect_timeout=90):
        super().__init__()
        self.executable = executable
        self.manual = manual
        self.connect_timeout = connect_timeout
        self.authorization = ("Bearer " + secrets.token_urlsafe(32)).encode()
        self.jobs = Queue()
        self.pending = {}
        self.server = None
        self.thread = None
        self.connected = False

    def start(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.server.bridge = self
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        token = self.authorization.decode().split()[1]
        url = f"{EXTENSION_ORIGIN}/cli.html#{self.server.server_port}/{token}"
        print(f"Connect QOJ VP in your browser: {url}", file=sys.stderr, flush=True)
        if not self.manual and (executable := self.executable or chromium()):
            open_page(url, executable=executable)

    def close(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = None
        super().close()

    def request(self, method, url, **kwargs):
        files = []
        for field, (filename, source, content_type) in (kwargs.get("files") or {}).items():
            if len(source) > MAX_SOURCE:
                raise QojError("Browser submissions support source files up to 512 KiB")
            files.append({"field": field, "filename": filename, "contentType": content_type,
                          "contentsBase64": base64.b64encode(source).decode("ascii")})
        timeout = float(kwargs.get("timeout", 20))
        job = {"method": method, "url": url, "allowRedirects": False,
               "timeoutMs": int(timeout * 1000), "data": kwargs.get("data"), "files": files}
        if self.server is None:
            self.start()
        identifier = secrets.token_hex(16)
        result = self.pending[identifier] = Queue()
        self.jobs.put({"id": identifier, "request": job})
        try:
            reply = result.get(timeout=timeout + 10 if self.connected else self.connect_timeout)
        except Empty as exc:
            if not self.connected:
                raise QojError("QOJ VP did not connect. Open the link above in the browser with QOJ VP installed.") from exc
            raise requests.ConnectionError("QOJ VP did not return the browser response") from exc
        finally:
            self.pending.pop(identifier, None)
        self.connected = True
        if reply.get("error"):
            raise requests.RequestException("QOJ VP could not complete the browser request")
        try:
            payload = reply["response"]
            response = requests.Response()
            response.status_code = int(payload["status"])
            response.url = payload["url"]
            response.headers = requests.structures.CaseInsensitiveDict(payload["headers"])
            response._content = base64.b64decode(payload["bodyBase64"], validate=True)
            response.encoding = requests.utils.get_encoding_from_headers(response.headers) or "utf-8"
            return response
        except (KeyError, TypeError, ValueError) as exc:
            raise requests.RequestException("QOJ VP returned an invalid response") from exc
