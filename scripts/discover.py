#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全网资源发现：不依赖单一上游，按分类全网搜索并提取真实站点。

发现链路：
  1. 按每个分类的关键词调用 GitHub 仓库搜索 API（全网仓库）；
  2. 从命中仓库的 homepage 字段 + README 正文提取真实 http(s) 链接；
  3. 经过域名黑名单 / 内容安全 / 相关性过滤后归类，输出 reports/discovered.json；
  4. 由 crawler.py 读取该文件，做可用性检测后再决定入库。

安全与配额：
  - 认证令牌走 GITHUB_TOKEN（搜索 API 30 次/分钟），脚本自身控制并发与延时；
  - 内置域名黑名单（CDN/徽章/文档/示例站）与内容安全黑名单，避免垃圾与敏感内容入库；
  - 只做"发现"，不直接写 resources.json，是否入库由检测结果决定。

纯 Python 标准库，零依赖。
"""
import os
import re
import sys
import ssl
import json
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from publish import CATEGORY_NAMES  # noqa: E402

OUT_PATH = os.path.join(ROOT, "reports", "discovered.json")

# 每个分类的全网搜索关键词（中文为主，命中中文资源仓库更准）
QUERIES = [
    ("online_video", "免费影视 在线观看"),
    ("video_app", "影视 app 开源"),
    ("tvbox_config", "tvbox 配置 订阅"),
    ("magnet_search", "磁力搜索"),
    ("cloud_search", "网盘搜索"),
    ("subscription", "影视订阅 源"),
    ("subtitles", "字幕 下载"),
    ("player", "开源 视频播放器"),
    ("music", "无损音乐 下载"),
    ("open_source", "awesome 资源列表 导航"),
]

PER_QUERY = int(os.getenv("DISCOVER_PER_QUERY", "8"))       # 每个关键词取前 N 个仓库
MIN_STARS = int(os.getenv("DISCOVER_MIN_STARS", "3"))       # 过滤低星垃圾仓库
LINKS_PER_REPO = int(os.getenv("DISCOVER_LINKS_PER_REPO", "4"))
MAX_PER_CAT = int(os.getenv("DISCOVER_MAX_PER_CAT", "8"))   # 每类最多候选
REQUEST_DELAY = float(os.getenv("DISCOVER_DELAY", "0.6"))   # 搜索请求间隔（秒）
TIMEOUT = float(os.getenv("DISCOVER_TIMEOUT", "20"))
SSL_NO_VERIFY = os.getenv("SSL_NO_VERIFY") == "1"
TOKEN = (os.getenv("GITHUB_TOKEN") or "").strip()

# 域名黑名单：CDN / 徽章 / 文档 / 示例 / 代码托管 / 社交，均非资源站点
BLOCK_DOMAINS = (
    "github.com", "githubusercontent.com", "github.io", "gist.github.com",
    "jsdelivr.net", "unpkg.com", "cdnjs.", "fastly.", "jsdmirror.com",
    "shields.io", "badge.fury.io", "travis-ci", "circleci.com", "appveyor.com",
    "creativecommons.org", "w3.org", "apache.org", "example.com", "example.org",
    "example.net", "localhost", "127.0.0.1", "trendshift.io", "deepwiki.com",
    "wikipedia.org", "imgur.com", "raw.githubusercontent", "api.github.com", "octicon",
    "opensource.org", "spdx.org", "badgen.net", "codecov.io", "coveralls.io",
    "sentry.io", "discord.gg", "t.me", "telegram.me", "weibo.com", "zhihu.com",
    "stackoverflow.com", "npmjs.com", "pypi.org", "docker.com", "hub.docker.com",
    # 搜索引擎跳转 / 徽章图表 / 代码托管附属
    "google.com", "google.cn", "star-history", "code.google.com", "gitter.im",
    "bitbucket.org", "gitlab.com", "sourceforge.net",
    # 开发文档 / 语言工具站（非资源站，README 里高频噪声）
    "rust-lang.org", "nodejs.org", "pnpm.io", "yarnpkg.com", "typescriptlang.org",
    "libsdl.org", "ffmpeg.org", "zeranoe.com", "python.org", "golang.org",
    "microsoft.com", "microsoftedge.microsoft.com", "chrome.google.com",
    "chromewebstore.google.com", "developer.mozilla.org", "readthedocs.io",
    "themoviedb.org", "imdb.com", "douban.com",
    # 正规视频平台 / 视频页（用户明确不收录）
    "bilibili.com", "b23.tv", "iqiyi.com", "v.qq.com", "youku.com", "mgtv.com",
    # 论坛 / 问答 / misc（与资源导航无关）
    "linux.do", "v2ex.com", "virscan.org", "luoo.net", "fuli.ba",
    "workbuddy.cn", "codebuddy.cn", "tencent.com", "qq.com", "weixin.qq.com",
    "git.ci", "gitads.io", "greasyfork.org", "twitter.com", "x.com",
    "cnblogs.com", "edu.cn", "liaoxuefeng.com", "iconfont.cn", "biliplus.com",
    "visionular.net", "vuejs.org", "reactjs.org", "github.blog",
)

# 每个分类的语义信号词：README 提取的链接必须命中之一才保留（homepage 直接采信）
CATEGORY_SIGNALS = {
    "online_video": ("影视", "电影", "视频", "追剧", "播放", "观影", "高清", "剧集",
                     "movie", "video", "iptv", "netflix", "stream", "tv"),
    "video_app": ("影视", "app", "apk", "应用", "客户端", "android", "ios", "软件", "video"),
    "tvbox_config": ("tvbox", "配置", "订阅", "接口", "直播", "源", "juhe", "subhub",
                     "json", "m3u", "iptv", "box"),
    "magnet_search": ("磁力", "种子", "bt", "torrent", "magnet", "资源搜索", "搜片"),
    "cloud_search": ("网盘", "云盘", "pansou", "盘搜", "cloud", "drive", "搜索", "资源"),
    "subscription": ("订阅", "源", "iptv", "m3u", "rss", "直播", "频道"),
    "subtitles": ("字幕", "subtitle", "中文字幕", "chinesesubfinder", "自动字幕"),
    "player": ("播放器", "player", "mpv", "vlc", "potplayer", "播放", "解码"),
    "music": ("音乐", "无损", "flac", "music", "歌曲", "听歌", "网易云", "下载", "音源"),
    "open_source": ("awesome", "开源", "资源", "导航", "列表", "项目", "合集"),
}

# 内容安全黑名单：命中仓库名/描述/URL 即整条丢弃（不入库、不展示）
BLOCK_WORDS = (
    "dictatorship", "xi jinping", "ccp", "politics", "political",
    "政治", "独裁", "维权", "法轮", "六四", "天安门",
    "porn", "adult", "xxx", "sex", "erotic", "nude",
    "色情", "成人", "淫", "涩", "福利", "约炮", "偷拍",
    "gambling", "casino", "betting", "博彩", "赌博", "彩票",
    "malware", "virus", "hack tool", "破解版", "外挂",
)

# 静态资源后缀，不是可访问站点
SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
            ".css", ".js", ".woff", ".woff2", ".ttf", ".pdf", ".zip",
            ".tar", ".gz", ".exe", ".dmg", ".apk", ".mp4", ".m3u8")


def _opener():
    handlers = []
    if SSL_NO_VERIFY:
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    return urllib.request.build_opener(*handlers)


OPENER = _opener()
UA = "link-monitor-discover/1.0"


def _headers(accept="application/vnd.github+json"):
    h = {"Accept": accept, "User-Agent": UA}
    if TOKEN:
        h["Authorization"] = "Bearer " + TOKEN
    return h


def api_get(url, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers=_headers(accept))
    with OPENER.open(req, timeout=TIMEOUT) as resp:
        raw = resp.read()
    ctype = resp.headers.get("Content-Type", "")
    if "json" in ctype:
        return json.loads(raw.decode("utf-8", "ignore"))
    return raw.decode("utf-8", "ignore")


def norm_url(url):
    """URL 归一化，用于去重。"""
    u = (url or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("#")[0]
    u = re.sub(r"[?&](utm_[^=]+|from|ref)=[^&]*", "", u)
    return u.rstrip("/")


def safe_text(*parts):
    """把多个字段拼成小写文本，用于安全黑名单匹配。"""
    return " ".join(str(p or "") for p in parts).lower()


def is_blocked(url, name="", desc=""):
    """域名黑名单 + 内容安全黑名单 + 内网/占位符过滤。"""
    text = safe_text(name, desc, url)
    for word in BLOCK_WORDS:
        if word in text:
            return True

    # 内网地址 / 占位符 / 模板变量 / 中文占位 IP（README 里常见示例）
    if re.search(r"127\.|192\.168\.|10\.\d+\.|172\.(1[6-9]|2\d|3[01])\.", url):
        return True
    # URL 中含未闭合的模板占位符 <xxx 或 {xxx（如 /rank/<category）
    if re.search(r"[<{][A-Za-z_]", url):
        return True
    if re.search(r"localhost|<[^>]+>|\$\{|服务器\s*ip|nas-ip|\{\{|example\d+", text, re.I):
        return True
    if "$host" in text or "request_uri" in text:
        return True

    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc.lower()
    except Exception:
        return True
    host = re.sub(r"^\d+\.", "", host)  # 去掉可能的数字子域前缀
    for d in BLOCK_DOMAINS:
        if host == d or host.endswith("." + d) or d in host:
            return True
    path = parsed.path.lower()
    if path.endswith(SKIP_EXT):
        return True
    # 带明显查询参数且是 SVG/图片徽章的
    if ".svg" in parsed.query.lower() or "badge" in path:
        return True
    return False


def domain_name(url):
    try:
        host = urllib.parse.urlparse(url).netloc.lower().replace("www.", "")
    except Exception:
        return "site"
    base = host.split(".")[0]
    return base[:28] if base else "site"


def extract_links(readme):
    """从 README 提取 (名称, URL) 候选。Markdown 链接优先，其次裸 URL。"""
    out = []
    # Markdown 链接 [name](url)
    for m in re.finditer(r"\[([^\]]{1,60})\]\((https?://[^\s\)]+)\)", readme):
        name = re.sub(r"\s+", " ", m.group(1)).strip()
        out.append((name, m.group(2)))
    # 裸 URL
    for m in re.finditer(r"(?<!\]\()(https?://[^\s\)\]\>\"'`]+)", readme):
        out.append(("", m.group(1)))
    return out


def search_repos(query):
    """调用 GitHub 仓库搜索 API。"""
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({
        "q": query, "sort": "stars", "order": "desc", "per_page": PER_QUERY,
    })
    data = api_get(url)
    return data.get("items", [])


def fetch_readme(full_name):
    """抓仓库 README 原文。"""
    try:
        return api_get("https://api.github.com/repos/%s/readme" % full_name,
                       accept="application/vnd.github.raw")
    except Exception:
        return ""


def build_item(url, name, cat, source_repo, from_homepage=False):
    """构造符合本仓库 schema 的轻量候选，交给 crawler 检测。"""
    url = url.strip().rstrip(",.;")
    if not url.startswith(("http://", "https://")):
        return None
    if is_blocked(url, name):
        return None
    # README 提取的链接需命中分类信号词；homepage 是仓库作者指定的项目主页，直接采信
    if not from_homepage:
        signals = CATEGORY_SIGNALS.get(cat, ())
        hay = (safe_text(name, url))
        if signals and not any(s in hay for s in signals):
            return None
    clean_name = re.sub(r"\s+", " ", name or "").strip()
    # 名称如果是 Markdown 残留 / 纯 URL / 过长 / 含模板符号，用域名代替
    if (not clean_name or len(clean_name) > 40
            or clean_name.startswith(("http://", "https://", "![", "**", "<"))
            or "$" in clean_name or "百度云" in clean_name):
        clean_name = domain_name(url)
    cat_name = CATEGORY_NAMES.get(cat, cat)
    return {
        "name": clean_name,
        "url": url,
        "category": cat,
        "summary": "%s · 全网发现（来源仓库 %s）" % (cat_name, source_repo),
        "summary_short": cat_name,
        "tags": [cat_name, "全网发现"],
        "discovered_from": source_repo,
    }


def main():
    if not TOKEN:
        print("[WARN] 未设置 GITHUB_TOKEN，搜索 API 匿名配额仅 10 次/分钟，可能受限。")

    all_items = []
    seen = set()
    stats = {"queries": 0, "repos_seen": 0, "repos_scanned": 0, "links_extracted": 0, "blocked": 0}

    for cat, query in QUERIES:
        try:
            repos = search_repos(query)
        except Exception as exc:  # noqa: BLE001
            print("  [WARN] 搜索失败 [%s] %s: %s" % (cat, query, str(exc)[:100]))
            continue
        stats["queries"] += 1
        stats["repos_seen"] += len(repos)
        print("搜索 [%s] %s -> %d 个仓库" % (cat, query, len(repos)))

        # 过滤低星与内容不安全的仓库
        good = []
        for r in repos:
            if int(r.get("stargazers_count") or 0) < MIN_STARS:
                continue
            full = r.get("full_name", "")
            desc = r.get("description", "")
            if is_blocked(r.get("homepage") or "https://example.invalid", full, desc):
                stats["blocked"] += 1
                continue
            good.append(r)
        if not good:
            continue

        # 并发抓 README，提取链接
        cat_items = []
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(fetch_readme, r["full_name"]): r for r in good}
            for fut in as_completed(futs):
                r = futs[fut]
                full = r.get("full_name", "")
                candidates = []
                home = (r.get("homepage") or "").strip()
                if home.startswith(("http://", "https://")):
                    candidates.append((r.get("name") or full, home, True))
                try:
                    readme = fut.result() or ""
                except Exception:
                    readme = ""
                candidates.extend((n, u, False) for n, u in extract_links(readme)[:20])
                used = 0
                for name, url, from_home in candidates:
                    if used >= LINKS_PER_REPO:
                        break
                    key = norm_url(url)
                    if not key or key in seen:
                        continue
                    # 同一注册域名最多 2 条，避免单仓库刷屏
                    try:
                        reg = ".".join(urllib.parse.urlparse(url).netloc.lower().split(".")[-2:])
                    except Exception:
                        reg = ""
                    if reg and sum(1 for it in cat_items
                                   if ".".join(urllib.parse.urlparse(it["url"]).netloc.lower().split(".")[-2:]) == reg) >= 2:
                        continue
                    seen.add(key)
                    item = build_item(url, name, cat, full, from_homepage=from_home)
                    if item:
                        cat_items.append(item)
                        used += 1
                        stats["links_extracted"] += 1
                    else:
                        stats["blocked"] += 1
                stats["repos_scanned"] += 1

        # 每类限量，避免单次发现过多
        cat_items = cat_items[:MAX_PER_CAT]
        print("  [%s] 提取 %d 条候选" % (cat, len(cat_items)))
        all_items.extend(cat_items)
        if REQUEST_DELAY:
            time.sleep(REQUEST_DELAY)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": "github-search + readme-extract",
        "stats": stats,
        "resources": all_items,
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print("\n发现完成：%d 条候选 -> %s（搜索 %d 次，扫描仓库 %d，过滤 %d 条）"
          % (len(all_items), OUT_PATH, stats["queries"], stats["repos_scanned"], stats["blocked"]))


if __name__ == "__main__":
    main()
