# Tasker 全家桶自动同步

每 15 分钟探测开发者的发布目录，发现变化就把需要的 4 个 APK 取出来传到 Cloudflare R2，并更新两个页面。

- 下载页：`https://273150.xyz/dl/`
- 仓库：`hch838/hch838.github.io`（**master** 分支，不是 main）
- R2 桶：`dl273150`，对外域名 `dl.273150.xyz`

## 同步哪 4 个

配置在 `scripts/targets.json`，改这个文件就能增删条目，代码不用动。

| slug | 目录里的文件名 | R2 对象名 | 说明 |
|---|---|---|---|
| `appfactory` | `AppFactory.apk` | `AppFactory.latest.apk` | 应用工厂 |
| `trial` | `Tasker.35.Trial.apk` | `Tasker.Trial.latest.apk` | 试用版 |
| `store` | `Tasker.35.apk` | `Tasker.Store.latest.apk` | 商店版（Play） |
| `direct` | `Tasker.28.Direct.apk` | `Tasker.latest.apk` | 直购版 |

直购版**沿用了老的对象名 `Tasker.latest.apk`**，所以以前收藏的链接不用改。

## 数据来源

开发者的发布目录是一个 Dropbox 共享文件夹：

```
https://www.dropbox.com/scl/fo/z1p8lmtbpxgy8l7n2clvi/AMfpyxE25V0QH6bgLUSdK04?rlkey=...&dl=1
```

加 `dl=1` 会得到整个目录的 zip，**约 2.38 GB、83 个条目**（含 AutoApps 全套插件和 `Archive/` 历史版本）。里面确实有我们要的 4 个文件，代价是必须整包处理，见「变更检测」。

**不需要 Dropbox API 和任何 Dropbox 凭证。**

## 变更检测

能用的信号只有 zip 的 `Content-Length`：

- zip 直链**没有 ETag / Last-Modified**（是动态打包出来的）
- zip 直链**不支持 Range**：带 `Range` 头请求会直接返回一张 283 KB 的 HTML 页面，不给 zip
- 文件夹页面是 React 空壳，HTML 里没有任何文件清单，抓不到 `content_hash`

好在目录里任何一个文件变动都会改变 zip 总长度。所以每轮只发一个 HEAD（几 KB），长度没变就结束；变了才去下那 2.38 GB，再从里面抽 4 个目标文件。

比对记录存在 `.sync-state.json`：

```json
{
  "zip_length": "2384972267",
  "synced_at": "...",
  "files": {
    "direct": { "sha256": "...", "size": 50227527, "version": "6.8.1-beta",
                "mtime": "2026-12-03 15:30", "filename": "Tasker-6.8.1-beta-20261203_1530.apk",
                "synced_at": "..." }
  }
}
```

拿到 zip 后逐个比 `sha256`，**只上传内容真正变了的对象**；没变的保留原来的下载文件名，不重新上传。

## 执行流程

```
Probe zip size              → HEAD 拿 Content-Length
Decide whether to download  → 与 state 比对；无变化直接结束（约 15 秒）
Download folder zip         → 下载 2.38 GB，用 zipfile 校验完整性
Extract target APKs         → 按 targets.json 抽 4 个，算 sha256 / versionName / 原始 mtime
Upload changed to R2        → 只传 sha256 变化的，写 Content-Disposition
Verify public URLs          → 4 个公开地址有一个不是 200 就中断
Update pages & state        → 改 dl/index.html + Tasker/index.html + 写 state + 一次 commit
```

任何一步失败都会中断，不会发布指向坏链接的页面。

## 文件名

下载时通过 `Content-Disposition` 还原成 `<前缀>-<版本号>-<文件原始修改时间>.apk`，例如：

```
Tasker-6.8.1-beta-20261203_1530.apk
AppFactory-6.8.1-beta-20261203_1528.apk
```

版本号取自 APK 内 `AndroidManifest.xml` 的 `versionName`（`scripts/axml.py`，纯标准库解析二进制 AXML）；时间取 zip 条目里该文件自己的修改时间，不是同步时间。取不到版本号时退化为 `<前缀>-<时间>.apk`。

## 定时触发（Cloudflare Worker）

GitHub 自带 cron 太不可靠（见「已知问题」），定时职责交给 Cloudflare Worker：

```
Cloudflare Cron（UTC :05 :20 :35 :50）
   ↓
Worker  tasker-sync-cron   一行 fetch，带 secret 里的 PAT
   ↓
POST /repos/hch838/hch838.github.io/actions/workflows/sync.yml/dispatches
   ↓
GitHub Actions 照常干活
```

| 项 | 值 |
|---|---|
| 脚本 | `worker/cron.js`（module worker，`main_module = cron.js`） |
| 名称 | `tasker-sync-cron` |
| cron | `5,20,35,50 * * * *`（UTC，每 15 分钟） |
| 地址 | `https://tasker-sync-cron.hch838.workers.dev` |
| 手动触发 | `GET /run?k=<RUN_KEY>`，成功返回 `{"ok":true,"status":204}` |
| Secret | `GH_TOKEN`（GitHub PAT）、`RUN_KEY`（手动触发口令） |
| 日志 | Dashboard → Workers & Pages → tasker-sync-cron → Logs，已开 observability |

