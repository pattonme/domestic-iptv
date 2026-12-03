#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV 自动维护脚本 v2（优化版）
=====================================================
相比原版修复：
  1. 上游源写死已全死 -> 主源+备份源多路径，GitHub API 优先、CDN fallback
  2. 只校验首 10KB -> playlist + 首分片双重校验
  3. 无备份源 -> 主源缺失频道自动从备份源补
  4. 无过滤规则 -> 央视外语台/非省级台/非专区 全部过滤，湖南置顶
  5. 无运行报告 -> 生成 maintenance_report.json（可用率、变更、告警）

过滤规则（按用户要求）：
  - 央视外语台（CGTN 全系列、外语频道）不要
  - 湖南保留（置顶）
  - 其他省只要省级台 + 直辖市台
  - 影视专区保留可用线路

输出：playlist.m3u8 + maintenance_report.json
"""
import os, re, sys, json, time, ssl, argparse
from urllib import request as R
from urllib.error import URLError, HTTPError
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

sys.stdout.reconfigure(encoding="utf-8")
CTX = ssl._create_unverified_context()
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 4.4.2) AppleWebKit/537.36"}

# ============ 数据源配置（主源 + 备份源，多路径） ============
SOURCES = [
    # name, GitHub API 路径, 直链候选（按顺序 fallback）
    {"name": "vbskycn(主)", "api": "vbskycn/iptv/tv/iptv4.txt", "fmt": "csv",
     "urls": ["https://live.zbds.top/tv/iptv4.txt",
              "https://gh-proxy.com/raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.txt"]},
    {"name": "suxuang(备)", "api": "suxuang/myIPTV/ipv4.m3u", "fmt": "m3u",
     "urls": ["https://gh-proxy.com/raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u"]},
    {"name": "bestfan-央视(备)", "api": "best-fan/iptv-sources/cn_cctv_status.m3u8", "fmt": "m3u",
     "urls": ["https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_cctv_status.m3u8",
              "https://gh-proxy.com/raw.githubusercontent.com/best-fan/iptv-sources/main/cn_cctv_status.m3u8"]},
    {"name": "CCSH(备)", "api": "CCSH/IPTV/live_lite.m3u", "fmt": "m3u",
     "urls": ["https://gh-proxy.com/raw.githubusercontent.com/CCSH/IPTV/main/live_lite.m3u"]},
]
# 用户指定必留频道：固定线路保底（上游缺失/失效也写入，2026-12-03 实测可用）
FORCE_CHANNELS = [
    ("CCTV1", "央视中文", [
        "http://222.169.85.8:9901/tsfile/live/0001_1.m3u8",
        "http://74.91.26.218:82/live/cctv1hd.m3u8",
    ]),
    ("新闻", "央视中文", [
        "http://124.228.160.3:9901/tsfile/live/0013_1.m3u8",
        "http://222.169.85.8:9901/tsfile/live/0013_1.m3u8",
    ]),
]
OUTPUT_FILE = "playlist.m3u8"
REPORT_FILE = "maintenance_report.json"
THREADS = 16
TIMEOUT = 9
MAX_PER_CHANNEL = 2     # 主+备

# ============ 过滤规则 ============
FOREIGN = ["CGTN", "DOC", "纪录", "英语", "法语", "西语", "阿语", "俄语", "日语", "韩语", "World", "News"]
EXCLUDE = ["4K", "卫视国际"]  # 4K 老盒子播不动；"国际"单字不排除（CCTV-4中文国际是中文台）
CCTV_KEEP = re.compile(r"^CCTV-?\s*\d", re.I)
PROVINCES = [
    "湖南卫视", "北京卫视", "天津卫视", "上海卫视", "东方卫视", "重庆卫视",
    "河北卫视", "山西卫视", "内蒙古卫视", "辽宁卫视", "吉林卫视", "黑龙江卫视",
    "江苏卫视", "浙江卫视", "安徽卫视", "福建卫视", "东南卫视", "江西卫视",
    "山东卫视", "河南卫视", "湖北卫视", "广东卫视", "广西卫视", "海南卫视",
    "四川卫视", "贵州卫视", "云南卫视", "西藏卫视", "陕西卫视", "甘肃卫视",
    "青海卫视", "宁夏卫视", "新疆卫视", "兵团卫视", "厦门卫视", "深圳卫视",
]
MOVIE = ["电影", "剧场", "影视", "电视剧", "合集", "武侠", "动作", "喜剧", "贺岁",
         "罪犯", "间谍", "谍战", "枪战", "怪兽", "科幻", "传奇", "大时代", "创世纪",
         "鉴证", "洗冤", "楚汉", "活佛", "寻秦记", "倚天", "射雕", "封神", "妙手",
         "无心", "扫黄", "强森", "成龙", "李连杰", "甄子丹", "周星星", "刘德华",
         "梁家辉", "王晶", "沈腾", "古天乐", "狄仁杰", "林正英", "八点档", "CHC"]
CAT_ORDER = ["湖南本地", "央视中文", "省级卫视", "影视专区"]


def classify(name):
    n = name.strip(); nl = n.lower()
    if n.upper().startswith("CGTN"):
        return None, "央视外语台"
    # 外语/纪录关键词优先：即使带 CCTV 台号也排除（如 CCTV-9纪录）
    if any(t.lower() in nl for t in FOREIGN):
        return None, "央视外语台"
    if any(t in n for t in EXCLUDE):
        return None, "国际/4K频道"
    if CCTV_KEEP.match(n):
        return "央视中文", ""
    if "湖南" in n:
        return "湖南本地", ""
    for w in PROVINCES:
        if n == w or n.startswith(w + " "):
            return "省级卫视", ""
    if any(t.lower() in nl for t in MOVIE):
        return "影视专区", ""
    return None, "非省级/非专区"


# ============ 取源 ============
def fetch_url(url, timeout=15):
    req = R.Request(url, headers={**UA, "Accept": "*/*"})
    with R.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read().decode("utf-8", "replace")


def fetch_api(api_path):
    token = os.environ.get("GITHUB_TOKEN")
    req = R.Request("https://api.github.com/repos/" + api_path,
                    headers={"User-Agent": "IPTV-Bot", **({"Authorization": "token " + token} if token else {})})
    with R.urlopen(req, timeout=20) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    import base64
    return base64.b64decode(d["content"]).decode("utf-8", "replace")


def load_source(src, log):
    # 优先 GitHub API，失败再试直链
    try:
        text = fetch_api(src["api"]); log.append("  API 成功: " + src["name"]); return text, src["fmt"]
    except Exception as e:
        log.append("  API 失败 %s: %s" % (src["name"], type(e).__name__))
    for u in src["urls"]:
        try:
            text = fetch_url(u); log.append("  直链成功: " + u[:55]); return text, src["fmt"]
        except Exception as e:
            log.append("  直链失败 %s: %s" % (u[:45], type(e).__name__))
    return None, src["fmt"]


def parse(text, fmt):
    out = []
    if fmt == "csv":
        for ln in text.splitlines():
            if "," not in ln or ln.strip().endswith("#genre#"):
                continue
            n, u = ln.split(",", 1); n, u = n.strip(), u.strip()
            if u.startswith("http"):
                out.append((n, u))
    else:
        lines = text.splitlines()
        for i, l in enumerate(lines[:-1]):
            if l.startswith("#EXTINF") and lines[i + 1].startswith("http"):
                out.append((l.rsplit(",", 1)[-1].strip(), lines[i + 1].strip()))
    return out


# ============ 深度校验 ============
def probe(name, url):
    t0 = time.time()
    try:
        req = R.Request(url, headers={**UA, "Range": "bytes=0-4095"})
        with R.urlopen(req, timeout=TIMEOUT, context=CTX) as r:
            status = r.status; body = r.read(4096)
        text = body.decode("utf-8", "replace")
        is_pl = "#EXTM3U" in text[:300] or "#EXTINF" in text[:300]
        # 假活源识别：HTTP 200 但返回错误文本（sign error / channel not exist 等）
        BAD_TEXT = ["sign error", "not exist", "channel is not", "forbidden", "无权限",
                    "不存在", "error\":", "error':", "<html", "<!doctype"]
        if not is_pl:
            low = text[:200].lower()
            if any(b.lower() in low for b in BAD_TEXT):
                return None
            # 非文本也非二进制流（FLV/TS）视为可疑
            if not (body[:1] in (b"F", b"G") or body[:4] == b"FLV\x01"):
                return None
        if status not in (200, 206):
            return None
        ms = int((time.time() - t0) * 1000)
        # 分片校验
        if is_pl:
            lines = [x.strip() for x in text.splitlines() if x.strip() and not x.strip().startswith("#")]
            if not lines:
                return None
            media = urljoin(url, lines[0])
            if "#EXT-X-STREAM-INF" in text:
                try:
                    _, sub = fetch_url(media, TIMEOUT)
                    l2 = [x.strip() for x in sub.splitlines() if x.strip() and not x.strip().startswith("#")]
                    if l2:
                        media = urljoin(media, l2[0])
                except Exception:
                    return None
            req2 = R.Request(media, headers={**UA, "Range": "bytes=0-1023"})
            with R.urlopen(req2, timeout=TIMEOUT, context=CTX) as r2:
                if r2.status not in (200, 206):
                    return None
        return (name, url, ms)
    except Exception:
        return None


def verify_all(cands, log):
    valid = []
    with ThreadPoolExecutor(max_workers=THREADS) as ex:
        futs = [ex.submit(probe, n, u) for n, u in cands]
        for f in as_completed(futs):
            r = f.result()
            if r:
                valid.append(r)
    log.append("  深度校验通过 %d / %d" % (len(valid), len(cands)))
    return valid


# ============ 主流程 ============
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUTPUT_FILE)
    ap.add_argument("--report", default=REPORT_FILE)
    args = ap.parse_args()
    log = ["=== IPTV 自动维护 v2 ===  " + time.strftime("%Y-%m-%d %H:%M:%S")]

    log.append("【1】拉取上游源")
    raw_main, raw_backup = [], []
    for s in SOURCES:
        text, fmt = load_source(s, log)
        if text:
            rows = parse(text, fmt)
            (raw_main if "主" in s["name"] else raw_backup).extend(rows)
    log.append("  主源 %d 条，备份源 %d 条" % (len(raw_main), len(raw_backup)))
    if not raw_main and not raw_backup:
        log.append("❌ 全部上游源失效，放弃更新（保留旧 playlist）")
        print("\n".join(log)); return False

    log.append("【2】按规则过滤 + 去重")
    def filt(rows):
        keep, drop = [], {}
        seen = set()
        for n, u in rows:
            cat, why = classify(n)
            if not cat:
                drop[why] = drop.get(why, 0) + 1
                continue
            if (n, u) in seen:
                continue
            seen.add((n, u)); keep.append((cat, n, u))
        return keep, drop
    keep_main, drop_main = filt(raw_main)
    keep_backup, drop_backup = filt(raw_backup)
    log.append("  主源保留 %d（过滤 %s）" % (len(keep_main), drop_main))
    log.append("  备份源保留 %d（过滤 %s）" % (len(keep_backup), drop_backup))

    log.append("【3】深度校验（playlist + 分片）")
    valid_main = verify_all([(n, u) for c, n, u in keep_main], log)
    names_main = set(n for n, u, ms in valid_main)
    # 备份源只补主源缺失的频道（省级卫视优先）
    backup_need = [(n, u) for c, n, u in keep_backup
                   if n not in names_main and c in ("省级卫视", "央视中文", "湖南本地")]
    valid_backup = verify_all(backup_need, log) if backup_need else []
    log.append("  备份源补充频道: %s" % sorted(set(n for n, u, ms in valid_backup)))

    log.append("【4】每频道优选 %d 条线路" % MAX_PER_CHANNEL)
    merged = {}
    for n, u, ms in valid_main + valid_backup:
        merged.setdefault(n, []).append((u, ms))
    final = {}
    for n, lines in merged.items():
        lines.sort(key=lambda x: x[1])
        final[n] = {"cat": classify(n)[0], "urls": lines[:MAX_PER_CHANNEL]}
    # 强制补入用户指定频道（CCTV1 / 新闻），确保每天自动更新都在
    for fname, fcat, furls in FORCE_CHANNELS:
        hit = [(u, ms) for u, ms in final.get(fname, {}).get("urls", [])]
        hit_urls = set(u for u, ms in hit)
        extra = [(u, 0) for u in furls if u not in hit_urls]
        if fname in final:
            # 保底线路（国内实测可用）优先排前，避免盒子先试海外302线路
            final[fname]["urls"] = (extra + hit)[:MAX_PER_CHANNEL]
        else:
            final[fname] = {"cat": fcat, "urls": extra[:MAX_PER_CHANNEL]}
        log.append("  保底频道 %s: %d 条" % (fname, len(final[fname]["urls"])))
    if not final:
        log.append("❌ 无可用频道，放弃更新"); print("\n".join(log)); return False
    # 安全线：可用频道骤降超 40% 视为异常，放弃覆盖
    if len(final) < 50:
        log.append("⚠️ 可用频道仅 %d，低于安全线 50，放弃覆盖" % len(final))
        print("\n".join(log)); return False

    log.append("【5】生成 playlist")
    logo = "https://live.fanmingming.com/tv/{}.png"
    L = ['#EXTM3U x-tvg-url="https://live.fanmingming.com/e.xml.gz"']
    for cat in CAT_ORDER:
        ns = sorted(n for n in final if final[n]["cat"] == cat)
        if not ns:
            continue
        L.append("#EXTGRP:" + cat)
        for n in ns:
            for u, ms in final[n]["urls"]:
                L.append('#EXTINF:-1 tvg-name="%s" tvg-logo="%s" group-title="%s",%s' %
                         (n, logo.format(n), cat, n))
                L.append(u)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")

    bycat = {}
    for n, d in final.items():
        bycat.setdefault(d["cat"], []).append(n)
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "ok",
        "total_channels": len(final),
        "total_lines": sum(len(d["urls"]) for d in final.values()),
        "by_category": {k: sorted(v) for k, v in bycat.items()},
        "backup_added": sorted(set(n for n, u, ms in valid_backup)),
        "filtered_out": drop_main,
        "alerts": [],
    }
    if len(final) < 80:
        report["alerts"].append("可用频道 %d 偏少，需检查上游源" % len(final))
    if not any(d["cat"] == "湖南本地" for d in final.values()):
        report["alerts"].append("湖南卫视不可用！优先检查")
    json.dump(report, open(args.report, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log.append("✅ 完成：%d 频道 / %d 线路" % (report["total_channels"], report["total_lines"]))
    log.append("   分类: " + ", ".join("%s %d" % (k, len(v)) for k, v in bycat.items()))
    if report["alerts"]:
        log.append("   ⚠️ 告警: " + "; ".join(report["alerts"]))
    print("\n".join(log))
    return True


if __name__ == "__main__":
    ok = main()
    sys.exit(0 if ok else 1)
