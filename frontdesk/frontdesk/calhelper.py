"""Run the Calendar helper app (EventKit) and relay its output.

macOS grants calendar access per app. The helper is a small app bundle with its own name and
usage description, launched through LaunchServices so that the permission is asked once, in its
name, whatever terminal or agent runs the command.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .mailindex import MailError

APP_NAME = "Frontdesk Calendar.app"


def app_path() -> Path:
    default = f"~/Library/Scripts/mac-toolkit/frontdesk/{APP_NAME}"
    return Path(os.environ.get("FRONTDESK_CALENDAR_APP", default)).expanduser()


def run(args: list) -> int:
    app = app_path()
    if not (app / "Contents" / "MacOS" / "frontdesk-cal").exists():
        raise MailError(f"The Calendar helper is not installed ({app}). Run ./install.sh frontdesk from mac-toolkit.")
    tmp = Path(tempfile.mkdtemp(prefix="frontdesk-cal-"))
    try:
        out, err, status = tmp / "out", tmp / "err", tmp / "status"
        cmd = [
            "/usr/bin/open", "-W", "-n", "-g", "-a", str(app),
            "--stdout", str(out), "--stderr", str(err),
            "--args", "--status-file", str(status), *args,
        ]
        try:
            subprocess.run(cmd, check=False, timeout=240)
        except subprocess.TimeoutExpired as exc:
            raise MailError("The Calendar helper did not finish within 4 minutes.") from exc
        if out.exists():
            sys.stdout.write(out.read_text(encoding="utf-8", errors="replace"))
        if err.exists():
            sys.stderr.write(err.read_text(encoding="utf-8", errors="replace"))
        try:
            return int(status.read_text().strip())
        except (OSError, ValueError):
            return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
