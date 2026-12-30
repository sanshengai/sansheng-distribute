"""Dedicated Chrome on loopback. The default is attach_only.

Set browser_runtime.launch_mode or SANSHENG_BROWSER_LAUNCH_MODE to
attach_or_headless for on-demand, installed macOS Chrome. A self-started
browser lives only for the duration of connect(). Never use ephemeral
sessions for tasks that need to retain an editor between connections."""
from __future__ import annotations
import argparse
import base64
import contextlib
import contextvars
import ctypes
from dataclasses import dataclass
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from urllib.request import urlopen

from environment import load_profile, offline_only
from publish_core import PublishError, require_online_target
from chrome_background_guard import keep_chrome_in_background

ORIGINS = {
    'x': {'https://x.com'}, 'weibo': {'https://weibo.com', 'https://www.weibo.com'},
    'douyin': {'https://creator.douyin.com'}, 'bilibili': {'https://member.bilibili.com'},
    'wechat_channels': {'https://channels.weixin.qq.com'},
    'xiaohongshu': {'https://creator.xiaohongshu.com'}, 'wechat': {'https://mp.weixin.qq.com'},
}


def endpoint(value):
    try:
        parts = urlsplit(value)
        valid = (parts.scheme == 'http' and parts.hostname in {'127.0.0.1', 'localhost'} and parts.port
                 and parts.path in {'', '/'} and not parts.query and not parts.fragment
                 and not parts.username and not parts.password)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise PublishError('仅连接显式配置的本机专用 CDP 端点')
    return value.rstrip('/')


def browser_arguments(session):
    try:
        return session.send('Browser.getBrowserCommandLine')['arguments']
    except Exception:
        processes = session.send('SystemInfo.getProcessInfo')['processInfo']
        ids = [p['id'] for p in processes if p['type'] == 'browser']
        if len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0:
            raise PublishError('无法确定实际连接的浏览器进程')
        process = subprocess.run(['ps', '-ww', '-p', str(ids[0]), '-o', 'command='],
                                 capture_output=True, text=True, timeout=5)
        if process.returncode:
            raise PublishError('无法只读核对实际浏览器进程')
        values = re.findall(r'(?:^|\s)--user-data-dir=(.*?)(?=\s--[a-zA-Z]|$)', process.stdout.strip())
        return ['--user-data-dir=' + v for v in values]


def _launch_mode(profile):
    if not isinstance(profile, dict):
        raise PublishError('缺少浏览器配置')
    cfg = profile.get('browser_runtime', {})
    if not isinstance(cfg, dict):
        raise PublishError('browser_runtime 须为对象')
    mode = os.environ.get('SANSHENG_BROWSER_LAUNCH_MODE', cfg.get('launch_mode', 'attach_only'))
    if mode not in ('attach_only', 'attach_or_headless'):
        raise PublishError('launch_mode 仅支持 attach_only 或 attach_or_headless')
    return mode


def browser_config(profile):
    url, browser, _ = _settings(profile)
    return url, browser


def _settings(profile):
    mode = _launch_mode(profile)
    cfg = profile.get('browser_runtime', {})
    prefill = profile.get('browser_prefill') or {}
    url = cfg.get('cdp_url') or (prefill.get('cdp_url') if isinstance(prefill, dict) else None)
    browser = profile.get('browser_profile')
    if not isinstance(browser, str) or not Path(browser).is_absolute():
        raise PublishError('需要专用 browser_profile 绝对路径')
    # Keep the raw spelling until the directory has passed kernel validation.
    if (mode == 'attach_or_headless' and 'cdp_url' not in cfg
            and isinstance(prefill, dict) and 'cdp_url' not in prefill):
        return None, browser, mode
    return endpoint(url), browser, mode


class BrowserBusy(PublishError):
    """The caller may skip this attempt without treating it as a platform error."""


CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
MAIN = Path.home() / 'Library/Application Support/Google/Chrome'
LOCKS = Path.home() / '.local/state/sansheng-distribute/browser-locks'
if sys.platform == 'darwin':
    _libc = ctypes.CDLL(None)
    _sysctl = _libc.sysctl
    _sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
    _sysctl.restype = ctypes.c_int
    _proc_pidpath = _libc.proc_pidpath
    _proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    _proc_pidpath.restype = ctypes.c_int


@dataclass(frozen=True)
class ChromeSession:
    cdp_url: str
    profile_dir: Path
    owned: bool
    headless: bool
    pid: int
    ws_path: str


