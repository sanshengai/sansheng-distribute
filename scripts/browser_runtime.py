"""Shared attached-Chrome connection: profile binding, local endpoint and per-profile lease."""
from __future__ import annotations
import argparse
import contextlib
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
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


def assert_profile(session, expected):
    profiles = [a.partition('=')[2] for a in browser_arguments(session) if a.startswith('--user-data-dir=')]
    if len(profiles) != 1 or Path(profiles[0]).resolve() != Path(expected).resolve():
        raise PublishError('实际连接的 Chrome 不是约定的专用 profile')


def browser_config(profile):
    cfg = profile.get('browser_runtime', {})
    # Existing prefill endpoint continues to be accepted without rewriting profiles.
    url = cfg.get('cdp_url') or profile.get('browser_prefill', {}).get('cdp_url')
    browser = profile.get('browser_profile')
    if not isinstance(browser, str) or not Path(browser).is_absolute():
        raise PublishError('需要专用 browser_profile 绝对路径')
    return endpoint(url), str(Path(browser).resolve())


@contextlib.contextmanager
def profile_lease(browser, *, directory=None, timeout=120):
    root = Path(directory) if directory else Path.home()/'.local/state/sansheng-distribute/browser-locks'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(str(Path(browser).resolve()).encode()).hexdigest()
    with (root/(key+'.lock')).open('a') as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise PublishError('同一专用浏览器正在执行另一任务；保留当前任务，不并行写入') from exc
                time.sleep(.1)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def connect(profile, *, writing=False):
    url, browser = browser_config(profile)
    try:
        from cdp_driver import sync_playwright, ensure_available  # SANSHENG_CDP_DRIVER=patchright 切干净连接；默认原 Playwright
        ensure_available()
    except ImportError as exc:
        raise PublishError('浏览器依赖未准备；使用 setup.py --prepare-runtime') from exc
    lease = profile_lease(browser) if writing else contextlib.nullcontext()
    with lease, keep_chrome_in_background(url), sync_playwright() as pw:
        # Only the validated loopback endpoint and dedicated profile are supported.
        # Playwright 1.62 otherwise treats CDP as remote and refuses files >50MB.
        connection = pw.chromium.connect_over_cdp(url, timeout=15000, no_defaults=True, is_local=True)
        assert_profile(connection.new_browser_cdp_session(), browser)
        # Do not hide or show Chrome here. Open pages with createTarget
        # background=true focus=false only.
        # Stop only our Playwright driver on exit; never close/restart the user's Chrome.
        yield connection


@contextlib.contextmanager
def _owned_page(anchor, params, *, retain=False):
    context = anchor.context
    session = context.new_cdp_session(anchor)
    owned = None
    target = None
    try:
        info = session.send('Target.getTargetInfo')['targetInfo']
        params = dict(params)
        # macOS: omitting focus, or passing newWindow=True / background=False,
        # lets Chrome raise the app. Always create an unfocused background target.
        # Never new_page(), activateTarget, bring_to_front, or json/activate.
        params['focus'] = False
        params['background'] = True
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

    newWindow=True + background=False can raise macOS Chrome to the foreground
    when the resident tab is gone. Open a background, unfocused target in the
    existing window instead, and emulate page focus for file/media input. Older
    Chrome builds can ignore unknown protocol parameters -- require the explicit
    focus option first; never fall back to a focused window or change an existing
    visible tab.
    """
    try:
        with urlopen(endpoint(cdp_url)+'/json/protocol',timeout=5) as response:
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


def render_background_page(page):
    """Realize Chrome's unpainted background viewport without activating it.

    Chrome can report a normal inner viewport but zero outerHeight for a newly
    created background target. X then renders a zero-height composer. A native
    capture realizes the surface; its pixels are discarded, never saved/logged.
    """
    metrics='()=>({inner:innerHeight,outer:outerHeight,hidden:document.visibilityState==="hidden"})'
    value=page.evaluate(metrics)
    if value['outer']>0:
        return
    if not value['hidden'] or value['inner']<=0:
        raise PublishError('后台页面视口尚未就绪；不激活前台或继续填稿')
    session=page.context.new_cdp_session(page)
    try:
        session.send('Page.captureScreenshot', dict(format='png',fromSurface=True,
                                                   captureBeyondViewport=False))
    finally:
        session.detach()
    if page.evaluate(metrics)['outer']<=0:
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
        return dict(ok=True, dedicated_profile_verified=True, platform_page_counts=counts,
                    browser_restarted=False, writes=False)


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
