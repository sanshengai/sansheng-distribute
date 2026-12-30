"""No website access. The native test uses a disposable, offline macOS profile."""
import base64
from contextlib import contextmanager, nullcontext
import contextvars
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import signal
import time
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import browser_runtime as rt
from publish_core import PublishError


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tmp-browser-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.profile = self.base / 'Test Browser'
        self.profile.mkdir()
        self.cfg = dict(browser_profile=str(self.profile),
                        browser_runtime={'cdp_url': 'http://127.0.0.1:9333'})
        locks = patch.object(rt, 'LOCKS', self.base / 'locks')
        locks.start()
        self.addCleanup(locks.stop)
        env = patch.dict(os.environ, TMPDIR=str(self.base))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('SANSHENG_BROWSER_LAUNCH_MODE', None)

    def test_attach_only_default_and_overrides(self):
        self.assertEqual(rt._launch_mode(self.cfg), 'attach_only')
        self.cfg['browser_runtime'] = {'launch_mode': 'attach_or_headless'}
        self.assertEqual(rt.browser_config(self.cfg), (None, str(self.profile)))
        self.assertEqual(rt.browser_config(dict(self.cfg, browser_prefill=None)), (None, str(self.profile)))
        with patch.dict(os.environ, SANSHENG_BROWSER_LAUNCH_MODE='attach_only'):
            with self.assertRaises(PublishError):
                rt.browser_config(self.cfg)
        for value in ('', 'visible', False, None, []):
            with self.subTest(value=value), self.assertRaises(PublishError):
                rt.browser_config(dict(self.cfg, browser_runtime={'launch_mode': value}))
        with patch.dict(os.environ, SANSHENG_BROWSER_LAUNCH_MODE='attach_or_headless'):
            self.assertEqual(rt._launch_mode({}), 'attach_or_headless')
            for value in (None, '', 'http://remote.example:1234', 'https://localhost:1234'):
                with self.assertRaises(PublishError):
                    rt.browser_config(dict(self.cfg, browser_runtime={'cdp_url': value}))

    def test_attach_proof_cannot_come_from_positionals_or_other_processes(self):
        session = Mock()
        good = f'--user-data-dir={self.profile}'
        for args in ([], ['', good], ['-program', good], ['chrome', '--', good]):
            session.send.return_value = {'arguments': args}
            with self.assertRaises(PublishError):
                rt.assert_profile(session, self.profile)
        session.send.return_value = {'arguments': ['chrome', good, '--', '--headless=new']}
        self.assertNotIn('--headless=new', rt.assert_profile(session, self.profile))
        if sys.platform == 'darwin':
            session.send.return_value = {'processInfo': [{'type':'browser','id':1}]}
            with self.assertRaises(PublishError):
                rt.assert_profile(session, self.profile, expected_pid=2)

    def test_default_connect_does_not_launch_and_locks_during_attach(self):
        import cdp_driver
        driver = Mock()
        def stop(*args, **kwargs):
            with self.assertRaises(rt.BrowserBusy):
                with rt.profile_lease(self.profile, timeout=0):
                    self.fail()
            raise ConnectionRefusedError()
        driver.chromium.connect_over_cdp.side_effect = stop
        with (patch.object(rt, '_on_demand') as launch,
              patch.object(cdp_driver, 'ensure_available'),
              patch.object(cdp_driver, 'sync_playwright') as pw):
            pw.return_value.__enter__.return_value = driver
            for write in (False, True):
                with self.assertRaises(ConnectionRefusedError), rt.connect(self.cfg, writing=write):
                    self.fail()
            launch.assert_not_called()
        self.assertEqual(driver.chromium.connect_over_cdp.call_count, 2)

    def test_inspect_without_context_and_version_failures(self):
        with patch.object(rt, 'connect', return_value=nullcontext(Mock(contexts=[]))):
            result = rt.inspect(self.cfg)
            self.assertTrue(result['ok'])
            self.assertFalse(result['browser_restarted'])
        for failure in (OSError(), subprocess.TimeoutExpired('version', 5)):
            with patch.object(rt.subprocess, 'check_output', side_effect=failure), self.assertRaises(PublishError):
                rt._command(self.profile)
        with patch.object(rt.subprocess, 'check_output', return_value=''), self.assertRaises(PublishError):
            rt._command(self.profile)
        with patch.object(rt.subprocess, 'check_output', return_value='Google Chrome 234.5.6.7'):
            args = rt._command(self.profile)
            self.assertTrue(any(a.startswith('--user-agent=') and 'Chrome/234.0.0.0' in a for a in args))
            self.assertIn('--screen-info={1440x900}', args)

    def test_different_lock_files_and_replaced_inode_do_not_borrow(self):
        with rt.profile_lease(self.profile, directory=self.base/'outside', timeout=0):
            with rt._connection_lease(self.profile, 'read', 0):
                with self.assertRaises(rt.BrowserBusy), rt.profile_lease(self.profile, timeout=0):
                    self.fail()
        with rt.profile_lease(self.profile, timeout=0):
            path, = rt.LOCKS.iterdir()
            path.rename(self.base/'old.lock')
            path.touch()
            with rt._connection_lease(self.profile, 'read', 0):
                with self.assertRaises(rt.BrowserBusy), rt.profile_lease(self.profile, timeout=0):
                    self.fail()

    def test_role_budgets(self):
        self.assertEqual(rt._budget('publish', None), 120)
        self.assertEqual(rt._budget('read', None), 15)
        for role, timeout in (('other', 1), ('', 0), ('read', -1), ('publish', True),
                              ('read', float('inf')), ('read', float('nan'))):
            with self.assertRaises(PublishError), rt.profile_lease(self.profile, role=role, timeout=timeout):
                self.fail()
        with self.assertRaises(PublishError), rt.connect(self.cfg, writing=True, role='read'):
            self.fail()

    def test_exclusive_in_other_threads_and_processes(self):
        with rt.profile_lease(self.profile, role='read', timeout=0):
            expected = rt.LOCKS / (hashlib.sha256(os.fsencode(self.profile)).hexdigest() + '.lock')
            self.assertTrue(expected.exists())
            with rt._connection_lease(self.profile, 'publish', 0):
                with self.assertRaises(rt.BrowserBusy), rt.profile_lease(self.profile, timeout=0):
                    self.fail()
            result = []
            def try_lease():
                try:
                    with rt._connection_lease(self.profile, 'read', 0):
                        result.append('unsafe')
                except rt.BrowserBusy:
                    result.append('busy')
            snapshot = contextvars.copy_context()
            worker = threading.Thread(target=snapshot.run, args=(try_lease,))
            worker.start()
            worker.join(5)
            self.assertEqual(result, ['busy'])
            probe = '''import sys,fcntl
with open(sys.argv[1], "a") as fd:
    try: fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: sys.exit(3)
'''
            self.assertEqual(subprocess.run([sys.executable, '-B', '-c', probe, expected]).returncode, 3)
        with rt.profile_lease(self.profile, timeout=0):
            snapshot.run(try_lease)
            self.assertEqual(result, ['busy', 'busy'])

    def test_profile_binding_rejects_empty_aliases_and_personal_directory(self):
        alias = self.base / 'indirection'
        alias.symlink_to(self.profile)
        for value in ('', None, b'bad', 'relative', alias, rt.MAIN, rt.MAIN / 'Default',
                      rt.MAIN.parent, str(self.profile) + '/', self.profile / 'missing'):
            with self.subTest(value=value), self.assertRaises(PublishError):
                rt._profile(value)
        if sys.platform == 'darwin':
            for alternate in (self.base / 'test browser', '/System/Volumes/Data' + str(self.profile)):
                with self.assertRaises(PublishError):
                    rt._profile(alternate)

    def test_argument_boundaries(self):
        good = f'--user-data-dir={self.profile}'
        for args in ([good, good], ['--', good], [good+'-child'], [good, '-user-data-dir=other'],
                     [good, '-headless'], [good, '--headless=old'], [good, '-remote-debugging-port=9']):
            with self.assertRaises(PublishError):
                rt._check_args(args, self.profile)
        self.assertEqual(rt._check_args([good, '--', '--headless=new'], self.profile), [good])

    def test_render_requires_verified_context_and_positive_dimensions(self):
        page, other = Mock(), Mock()
        browser = Mock(contexts=[page.context])
        token = rt._CONNECTED.set(((browser, None, True, True),))
        self.addCleanup(rt._CONNECTED.reset, token)
        bad = dict(inner=800, innerW=1440, outer=900, outerW=0, hidden=False)
        other.evaluate.return_value = bad
        with self.assertRaises(PublishError):
            rt.render_background_page(other)
        other.context.new_cdp_session.assert_not_called()
        page.evaluate.side_effect = [bad, dict(bad, outerW=1440), bad, bad, dict(bad, inner=0)]
        rt.render_background_page(page)
        with self.assertRaises(PublishError):
            rt.render_background_page(page)
        with self.assertRaises(PublishError):
            rt.render_background_page(page)
        self.assertEqual(page.context.new_cdp_session.call_count, 2)
        page.evaluate.side_effect = [dict(bad, outerW=800)] * 2
        with self.assertRaises(PublishError):
            rt.render_background_page(page, full_size=True)
        with self.assertRaises(PublishError), rt._owned_page(page, {}, retain=True):
            self.fail()

    def test_no_fallback_on_conflicting_profile_or_listener(self):
        with (patch.object(rt, '_probe', return_value=None),
              patch.object(rt, '_listeners', return_value={123}),
              patch.object(rt.subprocess, 'Popen') as launch):
            with self.assertRaises(PublishError), rt._on_demand(self.profile, 'http://127.0.0.1:9333'):
                self.fail()
            launch.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin' and Path(rt.CHROME).is_file(), 'installed macOS Chrome')
    def test_offline_virtual_window_borrow_cleanup_and_original_exception(self):
        self.cfg['browser_runtime'] = {'launch_mode': 'attach_or_headless'}
        command = rt._command(self.profile)
        self.assertIn('--headless=new', command)
        self.assertEqual(command[-1], 'about:blank')
        offline = command[:-1] + ['--disable-component-update', '--host-resolver-rules=MAP * ~NOTFOUND',
                                 '--proxy-server=http://127.0.0.1:9', 'about:blank']
        with (patch.object(rt, '_command', return_value=offline),
              patch.object(rt, '_close_cdp', wraps=rt._close_cdp) as closed,
              self.assertRaisesRegex(RuntimeError, 'test failure'),
              rt.connect(self.cfg, timeout=0) as browser):
            anchor = browser.contexts[0].pages[0]
            url, headless, owned = rt._verified(anchor.context)
            self.assertEqual((headless, owned), (True, True))
            ua, webdriver, width, height = anchor.evaluate(
                '()=>[navigator.userAgent, navigator.webdriver, screen.width, screen.height]')
            self.assertNotIn('HeadlessChrome', ua)
            self.assertIn('--user-agent=' + ua, command)
            self.assertIs(webdriver, False)
            self.assertEqual([width, height], [1440, 900])
            with rt._on_demand(self.profile, None) as borrowed:
                self.assertFalse(borrowed.owned)
                self.assertEqual(borrowed.cdp_url, url)
            closed.assert_not_called()
            for cm in (rt.background_tab(anchor), rt.background_window(anchor, cdp_url=None)):
                with cm as page:
                    self.assertEqual(page.url, 'about:blank')
                    self.assertEqual(page.evaluate('()=>[outerWidth,outerHeight]'), [1440, 900])
                    rt.render_background_page(page)
                self.assertTrue(page.is_closed())
            self.assertFalse(anchor.is_closed())
            raise RuntimeError('test failure')
        closed.assert_called_once()
        self.assertFalse(os.path.lexists(self.profile / 'SingletonLock'))
        self.assertFalse(rt._listeners(int(url.rsplit(':', 1)[1])))
        with self.assertRaises(ProcessLookupError):
            os.kill(borrowed.pid, 0)
        with rt.profile_lease(self.profile, timeout=0):
            pass


