# 小红书离线取稿

作者选择手动取稿或本机启用纯本地偏好时，直接按下列流程交付。不执行账号初始化、登录、预填、上传、状态查询、互动或定时任务。封存和取稿不依赖账号配置、账本或浏览器。图文及视频封面检查使用本机 Pillow，已有视频需本机 ffprobe。缺依赖时先说明。

1. 使用生产端已定稿的交接单。合同 v1 目标使用 platform 为 xiaohongshu、endpoint 为 offline，不带 account。图文用 images，按 asset_ids 的顺序放图，首图作封面，不能再放一遍。提供原尺寸 1080×1440 静态 PNG 或 JPEG。视频用 video，提供一份本地 MP4、MOV 或 M4V，可选一张 cover_asset_id 图片与字幕。字幕仅供复核。
2. title 为单行搜索标题，text 为完整正文，tags 是字符串列表，不另附链接。核对 platform_metadata.note 中的 number、topic、依据、逐页文案或选段。旧版 draft 或 prefill 也可只读取稿，无 note 时另传 --number 和 --topic，不改变旧任务。普通笔记不用绑定产品。
3. 逐张查看小尺寸预览与原图，视频从头到尾审看画面、旁白和字幕。核对试题出处、设备版本、自有关系、AI 使用、素材授权、学生隐私与首尾引导，确认没有二维码或旧入口。脚本仅筛查常见文字并核实文件，无法辨认所有画面和事实。确认后才加 --reviewed。

```sh
python3 scripts/publish.py seal note.json --output sealed.json
python3 scripts/publish.py check sealed.json --target note
python3 scripts/publish.py xhs-export sealed.json --target note --root "$DEST" --reviewed
```

DEST 指向已有取稿目录。可从已配置的写作端运行 write.py xhs-root 取得。按“序号-简短选题”取稿，图片中只有顺序图，视频和独立封面分开，文案.txt 依次为标题、正文和话题。核对中另存依据、预览、字幕与文件摘要，请勿选入发布素材。相同内容再次导出先核对文件并复用，已占篇号、冲突或文件有变时停下。跨日沿用篇号，不按日期重置。

作者自行操作后如需记录，运行 `python3 scripts/publish.py xhs-receipt "$PACKAGE" --work-id "$WORK_ID"`。PACKAGE 是该篇导出目录，WORK_ID 是作者提供的稳定作品编号，只用字母、数字、下划线和连字符。同一取稿根内重复回执只记一次。回执只代表作者报告，不证明线上状态。

## 可选的本机偏好

保留 `~/.config/sansheng-distribute/preferences.json` 现有字段，可合入 `"xiaohongshu_offline_only": true`。开启后小红书只做离线交付，不创建账号配置、平台任务或浏览器接力，不读回或监看。其他平台沿用原设置。未配置时旧终点照常按原授权规则处理。
