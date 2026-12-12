"""Use the signed-in QOJ VP browser via an ephemeral loopback connection."""

import base64
from configparser import ConfigParser, Error as ConfigError
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import secrets
import shutil
import socket
import stat
import sys
from threading import Thread
from uuid import UUID

import requests

from .browser import open_page
from .client import BrowserConnectionError, QojError


EXTENSION_ORIGIN = "chrome-extension://ckchbpflecnnhgdlnhcephoepkadfbfa"
FIREFOX_EXTENSION_ID = "qoj-vp@littledrinks.local"
FIREFOX_EXECUTABLES = ("firefox-esr", "firefox")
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
                or not bridge.accepts_origin(self.headers.get("Origin"))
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


def firefox_profile(executable):
    override = os.environ.get("QOJ_FIREFOX_PROFILE")
    if override:
        return Path(override).expanduser()

    profile_root = Path.home() / ".mozilla"
    names = ("firefox-esr", "firefox") if Path(executable).name == "firefox-esr" else ("firefox", "firefox-esr")
    for name in names:
        root = profile_root / name
        profiles = ConfigParser(interpolation=None)
        try:
            profiles.read(root / "profiles.ini", encoding="utf-8")
            defaults = {root / profiles[section]["Default"] for section in profiles.sections()
                        if section.startswith("Install") and profiles[section].get("Default")}
            if not defaults:
                defaults = {root / profiles[section]["Path"] for section in profiles.sections()
                            if section.startswith("Profile") and profiles[section].get("Default") == "1"}
        except (OSError, UnicodeError, ConfigError, KeyError):
            continue
        if len(defaults) == 1:
            return defaults.pop()
        if defaults:
            raise QojError("Several Firefox profiles are configured. Set QOJ_FIREFOX_PROFILE to the profile directory shown in about:support.")
    raise QojError("Firefox profile not found. Set QOJ_FIREFOX_PROFILE to the profile directory shown in about:support.")


def firefox_extension_origin(profile):
    preference = 'user_pref("extensions.webextensions.uuids", '
    try:
        for line in (profile / "prefs.js").read_text(encoding="utf-8").splitlines():
            if line.startswith(preference) and line.endswith(");"):
                uuids = json.loads(json.loads(line[len(preference):-2]))
                return "moz-extension://" + str(UUID(uuids[FIREFOX_EXTENSION_ID]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    raise QojError("Open Firefox with QOJ VP installed before connecting from the terminal.")


def connect_firefox_background(origin, port, token):
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    directory = runtime / "qoj-vp"
    path = directory / f"{origin.removeprefix('moz-extension://')}.sock"
    try:
        details = directory.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077:
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1)
            connection.connect(str(path))
            connection.sendall(json.dumps({"port": port, "token": token}).encode("utf-8") + b"\n")
            with connection.makefile("rb") as response:
                return response.readline(4) == b"ok\n"
    except OSError:
        return False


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
        self.origin = EXTENSION_ORIGIN
        self.background = False

    def accepts_origin(self, origin):
        # Firefox can omit Origin for extension fetches covered by host_permissions.
        # Every request still needs the per-command bearer and exact loopback Host.
        return origin == self.origin or (origin is None and self.origin.startswith("moz-extension://"))

    def start(self):
        executable = self.executable or os.environ.get("QOJ_BROWSER") or chromium()
        if not executable:
            executable = shutil.which("firefox-esr") or shutil.which("firefox")
        if executable and Path(executable).name in FIREFOX_EXECUTABLES:
            profile = firefox_profile(executable).resolve()
            self.origin = firefox_extension_origin(profile)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.server.bridge = self
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        token = self.authorization.decode().split()[1]
        if (sys.platform == "linux" and not self.manual and self.origin.startswith("moz-extension://")
                and connect_firefox_background(self.origin, self.server.server_port, token)):
            self.background = True
            return
        url = f"{self.origin}/cli.html#{self.server.server_port}/{token}"
        print(f"Connect QOJ VP in your browser: {url}", file=sys.stderr, flush=True)
        if not self.manual and executable:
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
                if self.background:
                    raise QojError("QOJ VP did not respond in Firefox. Restart Firefox and try again.") from exc
                raise QojError("QOJ VP did not connect. Open the link above in the browser with QOJ VP installed.") from exc
            raise requests.ConnectionError("QOJ VP did not return the browser response") from exc
        finally:
            self.pending.pop(identifier, None)
        self.connected = True
        if error := reply.get("error"):
            detail = error if isinstance(error, str) and re.fullmatch(r"[A-Z_]{4,40}", error) else "BROWSER_REQUEST_FAILED"
            raise BrowserConnectionError(f"QOJ VP browser request failed ({detail})")
        try:
            payload = reply["response"]
            response = requests.Response()
            response.status_code = int(payload["status"])
            response.url = payload["url"]
            response.headers = requests.structures.CaseInsensitiveDict(payload["headers"])
            response._content = base64.b64decode(payload["bodyBase64"], validate=True)
            response._content_consumed = True
            response.encoding = requests.utils.get_encoding_from_headers(response.headers) or "utf-8"
            return response
        except (KeyError, TypeError, ValueError) as exc:
            raise requests.RequestException("QOJ VP returned an invalid response") from exc
