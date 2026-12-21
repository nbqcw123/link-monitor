#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日资源爬虫：从上游/可配置数据源抓取资源，检测通过后按分类合入 resources.json。

设计要点：
  - 数据源可配置，默认上游 awesome-zhuiju-free 的 resources.json；支持多个源、本地文件。
  - 按 URL 规范化去重，已存在的资源不重复添加。
  - 新增候选逐个做可用性检测，"需验证"(401/403/验证码/证书异常) 视为可用并保留标注。
  - 只把 reachable / restricted 的候选写入，真正的死链不入库。
  - 输出 reports/crawl.json 便于追溯。
纯 Python 标准库，零依赖。
"""
import os
import re
import sys
import json
import hashlib
import base64
import urllib.request
import urllib.error
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import check  # noqa: E402
from publish import CATEGORY_NAMES  # noqa: E402

RES_PATH = os.path.join(ROOT, "resources", "resources.json")
CRAWL_REPORT = os.path.join(ROOT, "reports", "crawl.json")

# 逗号分隔的多个种子源；支持 http(s) / file:// / 本地路径
# 注意：这里只是"种子源"（结构化的 resources.json）；全网发现走 discover.py。
SOURCES = [s.strip() for s in os.getenv(
    "CRAWL_SOURCES",
    "https://raw.githubusercontent.com/laoma528/awesome-zhuiju-free/main/resources/resources.json",
).split(",") if s.strip()]
DISCOVER_PATH = os.path.join(ROOT, "reports", "discovered.json")
ENABLE_DISCOVER = os.getenv("CRAWL_DISCOVER", "1") == "1"   # 是否读取全网发现结果
MAX_NEW = int(os.getenv("CRAWL_MAX_NEW", "10"))
WORKERS = int(os.getenv("CRAWL_WORKERS", "6"))
TIMEOUT = float(os.getenv("CRAWL_TIMEOUT", "20"))
PROXY = (os.getenv("CRAWL_PROXY") or os.getenv("GITHUB_PROXY") or "").strip()
ALLOWED_CATS = set(CATEGORY_NAMES)


def _openers():
    """返回 (直连, 代理) opener 列表，按顺序尝试，避免单一网络路径失败。"""
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    result = [direct]
    if PROXY:
        result.append(urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": PROXY, "https": PROXY})
        ))
    return result


def fetch_text(url):
    """抓取一个数据源文本，支持 raw URL / GitHub API / 本地文件 / file://。"""
    if url.startswith("file://") or (not url.startswith("http") and os.path.isfile(url)):
        path = url[7:] if url.startswith("file://") else url
        with open(path, encoding="utf-8") as f:
            return f.read()

    candidates = [url]
    # raw.githubusercontent.com 失败时回退到 Contents API
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)", url)
    if m:
        owner, repo, branch, path = m.groups()
        candidates.append(
            "https://api.github.com/repos/%s/%s/contents/%s?ref=%s" % (owner, repo, path, branch)
        )

    last = None
    for target in candidates:
        for opener in _openers():
            try:
                req = urllib.request.Request(
                    target,
                    headers={"User-Agent": "link-monitor-crawler/1.0",
                             "Accept": "application/vnd.github+json,text/plain,*/*"},
                )
                with opener.open(req, timeout=TIMEOUT) as resp:
                    raw = resp.read()
                text = raw.decode("utf-8", "ignore")
                # Contents API 返回 JSON，content 字段为 base64
                if target.startswith("https://api.github.com/"):
                    payload = json.loads(text)
                    text = base64.b64decode(payload.get("content", "")).decode("utf-8", "ignore")
                return text
            except Exception as exc:  # noqa: BLE001
                last = exc
    raise RuntimeError("抓取失败 %s: %s" % (url, str(last)[:120]))


def norm_url(url):
    """URL 归一化用于去重：去协议、www、尾斜杠、常见追踪参数。"""
    u = (url or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("#")[0]
    u = re.sub(r"[?&](utm_[^=]+|from|ref)=[^&]*", "", u)
    return u.rstrip("/")


def make_id(name, url, used):
    base = re.sub(r"[^a-z0-9]+", "-", re.sub(r"[^a-zA-Z0-9]+", " ", name or "site").lower()).strip("-")
    if not base:
        base = "site"
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:6]
    rid = "%s-%s" % (base[:28], digest)
    n = 2
    while rid in used:
        rid = "%s-%s-%d" % (base[:26], digest, n)
        n += 1
    return rid


def parse_source(text, source_url):
    """从源文本解析资源列表，兼容 {resources:[...]} 与裸数组。"""
    payload = json.loads(text)
    items = payload.get("resources", []) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("数据源结构不含 resources 数组")
    return items


def build_candidate(item, source_url, existing_urls, used_ids, today,
                    origin="seed"):
    """把候选条目转成符合本仓库 schema 的记录；返回 None 表示跳过。
    origin: seed=种子源 / discovered=全网发现。
    """
    url = (item.get("url") or item.get("link_url") or "").strip()
    name = (item.get("name") or "").strip()
    cat = item.get("category") or "other"
    if not url or not name or not url.startswith(("http://", "https://")):
        return None
    if norm_url(url) in existing_urls:
        return None
    if cat not in ALLOWED_CATS:
        return None

    rid = make_id(name, url, used_ids)
    res = dict(item)  # 保留源站完整字段结构
    res.update({
        "id": rid,
        "name": name,
        "url": url,
        "link_url": url,
        "category": cat,
        "enabled": True,
        "featured": False,
        "scores_locked": True,  # 上游手填评分不被 Star 自动覆盖
        "source": {
            "submitted_by": "discovered" if origin == "discovered" else "crawler",
            "added_at": today,
            "source_url": source_url,
        },
        "verification": {
            "status": "active",
            "last_checked": today,
            "method": "auto",
            "notes": "爬虫新增，待检测",
        },
    })
    used_ids.add(rid)
    existing_urls.add(norm_url(url))
    return res


