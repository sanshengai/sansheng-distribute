"""2026-11 asynchronous Weibo video acceptance (ok=1, no identity) is claimed only with the same proof as recover-weibo."""
import contextlib, io, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'scripts'))
import weibo_video_publish_browser as vb
import weibo_video_submission as sub
from publish_core import PublishError
import cdp_driver

UID='1234567890';MEDIA='5000000000000000001';RID='5200000000000000001'
BOUND=dict(pack_digest='d'*64,identity=UID,cdp_url='http://127.0.0.1:9333',browser_profile='p')
PACK=dict(manifest_digest='m',target_id='t',platform='weibo',account='a')

def saved(**kw):
    s=dict(BOUND,anchor_target_id='A',receipt_error='微博原生受理身份未能完整核对或保存；不重复发送',
        native_input_count=1,native_response_count=1,native_input_checkpointed_at='2026-11-10T00:00:00Z',
        native_input_receipt=dict(media_id=MEDIA),native_video=dict(media_id=MEDIA),
        native_submission_diagnostic=dict(response=dict(ok=1,identity_field_types=dict(vb.NO_IDENTITY))))
    s.update(kw);return s

class AsyncReceipt(unittest.TestCase):
    def setUp(self):
        p=patch.dict(os.environ,{vb.ASYNC_ENV:'1'});p.start();self.addCleanup(p.stop)
    def test_accepts_only_exact_shape(self):
        self.assertTrue(vb.async_receipt(saved()))
    def test_env_off_keeps_unknown(self):
        with patch.dict(os.environ,{vb.ASYNC_ENV:''}):self.assertFalse(vb.async_receipt(saved()))
    def test_rejects_any_deviation(self):
        bad=[dict(native_input_count=2),dict(native_response_count=0),dict(native_input_checkpointed_at=None),
             dict(accepted=dict(remote_id=RID)),dict(click_reply_unknown=True),dict(receipt_error='other'),
             dict(native_video=dict(media_id='5000000000000000002')),dict(native_input_receipt=None),
             dict(native_submission_diagnostic=dict(response=dict(ok=0,identity_field_types=dict(vb.NO_IDENTITY)))),
             dict(native_submission_diagnostic=dict(response=dict(ok=1,identity_field_types=dict(vb.NO_IDENTITY,id='str')))),
             dict(native_submission_diagnostic=dict(input_error_type='X',response=dict(ok=1,identity_field_types=dict(vb.NO_IDENTITY))))]
        for kw in bad:
            with self.subTest(kw=kw):self.assertFalse(vb.async_receipt(saved(**kw)))

class ClaimAsync(unittest.TestCase):
    def run_claim(self,results,readback=None,**kw):
        with tempfile.TemporaryDirectory() as d:
            marker=Path(d)/'m.json';marker.write_text(json.dumps(saved()))
            seq=iter(results);calls=[]
            def find():calls.append(1);return next(seq)
            rb=readback or (lambda pack,bound,s,profile,c:(dict(remote_id=c,identity=UID,mblogid='Abcde1'),{'o':1},{'state':'published'}))
            with patch.object(vb,'recovered_readback',rb):
                out=vb.claim_async(PACK,BOUND,marker,{},sleep=lambda s:None,find=find,**kw)
            return out,json.loads(marker.read_text()),len(calls)
    def test_single_match_after_wait(self):
        out,m,n=self.run_claim([[],[dict(remote_id=RID,identity=UID,mblogid='Abcde1')]],wait_s=60)
        self.assertEqual((out['state'],out['remote_id'],n),('pending',RID,2))
        self.assertTrue(m['accepted']['async_receipt'] and m['accepted']['recovered_from_independent_detail'] and m['recovery_verified'])
        self.assertIsNone(m['receipt_error']);self.assertEqual(m['async_receipt_lookups'],2)
    def test_two_matches_refused(self):
        two=[dict(remote_id=RID,identity=UID,mblogid='Abcde1'),dict(remote_id='5200000000000000002',identity=UID,mblogid='Abcde2')]
        with self.assertRaisesRegex(PublishError,'多条'):self.run_claim([two])
    def test_timeout_stays_unknown(self):
        with self.assertRaises(PublishError) as cm:self.run_claim([[]]*5,wait_s=0)
        self.assertEqual(str(cm.exception),vb.UNKNOWN_SEND)
    def test_identity_mismatch_refused(self):
        rb=lambda *a:(dict(remote_id=RID,identity=UID,mblogid='Other1'),{},{})
        with self.assertRaisesRegex(PublishError,'不一致'):self.run_claim([[dict(remote_id=RID,identity=UID,mblogid='Abcde1')]],readback=rb)


