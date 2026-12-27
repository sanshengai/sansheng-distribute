from pathlib import Path

import pytest

import environment
import publish_core as core
from xhs_export import export_note, receipt


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "out"
    root.mkdir()
    assets = []
    for index, color in enumerate(["blue", "red"], 1):
        path = tmp_path / f"{index:02d}.png"
        image.new("RGB", (1080,1440), color).save(path)
        assets.append(dict(id=f"p{index}", kind="image", path=path.name))
    target = dict(id="note", platform="xiaohongshu", content_type="images",
                  title="观察", text="画下影子", tags=["练习"], endpoint="offline",
                  cover_asset_id="p1", asset_ids=["p1","p2"])
    data = dict(schema_version=1, producer="test", content_status="final", job_id="story",
                source_root=str(tmp_path), assets=assets, documents=[], targets=[target])
    core.validate(data, sealing=True)
    return data, target, root


def export(data, root, number=1, topic="画图", reviewed=True):
    return export_note(data, "note", root, number=number, topic=topic, reviewed=reviewed)


def test_export_and_receipt(handoff):
    data, target, root = handoff
    package = Path(export(data, root)["package"])
    assert (package/"文案.txt").read_text(encoding="utf-8") == "观察\n\n画下影子\n\n#练习\n"
    assert sorted(x.name for x in (package/"图片").iterdir()) == ["01-封面.png", "02-正文.png"]
    assert (package/"核对"/"预览-01.png").exists()
    data["job_id"] = "tomorrow"
    assert export(data, root)["reused"]
    with pytest.raises(core.PublishError):
        export(data, root, 2)
    target.update(text="换个时间观察")
    with pytest.raises(core.PublishError):
        export(data, root)
    second = Path(export(data, root, 2)["package"])
    assert receipt(package, "abc") == receipt(package, "abc")
    for path, work in [(package,"other"), (second,"abc"), (second,"")]:
        with pytest.raises(core.PublishError):
            receipt(path, work)
    (second/"图片"/"extra.txt").write_text("test")
    with pytest.raises(core.PublishError):
        export(data, root, 2)
    (package/"文案.txt").write_text("manual")
    with pytest.raises(core.PublishError):
        receipt(package, "abc")


def test_reject_bad_input_and_asset_changes(handoff):
    data, target, root = handoff
    for params in [dict(topic=""),dict(topic="../"),dict(number=0),dict(reviewed=False)]:
        with pytest.raises(core.PublishError):
            export(data,root,**params)
    for patch in [dict(text="扫码下载"), dict(title=""), dict(text=""), dict(account="unneeded"),
                  dict(cover_asset_id="p2"),dict(asset_ids=["p2","p1"],cover_asset_id="p2"),
                  dict(links=[dict(url="https://example.org")]),dict(asset_ids=[])]:
        with pytest.raises(core.PublishError):
            export(dict(data,targets=[dict(target,**patch)]),root)
    path = root.parent/"02.png"
    path.write_bytes(b"changed")
    with pytest.raises(core.PublishError):
        core.validate(data,sealing=True)
    pytest.importorskip("PIL.Image").new("RGB",(1000,1440)).save(path)
    data["assets"][1]["sha256"] = core.file_hash(path)
    with pytest.raises(core.PublishError):
        export(data,root)
    path.unlink()
    with pytest.raises(core.PublishError):
        export(data,root)
    assert not list(root.iterdir())


def test_local_preference_and_legacy(handoff):
    data, target, root = handoff
    with pytest.raises(core.PublishError):
        core.require_online_target(target)
    target.update(account="old",endpoint="draft")
    core.require_online_target(target)
    path = root.parent/".config"/"sansheng-distribute"/"preferences.json"
    path.parent.mkdir(parents=True)
    core.write_json(path,dict(xiaohongshu_offline_only=True))
    with pytest.raises(environment.EnvironmentError):
        environment.initialize(root/"settings.json",platforms=["xiaohongshu"])
    with pytest.raises(core.PublishError):
        core.adapter_config({}, target, readonly=True)
    core.require_online_target(dict(platform="weibo"))
    import runtime
    assert runtime.selected(dict(configured_modules=['weibo','xiaohongshu'])) == ['weibo']
    import browser_runtime, campaign, interaction_monitor, platform_guide
    manifest = root.parent/"handoff.json"
    core.write_json(manifest, data)
    assert campaign.preflight_campaign(manifest, {})["blocked_count"] == 1
    with pytest.raises(core.PublishError):
        campaign.prepare_campaign(manifest, None)
    with pytest.raises(core.PublishError):
        browser_runtime.select_page(None, "xiaohongshu")
    with pytest.raises(core.PublishError):
        interaction_monitor.Monitor(root,"xiaohongshu","old","sample",interval=300,cycles=1)
    assert "xhs-export" in platform_guide.platform_guide("xiaohongshu")["checks"][0]
    assert not list(root.iterdir())
    assert export(data,root)["reused"] is False
    assert target["endpoint"] == "draft"


def test_offline_setup_skips_prompt(handoff, monkeypatch):
    import runpy
    import sys
    _, _, root = handoff
    prefs = root.parent/".config"/"sansheng-distribute"/"preferences.json"
    core.write_json(prefs,dict(xiaohongshu_offline_only=True))
    main = runpy.run_path(str(Path(__file__).resolve().parents[1]/"setup.py"))["main"]
    prompts = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    argv = ["--profile",str(root/"test.json"),"--state-dir",str(root/"state")]
    assert main(argv+["--platform","xiaohongshu"]) != 0
    assert not prompts and not (root/"test.json").exists()
    assert main(argv) == 0
    assert prompts and all("小红书" not in q for q in prompts)
