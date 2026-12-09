"""Read back one existing draft and return a compatible, evidence-bound Write receipt.

Never uploads, creates a draft, changes the remote article, or overwrites an old
Write receipt. Write owns the subsequent local state transition and archive.
"""
from __future__ import annotations
import fcntl
import hashlib
from pathlib import Path
import sys
import secrets

from publish_core import (PublishError, adapter_config, digest, file_hash, invoke,
                          now, read_json, target_of, validate, write_json)
from wechat_adapter import normalize_legacy_anchors
from wechat_media import reconcile
from wechat_links import project_links


def comparison_expected(expected, profile, account):
    """The only allowed text projection is the account's explicit URL policy."""
    policy = profile.get('accounts',{}).get(account,{}).get('external_link_policy','strict')
    if policy == 'strict':
        return expected, None
    if policy != 'visible_url':
        raise PublishError('未知公众号外链策略')
    projected, _, changes = project_links(expected['content'])
    return dict(expected, content=projected), dict(policy=policy, changes=changes,
        source_sha256=hashlib.sha256(expected['content'].encode()).hexdigest(),
        projected_sha256=hashlib.sha256(projected.encode()).hexdigest())


def load_write_v4_manifest(manifest_path: str | Path) -> dict:
    """Pure-JSON consumer for sansheng-write v4.0 publish-manifest.json (schema_version=4).

    Never imports private modules from sansheng-write. Validates required article fields,
    markdown file presence/SHA-256, and surfaces social image aspect hints (default 3:4
    with central 1:1 safe crop shared across Xiaohongshu & Weibo).
    """
    path = Path(manifest_path).expanduser().resolve()
    if not path.is_file():
        raise PublishError(f'找不到 publish-manifest.json：{path}')
    data = read_json(path)
    if not isinstance(data, dict) or data.get('schema_version') != 4:
        raise PublishError('仅支持 sansheng-write schema_version=4 的 publish-manifest.json')
    if data.get('producer') != 'sansheng-write':
        raise PublishError('publish-manifest.json producer 必须为 sansheng-write')

    article_dir = Path(str(data.get('article_dir') or path.parent)).expanduser().resolve()
    article = data.get('article') or {}
    title = str(article.get('title') or '').strip()
    if not title:
        raise PublishError('publish-manifest.json 缺少 article.title')

    files = data.get('files') or {}
    md_rel = str(files.get('markdown') or '').strip()
    if not md_rel:
        raise PublishError('publish-manifest.json 缺少 files.markdown')
    md_path = (article_dir / md_rel).resolve()
    if not md_path.is_file():
        raise PublishError(f'publish-manifest.json 指向的正文不存在：{md_path}')
    expected_sha = str(files.get('markdown_sha256') or '').strip().lower()
    if expected_sha and file_hash(md_path) != expected_sha:
        raise PublishError('publish-manifest.json markdown_sha256 与当前正文不一致，请重新导出 handoff')

    media = data.get('media') or {}
    social = data.get('social_hints') or {}
    return {
        'schema_version': 4,
        'article_dir': str(article_dir),
        'title': title,
        'digest': str(article.get('digest') or ''),
        'mode': str(article.get('mode') or 'essay'),
        'tags': list(article.get('tags') or []),
        'source_url': str(article.get('source_url') or ''),
        'markdown_path': str(md_path),
        'html_path': str((article_dir / files['html']).resolve()) if files.get('html') and (article_dir / files['html']).is_file() else '',
        'cover_path': str((article_dir / media['cover']).resolve()) if media.get('cover') and (article_dir / media['cover']).is_file() else '',
        'body_images': list(media.get('body_images') or []),
        'bgm_audio': str((article_dir / media['bgm_audio']).resolve()) if media.get('bgm_audio') and (article_dir / media['bgm_audio']).is_file() else '',
        'podcast_audio': str((article_dir / media['podcast_audio']).resolve()) if media.get('podcast_audio') and (article_dir / media['podcast_audio']).is_file() else '',
        'shared_image_aspect': str(social.get('shared_image_aspect') or '3:4'),
        'safe_crop_center_square': bool(social.get('safe_crop_center_square', True)),
    }