def _profile(value, *, existing=True):
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise PublishError('需要专用 Chrome 目录字符串') from exc
    if not isinstance(raw, str) or not raw:
        raise PublishError('缺少专用 Chrome 目录')
    p = Path(raw)
    if not p.is_absolute() or '..' in p.parts or p == Path('/') or '\0' in raw:
        raise PublishError('需要专用 Chrome 目录的绝对路径')
    folded = Path(raw.casefold())
    for main in (MAIN, MAIN.resolve()):
        protected = Path(str(main).casefold())
        if folded.is_relative_to(protected) or protected.is_relative_to(folded):
            raise PublishError('禁止使用日常 Chrome 目录、子目录或上级目录')
    # resolve() alone misses APFS case, normalization and Data volume aliases.
    # Only the kernel's exact spelling may be used to derive the shared lease key.
    try:
        if p.resolve() != p or any(parent.is_symlink() for parent in (p, *p.parents)):
            raise PublishError('专用 Chrome 目录不得使用符号链接')
        # Legacy callers can reserve a future directory. Validate its nearest
        # existing ancestor with the same kernel check as an existing profile.
        check = p if existing or p.exists() else next(q for q in p.parents if q.exists())
        fd = os.open(check, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            real = (os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b'\0' * 1024).partition(b'\0')[0])
                    if sys.platform == 'darwin' else str(check.resolve(strict=True)))
        finally:
            os.close(fd)
        if (raw != str(p) or real != str(check) or
                (MAIN.exists() and any(parent.samefile(MAIN) for parent in (check, *check.parents)))):
            raise PublishError('禁止使用 Chrome 目录别名')
    except OSError as exc:
        raise PublishError('专用 Chrome 目录不存在或无法核验') from exc
    return p


# Shared across import aliases and late imports. Only connect() may borrow
# a live lease in this context. The descriptor stays open through teardown.
_HELD = vars(threading).setdefault(
    '_sansheng_browser_leases_v1', contextvars.ContextVar('browser_leases', default=()))
_CONNECTED = contextvars.ContextVar('verified_browsers', default=())
_TIMEOUTS = {'publish': 120., 'read': 15.}


def _budget(role, timeout):
    if role not in ('read', 'publish'):
        raise PublishError('浏览器租约角色须为 read 或 publish')
    if timeout is None:
        return _TIMEOUTS[role]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise PublishError('浏览器租约超时无效')
    return timeout


@contextlib.contextmanager
def profile_lease(browser, *, directory=None, role='publish', timeout=None):
    """Exclusive even for readers. Explicit acquisition never silently reenters."""
    budget = _budget(role, timeout)
    path = _profile(browser, existing=False)
    root = LOCKS if directory is None else Path(directory)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(os.fsencode(path)).hexdigest()
    with (root / (key + '.lock')).open('a') as lock:
        deadline = time.monotonic() + budget
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise BrowserBusy('专用浏览器正忙，保留当前任务，不并行写入') from exc
                time.sleep(min(.1, left))
        info = os.fstat(lock.fileno())
        owner = (os.getpid(), threading.get_ident(), info.st_dev, info.st_ino, path, lock)
        token = _HELD.set((*_HELD.get(), owner))
        try:
            yield
        finally:
            _HELD.reset(token)
            # An inherited descriptor must never unlock its parent's lease.
            if os.getpid() == owner[0]:
                fcntl.flock(lock, fcntl.LOCK_UN)


@contextlib.contextmanager
def _connection_lease(path, role, timeout):
    budget = _budget(role, timeout)
    key = hashlib.sha256(os.fsencode(path)).hexdigest()
    for pid, thread, device, inode, held, lock in _HELD.get():
        if (pid != os.getpid() or thread != threading.get_ident()
                or held != path or lock.closed):
            continue
        try:
            target = (LOCKS / (key + '.lock')).stat()
        except FileNotFoundError:
            break
        if (target.st_dev, target.st_ino) == (device, inode):
            yield
            return
    with profile_lease(path, role=role, timeout=budget):
        yield


