#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HG 短剧 · 电视直播源健康巡检脚本（供 GitHub Actions / 本地定时任务使用，不打入 APK）

功能：
  1. 并发拉取主流开源 IPTV M3U / TXT 直播源（可自定义源列表，见 SOURCES）；
  2. 过滤带短期时效签名参数的临时死链（expire= / expires= / auth_key= / wsSecret= / sign= / txSecret= 等）
     及非白名单裸 IP 源；
  3. 4 秒首包测活：优先 ffprobe 探音视频轨；无 ffprobe 时退化为 HTTP 200 + 流头（#EXTM3U / TS 同步字节 / FLV 头）检测；
  4. 排序输出：HTTPS 优先、已验证优质域名优先，央视 / 31 省卫视等主流频道尽量保留 5+ 条有效备用线；
  5. 输出干净的 dist/live.m3u 与 dist/live.json。

依赖：仅 Python 3.9+ 标准库；可选安装 ffmpeg（提供 ffprobe 后测活更精准）。

用法：
  python3 scripts/iptv-health-check.py
  python3 scripts/iptv-health-check.py --timeout 4 --workers 64 --out dist
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 可自定义：开源 IPTV 直播源（M3U / TXT 均可，按顺序抓取并合并去重）
# ---------------------------------------------------------------------------
SOURCES: List[str] = [
    # fanmingming/live（国内 IPv4/IPv6 优选，稳定性较好）
    "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/ipv6.m3u",
    "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/index.m3u",
    # iptv-org 中国区
    "https://iptv-org.github.io/iptv/countries/cn.m3u",
    # YanG-1989/Gather（多源聚合）
    "https://raw.githubusercontent.com/YanG-1989/m3u/main/Gather.m3u",
    # vbskycn/iptv 国内源
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u",
    # 其他常见公开聚合源
    "https://live.zbds.top/tv/iptv4.m3u",
    "https://live.zbds.top/tv/iptv6.m3u",
]

UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"

# 短期时效签名参数（命中即判死链）
EXPIRED_PARAM_RE = re.compile(
    r"[?&](?:expire|expires|auth_key|wssecret|sign|txsecret|txtime|wstime)=", re.I
)

# 裸 IP 白名单（真机实测稳定的高速 IP，可按需增删）
BARE_IP_WHITELIST = {
    "38.75.136.137",
    "63.141.230.178",
}

# 优质直连域名（HTTP 也优先保留）
QUALITY_HOSTS = (
    "cztv.com",
    "cztvcloud.com",
    "bestv.cn",
    "cmsrict.com",
    "hntv.tv",
    "hugd.com",
    "quklive.com",
    "myalicdn.com",
    "kwimgs.com",
    "51kandianshi.com",
    "gitv.tv",
)

# 央视 + 31 省卫视（含港澳台/兵团等常见卫视），保证每组尽量保 5+ 备用线
CCTV_KEYS = [f"cctv{i}" for i in range(1, 18)] + ["cctv5p"]
SATELLITE_PROVINCES = [
    "北京", "上海", "天津", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江", "江苏", "浙江", "安徽",
    "福建", "江西", "山东", "河南", "湖北", "湖南", "广东", "海南", "四川", "贵州", "云南", "陕西",
    "甘肃", "青海", "内蒙古", "广西", "西藏", "宁夏", "新疆",
]
SATELLITE_EXTRA = ["深圳", "厦门", "延边", "三沙", "兵团", "东南", "海峡"]
MAINSTREAM_SATELLITE = [f"{p}卫视" for p in SATELLITE_PROVINCES + SATELLITE_EXTRA]

MIN_BACKUP_LINES = 5          # 主流频道目标保留备用线数
MAX_LINES_PER_CHANNEL = 12    # 单频道最多输出线路数
DEADLINE_FIRST_BYTE = 4.0     # 4 秒首包超时
MAX_TOTAL_CHANNELS = 2000


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[iptv-health] {msg}", flush=True)


def is_bare_ip(host: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host or ""))


def is_expired_or_bad(url: str) -> bool:
    raw = (url or "").strip()
    if not raw or not re.match(r"^https?://", raw, re.I):
        return True
    if EXPIRED_PARAM_RE.search(raw):
        return True
    try:
        host = urllib.parse.urlparse(raw).hostname or ""
    except Exception:
        return True
    if is_bare_ip(host) and host not in BARE_IP_WHITELIST:
        return True
    return False


