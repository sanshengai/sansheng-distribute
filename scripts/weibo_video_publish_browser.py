"""Opt-in native single-video sender; immutable inputs and durable one attempt."""
from __future__ import annotations
import os
import re
import time
from urllib.parse import parse_qs,urlsplit

from browser_assets import stage
from browser_runtime import click_background
from platform_pack import build_pack
from publish_core import PublishError,digest,read_json,write_json
import weibo_browser as home
import weibo_publish_browser as shared
import weibo_video_browser as prefill
import weibo_video_fields as fields
import weibo_video_post as post
import weibo_video_submission as submission


def ready(page,pack,assets,uid,saved):
    prefill.video.assert_identity(page,uid);home.assert_no_warning(page)
    prefill.verify(page,pack,assets,saved)
    snapshot=submission.composer_state(page.evaluate(submission.COMPOSER),pack)
    snapshot['default_options']=submission.default_options(page)
    snapshot['cover_pid']=submission.cover_pid(page)
    return snapshot


class Capture(shared.Capture):
    def __init__(self,uid,pack,saved,marker,snapshot):
        super().__init__(uid,lambda value:shared.checkpoint(saved,marker,accepted=value,state='accepted'))
        self.pack,self.saved,self.marker,self.snapshot=pack,saved,marker,snapshot
        self.input_count=0;self.input_error=None;self.diagnostic={}

    def request(self,request):
        u=urlsplit(request.url)
        if u.scheme!='https' or u.netloc!='weibo.com' or u.path!='/ajax/statuses/update':return
        self.input_count+=1
        try:
            self.diagnostic['request']=input_shape(request)
            if self.input_count!=1:raise PublishError('微博原生视频出现多个发送请求')
            value=submission.native_input(request,self.pack,self.saved,self.snapshot)
            shared.checkpoint(self.saved,self.marker,native_input_receipt=value)
        except Exception as exc:
            self.diagnostic['input_error_type']=type(exc).__name__
            self.input_error='微博原生视频发送载荷未能完整核对或保存；不重复发送'

    def response(self,response):
        u=urlsplit(response.url)
        if u.scheme=='https' and u.netloc=='weibo.com' and u.path=='/ajax/statuses/update':
            try:self.diagnostic['response']=response_shape(response.json())
            except Exception as exc:self.diagnostic['response_shape_error']=type(exc).__name__
        super().response(response)


def input_shape(request):
    """Persist bounded field names/types, never text, cookies or request values."""
    pairs=parse_qs(request.post_data,keep_blank_values=True,strict_parsing=True,max_num_fields=30)
    result=dict(fields={k:len(v) for k,v in pairs.items()})
    if len(pairs.get('media',[]))==1:
        media=submission.unique_json(pairs['media'][0])
        if isinstance(media,dict):
            result['media_fields']={k:type(v).__name__ for k,v in media.items()}
            for key in ('titles','covers'):
                if isinstance(media.get(key),list):
                    result[key]=[{k:dict(type=type(v).__name__,value=v) if k in {'default','type','source','width','height'}
                                  else type(v).__name__ for k,v in node.items()} if isinstance(node,dict) else type(node).__name__
                                 for node in media[key][:4]]
            for key in ('free_duration','resource','follower_watch_entire','homemade','contribution'):
                if isinstance(media.get(key),dict):
                    result[key]={k:dict(type=type(v).__name__,value=v) if type(v) in (int,bool) else type(v).__name__
                                 for k,v in media[key].items()}
    return result


def response_shape(body):
    result=dict(body_type=type(body).__name__)
    if not isinstance(body,dict):return result
    result['body_keys']=sorted(body);result['ok']=body.get('ok') if type(body.get('ok')) is int else type(body.get('ok')).__name__
    data=body.get('data');result['data_type']=type(data).__name__
    if isinstance(data,dict):
        result['data_keys']=sorted(data)
        result['identity_field_types']={k:type(data.get(k)).__name__ for k in ('id','idstr','mid','mblogid','user')}
        if isinstance(data.get('user'),dict):result['user_keys']=sorted(data['user'])
    return result