两个坑：

- 改 cron 的接口**请求体必须是数组** `[{"cron":"..."}]`，用文档里的 `{"crons":[...]}` 会返回 `10026 Could not parse request body`。
- 部署后第一次 cron 有可能不触发（子域/部署状态刷新中），改完 `subdomain` 设置后重新观察一轮即可。

GitHub PAT 直接用现有的 classic token（`repo` 全权）。若想收窄，换成只含 `hch838/hch838.github.io` + `Actions: Read and write` 的 fine-grained token，更新 secret 即可，代码不用动。

## 两个页面一起改

都用 `id` 定位，按 `targets.json` 里的 `slug` 拼出来，加条目不用改代码：

| 文件 | 改什么 | 定位方式 |
|---|---|---|
| `dl/index.html` | 版本、大小、更新时间、文件名、下载链接 | `id="ver-<slug>"` / `id="size-<slug>"` / `id="time-<slug>"` / `id="name-<slug>"` / `id="dl-<slug>"` |
| `Tasker/index.html` | 导航列表里对应条目的 href 与文字 | `id="latest-<slug>"` |

链接统一带 `?v=<sha256 前 8 位>`，每次内容变化都是新 URL，绕开任何一层缓存。

**改这两个页面时不要把 `id` 弄丢**，丢了那一条就停在旧版本不再更新（工作流照常成功，只是没改到）。

## 仓库 Secrets

| Secret | 用途 |
|---|---|
| `R2_ACCESS_KEY_ID` | R2 API Token 的 Access Key |
| `R2_SECRET_ACCESS_KEY` | R2 API Token 的 Secret |

token 名 `github-actions`，权限 Object Read & Write，限定桶 `dl273150`。

## Cloudflare 侧

| 项 | 值 |
|---|---|
| 账户 ID | `9c41c820ae166ca1726efc6ffeb42da5` |
| 桶 | `dl273150`（WNAM，Standard） |
| 自定义域名 | `dl.273150.xyz`，证书 active |
| Endpoint | `https://9c41c820ae166ca1726efc6ffeb42da5.r2.cloudflarestorage.com` |
| 主站 | `273150.xyz` 8 条记录已设置灰云，直连 GitHub Pages |

4 个对象都固定 key、覆盖写，不累积。因为 key 固定，Cloudflare 边缘缓存可能回旧响应，所以页面链接都带 `?v=` 版本参数。

## 已知问题

**每次真更新都要下 2.38 GB。** 目录是整个 AutoApps 发行目录，没法只要其中几个文件。实测下载约 24 秒（runner 带宽好），但流量跑得多。若开发者更新频繁，可以考虑改用 Dropbox API（需要建 app + refresh token），那样能按文件读 `content_hash`，只下变化的文件。

**zip 总长度不变就查不出变化。** 理论上同尺寸重建会漏掉，实际极罕见（版本号/签名变化几乎必然改大小）。需要时可以手动 `workflow_dispatch` 强制跑，或改 `Decide` 步骤让它定期强刷。

**4 个包的 `versionName` 目前都是 `6.8.1-beta`**，包括 AppFactory（包名 `net.dinglisch.android.appfactory`）。这是开发者同一批构建统一打版本的结果，不是解析错。

**Pages 构建会间歇性 `errored`。** 连续提交时前面的构建被后来的取代并标记 failure，这类记录 `duration` 为 0，不是真失败。判断站点健康看 `pages.status == built`，别看构建历史里有没有红叉。仓库里有 453MB 静态文件，已提交 `.nojekyll` 跳过 Jekyll；单次构建约 50 秒。若卡在 `building`，手动触发：`POST /repos/hch838/hch838.github.io/pages/builds`。

**Cloudflare 会拦 Python 默认 UA。** `Python-urllib/3.x` 访问 `dl.273150.xyz` 返回 403（error 1010），浏览器、curl、wget、aria2 均正常。

**别开 R2 versioning。** 开了之后每次覆盖都保留旧对象，存储会像 git 历史一样累积。当前未开启。

**GitHub 自带的 schedule 不可靠。** 2026-11-09 ~ 12-04 实测：设定 96 次/天，24 天只跑了 74 次，平均 7.9 小时一次，最坏间隔 25.8 小时，丢弃率 96.8%。现在由 Cloudflare Worker 承担定时职责，GitHub 侧 `schedule` 保留作兜底。

## 免费额度

R2 每月 10 GB-month 存储、100 万次 Class A、1000 万次 Class B，**出站流量永久免费**。当前 4 个对象合计约 218 MB，占免费额度 2.1%。

## 本地目录

```
dropbox-to-github/
├── .github/workflows/sync.yml
├── dl/index.html              # 下载页模板（4 个条目）
├── worker/cron.js             # Cloudflare Worker 定时闹钟
├── scripts/
│   ├── targets.json           # 同步哪些文件，加条目改这里
│   ├── extract.py             # 从 zip 抽 4 个包，算 sha256 / 版本 / 时间
│   └── axml.py                # 纯标准库读 APK versionName
└── README.md
```
