# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from publish_core import PublishError  # noqa: E402
from write_bridge import load_write_v4_manifest  # noqa: E402


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_load_write_v4_manifest_roundtrip_and_shared_aspect(tmp_path: Path) -> None:
    md = tmp_path / "定稿.md"
    md.write_text("# 标题\n\n正文内容。\n", encoding="utf-8")
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"png")

    manifest = tmp_path / "publish-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "producer": "sansheng-write",
                "article_dir": str(tmp_path),
                "article": {"title": "测试标题", "digest": "摘要", "mode": "essay", "tags": ["AI"]},
                "files": {"markdown": "定稿.md", "markdown_sha256": _sha(md)},
                "media": {"cover": "cover.png", "body_images": []},
                "social_hints": {"shared_image_aspect": "3:4", "safe_crop_center_square": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    loaded = load_write_v4_manifest(manifest)
    assert loaded["title"] == "测试标题"
    assert loaded["shared_image_aspect"] == "3:4"
    assert loaded["safe_crop_center_square"] is True
    assert loaded["cover_path"] == str(cover.resolve())


def test_load_write_v4_manifest_rejects_bad_schema_empty_title_and_tampered_sha(tmp_path: Path) -> None:
    # 1. 不存在的文件
    with pytest.raises(PublishError):
        load_write_v4_manifest(tmp_path / "missing.json")

    # 2. 错误 schema_version
    bad_schema = tmp_path / "bad-schema.json"
    bad_schema.write_text(json.dumps({"schema_version": 1, "producer": "sansheng-write"}), encoding="utf-8")
    with pytest.raises(PublishError, match="schema_version=4"):
        load_write_v4_manifest(bad_schema)

    # 3. 空标题
    md = tmp_path / "定稿.md"
    md.write_text("# 标题\n", encoding="utf-8")
    empty_title = tmp_path / "empty-title.json"
    empty_title.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "producer": "sansheng-write",
                "article_dir": str(tmp_path),
                "article": {"title": "   "},
                "files": {"markdown": "定稿.md", "markdown_sha256": _sha(md)},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PublishError, match="article.title"):
        load_write_v4_manifest(empty_title)

    # 4. 正文被篡改导致 SHA 不一致
    bad_sha = tmp_path / "bad-sha.json"
    bad_sha.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "producer": "sansheng-write",
                "article_dir": str(tmp_path),
                "article": {"title": "正常标题"},
                "files": {"markdown": "定稿.md", "markdown_sha256": "0" * 64},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PublishError, match="markdown_sha256"):
        load_write_v4_manifest(bad_sha)