def dwell_bounds():
    """Optional author-paced pause after upload, before the single publish click.
    SANSHENG_WEIBO_DWELL="30,180" -> random whole seconds in [30,180]."""
    raw=os.environ.get('SANSHENG_WEIBO_DWELL','').strip()
    if not raw:return None
    try:low,high=(int(x) for x in raw.split(','))
    except ValueError as exc:raise PublishError('SANSHENG_WEIBO_DWELL 须为 "下限,上限" 秒') from exc
    if not 0<=low<=high<=600:raise PublishError('SANSHENG_WEIBO_DWELL 超出 0–600 秒')
    return low,high


def dwell(page,saved,marker):
    bounds=dwell_bounds()
    if bounds is None or saved.get('dwell_seconds') is not None:return
    import random,douyin_focus
    seconds=random.randint(*bounds);shared.checkpoint(saved,marker,dwell_seconds=seconds)
    end=time.monotonic()+seconds
    while (left:=end-time.monotonic())>0:
        page.wait_for_timeout(int(min(left,15)*1000));douyin_focus.ensure(page)


def submit_once(page,pack,assets,uid,saved,marker):
    if saved.get('submission_attempted_at') is not None or saved.get('accepted'):
        raise PublishError('微博视频已有发送尝试；只查询原作品，不再次点击')
    dwell(page,saved,marker)
    import douyin_focus;douyin_focus.ensure(page)
    snapshot=ready(page,pack,assets,uid,saved)
    button=page.get_by_role('button',name='发布',exact=True)
    if button.count()!=1 or not button.is_visible() or button.is_disabled():
        raise PublishError('微博视频原生发布按钮不唯一、不可见或禁用')
    button.scroll_into_view_if_needed(timeout=5000)
    shared.checkpoint(saved,marker,submission_attempted_at=time.time(),state='submission_unknown',
                      submission_snapshot=snapshot)
    capture=Capture(uid,pack,saved,marker,snapshot)
    page.on('request',capture.request);page.on('response',capture.response)
    def before_input():
        if ready(page,pack,assets,uid,saved)!=snapshot:
            raise PublishError('微博视频末次输入前状态改变；保留原稿')
        shared.checkpoint(saved,marker,native_input_checkpointed_at=time.time())
    try:
        try:click_background(page,button,before_input=before_input)
        except Exception as exc:
            saved['click_error_type']=type(exc).__name__
            saved['click_error_phase']='native_input_uncertain' if saved.get('native_input_checkpointed_at') else 'before_native_input'
            if saved['click_error_phase']=='before_native_input':
                raise PublishError('微博视频原生点击前检查未完成；保留同一稿，不自动重试') from exc
            saved['click_reply_unknown']=True
        deadline=time.monotonic()+20
        while capture.accepted is None and capture.error is None and time.monotonic()<deadline:
            page.wait_for_timeout(100)
    finally:
        page.remove_listener('request',capture.request);page.remove_listener('response',capture.response)
        saved['native_response_count']=capture.count;saved['native_input_count']=capture.input_count
        saved['native_submission_diagnostic']=capture.diagnostic
        if capture.error or capture.input_error:saved['receipt_error']=capture.error or capture.input_error
        write_json(marker,saved)
    if not saved.get('accepted'):
        raise PublishError('微博视频发送结果未知且没有可核对作品 ID；不重复发送')
    return saved['accepted']


def before_native_send(saved):
    if any(k in saved for k in ('native_input_checkpointed_at','accepted','native_input_receipt',
                               'receipt_error','click_reply_unknown')):return False
    if 'submission_attempted_at' not in saved:return True
    return (saved.get('click_error_phase')=='before_native_input' and saved.get('click_error_type')=='PublishError'
            and saved.get('native_input_count')==0 and saved.get('native_response_count')==0)


