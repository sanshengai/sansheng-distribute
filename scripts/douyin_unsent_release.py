"""Douyin / Weibo / X video: release an uploaded-but-never-sent attempt after explicit author confirmation.

Also covers X filled + fully uploaded + never sent when the original compose window is gone (explicit confirm_unsubmitted + resume only; default resume still reuses the original editor).

Applies when a publish attempt uploaded (or began uploading) the video but stopped
before the persisted send checkpoint. The send path writes
``submission_attempted_at`` durably before any native click, so its absence plus
no other send trace is the record-side proof. The author confirmation file
(written by ``confirm_unsubmitted.py``) adds the author's statement and a fresh
read-only listing with no match. If the original owned window still exists it
must still be on the native upload/post editor, never a manager or success page.
Verify marks not submitted; execute archives the attempt, closes only that owned
window and lets the executor start one fresh upload.
"""
import time
from urllib.parse import urlsplit
from publish_core import PublishError, digest, read_json, write_json
import browser_preinput as pre

STATES = {'owned_window_opened', 'attempted'}
# Weibo video: the executor stopped after the one file selection (upload may be
# complete) but before any field fill or send checkpoint.
WEIBO_STATES = {'before_file_selection', 'selected_once'}
# Stopped after local probe, before platform file selection / upload.
# Confirmable only when no upload events, no send traces, and the owned window is still
# a blank /upload/channel (or about:blank). Other Weibo states are not widened.
WEIBO_PREUPLOAD_STATES = {'local_media_verified'}
RELEASE_KEYS = ('release_original_state', 'release_verified_at', 'release_confirmation_digest',
               'release_listing_check', 'release_timeline_query', 'release_matches',
               'release_evidence_path', 'release_absence_scope')
# Send checkpoints (not the uploaded-video publication_media attached while filling).
SEND_TRACES = ('submission_attempted_at', 'native_input_checkpointed_at', 'accepted',
               'native_input_receipt', 'receipt_error', 'click_reply_unknown',
               'native_input_count', 'native_response_count', 'submission_snapshot')
FILLED_LOST_STATES = {'filled', 'unsent_video_verified'}
FILLED_LOST_SCOPE = 'author_confirmed_filled_uploaded_window_lost_unsent'
EDITOR_PATHS = {'/creator-micro/content/upload', '/creator-micro/content/post/video'}
WEIBO_EDITOR = ('weibo.com', '/upload/channel')
# X video: the one file selection happened and the upload ran,
# but the executor stopped waiting before the receipts were complete, so the
# original media cannot be bound. Never filled (copy is typed only after the
# upload is verified), never dwelt, no send checkpoint.
X_STATES = {'before_native_selection'}
X_EDITOR = ('x.com', '/compose/post')
X_FILLED = ('native_video', 'cloud_video', 'dwell_seconds')
FILLED = ('native_video', 'cover', 'cover_upload', 'fields_filled_at', 'dwell_seconds', 'video_verified_at')


def filled_window_lost_eligible(saved, platform):
    """X video filled and fully uploaded, never sent, so a lost window may be released.

    Default resume still reuses the original /compose/post editor. This path is
    only taken when an author confirmation file exists (confirm_unsubmitted) and
    resume is then called explicitly. publication_media here is the attached
    cloud video, not a post receipt.
    """
    if platform != 'x' or saved.get('submission_protocol') != 2 or not saved.get('target_id'):
        return False
    state = saved.get('release_original_state', saved.get('state'))
    if state not in FILLED_LOST_STATES:
        return False
    if any(k in saved for k in SEND_TRACES):
        return False
    if not saved.get('upload_events'):
        return False
    return bool(saved.get('native_video') and saved.get('cloud_video')
                and saved.get('publication_media') and 'dwell_seconds' in saved)


