"""Requests transport using libcurl for the QOJ main site."""

from email.message import Message
from io import BytesIO
from tempfile import TemporaryFile
from types import SimpleNamespace

import pycurl
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024


class AttachmentTooLarge(requests.RequestException):
    pass


class CurlAdapter(BaseAdapter):
    """Requests transport that keeps one libcurl handle so connections are reused."""
    def __init__(self):
        self.curl = None

    def _handle(self):
        if self.curl is None:
            self.curl = pycurl.Curl()
        return self.curl

    def _discard(self):
        if self.curl is not None:
            self.curl.close()
            self.curl = None

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        if cert or verify is not True:
            raise requests.RequestException("Unsupported libcurl transport option")
        curl = self._handle()
        # Preserve live connections and the DNS cache between commands.
        curl.reset()
        body = TemporaryFile() if stream else BytesIO()
        headers = Message()
        status = 0
        oversized = False

        def receive_header(line):
            nonlocal headers, status
            text = line.decode("iso-8859-1").strip()
            if text.startswith("HTTP/"):
                headers = Message()
                status = int(text.split()[1])
            elif ":" in text:
                name, value = text.split(":", 1)
                headers.add_header(name, value.strip())
            return len(line)

        try:
            curl.setopt(pycurl.URL, request.url)
            curl.setopt(pycurl.CUSTOMREQUEST, request.method)
            curl.setopt(pycurl.FOLLOWLOCATION, False)
            if stream:
                def write_chunk(chunk):
                    nonlocal oversized
                    if not 200 <= status < 300:
                        return len(chunk)
                    if body.tell() + len(chunk) > MAX_DOWNLOAD_BYTES:
                        oversized = True
                        return 0
                    return body.write(chunk)

                curl.setopt(pycurl.WRITEFUNCTION, write_chunk)
            else:
                curl.setopt(pycurl.WRITEFUNCTION, body.write)
            curl.setopt(pycurl.HEADERFUNCTION, receive_header)
            curl.setopt(pycurl.ACCEPT_ENCODING, "")
            curl.setopt(pycurl.HTTPHEADER, [f"{k}: {v}" for k, v in request.headers.items()
                                           if k.lower() != "accept-encoding"])
            if timeout is not None:
                value = timeout if isinstance(timeout, (int, float)) else max(timeout)
                curl.setopt(pycurl.TIMEOUT_MS, max(1, int(value * 1000)))
            if request.body is not None:
                data = request.body.encode() if isinstance(request.body, str) else request.body
                if not isinstance(data, bytes):
                    raise requests.RequestException("Unsupported streaming request body")
                curl.setopt(pycurl.POSTFIELDSIZE, len(data))
                curl.setopt(pycurl.POSTFIELDS, data)
            curl.perform()
            response = requests.Response()
            response.status_code = curl.getinfo(pycurl.RESPONSE_CODE)
            response.url = request.url
            response.request = request
            response.headers = CaseInsensitiveDict(headers.items())
            response.encoding = requests.utils.get_encoding_from_headers(response.headers)
            # requests.Session uses the original response headers to update its cookie jar.
            original = SimpleNamespace(msg=headers)
            if stream:
                body.seek(0)
                body._original_response = original
                # Requests calls release_conn after consuming the full body.
                body.release_conn = body.close
                response.raw = body
                body = None
            else:
                response._content = body.getvalue()
                response.raw = SimpleNamespace(_original_response=original)
            return response
        except pycurl.error as exc:
            code = exc.args[0]
            error = requests.RequestException
            if code == pycurl.E_OPERATION_TIMEDOUT:
                error = requests.Timeout
            elif code in (pycurl.E_COULDNT_RESOLVE_HOST, pycurl.E_COULDNT_RESOLVE_PROXY,
                          pycurl.E_COULDNT_CONNECT, pycurl.E_SEND_ERROR, pycurl.E_RECV_ERROR,
                          pycurl.E_GOT_NOTHING, pycurl.E_PARTIAL_FILE):
                error = requests.ConnectionError
            elif code in (pycurl.E_SSL_CACERT, pycurl.E_SSL_CONNECT_ERROR):
                error = requests.exceptions.SSLError
            self._discard()
            if oversized:
                raise AttachmentTooLarge("Attachment exceeds download size limit") from exc
            raise error(f"libcurl error {code}") from exc
        finally:
            if body is not None:
                body.close()

    def close(self):
        self._discard()