def recovered_readback(pack,bound,saved,profile,candidate):
    """Read the same candidate anew; prior recovery is never the proof itself."""
    post.post.status_url(bound['identity'],candidate)
    with home.connect(profile) as connection:
        anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
        home.assert_identity(anchor,bound['identity'])
        observed=post.observe_existing(anchor,bound['identity'],candidate,bound['cdp_url'])
    public=observed['public'];accepted=dict(remote_id=candidate,identity=bound['identity'],mblogid=public['mblogid'])
    previous=saved.get('accepted')
    if previous and any(previous.get(k)!=v for k,v in accepted.items()):
        raise PublishError('微博恢复后的作品身份改变；不认领其他作品')
    sources=post.bind_sources(pack,bound['identity'],accepted,saved,observed)
    expected_statement={'内容由AI生成':1,'内容为虚构演绎':2,'内容为转载':3,'内容为自主创作':4,'无':0}.get(pack['platform_metadata']['declaration'])
    if (expected_statement is None or public['statement']!=expected_statement or observed['edit']['playlists']!=[]):
        raise PublishError('微博候选的内容声明或合集不符；保持未知')
    result=dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},**sources,
        state='published',remote_url=post.post.status_url(bound['identity'],candidate),
        observed_account_identity=bound['identity'],tracking_scope='native_post_id',content_verified=True,
        declaration_verified=True,recovery_verified=True,verified_asset_ids=[a['id'] for a in pack['assets']])
    return accepted,observed,result


def recover_candidate(request,pack,bound,marker,profile):
    saved=read_json(marker);candidate=request.get('recovery_remote_id')
    if (request.get('recovery_platform')!='weibo' or request['job']['state']!='submission_unknown'
            or request['job'].get('remote_id') or any(saved.get(k)!=v for k,v in bound.items())
            or not saved.get('native_input_checkpointed_at') or saved.get('native_input_count')!=1
            or saved.get('native_response_count')!=1 or saved.get('accepted')):
        raise PublishError('微博候选恢复缺少原任务与唯一发送记录；不认领')
    accepted,observed,result=recovered_readback(pack,bound,saved,profile,candidate)
    shared.checkpoint(saved,marker,accepted=dict(accepted,recovered_from_independent_detail=True),
        state='accepted',original_receipt_error=saved.get('receipt_error'),receipt_error=None,
        recovery_verified=True,recovery_observation=observed)
    write_json(marker.with_suffix('.weibo-video-readback.json'),dict(observed=observed,result=result))
    return result


def recover_uploaded_unsent(action,request,pack,bound,marker,profile):
    """Reuse a complete original editor only when no send was ever attempted."""
    if not marker.exists():return None
    saved=read_json(marker)
    if saved.get('state') not in {'cover_uploaded','cover_verified','filled','unsent_video_verified','submission_unknown'}:
        return None
    if not before_native_send(saved):return None
    if (not saved.get('native_video') or not saved.get('upload_events') or saved.get('upload_errors')!=[]
            or not saved.get('anchor_target_id') or request['job'].get('remote_id')
            or any(saved.get(k)!=v for k,v in bound.items())):
        raise PublishError('微博已上传原稿绑定或完整上传证据缺失；不续写')
    assets=prefill.assets_for_resume(pack,request['request_path'])
    with home.connect(profile,writing=action=='execute') as connection:
        anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
        home.assert_identity(anchor,bound['identity'])
        page=home.select_page(connection,'weibo',path='/upload/channel',target_id=saved['target_id'])
        ready(page,pack,assets,bound['identity'],saved)
        if action=='verify':
            shared.checkpoint(saved,marker,state='unsent_video_verified')
            return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
                state='not_submitted',absence_verified=True,absence_scope='original_video_no_send_attempt',
                evidence_path=str(marker),observed_account_identity=bound['identity'])
        if action!='execute' or saved['state']!='unsent_video_verified' or request['job']['state']!='prepared':
            raise PublishError('微博原稿须先独立核对未发送状态')
        if 'submission_attempted_at' in saved:
            keys=('submission_attempted_at','submission_snapshot','click_error_type','click_error_phase',
                  'native_input_count','native_response_count')
            saved.setdefault('pre_native_input_failures',[]).append({k:saved.pop(k) for k in keys if k in saved})
            shared.checkpoint(saved,marker,state='unsent_video_verified')
        accepted=submit_once(page,pack,assets,bound['identity'],saved,marker)
        if not saved.get('receipt_error') and saved.get('native_input_receipt'):
            page.close();shared.checkpoint(saved,marker,owned_composer_closed_after_acceptance=True)
        return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
            state='pending',remote_id=accepted['remote_id'],
            remote_url=post.post.status_url(bound['identity'],accepted['remote_id']),
            observed_account_identity=bound['identity'],tracking_scope='native_post_id')