def _locked_pid(profile):
    lock = profile / 'SingletonLock'
    try:
        target = os.readlink(lock)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PublishError('无法识别 Chrome 单例锁') from exc
    match = re.fullmatch(r'.+-([1-9][0-9]{0,9})', target)
    if not match or int(match[1]) > 2**31 - 1:
        raise PublishError('Chrome 单例锁格式错误')
    pid = int(match[1])
    try:
        os.kill(pid, 0)  # liveness check only, never signal a borrowed PID
    except ProcessLookupError:
        return None
    except PermissionError as exc:
        raise PublishError('无法核验 Chrome 单例锁的进程') from exc
    return pid


def _arguments(pid, profile):
    # Darwin KERN_PROCARGS2 preserves argument boundaries (spaces, nested
    # profiles, duplicate flags). A flattened ps command cannot do that.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    buf = ctypes.create_string_buffer(os.sysconf('SC_ARG_MAX'))
    size = ctypes.c_size_t(len(buf))
    if _sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        raise PublishError('不能核验浏览器启动参数')
    return _parse_arguments(buf[:size.value], profile)


def _parse_arguments(data, profile):
    argc = int.from_bytes(data[:4], 'little')
    executable, _, rest = data[4:].partition(b'\0')
    argv = rest.lstrip(b'\0').split(b'\0', argc)[:argc]
    # NUL padding before argv is indistinguishable from an empty argv[0].
    # Do not accidentally consume a switch or an arbitrary target as the program.
    if (executable != os.fsencode(CHROME) or not argv or len(argv) != argc
            or not argv[0] or argv[0].startswith(b'-')
            or argv[0] not in (executable, os.path.basename(executable))):
        raise PublishError('单例锁进程不是实装 Chrome')
    return _check_args([os.fsdecode(arg) for arg in argv[1:]], profile)


def _check_args(args, profile):
    switches = args[:args.index('--')] if '--' in args else args
    if any(a.partition('=')[0] in {'-user-data-dir', '-remote-debugging-port', '-headless'}
           for a in switches):
        raise PublishError('浏览器存在非规范的单横线参数')
    dirs = [a for a in switches if a.partition('=')[0] == '--user-data-dir']
    if dirs != [f'--user-data-dir={profile}']:
        raise PublishError('浏览器 profile 不匹配')
    modes = [a for a in switches if a.partition('=')[0] == '--headless']
    if modes and modes not in (['--headless'], ['--headless=new']):
        raise PublishError('浏览器无头参数不明确')
    return switches


def _listeners(port):
    try:
        result = subprocess.run(
            ['/usr/sbin/lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-Fpn'],
            capture_output=True, text=True, errors='replace', timeout=3)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise PublishError('无法检查调试端口监听进程') from exc
    # Unrelated unmounted filesystems can produce warnings even for a free port.
    warnings = ('lsof: WARNING:', 'Output information may be incomplete.')
    if result.returncode not in (0, 1) or any(
            line.strip() and not line.strip().startswith(warnings) for line in result.stderr.splitlines()):
        raise PublishError('调试端口监听检查失败')
    owners, pid = set(), None
    addresses = {f'n{host}:{port}' for host in ('127.0.0.1', '*', '0.0.0.0', '[::]', '[::ffff:127.0.0.1]')}
    for line in result.stdout.splitlines():
        if line.startswith('p'):
            if not re.fullmatch(r'p[1-9][0-9]*', line):
                raise PublishError('调试端口监听进程无效')
            pid = int(line[1:])
        elif line in addresses:
            if not pid or result.returncode:
                raise PublishError('无法确定调试端口监听进程')
            owners.add(pid)
    return owners


def _owns_port(pid, port):
    owners = _listeners(port)
    if not owners:
        return False
    if owners != {pid}:
        raise PublishError('调试端口与专用浏览器 PID 不符')
    return True


def _check_orphan(port):
    # A stale ephemeral port can have been recycled by an unrelated service.
    # Check the executable only. Never contact it or trust it as a CDP endpoint.
    for pid in _listeners(port):
        path = ctypes.create_string_buffer(4096)
        if _proc_pidpath(pid, path, len(path)) <= 0:
            raise PublishError('无法核验旧端口监听进程')
        if re.search(rb'chrome|chromium', os.path.basename(path.value), re.I):
            raise PublishError('旧调试端口仍有 Chrome 监听，缺少匹配单例锁')


