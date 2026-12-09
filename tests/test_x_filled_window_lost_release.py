"""X video: filled + fully uploaded + never sent + original compose window lost
-> explicit confirm_unsubmitted + resume release, then one fresh upload.

Default resume without a confirmation file stays unchanged (returns None / keeps
the unknown job; recover_uploaded_unsent still needs the original editor).
"""
import contextlib, sys, unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import browser_preinput as recovery
import douyin_unsent_release as unsent
from publish_core import PublishError, read_json, write_json
from test_preinput_author_confirmation import AuthorConfirmationTests, BOUND


def filled_saved():
    return dict(
        BOUND, state='filled', target_id='owned', submission_protocol=2, source_size=10,
        upload_events=[{'command': 'INIT', 'status': 202}, {'command': 'FINALIZE', 'status': 200}],
        upload_errors=[],
        native_video={'source_asset_id': 'EP01-video', 'size': 10},
        cloud_video={'media_id': '2120885353292898304', 'processing': 'succeeded'},
        publication_media={'source_asset_id': 'EP01-video', 'native': {'media_id': '2120885353292898304'}},
        dwell_seconds=155,
    )


class XFilledWindowLostRelease(unittest.TestCase):
    def setUp(self):
        self.t = AuthorConfirmationTests('test_other_platforms_still_require_original_window')
        self.t.setUp()
        self.t.saved = filled_saved()
        write_json(self.t.marker, self.t.saved)
        self.t.request['target']['platform'] = 'x'
        write_json(self.t.root / 'requests' / f'{self.t.key}.json', self.t.request)
        self.t.pack['platform'] = 'x'

    def tearDown(self):
        self.t.tearDown()

    def page(self, url='https://x.com/compose/post', tid='owned'):
        p = MagicMock(); p.url = url
        p.locator.return_value.evaluate_all.return_value = ['filled copy', 'filled copy']
        return p, tid

    def rec(self, action, pages):
        ctx = MagicMock()
        browser = MagicMock(); browser.contexts = [ctx]
        found = []
        for item in pages:
            page, tid = item if isinstance(item, tuple) else (item, 'owned')
            found.append((page, tid))
        ctx.pages = [page for page, _ in found]

        def send(method):
            # called once per page in order
            page_tid = found[send.i][1] if send.i < len(found) else 'other'
            send.i += 1
            return {'targetInfo': {'targetId': page_tid}}
        send.i = 0
        ctx.new_cdp_session.return_value.send.side_effect = send

        @contextlib.contextmanager
        def connect(profile):
            yield browser
        with patch.object(recovery, 'connect', connect):
            return recovery.recover(action, self.t.request, self.t.pack, BOUND, self.t.marker, {})

    def test_eligible_only_when_filled_uploaded_unsent(self):
        s = self.t.saved
        self.assertTrue(unsent.filled_window_lost_eligible(s, 'x'))
        self.assertTrue(unsent.eligible(s, 'x'))
        self.assertFalse(unsent.filled_window_lost_eligible(s, 'douyin'))
        for extra in (
            dict(submission_attempted_at=1),
            dict(native_input_checkpointed_at=1),
            dict(accepted={'remote_id': '1'}),
            dict(submission_protocol=1),
            dict(upload_events=[]),
            dict(native_video=None),
            dict(cloud_video=None),
            dict(publication_media=None),
            dict(state='before_native_selection'),
        ):
            bad = dict(s, **{k: v for k, v in extra.items()})
            if 'dwell_seconds' in extra:
                pass
            self.assertFalse(unsent.filled_window_lost_eligible(bad, 'x'), extra)
        missing_dwell = dict(s); missing_dwell.pop('dwell_seconds')
        self.assertFalse(unsent.filled_window_lost_eligible(missing_dwell, 'x'))

    def test_without_confirmation_default_resume_does_not_release(self):
        self.assertIsNone(self.rec('verify', []))
        self.assertEqual(read_json(self.t.marker)['state'], 'filled')

    def test_confirmation_plus_lost_window_releases_once(self):
        self.assertEqual(self.t.confirm(), 0)
        r = self.rec('verify', [])
        self.assertEqual(r['state'], 'not_submitted')
        self.assertEqual(r['absence_scope'], unsent.FILLED_LOST_SCOPE)
        self.assertEqual(r['listing_check']['matches'], [])
        saved = read_json(self.t.marker)
        self.assertEqual(saved['state'], 'unsent_release_verified')
        self.assertEqual(saved['release_original_state'], 'filled')
        self.assertEqual(saved['release_matches'], [])
        self.assertEqual(saved['release_listing_check']['query'], 'S3E')
        self.assertTrue(saved.get('release_evidence_path'))
        self.t.request['job']['state'] = 'prepared'
        self.assertIsNone(self.rec('execute', []))
        self.assertFalse(self.t.marker.exists())
        self.assertTrue(list(self.t.marker.parent.glob('*.released-*')))

    def test_original_window_still_present_refuses_release(self):
        self.assertEqual(self.t.confirm(), 0)
        with self.assertRaises(PublishError) as ctx:
            self.rec('verify', [self.page()])
        self.assertIn('原编辑窗仍在', str(ctx.exception))
        self.assertEqual(read_json(self.t.marker)['state'], 'filled')

    def test_listing_with_matches_refuses_confirmation(self):
        import json
        d = json.loads(self.t.listing.read_text()); d['matches'] = ['2120864634924388606']
        self.t.listing.write_text(json.dumps(d))
        self.assertEqual(self.t.confirm(), 2)
        self.assertFalse(recovery.confirmation_path(self.t.marker).exists())

    def test_execute_before_verify_refuses(self):
        self.assertEqual(self.t.confirm(), 0)
        self.t.request['job']['state'] = 'prepared'
        with self.assertRaises(PublishError):
            self.rec('execute', [])


if __name__ == '__main__':
    unittest.main()