UNFILLED_STATES={'selected_once','video_verified'}
EMPTY_EDITOR='''()=>[...document.querySelectorAll('input[type=text],textarea')].every(n=>!n.value)
 &&[...document.querySelectorAll('input[type=file]')].every(n=>!n.files.length)
 &&[...document.querySelectorAll('[contenteditable=true]')].every(n=>!n.textContent.trim())'''


def recover_uploaded_unfilled(action,request,pack,bound,marker,profile):
    """Original editor finished the cloud upload but stopped before any field/send.

    verify proves no send was ever attempted and the editor is still empty;
    only then may execute fill and send once in that same window. Never uploads.
    """
    if not marker.exists():return None
    saved=read_json(marker)
    if saved.get('state') not in UNFILLED_STATES|{'uploaded_unfilled_verified'}:return None
    if not before_native_send(saved) or 'submission_attempted_at' in saved:return None
    if (not saved.get('upload_events') or saved.get('upload_errors')!=[] or not saved.get('anchor_target_id')
            or not saved.get('target_id') or saved.get('cover') or request['job'].get('remote_id')
            or any(saved.get(k)!=v for k,v in bound.items())):
        raise PublishError('微博已上传未填写原稿绑定或上传证据缺失；不续写')
    prefill.video.cloud_receipt(saved['upload_events'],saved['source_size'])
    assets=prefill.assets_for_resume(pack,request['request_path'])
    item=next(a for a in assets if a['kind']=='video')
    with home.connect(profile,writing=action=='execute') as connection:
        anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
        home.assert_identity(anchor,bound['identity'])
        page=home.select_page(connection,'weibo',path='/upload/channel',target_id=saved['target_id'])
        prefill.video.assert_identity(page,bound['identity']);home.assert_no_warning(page)
        if not page.evaluate(EMPTY_EDITOR):
            raise PublishError('微博原稿已有填写内容或待处理文件；不认定未填写')
        native=prefill.video.observe_source(page,item,saved)
        local=saved.get('local_video')
        if not isinstance(local,dict) or any(native[k]!=local.get(k) for k in ('width','height','duration')):
            raise PublishError('微博原生视频元数据与本地检查不符；不继续填写')
        if saved.get('native_video') is not None and saved['native_video']!=native:
            raise PublishError('微博原视频编辑会话身份改变；不认领其他稿件')
        if action=='verify':
            shared.checkpoint(saved,marker,state='uploaded_unfilled_verified',native_video=native,
                              unfilled_original_state=saved.get('unfilled_original_state',saved['state']))
            return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
                state='not_submitted',absence_verified=True,absence_scope='original_video_uploaded_unfilled_no_send_attempt',
                evidence_path=str(marker),observed_account_identity=bound['identity'])
        if action!='execute' or saved['state']!='uploaded_unfilled_verified' or request['job']['state']!='prepared':
            raise PublishError('微博已上传未填写原稿须先独立核对未发送状态')
        def progress(phase,extra=None):
            saved.update(extra or {});saved['state']=phase;write_json(marker,saved)
        progress('video_verified',{'native_video':native})
        fields.fill(page,pack,progress)
        if pack['cover_asset_id']:
            image=next(a for a in assets if a['id']==pack['cover_asset_id'])
            prepared=prefill.cover.prepare(page,image);prefill.cover.check_video_ratio(prepared,local)
            prefill.cover.upload(page,image,prepared,lambda phase,value:progress(phase,{'cover':value}))
        prefill.verify(page,pack,assets,saved);progress('filled')
        accepted=submit_once(page,pack,assets,bound['identity'],saved,marker)
        if not saved.get('receipt_error') and saved.get('native_input_receipt'):
            page.close();shared.checkpoint(saved,marker,owned_composer_closed_after_acceptance=True)
        return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
            state='pending',remote_id=accepted['remote_id'],
            remote_url=post.post.status_url(bound['identity'],accepted['remote_id']),
            observed_account_identity=bound['identity'],tracking_scope='native_post_id')