def weibo_preupload_eligible(saved, platform):
    """Weibo stopped after local media probe, before any platform upload.

    Record-side only: empty upload receipts, no send/fill traces, owned ids present.
    The live window (blank /upload/channel or about:blank) is checked in check_window.
    """
    if platform != 'weibo':
        return False
    state = saved.get('release_original_state', saved.get('state'))
    if state not in WEIBO_PREUPLOAD_STATES:
        return False
    if any(k in saved for k in SEND_TRACES) or any(k in saved for k in pre.SENDING):
        return False
    if any(k in saved for k in FILLED):
        return False
    if saved.get('upload_events') not in (None, []):
        return False
    if saved.get('upload_errors') not in (None, []):
        return False
    return bool(saved.get('target_id') and saved.get('anchor_target_id'))


def eligible(saved, platform):
    if platform not in ('douyin', 'weibo', 'x'):
        return False
    if filled_window_lost_eligible(saved, platform):
        return True
    if any(k in saved for k in pre.SENDING):
        return False
    state = saved.get('release_original_state', saved.get('state'))
    if platform == 'x':
        return (state in X_STATES and saved.get('submission_protocol') == 2
                and not any(k in saved for k in X_FILLED) and bool(saved.get('target_id'))
                and bool(saved.get('upload_events') or saved.get('upload_errors')))
    if platform == 'weibo':
        if weibo_preupload_eligible(saved, platform):
            return True
        return (state in WEIBO_STATES and not any(k in saved for k in FILLED)
                and bool(saved.get('target_id')) and bool(saved.get('anchor_target_id')))
    if not (saved.get('target_id') and saved.get('anchor_target_id')):
        return False
    if state in STATES and saved.get('phase') == 'upload':
        return True
    # Filled editor stopped at cover readback (never sent) whose
    # preview later expired, so same-window resume cannot bind the video. Only reachable
    # here once the author chose release (douyin_publish_browser skips resume then).
    import douyin_uploaded_resume as up
    base = dict(original(saved), resume_original_state=None)
    return state in ('uploaded', 'attempted') and up.cover_pending(base) and not up.unclicked(base)


def original(saved):
    value = {k: v for k, v in saved.items() if k not in RELEASE_KEYS}
    value['state'] = saved.get('release_original_state', saved.get('state'))
    return value


def owned_pages(browser, target_id):
    found = []
    for ctx in browser.contexts:
        for page in ctx.pages:
            session = ctx.new_cdp_session(page)
            try: tid = session.send('Target.getTargetInfo')['targetInfo']['targetId']
            finally: session.detach()
            if tid == target_id: found.append(page)
    return found


def _weibo_blank_upload_channel(page):
    files = page.locator('input[type=file]').evaluate_all('(ns)=>ns.map(n=>n.files.length)')
    if any(files):
        raise PublishError('微博原窗口已选文件；不能认定未上传')
    texts = page.locator('input[type=text],textarea').evaluate_all("(ns)=>ns.map(n=>(n.value||''))")
    if any((t or '').strip(' \t\r\n\u200b\ufeff') for t in texts):
        raise PublishError('微博原窗口已有标题或正文；不能认定未填写未上传')


def check_window(pages, platform='douyin', saved=None):
    if len(pages) > 1:
        raise PublishError('原窗口不唯一；保持未知')
    state = (saved or {}).get('release_original_state', (saved or {}).get('state'))
    weibo_preupload = platform == 'weibo' and state in WEIBO_PREUPLOAD_STATES
    if weibo_preupload and not pages:
        raise PublishError('微博本地核验后原窗口已丢失；不能认定未上传')
    for page in pages:
        u = urlsplit(page.url)
        if platform == 'x':
            if (u.netloc, u.path) != X_EDITOR:
                raise PublishError('X 原窗口已离开编辑页；不能认定未发送')
            # X renders the textbox and an inner node with the same test id.
            texts = page.locator('[data-testid="tweetTextarea_0"]').evaluate_all('ns=>ns.map(n=>n.innerText)')
            if not texts or any(t.strip(' \t\r\n\u200b\ufeff') for t in texts):
                raise PublishError('X 原窗口已有文案；不能认定未填写未发送')
            continue
        if platform == 'weibo':
            if weibo_preupload:
                if page.url == 'about:blank' or (u.scheme == 'about' and u.path == 'blank'):
                    continue
                if (u.netloc, u.path) != WEIBO_EDITOR:
                    raise PublishError('微博原窗口已离开本地核验或视频发布页；不能认定未上传')
                _weibo_blank_upload_channel(page)
                continue
            if (u.netloc, u.path) != WEIBO_EDITOR:
                raise PublishError('微博原窗口已离开视频发布页；不能认定未发送')
            continue
        if u.netloc != 'creator.douyin.com' or u.path not in EDITOR_PATHS:
            raise PublishError('抖音原窗口已离开上传编辑页；不能认定未发送')


