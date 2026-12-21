# link-monitor —— 自建资源检测 + 发布流程

照着 `awesome-zhuiju-free` 的机制搭的通用版：**数据驱动 → 每日自动流程（全网发现 + 爬虫 + 检测 + 淘汰）→ 生成静态导航页 → 发布**。资源内容完全由你自己定——合法网站、自建服务、订阅源都行，也可以进管理页自行增删改；新加的内容会自动纳入检测，长期打不开的会被自动淘汰。项目只提供"检测 + 发布"的工程框架，纯标准库、零第三方依赖。

> **推荐部署方式：飞牛 NAS 服务端（方式 A）**。数据和管理员口令都留在 NAS 本地，管理页登录后一键保存即可，不推送 GitHub、浏览器全程拿不到凭据。公网展示可用 GitHub Pages 或 Cloudflare Pages；只有 Actions 静态部署才需要把更改提交到部署人自己的仓库。详见第五节。

## 一、它做了什么

```
resources/resources.json   ← 你维护的资源清单（唯一数据源）
        │
        ▼  每天定时
scripts/check.py           ← 刷新 GitHub Star → 自动算评分 → 并发检测可用性 → reports/availability.json
        │
        ▼
scripts/publish.py         ← 合并数据 + 检测结果 → index.html（静态导航页）
        │
        ▼
GitHub Pages / Cloudflare Pages / NAS 静态服务器 ← 对外发布
```

和原项目一样的设计：检测脚本纯标准库、并发请求、超时重试、状态分级（`reachable`/`restricted`/`unreachable`），报告回写 + 静态页重新生成。

## 二、目录结构

```
link-monitor/
├── resources/
│   ├── resources.json      # 资源数据（你要改的就是这个）
│   └── schema.json         # 字段结构定义
├── reports/
│   ├── availability.json   # 每日检测报告（自动生成）
│   ├── crawl.json          # 爬虫入库记录（自动生成）
│   └── discovered.json     # 全网发现候选（自动生成）
├── scripts/
│   ├── discover.py         # 全网发现（GitHub 搜索 + README 提取）
│   ├── crawler.py          # 爬虫（种子源 + 全网发现 → 检测入库）
│   ├── check.py            # 检测脚本
│   ├── publish.py          # 发布页生成脚本
│   └── set_admin_password.py  # 设置管理员口令（静态页 / 服务端）
├── server.py               # 服务端模式（NAS 部署，含登录与保存接口）
├── Dockerfile              # 容器镜像
├── docker-compose.yml      # 一键部署
├── .env.example            # 服务端配置模板（复制为 .env）
├── .github/workflows/
│   └── daily.yml           # GitHub Actions 每天 01:00 定时
├── run_daily.sh            # NAS 本地定时入口（不用容器时）
├── index.html              # 生成的静态发布页
├── admin.html              # 数据字段管理页（自动识别静态/服务端模式）
├── _headers                # Cloudflare Pages 缓存与安全响应头
└── README.md
```

## 三、资源数据格式

`resources/resources.json` 每条资源：

```json
{
  "id": "唯一英文标识",
  "name": "显示名称",
  "url": "https://...",
  "category": "online_video | video_app | tvbox_config | magnet_search | cloud_search | subscription | subtitles | player | open_source",
  "summary": "一句话简介",
  "summary_short": "短简介",
  "tags": ["标签1", "标签2"],
  "access": { "requires_login": false, "free_level": "free", "regions": ["GLOBAL"] },
  "scores": { "more": 5, "speed": 5, "clean": 5, "stable": 5, "ease": 5 },
  "risks": { "copyright": "low", "safety": "low", "privacy": "low", "payment": "low" },
  "verification": { "status": "active", "last_checked": "2026-11-25", "method": "manual", "notes": "" },
  "source": { "submitted_by": "maintainer", "added_at": "2026-11-25" },
  "github": { "full_name": "owner/repo" },
  "featured": true,
  "enabled": true
}
```

- `enabled: false` 的资源不参与检测和发布（相当于原项目的失效停用）
- `category` 的中文名在 `publish.py` 顶部的 `CATEGORY_NAMES` 里改
- 只填必填字段（`id` / `name` / `url` / `category`）也能跑；其余字段可后补

## 四、自动评分（GitHub Star）

新增开源项目**不用手填 `scores`**：只要填 `github.full_name`，每天检测时脚本会：

1. 调 GitHub API 拉取最新 `stargazers_count` 和 `pushed_at`，写回 `github` 字段
2. 按 Star 数自动计算 1–5 分，写入 `scores` 的五个维度，并标记 `scores_source: "github-stars"`

换算公式（对数映射，保留 1 位小数）：

```
score = clamp(2.0 + log10(stars + 1) * 0.75, 1, 5)
```