COVER_UNRECEIPTED_STATES={'cover_uploading','cover_unreceipted_verified'}


def public_image(url):
    """Anonymous GET of the public sinaimg cover; no cookies or account headers."""
    from urllib.request import Request,urlopen
    u=urlsplit(url)
    if u.scheme!='https' or not re.fullmatch(r'(?:[A-Za-z0-9-]+\.)*sinaimg\.cn',u.netloc):
        raise PublishError('微博封面地址不是公开图床')
    with urlopen(Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://weibo.com/'}),timeout=20) as r:
        return r.read(20*1024*1024+1)


def recover_cover_unreceipted(action,request,pack,bound,marker,profile,fetch=public_image):
    """Filled original editor whose cover reply was missed; never re-uploads.

    verify re-proves no send trace, the same native video, sealed title/text/
    type/declaration, and the visible cover PID decoding to the sealed 3:4 image;
    only then may execute send once in the same window.
    """
    if not marker.exists():return None
    saved=read_json(marker)
    if saved.get('state') not in COVER_UNRECEIPTED_STATES:return None
    if not before_native_send(saved) or 'submission_attempted_at' in saved:return None
    if (not saved.get('native_video') or saved.get('upload_errors')!=[] or not isinstance(saved.get('cover'),dict)
            or not saved.get('anchor_target_id') or not saved.get('target_id') or not pack['cover_asset_id']
            or request['job'].get('remote_id') or any(saved.get(k)!=v for k,v in bound.items())):
        raise PublishError('微博封面未收回执原稿绑定缺失；不续写')
    assets=prefill.assets_for_resume(pack,request['request_path'])
    image=next(a for a in assets if a['id']==pack['cover_asset_id'])
    with home.connect(profile,writing=action=='execute') as connection:
        anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
        home.assert_identity(anchor,bound['identity'])
        page=home.select_page(connection,'weibo',path='/upload/channel',target_id=saved['target_id'])
        prefill.video.assert_identity(page,bound['identity']);home.assert_no_warning(page)
        prepared=prefill.cover.prepare(page,image)
        if saved['cover'].get('prepared')!=prepared:raise PublishError('微博封面封存源图已变')
        cover=dict(saved['cover']);cover.pop('recovered_pid',None)
        cover['recovered_pid']=prefill.cover.recover_unreceipted(page,image,prepared,cover,fetch)
        saved['cover']=cover
        prefill.verify(page,pack,assets,saved)
        if action=='verify':
            shared.checkpoint(saved,marker,state='cover_unreceipted_verified',cover=cover,
                              cover_unreceipted_original_state=saved.get('cover_unreceipted_original_state',saved['state']))
            return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
                state='not_submitted',absence_verified=True,absence_scope='original_video_filled_cover_unreceipted_no_send_attempt',
                evidence_path=str(marker),observed_account_identity=bound['identity'])
        if action!='execute' or saved['state']!='cover_unreceipted_verified' or request['job']['state']!='prepared':
            raise PublishError('微博封面未收回执原稿须先独立核对未发送状态')
        shared.checkpoint(saved,marker,state='filled',cover=cover)
        accepted=submit_once(page,pack,assets,bound['identity'],saved,marker)
        if not saved.get('receipt_error') and saved.get('native_input_receipt'):
            page.close();shared.checkpoint(saved,marker,owned_composer_closed_after_acceptance=True)
        return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
            state='pending',remote_id=accepted['remote_id'],
            remote_url=post.post.status_url(bound['identity'],accepted['remote_id']),
            observed_account_identity=bound['identity'],tracking_scope='native_post_id')