def has_cjk(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


def is_junk_name(name: str) -> bool:
    n = (name or "").strip()
    if not n or len(n) > 30:
        return True
    if re.search(r"测试|demo|test|成人|福利|加群|微信|qq群", n, re.I):
        return True
    return False


def normalize_name(name: str) -> str:
    """规范化频道名：CCTV-1 综合 / cctv1 / 央视一套 → CCTV1；xx卫视保持中文。"""
    n = re.sub(r"\s+", "", (name or "")).strip()
    n = n.replace("－", "-").replace("—", "-")
    up = n.upper().replace("中央", "CCTV").replace("央视", "CCTV")
    # CCTV-1 / CCTV1综合 / CCTV-1(综合) / CCTV1HD
    m = re.search(r"CCTV[-_ ]?(\d{1,2})|CCTV[-_ ]?(5\S?)", up)
    if m:
        num = m.group(1) or "5+"
        if "5+" in up or "5PLUS" in up:
            num = "5P"
        elif num == "5" and re.search(r"5\+|5P|奥运", up):
            num = "5P"
        if num == "5P":
            return "CCTV5+"
        return f"CCTV{int(num)}"
    if re.search(r"(\d{2})卫视$", n):
        return n
    nm = re.sub(r"(高清|超清|蓝光|超高清|HD|FHD|UHD|\+)$", "", n, flags=re.I)
    return nm or n


def channel_group(norm: str) -> str:
    if norm.startswith("CCTV"):
        return "央视频道"
    if norm.endswith("卫视"):
        return "省级卫视"
    return "地方台"


def is_mainstream(norm: str) -> bool:
    if norm in {"CCTV1", *(f"CCTV{i}" for i in range(1, 18)), "CCTV5+"}:
        return True
    return norm in MAINSTREAM_SATELLITE


def url_score(url: str, is_https_first: bool = True) -> int:
    score = 0
    if url.lower().startswith("https://"):
        score += 20
    low = url.lower()
    if any(h in low for h in QUALITY_HOSTS):
        score += 12
    if ".m3u8" in low:
        score += 6
    if re.match(r"^https?://\[", low):
        score -= 30
    if re.search(r"ipv6", low):
        score -= 10
    if url in BARE_IP_WHITELIST:
        score += 10
    return score


# ---------------------------------------------------------------------------
# 抓源 & 解析
# ---------------------------------------------------------------------------
def http_get(url: str, timeout: float = 12.0, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes)


def fetch_source(url: str) -> str:
    try:
        data = http_get(url)
        text = data.decode("utf-8", errors="ignore")
        log(f"拉取成功 {url} ({len(text)} 字符)")
        return text
    except Exception as e:  # noqa: BLE001
        log(f"拉取失败 {url}: {e}")
        return ""


def parse_m3u(text: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    lines = [ln.strip() for ln in (text or "").replace("\r", "").split("\n")]
    cur_name = ""
    cur_group = ""
    for ln in lines:
        if not ln:
            continue
        if ln.upper().startswith("#EXTINF"):
            # tvg-name / group-title
            m_name = re.search(r'tvg-name="([^"]*)"', ln)
            m_group = re.search(r'group-title="([^"]*)"', ln)
            cur_group = m_group.group(1).strip() if m_group else ""
            comma = ln.rfind(",")
            tail = ln[comma + 1 :].strip() if comma >= 0 else ""
            cur_name = (m_name.group(1).strip() if m_name else "") or tail
        elif ln.startswith("#"):
            continue
        elif re.match(r"^https?://", ln, re.I):
            if cur_name:
                out.append({"name": cur_name, "url": ln, "group": cur_group})
            cur_name, cur_group = "", ""
    return out


def parse_txt(text: str) -> List[Dict[str, str]]:
    """中文 TXT 格式：#genre# 分组 + 频道名,URL"""
    out: List[Dict[str, str]] = []
    group = ""
    for ln in (text or "").replace("\r", "").split("\n"):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if "#genre#" in ln:
            group = ln.split(",")[0].strip()
            continue
        if "," in ln:
            name, url = ln.split(",", 1)
            name, url = name.strip(), url.strip()
            if name and re.match(r"^https?://", url, re.I):
                out.append({"name": name, "url": url, "group": group})
    return out


def parse_any(text: str) -> List[Dict[str, str]]:
    if not text.strip():
        return []
    if "#EXTM3U" in text or "#EXTINF" in text:
        items = parse_m3u(text)
        if items:
            return items
    return parse_txt(text)


# ---------------------------------------------------------------------------
# 测活：ffprobe 优先，退化 HTTP 200 + 流头检测，4 秒首包
# ---------------------------------------------------------------------------
HAS_FFPROBE = shutil.which("ffprobe") is not None


def probe_ffprobe(url: str, timeout: float) -> bool:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-rw_timeout", str(int(timeout * 1_000_000)),
        "-analyzeduration", "1500000",
        "-probesize", "2000000",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height",
        "-of", "csv=p=0",
        url,
    ]
    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout + 1.5,
            check=False,
        )
        out = (r.stdout or b"").decode("utf-8", errors="ignore").strip()
        return bool(out)
    except Exception:  # noqa: BLE001
        return False


