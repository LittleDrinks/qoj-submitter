"""Open a QOJ page through the desktop's normal browser launcher."""

import os
import platform
import shutil
import subprocess
import sys


def open_page(url, *, executable=None, disabled=False):
    if disabled or (executable is None and not sys.stdin.isatty()):
        return
    try:
        if executable:
            # Resolve local paths before spawning, including paths with spaces.
            command = [shutil.which(executable) or os.path.abspath(executable), url]
        elif sys.platform == "win32":
            os.startfile(url)
            return
        elif sys.platform == "darwin":
            command = ["open", url]
        elif "microsoft" in platform.release().lower() and (launcher := shutil.which("rundll32.exe")):
            command = [launcher, "url.dll,FileProtocolHandler", url]
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            command = ["xdg-open", url]
        else:
            return
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError:
        # The terminal message always includes the URL for manual opening.
        pass
