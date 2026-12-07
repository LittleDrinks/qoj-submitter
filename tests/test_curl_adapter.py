import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from qoj_submitter.curl_adapter import CurlAdapter


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.calls.append((self.client_address, self.command, self.headers.get("Content-Length")))
        self.send_response(200)
        self.send_header("Set-Cookie", "session=test-session; Path=/; HttpOnly")
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"ready")

    def do_POST(self):
        self.server.calls.append((self.client_address, self.command, self.headers.get("Content-Length")))
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.reply(200 if self.headers.get("Cookie") == "session=test-session"
                   and b"sample-code" in body else 400, b"ok")


class CurlTransportTests(unittest.TestCase):
    def test_cookie_and_multipart_round_trip(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.calls = []
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        session = requests.Session()
        session.trust_env = False
        session.mount("http://", CurlAdapter())
        url = f"http://127.0.0.1:{server.server_port}/"
        try:
            with session.get(url, timeout=5, stream=True) as response:
                self.assertEqual(list(response.iter_content(2)), [b"re", b"ad", b"y"])
            self.assertTrue(response.raw.closed)
            response = session.post(url, files={"code": ("a.cpp", b"sample-code")}, timeout=5)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(session.get(url, timeout=5).text, "ready")
            self.assertEqual(len({call[0] for call in server.calls}), 1)
            self.assertIsNone(server.calls[2][2])
        finally:
            session.close()
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    unittest.main()