def return_to_write(store, key, profile, article_dir, write_scripts):
    scripts = Path(write_scripts).expanduser().resolve()
    if not (scripts/'release_to_draft.py').is_file():
        raise PublishError('缺 Write v3 的 release_to_draft.py；sansheng-write v4.0 请直接通过 publish-manifest.json 交接')
    sys.path.insert(0, str(scripts))
    import evidence
    import release_to_draft as release
    import profile_config

    job = store.status(key)
    manifest = read_json(store.directory/'snapshots'/f'{key}.json')
    validate(manifest)
    root = Path(article_dir).expanduser().resolve()
    if manifest.get('producer') != 'sansheng-write' or Path(manifest['source_root']).resolve() != root:
        raise PublishError('回传只能交给原 Write 文章目录')
    if digest(manifest) != job['manifest_digest']:
        raise PublishError('回传快照与账本版本不符')
    target = target_of(manifest, job['target_id'])
    if (target['platform'], target['content_type'], target['endpoint']) != ('wechat','article','draft'):
        raise PublishError('此回传入口只处理公众号文章草稿')
    if not job.get('remote_id') or job['state'] not in {'pending','draft_ready'}:
        raise PublishError('尚无已读回的目标草稿；先 resume 核实')
    profile_config.bind_workspace(root)
    ready, errors = evidence.verify_publish_ready(root)
    expected, more = release.build_expected_draft(root)
    if errors or more or not ready or not expected:
        raise PublishError('Write 封存已失效：'+'; '.join(errors+more))
    # A different legacy remote identity must never be silently superseded.
    for prefix in ('', '过程记录'):
        for name in ('_release-attempt.json','_publish-receipt.json','_external-publish-receipt.json'):
            old = root/prefix/name
            if old.exists() and read_json(old).get('draft_media_id') != job['remote_id']:
                raise PublishError('Write 已绑定另一草稿；不能覆盖其发布记录')
    lock_dir = store.directory/'locks'; lock_dir.mkdir(exist_ok=True)
    lock = lock_dir/(digest({'platform':target['platform'],'account':target['account']})+'.lock')
    with lock.open('a') as stream:
        try:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PublishError('账号仍有活跃发布进程；不能并发回传') from exc
        owner = store.db.execute('SELECT job_key FROM account_locks WHERE platform=? AND account=?',
                                 (target['platform'],target['account'])).fetchone()
        if owner and owner['job_key'] != key:
            raise PublishError('账号另一任务的结果尚未核实；不能回传')
        request_path = store.directory/'requests'/f'{key}.json'
        request = dict(schema_version=1,manifest_path=str(store.directory/'snapshots'/f'{key}.json'),
                       manifest_digest=job['manifest_digest'],target=target,job=job,
                       verification_nonce=secrets.token_hex(16),
                       document_snapshot_path=str(store.directory/'snapshots'/f'{key}.documents.json'))
        write_json(request_path,request)
        with store.measure(key,'verify'):
            observation = invoke(adapter_config(profile,target,readonly=True),'verify',request_path,lock_fd=stream.fileno())
            store.save_observation(key,observation,verified=True)
        if observation.get('state') != 'draft_ready':
            raise PublishError('草稿尚未完成媒体/视觉核验，不能回传成功')
        raw = read_json(request_path.with_suffix('.readback.json'))
        if (raw.get('manifest_digest') != job['manifest_digest'] or raw.get('remote_id') != job['remote_id']
                or raw.get('verification_nonce') != request['verification_nonce']):
            raise PublishError('当前官方读回证据与任务不符')
        actual = raw['article']
        native = read_json(request_path.with_suffix('.native-media.json'))
        slots = [s for s in manifest.get('media_slots',[]) if s['document_id']==target['document_id']]
        restored = normalize_legacy_anchors(actual.get('content',''),slots)
        if slots:
            restored, remaining = reconcile(restored,slots,{a['id']:a for a in manifest['assets']},native,
                                           manifest_digest=job['manifest_digest'],remote_id=job['remote_id'])
            if remaining:
                raise PublishError('媒体核验仍有未完成项')
        for slot in slots:
            anchor = slot.get('source_anchor') or slot.get('legacy_anchor')
            token = '【发布媒体:'+slot['id']+'】'
            if not anchor or expected['content'].count(anchor)!=1 or restored.count(token)!=1:
                raise PublishError('缺唯一原稿锚点；先重新导出，不能猜回填位置')
            restored = restored.replace(token,anchor)
        compared = dict(actual,content=restored)
        projected_expected, projection = comparison_expected(expected,profile,target['account'])
        checks, errors = release._compare_readback(projected_expected,compared,str(actual.get('thumb_media_id') or ''))
        # The external path does not inherit the legacy reader's fuzzy drift allowance.
        if release._semantic_body_digest(projected_expected['content']) != release._semantic_body_digest(restored):
            errors.append('外部回传正文与 Write 原稿不一致')
        if errors:
            raise PublishError('; '.join(errors))
        checks.pop('body_drift_tolerated',None)
        checks.update(native_media=True,layout=True)
        source_digest = evidence.stable_digest(ready['manifest'])
        receipt = dict(schema_version=2,sealed_at=now(),scope='wechat-draft',formal_publish=False,
                       draft_media_id=job['remote_id'],cover_media_id=actual['thumb_media_id'],
                       publish_ready_digest=ready['manifest_digest'],expected_draft_digest=evidence.stable_digest(expected),
                       manifest=ready['manifest'],manifest_digest=source_digest,remote_verified=True,
                       remote_readback=dict(checks=checks,title=actual.get('title'),digest=actual.get('digest'),
                         source_url=actual.get('content_source_url',''),body_digest=release._semantic_body_digest(restored),
                         image_count=release._image_count(restored),image_sources=release._image_sources(restored),
                         thumb_media_id=actual['thumb_media_id'],remote_digest=evidence.stable_digest(actual)),
                       external_publisher=dict(schema_version=1,job_key=key,manifest_digest=job['manifest_digest'],
                         platform=target['platform'],account=target['account'],target_id=target['id'],
                         content_sha256=hashlib.sha256(actual['content'].encode()).hexdigest(),
                         source_files=[dict(path=r['path'],sha256=r['sha256']) for r in manifest['documents']+manifest['assets']]),
                       native_media=native)
        if projection:
            receipt['external_publisher']['content_projection'] = projection
        # A later readback must never invalidate an already imported receipt.
        destination = root/'过程记录'/'publish'/'returned'/key/request['verification_nonce']
        destination.mkdir(parents=True,exist_ok=True)
        proof = destination/'official-readback.json'
        write_json(proof,raw)
        receipt['external_publisher']['readback_evidence'] = dict(path=proof.relative_to(root).as_posix(),sha256=file_hash(proof))
        output = destination/'write-receipt.json'
        write_json(output,receipt)
        return dict(receipt=str(output),draft_media_id=job['remote_id'],state='draft_ready')
