"""Do not change the dedicated Chrome (port 9333) visibility or focus.

Opening pages must use Target.createTarget with background=true and focus=false.
This module must not set visible, frontmost, hide, or activate the dedicated
Chrome — including to "put it back" after work. A user who opens Chrome9333
must be left alone.

set_visible(True) still raises, so old restore-to-front callers cannot sneak
back in. set_visible(False), ensure_hidden, and keep_chrome_in_background are
no-ops and never call System Events.
"""
from __future__ import annotations
import contextlib
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse


def _port_from_cdp(cdp_url: str) -> int:
    return int(urlparse(cdp_url).port or 9333)


def _env_enabled() -> bool:
    env = os.environ.get('SANSHENG_CHROME_BACKGROUND', '0').strip().lower()
    return env in ('1', 'true', 'yes', 'on')


def _manual_login() -> bool:
    flag = Path.home()/'.config/sansheng-distribute/manual-login.flag'
    return flag.exists() and time.time()-flag.stat().st_mtime < 2*3600


def dedicated_chrome_pid(port: int = 9333) -> int | None:
    out = subprocess.check_output(['ps', '-ax', '-o', 'pid=,command='], text=True)
    needle = f'--remote-debugging-port={port}'
    for line in out.splitlines():
        if needle not in line:
            continue
        if 'Google Chrome.app/Contents/MacOS/Google Chrome' not in line:
            continue
        if '--type=' in line:
            continue
        return int(line.split(None, 1)[0])
    return None


def _osascript(script: str) -> str:
    r = subprocess.run(['/usr/bin/osascript', '-e', script],
                      capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or 'osascript failed')
    return (r.stdout or '').strip()


def set_visible(pid: int, visible: bool) -> None:
    """Never change macOS visibility. True is rejected; False is ignored."""
    if visible:
        raise RuntimeError('禁止把专用 Chrome 设为 visible=true / 提到前台')
    # Also do not hide. User-opened Chrome9333 must not be pulled back.


def visible_and_frontmost(pid: int) -> tuple[bool, bool]:
    out = _osascript(
        f'tell application "System Events" to tell '
        f'(first process whose unix id is {pid}) to get {{visible, frontmost}}')
    parts = [p.strip().lower() for p in out.replace('{', '').replace('}', '').split(',')]
    if len(parts) < 2:
        raise RuntimeError(f'unexpected visibility reply: {out!r}')
    return parts[0] == 'true', parts[1] == 'true'


def is_frontmost(pid: int) -> bool:
    return visible_and_frontmost(pid)[1]


def ensure_hidden(cdp_url: str = 'http://127.0.0.1:9333') -> None:
    """No-op. Scripts must not hide or show the dedicated Chrome."""
    return


@contextlib.contextmanager
def keep_chrome_in_background(cdp_url: str = 'http://127.0.0.1:9333', *, enabled: bool | None = None):
    """Compatibility wrapper; does not change Chrome visibility."""
    yield