def _dispatch(request_path,action,profile,lock_fd):
    if action not in {'execute','verify'}:raise PublishError('不支持的微博视频发送阶段')
    try:os.fstat(lock_fd)
    except OSError as exc:raise PublishError('微博视频发送须继承核心账号锁') from exc
    request=read_json(request_path);manifest=read_json(request['manifest_path'])
    if digest(manifest)!=request['manifest_digest'] or request['target'] not in manifest.get('targets',[]):
        raise PublishError('微博视频发送请求与封存清单不符')
    target=request['target'];uid,endpoint,browser=home.settings(profile,target)
    if action=='execute' and profile['accounts'][target['account']].get('restricted'):
        raise PublishError('微博账号受限，只准备本地包')
    pack=build_pack(manifest,target['id'],profile,check_files=action=='execute');fields.check(pack,publishing=True)
    bound=dict(pack_digest=digest(pack),identity=uid,cdp_url=endpoint,browser_profile=browser)
    marker=home.marker_path(request_path)
    if action=='verify' and request.get('recovery_remote_id') is not None:
        return recover_candidate(request,pack,bound,marker,profile)
    from browser_preinput import recover
    recovered = recover(action, request, pack, bound, marker, profile)
    if recovered is not None: return recovered
    # The request file location is runtime context, never part of the sealed pack.
    recovered = recover_uploaded_unsent(action,dict(request,request_path=str(request_path)),pack,bound,marker,profile)
    if recovered is not None:return recovered
    recovered = recover_uploaded_unfilled(action,dict(request,request_path=str(request_path)),pack,bound,marker,profile)
    if recovered is not None:return recovered
    recovered = recover_cover_unreceipted(action,dict(request,request_path=str(request_path)),pack,bound,marker,profile)
    if recovered is not None:return recovered
    if action=='execute' and marker.exists():raise PublishError('微博视频任务已有尝试；只查询，不重填或重传')
    if action=='verify':
        saved=read_json(marker)
        if any(saved.get(k)!=v for k,v in bound.items()) or not saved.get('anchor_target_id'):
            raise PublishError('微博原视频发送绑定已改变')
        accepted=saved.get('accepted')
        if not saved.get('submission_attempted_at') or not isinstance(accepted,dict):
            raise PublishError('微博视频缺少原生作品 ID；保持未知，不重新发送')
        post.post.status_url(uid,accepted.get('remote_id'))
        if (accepted.get('identity')!=uid or request['job'].get('remote_id') not in (None,accepted['remote_id'])):
            raise PublishError('微博视频原作品或作者与核心账本矛盾')
        if saved.get('recovery_verified') is True and accepted.get('recovered_from_independent_detail') is True:
            if (not saved.get('native_input_checkpointed_at') or saved.get('native_input_count')!=1
                    or saved.get('native_response_count')!=1):
                raise PublishError('微博原候选恢复缺少唯一发送记录')
            _,observed,result=recovered_readback(pack,bound,saved,profile,accepted['remote_id'])
            write_json(marker.with_suffix('.weibo-video-readback.json'),dict(observed=observed,result=result))
            return result
        receipt=saved.get('native_input_receipt');snapshot=saved.get('submission_snapshot')
        if (saved.get('receipt_error') or saved.get('native_input_count')!=1 or saved.get('native_response_count')!=1
                or not saved.get('native_input_checkpointed_at') or not isinstance(receipt,dict)
                or not isinstance(snapshot,dict) or receipt.get('pack_digest')!=digest(pack)
                or receipt.get('statement')!=snapshot.get('statement') or receipt.get('cover_pid')!=snapshot.get('cover_pid')):
            raise PublishError('微博视频原生发送载荷或持久回执不完整；不重发或冒称成功')
    from browser_engine import target_id
    with home.connect(profile,writing=action=='execute') as connection:
        if action=='verify':
            anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
        else:
            try:anchor=home.select_page(connection,'weibo',path='/')
            except PublishError:
                from browser_runtime import weibo_home_anchor
                anchor=weibo_home_anchor(connection)  # externally closed anchor: reopen in background
        home.assert_identity(anchor,uid)
        if action=='execute':
            assets=stage(pack,request_path)
            with prefill.filled_editor(anchor,pack,assets,dict(bound,anchor_target_id=target_id(anchor)),marker,endpoint) as (page,saved):
                accepted=submit_once(page,pack,assets,uid,saved,marker)
                # Keep the owned editor for uncertain/invalid native receipts.
                if not saved.get('receipt_error') and saved.get('native_input_receipt'):
                    try:page.close();saved['owned_composer_closed_after_acceptance']=True
                    except Exception as exc:saved['owned_composer_cleanup_error']=type(exc).__name__
                    write_json(marker,saved)
            return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
                state='pending',remote_id=accepted['remote_id'],remote_url=post.post.status_url(uid,accepted['remote_id']),
                observed_account_identity=uid,tracking_scope='native_post_id')
        observed=post.observe_existing(anchor,uid,accepted['remote_id'],endpoint)
        sources=post.bind_sources(pack,uid,accepted,saved,observed)
        if receipt['media_id']!=sources['native_media_id'] or receipt['cover_pid']!=observed['public']['cover_pid']:
            raise PublishError('微博视频实际发送媒体与独立作品不一致')
        confirmed=observed['public']['statement'] is not None and observed['public']['statement']==receipt['statement']
        result=dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},**sources,
            state='published' if confirmed else 'pending',remote_url=post.post.status_url(uid,accepted['remote_id']),
            observed_account_identity=uid,tracking_scope='native_post_id',content_verified=confirmed,
            declaration_verified=confirmed)
        if confirmed:result['verified_asset_ids']=[a['id'] for a in pack['assets']]
        else:result['pending_reason']='原生公开作品未返回可核对的独立内容声明，不推断为已声明或无声明'
        write_json(marker.with_suffix('.weibo-video-readback.json'),dict(observed=observed,result=result))
        return result


