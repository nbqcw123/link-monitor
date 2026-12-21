#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资源可用性检测：并发请求 + 超时重试 + 状态分级，输出 reports/availability.json。
纯 Python 标准库，零依赖。逻辑仿照 awesome-zhuiju-free 的 check-availability.mjs。
"""
import os
import json
import math
import re
import ssl
import html
import socket
import hashlib
import time
import urllib.request
import urllib.error
from urllib.parse import urlsplit, urlunsplit, quote
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES_PATH = os.path.join(ROOT, "resources", "resources.json")
REPORT_PATH = os.path.join(ROOT, "reports", "availability.json")

TIMEOUT = float(os.getenv("CHECK_TIMEOUT", "12"))
WORKERS = int(os.getenv("CHECK_WORKERS", "6"))
RETRIES = int(os.getenv("CHECK_RETRIES", "2"))
# 用常见浏览器 UA，降低被站点当成机器人直接拦截的概率
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
GH_TIMEOUT = float(os.getenv("GH_TIMEOUT", "10"))
GH_WORKERS = int(os.getenv("GH_WORKERS", "4"))
SKIP_AVAILABILITY = os.getenv("SKIP_AVAILABILITY") == "1"
# 本机缺 CA 证书时可设 1 跳过校验（GitHub Actions 无需设置）
SSL_NO_VERIFY = os.getenv("SSL_NO_VERIFY") == "1"
SSL_CTX = ssl._create_unverified_context() if SSL_NO_VERIFY else None
SCORE_KEYS = ("more", "speed", "clean", "stable", "ease")
# 连续 N 天检测为 unreachable 且无需验证，则自动从资源清单删除
MAX_FAIL_STREAK = int(os.getenv("MAX_FAIL_STREAK", "5"))


def normalize_url(url):
    """把中文域名/路径转成 urllib 可请求的 ASCII 形式，保留原始 URL 仅用于展示。"""
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return url
        host = parts.hostname.encode("idna").decode("ascii")
        port = parts.port
        netloc = host + (":%d" % port if port else "")
        path = quote(parts.path, safe="/%:@&=+$,;~!*'()")
        query = quote(parts.query, safe="/?:@&=+$,;~!*'()")
        return urlunsplit((parts.scheme, netloc, path, query, ""))
    except Exception:
        return url


def solve_cdndefend_challenge(body):
    """求解 cdndefend JS 质询，返回可放行的 Cookie；失败返回 None。"""
    if "cdndefend" not in (body or "").lower():
        return None
    m = re.search(r"['\"]([0-9A-Fa-f]{32,})['\"]", body)
    if not m:
        return None
    seed = m.group(1)
    try:
        index = int(seed[0], 16)
    except ValueError:
        return None
    name_m = re.search(r"['\"]([A-Za-z0-9_]+_cookie=)['\"]", body)
    name = (name_m.group(1) if name_m else "cdndefend_js_cookie=").rstrip("=")
    for i in range(200000):
        digest = hashlib.sha1((seed + str(i)).encode()).digest()
        if digest[index] == 0xB0 and digest[index + 1] == 0x0B:
            return {name: seed + str(i)}
    return None


def star_score(stars):
    """GitHub Star 数 -> 1~5 分（对数映射，保留 1 位小数）。
    0→2.0，100→3.5，1k→4.3，10k+→5.0。
    """
    try:
        n = int(stars)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return round(max(1.0, min(5.0, 2.0 + math.log10(n + 1) * 0.75)), 1)


def fetch_github_meta(full_name):
    """从 GitHub API 拉取仓库最新 stars / pushed_at；失败返回 None。"""
    url = "https://api.github.com/repos/%s" % full_name
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer %s" % token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=GH_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    stars = payload.get("stargazers_count")
    if stars is None:
        return None
    return {"stars": int(stars), "pushed_at": payload.get("pushed_at")}


def update_github_meta(data):
    """并发刷新所有带 github.full_name 的仓库元数据，返回成功数量。"""
    targets = [r for r in data["resources"] if (r.get("github") or {}).get("full_name")]
    if not targets:
        return 0
    updated = 0
    with ThreadPoolExecutor(max_workers=GH_WORKERS) as ex:
        futures = {ex.submit(fetch_github_meta, r["github"]["full_name"]): r for r in targets}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                meta = fut.result()
            except Exception as e:
                print("  [WARN] GitHub meta %s: %s" % (r["id"], str(e)[:100]))
                continue
            if meta:
                g = r.setdefault("github", {})
                g.update(meta)
                updated += 1
    return updated


def apply_auto_scores(data):
    """按 GitHub Star 自动计算 scores；scores_locked=true 的资源保留手填分。"""
    scored = 0
    for r in data["resources"]:
        if r.get("scores_locked"):
            r["scores_source"] = "manual"
            continue
        stars = (r.get("github") or {}).get("stars")
        value = star_score(stars)
        if value is None:
            r["scores_source"] = "manual"
            continue
        r["scores"] = {k: value for k in SCORE_KEYS}
        r["scores_source"] = "github-stars"
        scored += 1
    return scored


NEEDS_VERIFY_CODES = (401, 403, 405, 429, 451)
# 命中这些特征说明站点还活着，只是要登录/过人机验证，绝不能判为"打不开"
CHALLENGE_MARKERS = (
    "just a moment", "verifying you are human", "checking your browser",
    "verifying your browser", "browser verification", "protected by cdndefend",
    "cdndefend", "cdn defend", "anti-bot", "bot check",
    "cf-challenge", "cf-browser-verification", "challenge-platform",
    "enable javascript and cookies", "captcha", "turnstile",
    "access denied", "you have been blocked", "request rejected",
    "attention required", "web server is down", "error 521", "error 523",
    "访问验证", "人机验证", "安全检查", "滑动验证", "请开启 javascript",
    "正在验证", "验证浏览器", "请稍候", " anti bot",
    "验证码不能为空", "网站防火墙", "网站访问认证页面", "请输入验证码后继续访问",
    "security_verify_", "yunsuo",
)
# 非标准 HTTP 状态码（如 850）多见于 WAF 自定义拦截响应，不能当成站点死亡
CDN_WAF_CODES = (520, 521, 522, 523, 524, 525, 526, 527, 850)
LOGIN_MARKERS = ("sign in", "log in", "登录", "login", "身份验证")


def _read_body(resp, limit=8192):
    try:
        raw = resp.read(limit)
    except Exception:
        return ""
    ct = ((getattr(resp, "headers", None) or {}).get("Content-Type") or "").lower()
    charset = "gbk" if ("gb2312" in ct or "gbk" in ct) else "utf-8"
    # 有些 WAF 把中文提示写成 HTML 数字实体，先反转义才能识别验证码特征
    return html.unescape(raw.decode(charset, "ignore"))


def classify_response(code, final_url, body, source_url):
    """返回 (status, needs_verification, note)。需要验证一律归 restricted。

    关键：验证码/挑战页特征优先于状态码判断。部分站点（如套 WAF 的影视站）
    会用 521/523/850 等非标准状态码返回一段 JS 验证码挑战，浏览器能正常过验证，
    但状态码看着像"源站挂了"——这类必须判为需验证，不能误杀成打不开。
    """
    low = (body or "").lower()
    # 1) 验证码/挑战特征：无论状态码是多少，都说明站点活着、只是要过验证
    if any(m in low for m in CHALLENGE_MARKERS):
        return "restricted", True, "页面为验证/挑战页 (HTTP %s)" % code
    # 2) CDN/WAF 自定义状态码（Cloudflare 5xx、cdndefend 850 等）
    if code in CDN_WAF_CODES:
        return "restricted", True, "CDN/WAF 拦截 (HTTP %s)" % code
    # 3) 非标准 HTTP 状态码，通常是 WAF 质询，不是源站故障
    if code is not None and not (100 <= code < 600) and body:
        return "restricted", True, "非标准状态码，疑似 WAF 质询 (HTTP %s)" % code
    # 4) 明确的需验证状态码
    if code in NEEDS_VERIFY_CODES:
        return "restricted", True, "HTTP %s 需验证/权限" % code
    # 5) 5xx 且带 WAF 质询 Cookie/JS 跳转特征（body 很短且含 captcha 字样）
    if code is not None and code >= 500 and body and len(body) < 4000:
        if "captcha" in low or "waf" in low or "challenge" in low:
            return "restricted", True, "WAF 验证拦截 (HTTP %s)" % code
    if code is not None and 200 <= code < 400:
        if final_url and source_url and final_url.rstrip("/") != source_url.rstrip("/"):
            if any(m in low for m in LOGIN_MARKERS) and len(body or "") < 20000:
                return "restricted", True, "跳转登录/验证页"
        return "reachable", False, ""
    return "unreachable", False, ("HTTP %s" % code if code else "无响应")


def status_from_code(code):
    """兼容旧调用：仅按状态码粗分。"""
    if code in NEEDS_VERIFY_CODES:
        return "restricted"
    if code is not None and 200 <= code < 400:
        return "reachable"
    return "unreachable"


def check_one(res):
    started = time.time()
    checked_at = datetime.now(timezone.utc).isoformat()
    last_err = None
    cookies = {}
    request_url = normalize_url(res["url"])
    for attempt in range(1, max(RETRIES, 2) + 1):
        try:
            headers = {
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/json,*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
            if cookies:
                headers["Cookie"] = "; ".join("%s=%s" % kv for kv in cookies.items())
            req = urllib.request.Request(request_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CTX) as resp:
                code = resp.status
                final = resp.geturl()
                body = _read_body(resp)
            status, needs_verify, note = classify_response(code, final, body, res["url"])
            if status == "unreachable" and code is not None and code >= 500 and attempt < max(RETRIES, 2):
                last_err = note
                continue
            return _result(res, status, code, final, started, checked_at, attempt,
                           needs_verify, note, None)
        except urllib.error.HTTPError as e:
            code = e.code
            body = _read_body(e)
            status, needs_verify, note = classify_response(code, e.geturl(), body, res["url"])
            # cdndefend 的 JS 质询可以在 Python 里直接求解，求解后重试拿真实状态
            if "cdndefend" in body.lower():
                solved = solve_cdndefend_challenge(body)
                if solved and attempt < max(RETRIES, 2):
                    cookies.update(solved)
                    last_err = note
                    continue
            if status != "unreachable" or attempt >= max(RETRIES, 2):
                return _result(res, status, code, None, started, checked_at, attempt,
                               needs_verify, note, None)
            last_err = note
        except Exception as e:
            # 域名解析失败是明确的可访问性故障，不能当成检测端网络波动
            reason = getattr(e, "reason", None)
            msg = str(reason or e)
            if isinstance(reason, socket.gaierror) or any(
                k in msg for k in ("getaddrinfo failed", "Name or service not known", "[Errno -2]")
            ):
                return _result(res, "unreachable", None, None, started, checked_at, attempt,
                               False, "域名解析失败", msg[:120])
            # urllib 常把 ssl.SSLError 包在 URLError 里，证书问题不代表站点打不开
            if isinstance(reason, ssl.SSLError) or isinstance(e, ssl.SSLError):
                return _result(res, "restricted", None, None, started, checked_at, attempt,
                               True, "证书异常，需人工确认", str(reason or e)[:120])
            last_err = str(e)
    # 超时、DNS 失败、代理异常可能是检测端网络问题，不能据此判定站点死亡；
    # 归为需复核，避免误报并防止连续失败自动删除。
    return _result(res, "restricted", None, None, started, checked_at, max(RETRIES, 2),
                   True, "检测端网络异常，待复核", last_err)


def _result(res, status, code, final, started, checked_at, attempt, needs_verify, note, error):
    return {
        "resource_id": res["id"],
        "url": res["url"],
        "status": status,
        "http_status": code,
        "final_url": final,
        "response_ms": int((time.time() - started) * 1000),
        "checked_at": checked_at,
        "attempts": attempt,
        "needs_verification": needs_verify,
        "note": note,
        "error": error,
    }


def main():
    with open(RES_PATH, encoding="utf-8") as f:
        data = json.load(f)

    # 先刷新 GitHub 元数据并自动评分；即使后续可用性检测失败也不影响评分结果
    gh_updated = update_github_meta(data)
    auto_scored = apply_auto_scores(data)
    print("GitHub 元数据更新：%d 个仓库，自动评分：%d 个资源" % (gh_updated, auto_scored))

    if SKIP_AVAILABILITY:
        with open(RES_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("仅刷新评分模式：已跳过可用性检测，reports/availability.json 未改动")
        return

    targets = [r for r in data["resources"] if r.get("enabled", True)]

    results = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = {ex.submit(check_one, r): r for r in targets}
        for fut in as_completed(futures):
            results.append(fut.result())
    results.sort(key=lambda x: x["resource_id"])

    # 将检测结果回写到 resources.json 的 verification 字段（仿源站机制）
    by_id = {r["resource_id"]: r for r in results}
    today_d = datetime.now(timezone.utc).date()
    today = today_d.isoformat()
    yesterday = (today_d - timedelta(days=1)).isoformat()
    removed = []
    kept = []
    for res in data["resources"]:
        rid = res["id"]
        if rid in by_id:
            r = by_id[rid]
            v = res.setdefault("verification", {})
            if r["status"] == "reachable":
                v["status"] = "active"
                v["notes"] = "自动检测通过 (HTTP %s, %dms)" % (r["http_status"], r["response_ms"])
            elif r["status"] == "restricted":
                v["status"] = "caution"
                v["notes"] = "%s (HTTP %s)" % (r.get("note") or "访问受限", r["http_status"])
            else:
                v["status"] = "unreachable"
                v["notes"] = "无法访问 (%s)" % (r.get("note") or r.get("error") or "timeout")
            v["last_checked"] = today
            v["method"] = "auto"
            v["needs_verification"] = bool(r.get("needs_verification"))

            # 连续失败天数：同一天重复运行不重复计数，只有连续自然日才累加
            is_dead = r["status"] == "unreachable" and not r.get("needs_verification")
            if is_dead:
                last_fail = v.get("last_fail_date")
                if last_fail == today:
                    pass  # 今天已计过
                elif last_fail == yesterday:
                    v["fail_streak"] = int(v.get("fail_streak", 0)) + 1
                else:
                    v["fail_streak"] = 1
                v["last_fail_date"] = today
            else:
                v["fail_streak"] = 0
                v.pop("last_fail_date", None)

            if int(v.get("fail_streak", 0)) >= MAX_FAIL_STREAK:
                removed.append({"id": rid, "name": res.get("name"), "url": res.get("url"),
                                "fail_streak": v["fail_streak"]})
                continue
        kept.append(res)

    data["resources"] = kept
    if removed:
        print("自动淘汰：连续 %d 天无法访问，删除 %d 项" % (MAX_FAIL_STREAK, len(removed)))
        for item in removed:
            print("  [DEL] %s (%s)" % (item["name"], item["id"]))
    with open(RES_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    report = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "checker": {
            "environment": "github-actions" if os.getenv("GITHUB_ACTIONS") == "true" else "local",
            "timeout_s": TIMEOUT,
            "workers": WORKERS,
            "retries": RETRIES,
        },
        "scoring": {
            "github_meta_updated": gh_updated,
            "auto_scored": auto_scored,
            "method": "score = clamp(2.0 + log10(stars + 1) * 0.75, 1, 5)",
        },
        "summary": {
            "total": len(results),
            "reachable": sum(1 for r in results if r["status"] == "reachable"),
            "restricted": sum(1 for r in results if r["status"] == "restricted"),
            "unreachable": sum(1 for r in results if r["status"] == "unreachable"),
            "auto_removed": len(removed),
        },
        "maintenance": {
            "max_fail_streak": MAX_FAIL_STREAK,
            "removed": removed,
        },
        "results": results,
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    icon = {"reachable": "[OK]", "restricted": "[!]", "unreachable": "[X]"}
    print("检测完成：%d 个资源" % report["summary"]["total"])
    for r in results:
        detail = r["http_status"] if r["http_status"] is not None else (r["error"] or "-")
        print("  %-4s %-16s %s (%dms)" % (icon[r["status"]], r["resource_id"], detail, r["response_ms"]))
    print("报告：%s" % REPORT_PATH)


if __name__ == "__main__":
    main()
