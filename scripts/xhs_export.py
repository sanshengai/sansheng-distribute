"""Offline material delivery. No profile, account, browser, job, or platform calls."""
from __future__ import annotations

import fcntl
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from platform_pack import build_pack
from publish_core import PublishError, digest, file_hash, now, read_json, write_json

LINK = re.compile(r"https?://|www\.|二维码|扫码|点击阅读原文|公众号名片|关注公众号|"
                  r"(?:应用|软件)(?:商店|市场).{0,10}(?:搜索|下载)|(?:私信|加微信).{0,8}(?:领|获取)|"
                  r"(?:点击|立即|前往|搜索|扫码).{0,6}下载|保证提分", re.I)
RECORD = "核对/记录.json"
RECEIPT = "核对/人工回执.json"


@contextmanager
def locked(root):
    if not root.is_dir() or root.is_symlink():
        raise PublishError("请明确选择已有的本地取稿目录")
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def records(root):
    for entry in root.iterdir():
        if re.match(r"^\d+-", entry.name) and not entry.is_symlink() and entry.is_dir():
            path = entry/RECORD
            if path.is_file() and not path.is_symlink() and not path.parent.is_symlink():
                yield entry, read_json(path)


def verify(package, record):
    if not isinstance(record.get('files'), dict) or '文案.txt' not in record['files']:
        raise PublishError('核对记录不完整')
    for name, sha in record["files"].items():
        path = package/name
        if (not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(package.resolve())
                or file_hash(path) != sha):
            raise PublishError("取稿文件缺失或内容有变，请人工复核，不覆盖")
    for folder in ("图片","视频","封面"):
        path = package/folder
        if path.exists() and (path.is_symlink() or not path.is_dir() or
                {p.name for p in path.iterdir() if p.name != ".DS_Store"} !=
                {Path(k).name for k in record["files"] if Path(k).parent == Path(folder)}):
            raise PublishError("取稿目录混入额外文件，请复核")


def artwork(path, overview, *, portrait):
    try:
        from PIL import Image
    except ImportError as exc:
        raise PublishError("图文或视频封面检查需要本机 Pillow") from exc
    with Image.open(path) as image:
        if image.format != {".png":"PNG",".jpg":"JPEG",".jpeg":"JPEG"}.get(path.suffix.lower()):
            raise PublishError("仅支持格式与扩展名一致的 PNG 或 JPEG")
        if getattr(image, "n_frames", 1) != 1:
            raise PublishError("请提供静态图片")
        image.load()
        if portrait and image.size != (1080,1440):
            raise PublishError("教育图卡需要 1080×1440 原图，不能强行拉伸")
        image.thumbnail((360,480))
        image.save(overview, "PNG")


def clean_text(value):
    if not isinstance(value,str) or not value.strip() or LINK.search(value):
        raise PublishError("文案为空或含旧入口、站外引导或效果承诺")
    return value.strip()


def copy_assets(pack, stage):
    selected = pack["assets"]
    images = [a for a in selected if a["kind"] == "image"]
    cover = pack["cover_asset_id"]
    video = pack["content_type"] == "video"
    if video:
        if len(images) != int(bool(cover)) or any(a["kind"] == "audio" for a in selected):
            raise PublishError("视频只带指定封面和可选字幕")
    elif len(images) != len(selected) or (cover and images[0]["id"] != cover):
        raise PublishError("图文只收顺序图片，封面须为第一张")
    if len({a["sha256"] for a in selected}) != len(selected):
        raise PublishError("素材重复，请核对封面与图序")
    files = {}
    pos = 0
    for asset in selected:
        src = Path(asset["absolute_path"])
        ext = src.suffix.lower()
        if asset["kind"] == "video":
            if ext not in (".mp4",".mov",".m4v"):
                raise PublishError("请提供本地主视频 MP4、MOV 或 M4V")
            name = "视频/成片"+ext
        elif asset["kind"] == "subtitle":
            if ext not in (".srt",".vtt",".ass",".txt"):
                raise PublishError("请核对字幕格式")
            clean_text(src.read_text(encoding="utf-8-sig"))
            name = "核对/字幕-"+asset["id"]+ext
        else:
            pos += 1
            index = re.match(r"^(\d+)(?:[-_]|$)",src.stem)
            if not video and index and int(index[1]) != pos:
                raise PublishError("图片顺序与源文件编号不符")
            name = "封面/封面"+ext if video else f"图片/{pos:02d}-{'封面' if pos == 1 else '正文'}{ext}"
        dest = stage/name
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(src,dest)
        if file_hash(dest) != asset["sha256"]:
            raise PublishError("复制中素材变化")
        files[name] = asset["sha256"]
        if asset["kind"] == "image":
            artwork(dest,stage/"核对"/f"预览-{pos:02d}.png",
                    portrait=not video and pack["endpoint"] == "offline")
    return files