def probe_http(url: str, timeout: float) -> bool:
    """HTTP 200 + 首包流头检测：m3u8 看 #EXTM3U，TS 看 0x47 同步字节，FLV 看 FLV 头。"""
    start = time.time()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "*/*",
            "Range": "bytes=0-2047",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 206):
                return False
            # 只读首包，边读边判定，保证 4 秒首包
            head = resp.read(2048)
            if time.time() - start > timeout:
                return False
            if not head:
                return False
            if b"#EXTM3U" in head:
                return True
            if head[:3] == b"FLV":
                return True
            if head[0:1] == b"\x47" or head[188:189] == b"\x47":
                return True
            low = head[:200].lower()
            if b"#extm3u" in low or b"<manifest" in low:
                return True
            return False
    except urllib.error.HTTPError as e:
        # 部分 CDN 不支持 Range，403/416 再退回普通 GET 试一次（不重试超时）
        if e.code in (416, 403, 400):
            try:
                req2 = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                    if resp2.status != 200:
                        return False
                    head = resp2.read(2048)
                    return (
                        b"#EXTM3U" in head
                        or head[:3] == b"FLV"
                        or head[0:1] == b"\x47"
                        or head[188:189] == b"\x47"
                    )
            except Exception:  # noqa: BLE001
                return False
        return False
    except Exception:  # noqa: BLE001
        return False


