import io
import socket
import sys
import unittest
from contextlib import redirect_stderr
from tempfile import TemporaryDirectory
from threading import Thread
from pathlib import Path
from unittest.mock import patch

from qoj_submitter.workbench import WorkbenchSession


@unittest.skipUnless(sys.platform == "linux", "Firefox background uses a Linux Unix socket")
class FirefoxBackgroundTests(unittest.TestCase):
    def test_firefox_background_connects_without_opening_a_page(self):
        profile = "2f099923-91d1-4b09-b3fd-2fc0a6298244"
        origin = "moz-extension://" + profile
        with TemporaryDirectory() as temporary, socket.socket(socket.AF_UNIX) as listener:
            runtime = Path(temporary)
            directory = runtime / "qoj-vp"
            directory.mkdir(mode=0o700)
            listener.bind(str(directory / f"{profile}.sock"))
            listener.listen()
            listener.settimeout(2)

            def accept():
                with listener.accept()[0] as connection:
                    connection.recv(256)
                    connection.sendall(b"ok\n")

            worker = Thread(target=accept)
            worker.start()
            try:
                with patch.dict("os.environ", {"XDG_RUNTIME_DIR": str(runtime)}), \
                        patch("qoj_submitter.workbench.firefox_profile", return_value=runtime), \
                        patch("qoj_submitter.workbench.firefox_extension_origin", return_value=origin), \
                        patch("qoj_submitter.workbench.open_page") as open_page, \
                        redirect_stderr(io.StringIO()) as output, \
                        WorkbenchSession(executable="firefox-esr") as session:
                    session.start()
                    self.assertTrue(session.background)
                    self.assertEqual(output.getvalue(), "")
                    open_page.assert_not_called()
            finally:
                worker.join()
