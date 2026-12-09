"""记录作者书面确认：YouTube 任务停在上传会话创建前/中（检查点 phase=initiating，无 session_url/video_id、无远端 ID），未提交。

只写一份绑定任务与检查点 binding 的确认文件，并附一次只读频道上传列表核对（matches 必须为空）；
不改账本、不连写接口。之后 `resume` 的 verify 会当场再读一次频道上传列表，仍无同名作品才归档检查点/素材快照
并把任务退回 prepared（可再 run 一次）；确认文件一次性使用。仿 confirm_unsubmitted.py（抖音/X）。
"""
import argparse, json, os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish_core import PublishError, digest, read_json
import youtube_adapter as ya


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--state-dir', required=True); ap.add_argument('--key', required=True)
    ap.add_argument('--statement', required=True, help='作者原话/规则与时间')
    ap.add_argument('--confirmed-at', required=True, help='带时区 ISO 时间')
    ap.add_argument('--binding-digest', help='无检查点时必填：adapter 现算的 binding 摘要')
    ap.add_argument('--listing', required=True, help='只读频道上传列表核对 JSON：observed_at/channel/query/matches/evidence_path')
    a = ap.parse_args(argv)
    try:
        req_path = Path(a.state_dir) / 'requests' / f'{a.key}.json'
        request = read_json(req_path)
        if request['target']['platform'] != 'youtube': raise PublishError('仅限 YouTube 任务')
        con = sqlite3.connect(f"file:{Path(a.state_dir)/'publish.sqlite3'}?mode=ro", uri=True)
        try: job = con.execute('SELECT state, remote_id FROM jobs WHERE key=?', (a.key,)).fetchone()
        finally: con.close()
        if not job or job[0] != 'submission_unknown' or job[1]: raise PublishError('只接受无远端 ID 的结果未知任务')
        cpp = ya.checkpoint_path(req_path)
        if cpp.exists():
            cp = read_json(cpp)
            if cp.get('phase') != 'initiating' or cp.get('session_url') or cp.get('video_id'):
                raise PublishError('检查点不是会话创建前状态')
        elif ya.snapshot_path(req_path).exists():
            raise PublishError('有素材快照但缺检查点')
        else:
            cp = None  # 检查点之前就中断：binding 由请求快照现算
        listing = json.loads(Path(a.listing).read_text())
        if listing.get('matches') != [] or not Path(str(listing.get('evidence_path'))).is_file():
            raise PublishError('只读列表核对不为空或缺证据')
        if not cp and not a.binding_digest: raise PublishError('无检查点时须给 --binding-digest')
        value = dict(schema_version=1, job_key=a.key, binding_digest=(digest(cp['binding']) if cp else a.binding_digest), author_statement=a.statement,
                     confirmed_at=a.confirmed_at, listing_check=listing)
        path = ya.unsubmitted_path(req_path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f: json.dump(value, f, ensure_ascii=False, indent=1)
    except (PublishError, OSError, KeyError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)); return 2
    print(json.dumps({'ok': True, 'confirmation': str(path)}, ensure_ascii=False)); return 0


if __name__ == '__main__':
    sys.exit(main())