def _listing_from_confirmation(marker):
    value = read_json(pre.confirmation_path(marker))
    listing = value.get('listing_check') if isinstance(value, dict) else None
    if not isinstance(listing, dict) or listing.get('matches') != []:
        raise PublishError('时间线核对有匹配或缺失；不能释放')
    return listing


def release(action, request, pack, bound, marker, profile, saved):
    if any(saved.get(k) != v for k, v in bound.items()) or request['job'].get('remote_id'):
        raise PublishError('抖音释放：原任务绑定不符或已有作品 ID')
    filled_lost = filled_window_lost_eligible(saved, pack['platform'])
    confirmed = pre.author_confirmation(marker, original(saved), request, bound)
    listing = _listing_from_confirmation(marker)
    with pre.connect(profile) as browser:
        pages = owned_pages(browser, saved['target_id'])
        if filled_lost:
            if pages:
                raise PublishError('X 原编辑窗仍在；应走 resume 复用原稿，不能释放重传')
        else:
            check_window(pages, pack['platform'], saved)
        if action == 'verify':
            if request['job'].get('state') != 'submission_unknown':
                raise PublishError('抖音释放只接受结果未知任务')
            scope = FILLED_LOST_SCOPE if filled_lost else 'author_confirmed_uploaded_never_sent'
            saved.update(release_original_state=saved.get('release_original_state', saved['state']),
                         state='unsent_release_verified', release_verified_at=time.time(),
                         release_confirmation_digest=confirmed,
                         release_listing_check=listing,
                         release_timeline_query=listing.get('query'),
                         release_matches=listing.get('matches'),
                         release_evidence_path=listing.get('evidence_path'),
                         release_absence_scope=scope)
            write_json(marker, saved)
            return dict({k: pack[k] for k in ('manifest_digest', 'target_id', 'platform', 'account')},
                        state='not_submitted', absence_verified=True,
                        absence_scope=scope,
                        evidence_path=str(marker), observed_account_identity=bound['identity'],
                        listing_check=listing)
        if (action != 'execute' or request['job'].get('state') != 'prepared'
                or saved.get('state') != 'unsent_release_verified'
                or saved.get('release_confirmation_digest') != confirmed):
            raise PublishError('抖音释放须先通过独立核对')
        for page in pages:
            page.close()  # Only this task's own window, proven never sent.
    suffix = '.released-' + digest(saved)[:16]
    archive = marker.with_name(marker.name + suffix)
    if archive.exists(): raise PublishError('抖音释放证据已存在；先查询')
    marker.rename(archive)
    confirmation = pre.confirmation_path(marker)
    if confirmation.exists(): confirmation.rename(confirmation.with_name(confirmation.name + suffix))
    chosen = marker.with_name(marker.name + '.author-release.json')
    if chosen.exists(): chosen.rename(chosen.with_name(chosen.name + suffix))
    assets = marker.parent / marker.name.replace('.browser-attempt.json', '.browser-assets')
    if assets.exists(): assets.rename(assets.with_name(assets.name + suffix))
    return None