def check_alive(url: str, timeout: float = DEADLINE_FIRST_BYTE) -> bool:
    if HAS_FFPROBE:
        if probe_ffprobe(url, timeout):
            return True
        # ffprobe 对部分 HLS 小分片过于严格，再退化 HTTP 首包检测兜底
        return probe_http(url, timeout)
    return probe_http(url, timeout)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="IPTV 直播源健康巡检")
    ap.add_argument("--timeout", type=float, default=DEADLINE_FIRST_BYTE, help="单线路首包超时（秒）")
    ap.add_argument("--workers", type=int, default=64, help="测活并发数")
    ap.add_argument("--out", type=str, default="dist", help="输出目录")
    ap.add_argument("--max-per-channel", type=int, default=MAX_LINES_PER_CHANNEL)
    ap.add_argument("--min-backup", type=int, default=MIN_BACKUP_LINES)
    args = ap.parse_args()

    log(f"ffprobe 可用: {HAS_FFPROBE}；超时 {args.timeout}s；并发 {args.workers}")

    # 1) 并发抓源
    raw_items: List[Dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(SOURCES) or 1)) as ex:
        texts = list(ex.map(fetch_source, SOURCES))
    for t in texts:
        raw_items.extend(parse_any(t))
    log(f"原始条目: {len(raw_items)}")

    # 2) 规范名 / 过滤垃圾名 / 过滤过期签名与裸 IP / 去重
    grouped: Dict[str, List[str]] = {}
    seen_urls = set()
    for it in raw_items:
        name = it.get("name", "")
        url = it.get("url", "").strip()
        if is_junk_name(name):
            continue
        if is_expired_or_bad(url):
            continue
        norm = normalize_name(name)
        if not norm:
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        grouped.setdefault(norm, []).append(url)

    log(f"过滤后频道数: {len(grouped)}，候选线路: {sum(len(v) for v in grouped.values())}")

    # 3) 排序候选（HTTPS > 优质域名 > m3u8，IPv6 沉底），每组先取上限数量去测活
    def probe_budget(norm: str) -> int:
        # 主流频道多测一些，保证 5+ 活线
        return max(args.max_per_channel * 3, 24) if is_mainstream(norm) else max(args.max_per_channel * 2, 8)

    candidates: List[Tuple[str, str]] = []
    for norm, urls in grouped.items():
        urls.sort(key=lambda u: -url_score(u))
        for u in urls[: probe_budget(norm)]:
            candidates.append((norm, u))
    log(f"待测活线路: {len(candidates)}")

    # 4) 并发测活
    alive_by_channel: Dict[str, List[str]] = {}

    def task(pair: Tuple[str, str]) -> Tuple[str, str, bool]:
        norm, u = pair
        try:
            return norm, u, check_alive(u, args.timeout)
        except Exception:  # noqa: BLE001
            return norm, u, False

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(4, args.workers)) as ex:
        futures = [ex.submit(task, c) for c in candidates]
        for fut in concurrent.futures.as_completed(futures):
            norm, u, ok = fut.result()
            done += 1
            if ok:
                alive_by_channel.setdefault(norm, []).append(u)
            if done % 200 == 0:
                log(f"测活进度 {done}/{len(candidates)}")

    # 5) 组装输出频道：HTTPS 优先排序，主流频道至少保 min-backup 条（不足则不硬凑，保留已有）
    channels: List[Dict[str, object]] = []
    stats = {"cctv": 0, "satellite": 0, "other": 0, "lines": 0}
    for norm, urls in alive_by_channel.items():
        urls_sorted = sorted(set(urls), key=lambda u: -url_score(u))
        keep_n = args.max_per_channel
        if is_mainstream(norm):
            keep_n = max(keep_n, args.min_backup)
        urls_final = urls_sorted[:keep_n]
        if not urls_final:
            continue
        grp = channel_group(norm)
        if grp == "央视频道":
            stats["cctv"] += 1
        elif grp == "省级卫视":
            stats["satellite"] += 1
        else:
            stats["other"] += 1
        stats["lines"] += len(urls_final)
        channels.append(
            {
                "name": norm,
                "group": grp,
                "mainstream": is_mainstream(norm),
                "urls": urls_final,
            }
        )

    # 排序：央视 > 卫视（主流优先）> 地方台
    def ch_order(ch: Dict[str, object]) -> Tuple[int, str]:
        n = str(ch["name"])
        if n.startswith("CCTV"):
            m = re.search(r"\d+", n)
            return (0, f"{int(m.group(0)) if m else 99:03d}")
        if n.endswith("卫视"):
            return (1 if ch["mainstream"] else 2, n)
        return (3, n)

    channels.sort(key=ch_order)
    channels = channels[:MAX_TOTAL_CHANNELS]

    # 6) 输出 dist/live.m3u 与 dist/live.json
    os.makedirs(args.out, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    m3u_lines = ["#EXTM3U x-tvg-url=\"\"", f"# 更新时间: {now} 频道数: {len(channels)}"]
    for ch in channels:
        name = str(ch["name"])
        grp = str(ch["group"])
        for u in ch["urls"]:  # type: ignore[union-attr]
            m3u_lines.append(f'#EXTINF:-1 tvg-name="{name}" group-title="{grp}",{name}')
            m3u_lines.append(u)
    m3u_path = os.path.join(args.out, "live.m3u")
    with open(m3u_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(m3u_lines) + "\n")

    json_path = os.path.join(args.out, "live.json")
    payload = {
        "updatedAt": now,
        "channelCount": len(channels),
        "lineCount": stats["lines"],
        "stats": stats,
        "channels": channels,
    }
    with open(json_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    log(
        f"完成：频道 {len(channels)}（央视 {stats['cctv']} / 卫视 {stats['satellite']} / 其他 {stats['other']}），"
        f"有效线路 {stats['lines']} → {m3u_path} , {json_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