def main():
    with open(RES_PATH, encoding="utf-8") as f:
        data = json.load(f)

    existing_urls = {norm_url(r.get("url")) for r in data["resources"]}
    used_ids = {r["id"] for r in data["resources"]}
    today = datetime.now(timezone.utc).date().isoformat()

    candidates, seen = [], set()
    source_errors = []
    for src in SOURCES:
        try:
            items = parse_source(fetch_text(src), src)
        except Exception as exc:  # noqa: BLE001
            source_errors.append("%s: %s" % (src, str(exc)[:120]))
            print("  [WARN] 数据源失败 %s: %s" % (src, str(exc)[:100]))
            continue
        print("数据源 %s：拉取 %d 条" % (src, len(items)))
        for item in items:
            key = norm_url(item.get("url") or item.get("link_url") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            cand = build_candidate(item, src, existing_urls, used_ids, today,
                                   origin="seed")
            if cand:
                candidates.append(cand)

    # 全网发现结果（discover.py 产出），与种子源一起去重
    discovered_count = 0
    if ENABLE_DISCOVER and os.path.isfile(DISCOVER_PATH):
        try:
            with open(DISCOVER_PATH, encoding="utf-8") as f:
                discovered = json.load(f)
            ditems = discovered.get("resources", [])
            print("全网发现源：读取 %d 条" % len(ditems))
            for item in ditems:
                key = norm_url(item.get("url") or item.get("link_url") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                src = "discover:" + str(item.get("discovered_from") or "github")
                cand = build_candidate(item, src, existing_urls, used_ids, today,
                                       origin="discovered")
                if cand:
                    candidates.append(cand)
                    discovered_count += 1
        except Exception as exc:  # noqa: BLE001
            print("  [WARN] 全网发现源读取失败: %s" % str(exc)[:100])
    elif ENABLE_DISCOVER:
        print("  [WARN] 未找到 %s，跳过全网发现（可先运行 discover.py）" % DISCOVER_PATH)

    print("去重后候选 %d 条（其中全网发现 %d 条），最多新增 %d 条"
          % (len(candidates), discovered_count, MAX_NEW))
    # 交错选取：种子源与全网发现各占一半名额，避免某一类来源独占
    seed_pool = [c for c in candidates
                 if c["source"]["submitted_by"] == "crawler"]
    disc_pool = [c for c in candidates
                 if c["source"]["submitted_by"] == "discovered"]
    interleaved = []
    for i in range(max(len(seed_pool), len(disc_pool))):
        if i < len(seed_pool):
            interleaved.append(seed_pool[i])
        if i < len(disc_pool):
            interleaved.append(disc_pool[i])
    candidates = interleaved[:MAX_NEW]

    accepted = []
    if candidates:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futures = {ex.submit(check.check_one, c): c for c in candidates}
            for fut in as_completed(futures):
                c = futures[fut]
                try:
                    r = fut.result()
                except Exception as exc:  # noqa: BLE001
                    print("  [WARN] 检测异常 %s: %s" % (c["name"], str(exc)[:80]))
                    continue
                if r["status"] in ("reachable", "restricted"):
                    v = c["verification"]
                    v["status"] = "active" if r["status"] == "reachable" else "caution"
                    v["notes"] = (("[%s] " % r["note"]) if r.get("note") else "") + \
                                 ("自动检测通过 (HTTP %s, %dms)" % (r["http_status"], r["response_ms"])
                                  if r["status"] == "reachable" else "需验证 (HTTP %s)" % r["http_status"])
                    v["needs_verification"] = bool(r.get("needs_verification"))
                    accepted.append((c, r))
                    print("  [ADD] %-24s %s" % (c["name"], r["status"]))
                else:
                    print("  [SKIP] %-24s %s (%s)" % (c["name"], r["status"], r.get("note") or "-"))

    # 按分类交错插入，避免新资源全堆在末尾；这里直接追加，由 publish 排序控制展示
    for c, _r in accepted:
        data["resources"].append(c)

    if accepted:
        data["updated_at"] = today
        with open(RES_PATH, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sources": SOURCES,
        "discover_enabled": ENABLE_DISCOVER,
        "discover_candidates": discovered_count,
        "source_errors": source_errors,
        "candidates": len(candidates),
        "added": len(accepted),
        "by_origin": {
            "discovered": sum(1 for c, _ in accepted
                              if c["source"]["submitted_by"] == "discovered"),
            "seed": sum(1 for c, _ in accepted
                        if c["source"]["submitted_by"] == "crawler"),
        },
        "items": [
            {"id": c["id"], "name": c["name"], "url": c["url"], "category": c["category"],
             "status": r["status"], "needs_verification": bool(r.get("needs_verification"))}
            for c, r in accepted
        ],
    }
    os.makedirs(os.path.dirname(CRAWL_REPORT), exist_ok=True)
    with open(CRAWL_REPORT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print("爬虫完成：新增 %d 条，报告 %s" % (len(accepted), CRAWL_REPORT))


if __name__ == "__main__":
    main()