| Star 数 | 0 | 100 | 1k | 10k | 100k+ |
|---|---|---|---|---|---|
| 分数 | 2.0 | 3.5 | 4.3 | 5.0 | 5.0 |

- 非 GitHub 资源（字幕站、播放器官网等）保留原有手填 `scores`
- 想强制保留自己的评分：给该资源加 `"scores_locked": true`，脚本会跳过并标记 `scores_source: "manual"`
- 发布页评分行会显示 `Star 自动` 小标记，方便区分自动 / 手填

## 五、部署方式（推荐 NAS 服务端）

三种方式可以单用，也可以组合：**NAS 管后台，Pages 管展示**。

| | 方式 A：NAS 服务端 | 方式 B：GitHub Actions | 方式 C：NAS 纯静态 |
|---|---|---|---|
| 管理页鉴权 | **服务端**，无法绕过 | 浏览器端，懂技术可绕 | 无 |
| 保存目标 | **只写 NAS 本地**，不推 GitHub | 提交到部署人自己的仓库 | 手动改文件 |
| GitHub Token | 不需要 | 需在页面填写，等于公开 | — |
| 访问范围 | 内网（可穿透/反代） | 公网所有人 | 内网 |
| 运维成本 | 一个容器 | 零 | 一条 cron |
| 适合 | **自己维护资源（推荐）** | 给别人看的展示页 | 临时试用 |

### 方式 A：飞牛 NAS 服务端

数据和口令都留在 NAS 本地：管理页保存时只写 `resources.json` 并重新生成 `index.html`，**不会推送 GitHub**。浏览器只拿到一个登录 Cookie。

```bash
# 1. 目录放到 NAS（直接复制项目文件即可，不需要 Git 仓库）
cd /vol1/1000/docker
cp -r /path/to/link-monitor .

# 2. 生成管理员口令（只写哈希，不存明文）
cd link-monitor
python3 scripts/set_admin_password.py --target env --password '你的密码'

# 3. 启动
docker compose up -d
```

打开 `http://<NAS_IP>:8801/` 就是导航页，`/admin.html` 是管理页，登录后加完字段直接点「保存到 NAS」即可——**不需要填任何 Token，也不会提交到仓库**。

想让首页也每天自动检测，加一条 cron：

```bash
# 每天 08:30 在容器内跑检测 + 重新生成页面
30 8 * * * docker exec link-monitor /bin/sh -c "cd /app && python3 scripts/check.py && python3 scripts/publish.py" >> /vol1/1000/docker/link-monitor/reports/cron.log 2>&1
```

`.env` 关键项：

| 变量 | 说明 |
|---|---|
| `PORT` / `HOST` | 监听地址，默认 `8801` / `0.0.0.0` |
| `ADMIN_USER` / `ADMIN_PASS_HASH` | 管理员账号；口令用上面的脚本生成，只存 PBKDF2 哈希 |
| `SESSION_HOURS` | 登录有效期，默认 12 小时 |
| `PUBLISH_ON_SAVE` | 保存后是否立即重生成 `index.html`，默认 1 |
| `PROTECT_ALL` | 1 = 首页也要登录；0 = 首页公开、仅管理页需登录（推荐） |
| `COOKIE_SECURE` | 前面挂了 HTTPS 反代时设为 1 |

**安全设计**：登录状态是 HttpOnly Cookie，脚本无法读取；连续输错 5 次锁 60 秒；密码用 `hmac.compare_digest` 常数时间比较；静态文件有路径穿越防护；`/api/save` 会校验 id 唯一、地址协议、必填字段。`.env` 已在 `.gitignore` 里，不会被提交。

### 方式 B：GitHub Actions + Pages（公网展示）

1. 把整个目录推到一个 GitHub 仓库
2. Settings → Pages → Source 选 `main` 分支根目录
3. Workflow 已配置每天 UTC 01:00（北京时间 09:00）自动跑：检测 → 生成 → 提交 → 发布
4. 也可以随时在 Actions 页面手动点 `Run workflow`

访问地址：`https://<用户名>.github.io/<仓库名>/`

> 这种方式下 `/admin.html` 会退化为前端校验模式（页面里只有口令哈希，保存需要手填 PAT 把更改提交到**部署人自己的仓库**）。只有这种部署方式才需要推仓库；适合"给别人看"，不适合当自己的后台。

### 方式 B+：Cloudflare Pages（公网展示）

想用 Cloudflare 的全球 CDN，直接用 Pages 接同一个 GitHub 仓库即可，Actions 不用改：

1. Cloudflare 控制台 → **Workers & Pages** → **Create** → **Pages** → **Connect to Git**，选择 `nbqcw123/link-monitor`。
2. 构建设置：Framework preset = **None**；Build command **留空**；Build output directory = **`.`**（仓库根目录）。
3. 部署后得到 `https://<项目>.pages.dev`；在 **Custom domains** 绑定自己的域名，HTTPS 自动配置。
4. 仓库根目录的 `_headers` 已让 `index.html` 不缓存旧状态，并加了基础安全响应头。

