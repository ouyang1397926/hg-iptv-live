# hg-iptv-live

电视直播源自动测活巡检仓库（仅含 GitHub Actions 工作流与巡检脚本，不含任何 App 源码）。

## 用途

- 每 **4 小时**（`cron: '0 */4 * * *'`）自动抓取公开 IPTV 直播源并逐路测活（默认并发 64、每路超时 4 秒）；
- 过滤短期签名死链与非白名单裸 IP，去重、排序后输出干净直播源；
- 结果自动提交回本仓库，并同时上传 Artifact 备份（保留 7 天）；
- 支持在 GitHub Actions 页面手动点击 **Run workflow**（`workflow_dispatch`）立即执行一次。

## 产出文件

| 文件 | 说明 |
| --- | --- |
| `dist/live.m3u` | 可直接导入播放器/App 的 M3U 直播源（HTTPS 优先，主流频道多线路备用） |
| `dist/live.json` | 结构化直播源清单，便于 App 端解析与展示 |

## 直链格式（GitHub Pages 或 jsDelivr）

替换 `ouyang1397926` 为你的 GitHub 用户名后：

- jsDelivr（跟随默认分支 `main`）：

  - M3U：`https://cdn.jsdelivr.net/gh/ouyang1397926/hg-iptv-live@main/dist/live.m3u`
  - JSON：`https://cdn.jsdelivr.net/gh/ouyang1397926/hg-iptv-live@main/dist/live.json`

- GitHub Raw：

  - M3U：`https://raw.githubusercontent.com/ouyang1397926/hg-iptv-live/main/dist/live.m3u`
  - JSON：`https://raw.githubusercontent.com/ouyang1397926/hg-iptv-live/main/dist/live.json`

- GitHub Pages（若开启）：`https://ouyang1397926.github.io/hg-iptv-live/dist/live.m3u`

> 首次推送后，在仓库 **Actions → IPTV Health Check → Run workflow** 手动运行一次，即可生成 `dist/live.m3u` 与 `dist/live.json`。

## 目录结构

```
.
├── .github/workflows/iptv-health-check.yml   # 每 4 小时定时 + 手动触发的测活工作流
├── scripts/iptv-health-check.py              # 纯 Python 标准库测活脚本（可选 ffprobe 精准探测）
└── README.md
```

## 本地运行（可选）

```bash
python3 scripts/iptv-health-check.py --timeout 4 --workers 64 --out dist
```