class CloseComposer(unittest.TestCase):
    TID='67D6C7B8BBDFCE1511BF7DDBBB47F1CD'
    def run_close(self,pages):
        calls=[]
        class R:
            def __init__(s,b):s.b=b
            def read(s):return s.b
        def opener(url,timeout=5):
            calls.append(url);return R(json.dumps(pages).encode() if url.endswith('/json/list') else b'Target is closing')
        with tempfile.TemporaryDirectory() as d:
            m=Path(d)/'m.json';m.write_text(json.dumps(dict(target_id=self.TID)))
            ok=vb.close_claimed_composer(m,'http://127.0.0.1:9333',opener=opener)
            return ok,calls,json.loads(m.read_text())
    def test_closes_only_upload_composer(self):
        ok,calls,m=self.run_close([dict(id=self.TID,type='page',url='https://weibo.com/upload/channel')])
        self.assertTrue(ok);self.assertTrue(calls[-1].endswith('/json/close/'+self.TID));self.assertTrue(m['owned_composer_closed_after_acceptance'])
    def test_other_url_left_open(self):
        ok,calls,m=self.run_close([dict(id=self.TID,type='page',url='https://weibo.com/')])
        self.assertFalse(ok);self.assertEqual(len(calls),1)

class Dispatch(unittest.TestCase):
    def test_non_unknown_errors_pass_through(self):
        with patch.object(vb,'_dispatch',side_effect=PublishError('别的错误')):
            with self.assertRaisesRegex(PublishError,'别的错误'):vb.dispatch('r','execute',{},0)
    def test_verify_unknown_not_claimed(self):
        with patch.object(vb,'_dispatch',side_effect=PublishError(vb.UNKNOWN_SEND)):
            with self.assertRaises(PublishError):vb.dispatch('r','verify',{},0)

class AiHighlight(unittest.TestCase):
    class Loc:
        def __init__(s,v):s.v=v
        def evaluate_all(s,js,arg):return s.v
    class Page:
        def __init__(s,v):s.v=v
        def locator(s,sel):return AiHighlight.Loc(s.v)
    REST=[dict(checked=False,on='true',off='false'),dict(checked=False,on='true',off='false'),dict(checked=True,on='1',off='0')]
    def test_absent_is_off_and_logged(self):
        err=io.StringIO()
        with contextlib.redirect_stderr(err):
            out=sub.default_options(self.Page(list(self.REST)))
        self.assertIn('不存在，视为关闭',err.getvalue());self.assertNotIn(dict(ai_highlight=False),out)
    def test_present_on_refused(self):
        v=list(self.REST)+[dict(checked=True,on='true',off='false',label=sub.AI_HIGHLIGHT)]
        with self.assertRaisesRegex(PublishError,'AI高光'):sub.default_options(self.Page(v))

class Driver(unittest.TestCase):
    def test_default_is_playwright(self):
        with patch.dict(os.environ,{'SANSHENG_CDP_DRIVER':''}):self.assertEqual(cdp_driver.driver_name(),'playwright')
    def test_bad_value(self):
        with patch.dict(os.environ,{'SANSHENG_CDP_DRIVER':'chrome-use'}):
            with self.assertRaises(RuntimeError):cdp_driver.driver_name()
    def test_human_off_by_default(self):
        with patch.dict(os.environ,{'SANSHENG_HUMAN_INPUT':''}):self.assertFalse(cdp_driver.human_input())

if __name__=='__main__':unittest.main()