Actions 每次把新 `index.html` 推到 `main`，Pages 会自动重新部署。GitHub Pages 可先保留，两个地址并存。

### 方式 C：NAS 纯静态（不推荐）

1. 把目录放到 NAS，例如 `/vol1/1000/docker/link-monitor`
2. 加 crontab：

```bash
# 每天 08:30 执行
30 8 * * * /bin/bash /vol1/1000/docker/link-monitor/run_daily.sh >> /vol1/1000/docker/link-monitor/reports/cron.log 2>&1
```

3. 用 NAS 自带的 Web 服务器指到该目录，或 `python3 -m http.server 8899`

> 没有服务端鉴权，管理页的口令只是前端遮挡。仅建议在完全可信的内网临时使用。

## 六、可调参数（检测脚本）


| 变量 | 默认 | 说明 |
|---|---|---|
| `CHECK_TIMEOUT` | 12 | 单个请求超时秒数 |
| `CHECK_WORKERS` | 6 | 并发线程数 |
| `CHECK_RETRIES` | 2 | 失败重试次数 |
| `GH_TIMEOUT` | 10 | GitHub API 请求超时秒数 |
| `GH_WORKERS` | 4 | GitHub API 并发数 |
| `GITHUB_TOKEN` | 空 | 发现脚本全网搜索 + 检测脚本拉 Star 元数据用；Actions 自动注入，NAS 服务端不再需要 |
| `SKIP_AVAILABILITY` | 0 | 设为 `1` 时只刷新 Star / 评分，不跑可用性检测，适合本地调试 |
| `MAX_FAIL_STREAK` | 5 | 连续多少天无法访问后自动删除该资源 |

### 每日自动流程（全网发现 + 爬虫 + 检测 + 淘汰）

GitHub Actions 每天北京时间 09:00 依次执行：

1. **全网发现**（`scripts/discover.py`）：按 10 个分类的关键词调用 GitHub 仓库搜索 API（**全网搜索，不限于任何单一上游**），从命中仓库的 homepage 与 README 中提取真实站点链接；经域名黑名单（CDN/徽章/示例站）、内容安全黑名单（政治/成人/博彩/恶意）与低星仓库过滤后，输出 `reports/discovered.json`。发现只产出候选，不直接入库。
2. **爬虫补新**（`scripts/crawler.py`）：合并「种子源」与「全网发现」两类来源，按 URL 归一化去重并交错分配名额；候选逐个实测，只有能打开的才按原分类入库。种子源记为 `crawler`，全网发现记为 `discovered`。
3. **检测与淘汰**（`scripts/check.py`）：检测全部资源、刷新 Star 评分；识别 cdndefend / Cloudflare 等 WAF 挑战页（含非标准状态码 850/521/523 与 HTML 数字实体验证码页），简单 JS 质询会自动求解后重试；中文域名自动编码；检测端网络异常记为「待复核」不参与淘汰。只有连续 5 天明确判定为「无法访问」（如域名解析失败、持续 4xx/5xx 且无挑战特征）的资源才自动删除。
4. **发布**（`scripts/publish.py`）：重新生成页面，打不开的资源排到各分类末尾。

相关参数：
- 全网发现：`DISCOVER_PER_QUERY`（每关键词取前 N 个仓库，默认 8）、`DISCOVER_MIN_STARS`（最低星数，默认 3）、`DISCOVER_MAX_PER_CAT`（每类最多候选，默认 8）、`DISCOVER_LINKS_PER_REPO`（每仓库最多提取链接数，默认 4）、`DISCOVER_DELAY`（请求间隔，默认 0.6 秒）、`GITHUB_TOKEN`（提高搜索 API 配额，Actions 自动注入）。
- 爬虫：`CRAWL_SOURCES`（逗号分隔的种子源，默认上游 `awesome-zhuiju-free`）、`CRAWL_DISCOVER`（是否读取全网发现结果，默认 1）、`CRAWL_MAX_NEW`（每天最多新增 10 条）、`CRAWL_WORKERS`、`CRAWL_TIMEOUT`、`CRAWL_PROXY`（可选代理）。

发现明细见 `reports/discovered.json`，入库明细见 `reports/crawl.json`。若要关闭全网发现、只保留种子源，把 `CRAWL_DISCOVER` 设为 `0`，或删除/清空 `reports/discovered.json`。

## 七、状态说明

