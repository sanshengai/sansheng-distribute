"""keep_chrome_in_background must not hide, show, or restore Chrome visibility."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import chrome_background_guard as guard


class GuardTests(unittest.TestCase):
    def test_keep_chrome_does_not_change_visibility(self):
        calls=[]
        with patch.object(guard,'_env_enabled',return_value=True), \
             patch.object(guard,'_manual_login',return_value=False), \
             patch.object(guard,'dedicated_chrome_pid',return_value=71923), \
             patch.object(guard,'set_visible',side_effect=lambda pid, visible: calls.append((pid, visible))), \
             patch.object(guard,'_osascript',side_effect=AssertionError('must not call osascript')):
            with guard.keep_chrome_in_background('http://127.0.0.1:9333'):
                self.assertEqual(calls,[])
            guard.ensure_hidden('http://127.0.0.1:9333')
        self.assertEqual(calls,[])

    def test_set_visible_true_is_rejected(self):
        with patch.object(guard,'_osascript',side_effect=AssertionError('must not call osascript')):
            with self.assertRaisesRegex(RuntimeError,'禁止把专用 Chrome'):
                guard.set_visible(71923, True)

    def test_set_visible_false_is_noop(self):
        with patch.object(guard,'_osascript',side_effect=AssertionError('must not call osascript')):
            guard.set_visible(71923, False)


if __name__=='__main__':
    unittest.main()