def _port_snapshot(profile):
    try:
        fd = os.open(profile / 'DevToolsActivePort', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 512:
                raise PublishError('调试端口文件无效')
            return info.st_ino, info.st_mtime_ns, os.read(fd, 513)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PublishError('无法安全读取调试端口文件') from exc


def _port_file(profile, started=None, previous=None):
    snapshot = _port_snapshot(profile)
    if snapshot is None or snapshot == previous:
        return None
    _, mtime_ns, raw = snapshot
    if started is not None and mtime_ns / 1e9 < started - 1:
        return None
    lines = raw.splitlines()
    if (len(lines) == 2 and re.fullmatch(rb'[0-9]{1,5}', lines[0])
            and 0 < int(lines[0]) < 65536
            and re.fullmatch(rb'/devtools/browser/[0-9a-fA-F-]+', lines[1])):
        return int(lines[0]), lines[1].decode('ascii')
    return None


def _endpoint(port):
    # No proxies, redirects or non-loopback WebSockets.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        conn.request('GET', '/json/version')
        response = conn.getresponse()
        if response.status != 200:
            raise PublishError('Chrome 调试接口未就绪')
        url = json.loads(response.read(65536)).get('webSocketDebuggerUrl')
    except (OSError, http.client.HTTPException):
        return None
    except (ValueError, AttributeError) as exc:
        raise PublishError('Chrome 调试响应无效') from exc
    finally:
        conn.close()
    match = re.fullmatch(rf'ws://127\.0\.0\.1:{port}(/devtools/browser/[0-9a-fA-F-]+)', str(url))
    if not match:
        raise PublishError('浏览器调试地址不匹配')
    return match[1]


def _probe(profile, child=None, started=None, previous=None):
    pid = _locked_pid(profile)
    entry = _port_file(profile, started, previous)
    if not pid:
        if child is None and entry:
            _check_orphan(entry[0])
        return None
    if child is not None and pid != child.pid:
        raise PublishError('单例锁不属于本轮启动的进程')
    if child is not None and not entry:
        return None
    args = _arguments(pid, profile)
    ports = [a.partition('=')[2] for a in args if a.partition('=')[0] == '--remote-debugging-port']
    if len(ports) != 1 or not re.fullmatch('[0-9]{1,5}', ports[0]) or int(ports[0]) > 65535:
        raise PublishError('专用浏览器已占用且没有可用调试端口')
    # A pre-existing fixed-port Chrome does not write DevToolsActivePort.
    if child is None and int(ports[0]):
        entry = int(ports[0]), None
    if entry and _owns_port(pid, entry[0]):
        port, expected = entry
        path = _endpoint(port)
        if path:
            if expected and path != expected:
                raise PublishError('浏览器 WebSocket 标识不匹配')
            headless = any(a in ('--headless', '--headless=new') for a in args)
            if child is not None and not headless:
                raise PublishError('未确认无头模式')
            return ChromeSession(f'http://127.0.0.1:{port}', profile, child is not None,
                                 headless, pid, path)
    if child is None:
        raise PublishError('专用浏览器已占用且没有可用调试端口')
    return None


def _command(profile):
    try:
        version = subprocess.check_output([CHROME, '--version'], timeout=5, text=True,
                                          stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise PublishError('无法读取实装 Chrome 版本') from exc
    match = re.match(r'Google Chrome ([1-9][0-9]*)\.', version)
    if not match:
        raise PublishError('无法确定 Chrome 主版本')
    ua = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
          f'(KHTML, like Gecko) Chrome/{match[1]}.0.0.0 Safari/537.36')
    return [CHROME, '--headless=new', '--remote-debugging-port=0', f'--user-data-dir={profile}',
            '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
            '--disable-blink-features=AutomationControlled', f'--user-agent={ua}',
            '--window-size=1440,900', '--screen-info={1440x900}', 'about:blank']


def _close_cdp(session):
    """One masked RFC 6455 text frame. Process exit is the acknowledgement."""
    port = int(session.cdp_url.rsplit(':', 1)[1])
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    accept = base64.b64encode(hashlib.sha1(
        (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
    try:
        conn.request('GET', session.ws_path, headers={
            'Connection': 'Upgrade', 'Upgrade': 'websocket',
            'Sec-WebSocket-Key': key, 'Sec-WebSocket-Version': '13'})
        with conn.getresponse() as response:
            if conn.sock is None:
                raise PublishError('关闭连接已断开')
            if (response.status != 101 or response.getheader('Sec-WebSocket-Accept') != accept
                    or not _owns_port(session.pid, port)):
                raise PublishError('无法确认关闭端点')
            msg = b'{"id":1,"method":"Browser.close"}'
            mask = os.urandom(4)
            conn.sock.sendall(bytes([0x81, 0x80 | len(msg)]) + mask +
                              bytes(b ^ mask[i % 4] for i, b in enumerate(msg)))
    finally:
        conn.close()


def _reap(child, profile, session):
    terminated = False
    try:
        if child.poll() is None and session is not None:
            _close_cdp(session)
            child.wait(timeout=8)
    except (PublishError, OSError, http.client.HTTPException, subprocess.TimeoutExpired):
        pass
    finally:
        # Even an unexpected exception in the CDP client must not orphan Chrome.
        if child.poll() is None:
            child.terminate()
            terminated = True
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired as exc:
                raise PublishError('无头 Chrome 未退出，请人工检查') from exc
    if child.returncode != 0 and not (terminated and child.returncode == -signal.SIGTERM):
        raise PublishError(f'无头 Chrome 异常退出，返回码 {child.returncode}')
    # macOS Chrome can leave a dead symlink after SIGTERM. Never unlink any
    # lock here. A live owner, an unreadable lock or a dirty normal exit is unsafe.
    if terminated:
        if _locked_pid(profile) is not None:
            raise PublishError('Chrome 退出后单例锁仍由存活进程持有')
    elif os.path.lexists(profile / 'SingletonLock'):
        raise PublishError('Chrome 退出后单例锁仍在')


def _stop(child, profile, session, *, exc_active=False):
    original = sys.exc_info()[1] if exc_active else None
    try:
        _reap(child, profile, session)
    except BaseException as cleanup:
        if not exc_active:
            raise
        if hasattr(original, 'add_note'):
            detail = str(cleanup) if isinstance(cleanup, PublishError) else type(cleanup).__name__
            original.add_note(f'无头 Chrome 回收异常，{detail}')


@contextlib.contextmanager
def _on_demand(profile, url, *, launch_timeout=15.):
    """Inside the profile lease. Never fall back from an ambiguous live peer."""
    if sys.platform != 'darwin':
        raise PublishError('按需启动仅支持 macOS 实装 Chrome')
    existing = _probe(profile)
    configured = urlsplit(url).port if url else None
    if (configured and (not existing or urlsplit(existing.cdp_url).port != configured)
            and _listeners(configured)):
        raise PublishError('配置端口已占用且无匹配专用实例')
    if existing:
        yield existing
        return
    previous = _port_snapshot(profile)
    started = time.time()
    try:
        child = subprocess.Popen(_command(profile), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise PublishError('无法启动实装 Chrome') from exc
    session = None
    try:
        deadline = time.monotonic() + launch_timeout
        while child.poll() is None:
            if time.monotonic() >= deadline:
                raise PublishError('等待无头 Chrome 调试端口超时')
            session = _probe(profile, child, started, previous)
            if session:
                yield session
                break
            time.sleep(.05)
        else:
            raise PublishError('无头 Chrome 提前退出')
    except BaseException:
        _stop(child, profile, session, exc_active=True)
        raise
    else:
        _stop(child, profile, session)


def assert_profile(session, expected, *, expected_pid=None):
    # Older automation-enabled peers support the command-line CDP method.
    # For installed Chrome, bind the real CDP PID to its kernel-delimited argv.
    if expected_pid is None:
        try:
            args = session.send('Browser.getBrowserCommandLine')['arguments']
        except Exception:
            args = None
        if args is not None:
            if (not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args)
                    or not args[0] or args[0].startswith('-')):
                raise PublishError('浏览器命令行无效')
            try:
                return _check_args(args[1:], expected)
            except PublishError as exc:
                raise PublishError('实际连接的 Chrome 不是约定的专用 profile') from exc
    if sys.platform != 'darwin':
        return _check_args(browser_arguments(session), expected)
    processes = session.send('SystemInfo.getProcessInfo')['processInfo']
    ids = [p['id'] for p in processes if p['type'] == 'browser']
    if (len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0
            or (expected_pid is not None and expected_pid != ids[0])):
        raise PublishError('实际连接的专用浏览器进程不匹配')
    return _arguments(ids[0], expected)


@contextlib.contextmanager
def connect(profile, *, writing=False, role=None, timeout=None):
    url, browser, mode = _settings(profile)
    path = _profile(browser)
    if type(writing) is not bool:
        raise PublishError('writing 须为布尔值')
    role = ('publish' if writing else 'read') if role is None else role
    if writing and role != 'publish':
        raise PublishError('写入任务必须使用 publish 租约')
    try:
        from cdp_driver import sync_playwright, ensure_available
        ensure_available()
    except ImportError as exc:
        raise PublishError('浏览器依赖未准备，请先准备运行环境') from exc
    with _connection_lease(path, role, timeout), contextlib.ExitStack() as stack:
        _profile(path)
        session = None
        if mode == 'attach_or_headless':
            session = stack.enter_context(_on_demand(path, url))
            url = session.cdp_url
        stack.enter_context(keep_chrome_in_background(url))
        pw = stack.enter_context(sync_playwright())
        connection = pw.chromium.connect_over_cdp(url, timeout=15000, no_defaults=True, is_local=True)
        cdp = connection.new_browser_cdp_session()
        try:
            switches = assert_profile(cdp, path, expected_pid=session.pid if session else None)
            headless = '--headless=new' in switches
        finally:
            cdp.detach()
        state = (connection, url, headless, bool(session and session.owned))
        token = _CONNECTED.set((*_CONNECTED.get(), state))
        try:
            yield connection
        finally:
            _CONNECTED.reset(token)


def _verified(context):
    for connection, url, headless, owned in reversed(_CONNECTED.get()):
        if any(candidate is context for candidate in connection.contexts):
            return url, headless, owned
    return None, False, False


@contextlib.contextmanager
def _owned_page(anchor, params, *, retain=False):
    context = anchor.context
    _, headless, ephemeral = _verified(context)
    if retain and ephemeral:
        raise PublishError('临时无头会话无法跨连接保留编辑页，请先连接常驻专窗')
    session = context.new_cdp_session(anchor)
    owned = None
    target = None
    try:
        info = session.send('Target.getTargetInfo')['targetInfo']
        params = dict(params)
        # Only a verified --headless=new process has virtual windows.
        # A visible or unverified peer must never receive a foreground target.
        if headless:
            params.update(newWindow=True, width=1440, height=900, background=False, focus=False)
        else:
            params.update(focus=False, background=True)
            params.pop('newWindow', None)
        if info.get('browserContextId'):
            params['browserContextId'] = info['browserContextId']
        with context.expect_page(timeout=10000) as created:
            target = session.send('Target.createTarget', params)['targetId']
        candidate = created.value
        check = context.new_cdp_session(candidate)
        try:
            actual = check.send('Target.getTargetInfo')['targetInfo']['targetId']
        finally:
            check.detach()
        if actual != target:
            # An unrelated concurrent popup is not ours to close or navigate.
            raise PublishError('后台身份页身份不符；不操作其他标签页')
        owned = candidate
        if headless:
            render_background_page(owned, full_size=True)
        try:
            focus = context.new_cdp_session(owned)
            try:
                focus.send('Emulation.setFocusEmulationEnabled', {'enabled': True})
            finally:
                focus.detach()
        except Exception:
            pass
        yield owned
    finally:
        try:
            if owned is not None and not retain:
                owned.close()
            elif owned is None and target is not None:
                session.send('Target.closeTarget', dict(targetId=target))
        finally:
            session.detach()


@contextlib.contextmanager
def background_tab(anchor):
    """Create an owned identity tab without activating Chrome or another tab."""
    with _owned_page(anchor,dict(url='about:blank',background=True,focus=False)) as page:
        yield page


@contextlib.contextmanager
def background_window(anchor, *, cdp_url, retain=False):
    """Owned background tab for native media work; never a new foreground window.

    Only a confirmed headless process may create a new virtual window.
    With a visible Chrome, open an unfocused background target in the
    existing window and emulate page focus for file/media input. Older
    Chrome builds can ignore unknown protocol parameters -- require the explicit
    focus option first; never fall back to a focused window or change an existing
    visible tab.
    """
    try:
        actual, _, _ = _verified(anchor.context)
        if cdp_url is not None:
            endpoint(cdp_url)
        with urlopen(endpoint(actual or cdp_url)+'/json/protocol',timeout=5) as response:
            raw=response.read(4*1024*1024+1)
        if len(raw)>4*1024*1024:raise ValueError('unexpected protocol size')
        protocol=json.loads(raw)
        commands=[c for d in protocol['domains'] if d['domain']=='Target'
                  for c in d.get('commands',[]) if c['name']=='createTarget']
        if len(commands)!=1 or not any(p.get('name')=='focus' and p.get('type')=='boolean'
                                     for p in commands[0].get('parameters',[])):
            raise ValueError('explicit focus option unavailable')
    except Exception as exc:
        raise PublishError('当前 Chrome 未证实支持不抢焦点的独立窗口；不创建窗口或降级激活') from exc
    # Retention is explicit: an editor's attempt must persist its target_id
    # before any mutation. Preserve that target on failure as well as success;
    # only a verified task-owned empty editor can later be cleaned up.
    if type(retain) is not bool:
        raise PublishError('窗口保留选项须为布尔值')
    with _owned_page(anchor,dict(url='about:blank',background=True,focus=False),retain=retain) as page:
        yield page


def select_page(connection, platform, *, target_id=None, path=None, anchor=False):
    """anchor=True: the page is only an anchor for opening a task-owned window
    (no input happens there). Several identical same-context home tabs (e.g. one
    left by another executor) are then interchangeable; take the first instead
    of failing. Editors and readbacks never use this."""
    require_online_target({'platform':platform})
    matches = []
    for context in connection.contexts:
        for page in context.pages:
            parts = urlsplit(page.url)
            if f'{parts.scheme}://{parts.netloc}' not in ORIGINS.get(platform, set()):
                continue
            if path is not None and parts.path != path:
                continue
            if target_id:
                session = context.new_cdp_session(page)
                try:
                    if session.send('Target.getTargetInfo')['targetInfo']['targetId'] != target_id:
                        continue
                finally:
                    session.detach()
            matches.append(page)
    if anchor and path is not None and not target_id and matches \
            and len({id(m.context) for m in matches}) == 1:
        return matches[0]
    if len(matches) != 1:
        raise PublishError('平台页面不是唯一；提供明确 target_id 或精确编辑路径，不猜选标签页')
    return matches[0]


def home_anchor(connection, platform, *, url, path, wait_s=20, sleep=time.sleep):
    """The platform's home anchor tab; reopen it in the background when it is missing.

    2026-11-02/03: the dedicated Chrome is shared with other executors and home
    anchor tabs (x.com/home, weibo.com/) were closed externally, so a run failed
    before touching the platform. A missing anchor is not a platform state: open
    exactly one background, unfocused target at ``url`` and select it. A missing
    tab after reopening still fails; no existing tab is navigated or activated."""
    require_online_target({'platform':platform})
    origins = ORIGINS.get(platform, set())
    def matches():
        return [p for c in connection.contexts for p in c.pages
                if f'{urlsplit(p.url).scheme}://{urlsplit(p.url).netloc}' in origins
                and urlsplit(p.url).path == path]
    parts = urlsplit(url)
    if f'{parts.scheme}://{parts.netloc}' not in origins or parts.path != path:
        raise PublishError('入口页地址与平台或路径不符；不打开')
    if not matches():
        session = connection.new_browser_cdp_session()
        try:
            session.send('Target.createTarget', {'url': url, 'background': True, 'focus': False})
        finally:
            try: session.detach()
            except Exception: pass
        waited = 0.0
        while not matches() and waited < wait_s:
            _pump(connection, sleep, 0.5); waited += 0.5
    return select_page(connection, platform, path=path, anchor=True)


def _pump(connection, sleep, seconds):
    """Wait while letting a sync Playwright connection dispatch target events.

    A plain time.sleep never processes Playwright's event queue, so a newly
    created target would not show up in context.pages (2026-11-03 weibo anchor).
    Waiting through an existing page's wait_for_timeout pumps the events."""
    if sleep is time.sleep:
        for context in getattr(connection, 'contexts', []):
            for page in getattr(context, 'pages', []):
                if hasattr(page, 'wait_for_timeout'):
                    try:
                        page.wait_for_timeout(int(seconds * 1000)); return
                    except Exception:
                        pass
    sleep(seconds)


def x_home_anchor(connection, *, wait_s=20, sleep=time.sleep):
    """The x.com/home anchor (see home_anchor)."""
    return home_anchor(connection, 'x', url='https://x.com/home', path='/home', wait_s=wait_s, sleep=sleep)


def weibo_home_anchor(connection, *, wait_s=20, sleep=time.sleep):
    """The weibo.com/ anchor used to open task-owned editor windows (see home_anchor)."""
    return home_anchor(connection, 'weibo', url='https://weibo.com/', path='/', wait_s=wait_s, sleep=sleep)


def render_background_page(page, *, full_size=False):
    """Realize Chrome's unpainted background viewport without activating it.

    Chrome can report a normal inner viewport but zero outerHeight for a newly
    created background target. X then renders a zero-height composer. A native
    capture realizes the surface; its pixels are discarded, never saved/logged.
    """
    _, headless, _ = _verified(getattr(page, 'context', None))
    metrics = ('()=>({inner:innerHeight,outer:outerHeight,innerW:innerWidth,'
               'outerW:outerWidth,hidden:document.visibilityState==="hidden"})')

    def ready(value):
        if full_size and (value.get('outerW'), value['outer']) != (1440, 900):
            return False
        return (value['outer'] > 0 and value['inner'] > 0 and
                value.get('outerW', 0 if headless else 1) > 0 and
                value.get('innerW', 0 if headless else 1) > 0)

    value = page.evaluate(metrics)
    if ready(value):
        return
    if ((not headless and not value['hidden']) or value['inner'] <= 0
            or value.get('innerW', 0 if headless else 1) <= 0):
        raise PublishError('后台页面视口尚未就绪，不激活前台或继续填稿')
    session=page.context.new_cdp_session(page)
    try:
        session.send('Page.captureScreenshot', dict(format='png',fromSurface=True,
                                                   captureBeyondViewport=False))
    finally:
        session.detach()
    if not ready(page.evaluate(metrics)):
        raise PublishError('后台页面原生渲染未就绪；不切到前台重试')


CLICK_TARGET = '''node => {
  const rect=node.getBoundingClientRect(), style=getComputedStyle(node);
  const x=rect.x+rect.width/2, y=rect.y+rect.height/2;
  let hit=document.elementFromPoint(x,y);
  while(hit?.shadowRoot?.elementFromPoint) {
    const inner=hit.shadowRoot.elementFromPoint(x,y);
    if(!inner || inner===hit)break;
    hit=inner;
  }
  return {x,y,width:rect.width,height:rect.height,
    ready:node.isConnected && !node.disabled && !node.matches(':disabled')
      && !node.closest('[inert],[aria-disabled="true"]')
      && style.visibility==='visible' && style.display!=='none'
      && Number(style.opacity)>0 && rect.width>0 && rect.height>0
      && x>=0 && y>=0 && x<innerWidth && y<innerHeight
      && !!hit && (hit===node || node.contains(hit))};
}'''


def click_background(page, node, *, before_input=None):
    """One native pointer click after two stable, unobscured observations.

    Locator.click waits for animation frames, which Chrome can suspend in a
    background tab. Do not solve that by activating it, force-clicking, sending
    synthetic DOM events, or retrying after an uncertain click. Callers must
    verify the expected native result and keep their own attempt checkpoint.
    """
    if node.count()!=1:
        raise PublishError('后台点击目标不唯一；不猜选或激活标签页')
    first=node.evaluate(CLICK_TARGET)
    if first.get('ready') is not True:
        raise PublishError('后台点击目标不可见、禁用、被遮挡或位于视口之外')
    time.sleep(.05)
    if node.count()!=1:
        raise PublishError('后台点击目标已改变；不继续点击')
    second=node.evaluate(CLICK_TARGET)
    if second!=first or second.get('ready') is not True:
        raise PublishError('后台点击目标尚未稳定；不点击或切到前台重试')
    if before_input is not None:
        before_input()
    from cdp_driver import human_input, human_move
    if human_input():
        human_move(page, second['x'], second['y'])
    page.mouse.click(second['x'],second['y'])


def inspect(profile):
    with connect(profile) as connection:
        counts = {p:0 for p in ORIGINS if not offline_only(p)}
        for context in connection.contexts:
            for page in context.pages:
                parts = urlsplit(page.url)
                origin = f'{parts.scheme}://{parts.netloc}'
                for platform, origins in ORIGINS.items():
                    if platform in counts and origin in origins:
                        counts[platform] += 1
        active = _CONNECTED.get()
        return dict(ok=True, dedicated_profile_verified=True, platform_page_counts=counts,
                    browser_restarted=active[-1][3] if active else False, writes=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['inspect'])
    parser.add_argument('--profile', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(inspect(load_profile(args.profile)), ensure_ascii=False)); return 0
    except Exception as exc:
        print(json.dumps(dict(ok=False, error=str(exc) if isinstance(exc, PublishError) else
            '浏览器连接或检查失败；未操作主浏览器', error_type=type(exc).__name__), ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__': raise SystemExit(main())