发布页上每个资源卡片会显示检测状态和响应时间：
- **可访问**（绿）：HTTP 2xx/3xx，或成功通过 WAF 挑战后拿到真实页面
- **访问受限 / 需验证**（黄）：401/403/405/429、Cloudflare/CDN 挑战页、非标准状态码（850/521/523）、HTML 数字实体验证码页、跳转登录页、证书异常、检测端网络异常待复核——这些都说明站点还在或原因不明，**不会**被当成打不开或计入淘汰
- **无法访问**（红）：域名解析失败、持续 4xx/5xx 且无挑战特征（如空 404）；连续 5 天如此会被自动删除
- 打不开的资源会排到所属分类的最末尾
- 页脚检测时间按**北京时间**显示

## 八、和原项目的差异

| 项 | 原项目 | 本方案 |
|---|---|---|
| 检测脚本 | Node.js `.mjs` | Python（零依赖） |
| 运行时 | GitHub Actions | GitHub Actions 或 NAS cron |
| 发布 | Typecho 站点 | GitHub Pages / 任意静态服务器 |
| 数据字段 | 20+（含评分/风险/验证） | 采用源站完整字段结构，20+ |
| 评分来源 | 人工维护 | GitHub Star 自动计算（可锁定手填） |
| 管理页鉴权 | 无 | 静态哈希 → 或 NAS 服务端鉴权（推荐） |
| 保存资源 | 手改文件 | 网页增删，一键保存（NAS 存本地 / Actions 推仓库） |
| 资源内容 | 影视站导航 | 由你自行填充合法来源 |

## 九、合规提示

本框架只做"链接可用性检测 + 静态展示"，不提供任何资源内容。请只填入你有权使用或公开的合法链接，通过正规渠道获取内容。

## 十、网页管理数据（管理员口令）

访问 `/admin.html` 可在线增删资源字段：只填 **名称 / 地址 / 类型**，保存时按源站完整字段结构写入 `resources/resources.json`。

页面会**自动识别运行环境**：

| 运行在 | 模式 | 登录校验 | 保存方式 |
|---|---|---|---|
| NAS（`server.py` / Docker） | 服务端 | `/api/login`，HttpOnly Cookie | 一键写入 NAS 本地，**不推送 GitHub、不填 Token** |
| GitHub Pages | 静态 | 页面内 PBKDF2 哈希比对 | 需手填 PAT 提交到部署人自己的仓库，或下载 JSON 手动替换 |

**设置口令**

```bash
python3 scripts/set_admin_password.py --target env --password '你的密码'   # NAS 服务端（写 .env）
python3 scripts/set_admin_password.py --password '你的密码'                # 静态页（写 admin.html）
python3 scripts/set_admin_password.py --target both --password '你的密码'  # 两边都改
python3 scripts/set_admin_password.py --print-only                        # 只看配置，不改文件
```

两种方式都只保存 PBKDF2-SHA256 的盐与派生值，**不存明文密码**。默认用户名 `admin`。

**保存方式对比**

| 方式 | 说明 |
|---|---|
| 保存到 NAS（服务端模式） | 后端只写 NAS 本地的 `resources.json`，并重生成 `index.html`；**不推送 GitHub** |
| 保存到仓库（静态 / GitHub Actions 模式） | 手填 PAT 调 Contents API，提交到部署人自己的仓库，随后触发 Actions 自动检测发布；Token 存本机 `localStorage` |
| 下载 JSON | 下载完整 `resources.json`，手动替换到 `resources/` |
| 复制 JSON | 复制到剪贴板 |

> 静态模式的口令校验跑在浏览器里，能挡住随手访问，但**挡不住懂技术的人**——他们可以改 JS 直接调接口。真正的写权限在 PAT 上，所以静态模式务必用细粒度、仅本仓库可写的 token。想要真正安全的鉴权，用第五节的 NAS 服务端模式。

## 十一、更新记录

### 2026-12-21

- 修复 WAF 误判：cdndefend 的非标准状态码 850 会返回 JS 质询页，脚本现在自动求解 Cookie 并重试，拿到真实状态；Cloudflare 521/523 与 HTML 数字实体形式的验证码页统一归为「需验证」。
- 中文域名/路径自动做 IDNA 编码；请求改用浏览器 UA；域名解析失败判为「无法访问」，检测端网络异常改为「待复核」，不再误触发连续失败自动删除。
- 清理资源描述中的「可访问」「可访问需梯子」等状态文案，状态只由卡片下方标签显示。
- 页脚检测时间从 UTC 改为北京时间。
- 新增 Cloudflare Pages 部署说明与 `_headers` 缓存配置。

以上改动均已推送到 GitHub 仓库，并由 GitHub Actions 重新检测、生成和发布。

## 赞赏

如果这个项目对你有帮助，欢迎赞赏（赞赏码来自 [mytv-android](https://github.com/yaoxieyoulei/mytv-android)）：

![赞赏码](https://raw.githubusercontent.com/yaoxieyoulei/mytv-android/master/screenshots/mm_reward_qrcode.png)