UNKNOWN_SEND='微博视频发送结果未知且没有可核对作品 ID；不重复发送'
ASYNC_ENV='SANSHENG_WEIBO_ASYNC_RECEIPT'
NO_IDENTITY=dict(id='NoneType',idstr='NoneType',mid='NoneType',mblogid='NoneType',user='NoneType')


def async_receipt(saved):
    """2026-11 起微博视频「发布」原生响应 ok=1，但 data 不再带 id/idstr/mid/mblogid 且 user=null（异步建博）。

    仅当：唯一一次原生输入已持久化、唯一一次响应、载荷回执完整且媒体一致、响应 ok=1 且身份字段全缺失，
    才把它当作「已受理待认领」，否则保持原来的未知/失败。"""
    diag=saved.get('native_submission_diagnostic') or {};reply=diag.get('response') or {}
    receipt=saved.get('native_input_receipt');video=saved.get('native_video') or {}
    return (os.environ.get(ASYNC_ENV,'').strip()=='1'
        and saved.get('receipt_error')=='微博原生受理身份未能完整核对或保存；不重复发送'
        and not saved.get('accepted') and not saved.get('click_reply_unknown')
        and saved.get('native_input_count')==1 and saved.get('native_response_count')==1
        and bool(saved.get('native_input_checkpointed_at')) and isinstance(receipt,dict)
        and receipt.get('media_id') and receipt.get('media_id')==video.get('media_id')
        and reply.get('ok')==1 and reply.get('identity_field_types')==NO_IDENTITY
        and 'input_error_type' not in diag and 'response_shape_error' not in diag)