def export_note(manifest, target, root, *, number=None, topic=None, reviewed=False):
    pack = build_pack(manifest,target)
    if pack["platform"] != "xiaohongshu":
        raise PublishError("仅适用小红书")
    fields = pack["fields"]
    note = pack["platform_metadata"].get("note", {})
    if not isinstance(note,dict):
        raise PublishError("笔记信息须为对象")
    if number is None:
        number = note.get("number")
    if topic is None:
        topic = note.get("topic")
    if (type(number) is not int or number < 1 or not isinstance(topic,str) or not topic.strip(" .")
            or topic != topic.strip(" .") or re.search(r'[\\/:*?"<>|\x00-\x1f]',topic)
            or number != note.get("number",number) or topic != note.get("topic",topic)):
        raise PublishError("请给出与交接一致的正整数篇号和不含路径的短选题")
    if fields["links"] or (fields["text"] and fields["description"] and fields["text"] != fields["description"]):
        raise PublishError("另有链接或不同描述，请先定稿")
    if any(not tag.strip("# ").strip() for tag in fields["tags"]) or "\n" in fields["title"]:
        raise PublishError("标题应为单行，话题不可为空")
    clean_text(fields["text"] or fields["description"])
    copy = clean_text(fields["title"])+"\n\n"+clean_text(fields["composed_text"])+"\n"
    if note:
        if any(note.get(k) != fields[k] for k in ("title","text","tags")):
            raise PublishError("文案与交接依据不一致")
        if pack["content_type"] == "images":
            pages = note.get("pages")
            if not isinstance(pages,list) or len(pages) != len(pack["assets"]):
                raise PublishError("图数与分页面计划不符")
            sources = note.get("sources", {})
            if not isinstance(sources, dict):
                raise PublishError("来源记录异常")
            for p in pages:
                if not isinstance(p,dict):
                    raise PublishError("页面说明缺失")
                if p.get("layout") == "screen":
                    source = sources.get(p.get("source")) if isinstance(p.get("source"), str) else None
                    if not isinstance(source, dict):
                        raise PublishError("截图来源缺失")
                    if "caption" in source:
                        clean_text(source["caption"])
                for k in ("heading","copy","before","after","after_label"):
                    if k in p:
                        clean_text(p[k])
                if not isinstance(p.get('items', []), list):
                    raise PublishError('列表内容格式不正确')
                for item in p.get("items",[]):
                    clean_text(item)
    if not reviewed:
        raise PublishError("先人工核查画面、封面、旁白、字幕、旧入口、隐私与使用权，再明确 --reviewed")
    root = Path(root).expanduser().absolute()
    dest = root/f"{number:03d}-{topic}"
    identity = digest({"copy":copy,"assets":[(a["kind"],a["sha256"]) for a in pack["assets"]]})
    with locked(root):
        for old, rec in records(root):
            if rec.get("content") == identity:
                verify(old,rec)
                if old != dest or rec.get("note") != note:
                    raise PublishError(f"作品已取稿，核对原篇号和依据：{old.name}")
                return {"package":str(old),"reused":True}
        if any(re.match(rf"^0*{number}-",p.name) for p in root.iterdir()):
            raise PublishError("篇号已占用，保留原稿")
        probe = None
        if pack["content_type"] == "video":
            from media_inspect import inspect
            probe = inspect(manifest,target)
        with tempfile.TemporaryDirectory(dir=root,prefix=".offline-") as temp:
            stage = Path(temp)/"note"
            (stage/"核对").mkdir(parents=True)
            files = copy_assets(pack,stage)
            (stage/"文案.txt").write_text(copy, encoding="utf-8")
            files["文案.txt"] = file_hash(stage/"文案.txt")
            record = dict(content=identity,number=number,topic=topic,note=note,files=files,
                          video=probe,source=pack["manifest_digest"],created=now(),
                          review="人工复核实际产品关系、AI 声明与素材权利。仅本地备稿，未验证发布。")
            write_json(stage/RECORD,record)
            verify(stage,record)
            if dest.exists() or dest.is_symlink():
                raise PublishError("目录已存在")
            stage.rename(dest)
    return {"package":str(dest),"reused":False}


def receipt(package, work_id):
    """One author-supplied ID per work, never an independently verified publication."""
    path = Path(package).expanduser().absolute()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",work_id):
        raise PublishError("请提供作者确认的作品编号")
    with locked(path.parent):
        candidates = dict(records(path.parent))
        if path not in candidates:
            raise PublishError("找不到对应的取稿记录")
        verify(path,candidates[path])
        for old in candidates:
            location = old/RECEIPT
            if location.is_symlink():
                raise PublishError("回执路径异常")
            if location.exists():
                previous = read_json(location)
                if old == path and previous.get("work_id") == work_id:
                    return previous
                if old == path or previous.get("work_id") == work_id:
                    raise PublishError("作品或篇号已有其他回执，保留原记录")
        item = dict(work_id=work_id, content=candidates[path]["content"], recorded=now(), source="author")
        write_json(path/RECEIPT,item)
        return item