@unittest.skipUnless(sys.platform == 'darwin' and Path(rt.CHROME).is_file(), 'installed macOS Chrome')
class NativeShutdownTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='tmp-chrome-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root/'empty profile'
        self.profile.mkdir()
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.root)))
        self.enterContext(patch.object(rt, 'LOCKS', self.root/'locks'))
        self.command = rt._command(self.profile)[:-1] + [
            '--disable-component-update', '--host-resolver-rules=MAP * ~NOTFOUND',
            '--proxy-server=http://127.0.0.1:9', 'about:blank']
        self.enterContext(patch.object(rt, '_command', return_value=self.command))

    @contextmanager
    def _watch(self):
        popen = subprocess.Popen
        children = []
        def spawn(command, *args, **kwargs):
            child = popen(command, *args, **kwargs)
            if command[0] == rt.CHROME:
                children.append(child)
            return child
        with patch.object(rt.subprocess, 'Popen', spawn):
            try:
                yield
                child, = children
                self.assertIn(child.returncode, (0, -signal.SIGTERM))
                with self.assertRaises(ChildProcessError):
                    os.waitpid(child.pid, os.WNOHANG)
                self.assertIsNone(rt._locked_pid(self.profile))
                port = rt._port_file(self.profile)
                if port:
                    self.assertFalse(rt._listeners(port[0]))
            finally:
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=8)
        with rt.profile_lease(self.profile, timeout=0):
            pass

    def test_sigterm_fallback_and_clean_restart(self):
        close = rt._close_cdp
        terminate = subprocess.Popen.terminate
        with (patch.object(subprocess.Popen, 'terminate', autospec=True, side_effect=terminate) as term,
              self._watch(), rt.profile_lease(self.profile, timeout=0),
              patch.object(rt, '_close_cdp', lambda s: close(replace(s, ws_path='/invalid')))):
            with rt._on_demand(self.profile, None) as first:
                self.assertTrue(first.owned)
            term.assert_called_once()
        with self._watch(), rt.profile_lease(self.profile, timeout=0), rt._on_demand(self.profile, None) as again:
            self.assertNotEqual(again.pid, first.pid)
        self.assertFalse(os.path.lexists(self.profile/'SingletonLock'))

    def test_startup_timeout_keeps_original_reason(self):
        reap = rt._reap
        def reap_then_fail(*args):
            reap(*args)
            raise PublishError('secondary cleanup failure')
        with (self._watch(), rt.profile_lease(self.profile, timeout=0),
              patch.object(rt, '_reap', reap_then_fail)):
            with self.assertRaisesRegex(PublishError, '等待无头 Chrome 调试端口超时') as raised:
                with rt._on_demand(self.profile, None, launch_timeout=0):
                    self.fail()
            if hasattr(raised.exception, 'add_note'):
                self.assertIn('secondary cleanup failure', raised.exception.__notes__[0])

    def test_upgrade_without_socket_reaps_child(self):
        class DropUpgrade(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def do_GET(self):
                key = self.headers['Sec-WebSocket-Key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
                self.send_response_only(101)
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'close')
                self.send_header('Sec-WebSocket-Accept', base64.b64encode(
                    hashlib.sha1(key.encode()).digest()).decode())
                self.end_headers()
                self.close_connection = True
        close, errors = rt._close_cdp, []
        with HTTPServer(('127.0.0.1', 0), DropUpgrade) as server, self._watch():
            server.timeout = 5
            def disconnect(session):
                try:
                    close(replace(session, cdp_url=f'http://127.0.0.1:{server.server_port}'))
                except PublishError as exc:
                    errors.append(str(exc))
                    raise
            thread = threading.Thread(target=server.handle_request)
            with (rt.profile_lease(self.profile, timeout=0), patch.object(rt, '_close_cdp', disconnect),
                  rt._on_demand(self.profile, None)):
                thread.start()
            thread.join(timeout=6)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, ['关闭连接已断开'])

    def test_single_dash_override_is_rejected_by_kernel_argv(self):
        other = self.root/'other'
        other.mkdir()
        command = self.command[:-1] + [f'-user-data-dir={other}', 'about:blank']
        with self._watch():
            child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 10
                while not rt._port_file(other) and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual(rt._locked_pid(other), child.pid)
                with self.assertRaisesRegex(PublishError, '单横线'):
                    rt._probe(other)
            finally:
                child.terminate()
                child.wait(timeout=8)
            self.assertIsNone(rt._locked_pid(other))

    def test_proc_pidpath_rejects_orphan_browser_listener(self):
        other = self.root/'orphan'
        other.mkdir()
        with self._watch(), rt.profile_lease(self.profile, timeout=0), rt._on_demand(self.profile, None) as chrome:
            (other/'DevToolsActivePort').write_bytes((self.profile/'DevToolsActivePort').read_bytes())
            with self.assertRaisesRegex(PublishError, 'Chrome 监听'):
                rt._probe(other)
            self.assertEqual(rt._locked_pid(self.profile), chrome.pid)


if __name__ == '__main__':
    unittest.main()