def claim_async(pack,bound,marker,profile,*,wait_s=240,step_s=30,sleep=time.sleep,find=None):
    """Find the single own-profile post for the original media, then the same independent
    detail readback as recover-weibo. Never clicks or sends again."""
    saved=read_json(marker)
    if any(saved.get(k)!=v for k,v in bound.items()) or not saved.get('anchor_target_id'):
        raise PublishError('微博视频异步受理认领的原任务绑定已改变')
    media=saved['native_input_receipt']['media_id'];uid=bound['identity']
    def lookup():
        with home.connect(profile) as connection:
            anchor=home.select_page(connection,'weibo',path='/',target_id=saved['anchor_target_id'])
            home.assert_identity(anchor,uid)
            return post.own_profile_media(anchor,uid,media,bound['cdp_url'])
    find=find or lookup;deadline=time.monotonic()+wait_s;tries=0
    while True:
        found=find();tries+=1
        if len(found)>1:raise PublishError('微博主页同一原媒体出现多条作品；不认领，保持未知')
        if len(found)==1:break
        if time.monotonic()>=deadline:raise PublishError(UNKNOWN_SEND)
        sleep(step_s)
    candidate=found[0]['remote_id']
    accepted,observed,result=recovered_readback(pack,bound,saved,profile,candidate)
    if accepted['identity']!=found[0]['identity'] or accepted['mblogid']!=found[0]['mblogid']:
        raise PublishError('微博主页候选与独立详情身份不一致；不认领')
    shared.checkpoint(saved,marker,accepted=dict(accepted,recovered_from_independent_detail=True,async_receipt=True),
        state='accepted',original_receipt_error=saved.get('receipt_error'),receipt_error=None,
        recovery_verified=True,recovery_observation=observed,async_receipt_lookups=tries)
    write_json(marker.with_suffix('.weibo-video-readback.json'),dict(observed=observed,result=result))
    return dict({k:pack[k] for k in ('manifest_digest','target_id','platform','account')},
        state='pending',remote_id=candidate,remote_url=post.post.status_url(uid,candidate),
        observed_account_identity=uid,tracking_scope='native_post_id')


def dispatch(request_path,action,profile,lock_fd):
    try:
        return _dispatch(request_path,action,profile,lock_fd)
    except PublishError as exc:
        if action!='execute' or str(exc)!=UNKNOWN_SEND:raise
        marker=home.marker_path(request_path)
        if not marker.exists() or not async_receipt(read_json(marker)):raise
        request=read_json(request_path);manifest=read_json(request['manifest_path'])
        target=request['target'];uid,endpoint,browser=home.settings(profile,target)
        pack=build_pack(manifest,target['id'],profile,check_files=False)
        bound=dict(pack_digest=digest(pack),identity=uid,cdp_url=endpoint,browser_profile=browser)
        result=claim_async(pack,bound,marker,profile)
        close_claimed_composer(marker,endpoint)
        return result


def close_claimed_composer(marker,cdp_url,*,opener=None):
    """After an async claim is verified, close only the original owned composer tab (best effort).
    Same as the normal path, which closes the owned editor after a complete receipt."""
    import json as _json,urllib.request
    opener=opener or urllib.request.urlopen
    saved=read_json(marker);tid=saved.get('target_id')
    if not isinstance(tid,str) or not re.fullmatch(r'[0-9A-F]{32}',tid):return False
    try:
        pages=_json.loads(opener(cdp_url.rstrip('/')+'/json/list',timeout=5).read())
        if not any(t.get('id')==tid and t.get('type')=='page' and str(t.get('url','')).startswith('https://weibo.com/upload/channel') for t in pages):
            return False
        opener(cdp_url.rstrip('/')+'/json/close/'+tid,timeout=5).read()
        saved['owned_composer_closed_after_acceptance']=True
    except Exception as exc:
        saved['owned_composer_cleanup_error']=type(exc).__name__
    write_json(marker,saved);return saved.get('owned_composer_closed_after_acceptance') is True
