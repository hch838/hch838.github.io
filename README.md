# Tasker 全家桶自动同步

每 2 小时探测开发者的发布目录（UTC 偶数小时 :17），发现变化就把需要的 4 个 APK 取出来传到 Cloudflare R2，并更新两个页面。

- 下载页：`https://273150.xyz/dl/`
- 仓库：`hch838/hch838.github.io`（**master** 分支，不是 main）
- R2 桶：`dl273150`，对外域名 `dl.273150.xyz`

## 同步哪 4 个

配置在 `scripts/targets.json`，改这个文件就能增删条目，代码不用动。

| slug | 匹配规则（正则） | 当前命中 | R2 对象名 | 说明 |
|---|---|---|---|---|
| `appfactory` | `^AppFactory.*\.apk$` | `AppFactory.apk` | `AppFactory.latest.apk` | 应用工厂 |
| `trial` | `^Tasker\..*\.Trial\.apk$` | `Tasker.35.Trial.apk` | `Tasker.Trial.latest.apk` | 试用版 |
| `store` | `^Tasker\.(?!.*\.(Trial\|Direct)\.apk$).*\.apk$` | `Tasker.35.apk` | `Tasker.Store.latest.apk` | 商店版（Play） |
| `direct` | `^Tasker\..*\.Direct\.apk$` | `Tasker.28.Direct.apk` | `Tasker.latest.apk` | 直购版 |

文件名里的版本号会随发布变化（`Tasker.35` → `Tasker.36`），所以不用固定文件名，而是用正则匹配；目录里同名历史版本会同时存在（`Tasker.34` 和 `Tasker.35` 并存），命中多个时取**版本号最高**的那个。

直购版**沿用了老的对象名 `Tasker.latest.apk`**，所以以前收藏的链接不用改。

## 数据来源

开发者的发布目录是一个 Dropbox 共享文件夹（37 个文件，共约 489 MB，含 AutoApps 全套插件和 `Tasker.4.9u5`/`5.1`/`34` 等历史版本）：

```
https://www.dropbox.com/scl/fo/z1p8lmtbpxgy8l7n2clvi/AMfpyxE25V0QH6bgLUSdK04?rlkey=...&dl=0
```

**不再下整个目录的 zip。** 现在借网页版自己用的接口，一次 POST 就能拿到完整清单：

```
GET  文件夹页 → cookie 里的 t 就是 CSRF token（值同 __Host-js_csrf）
POST https://www.dropbox.com/list_shared_link_folder_entries
     is_xhr=true&t=<t>&link_key=<link_key>&link_type=c
     &secure_hash=<secure_hash>&sub_path=&rlkey=<rlkey>
  →  entries[{filename, bytes, revision_id, ts, href, file_id}]
      has_more_entries / next_request_voucher（后端页大小固定 30，按 voucher 翻页）
```

拿到 `href` 把 `dl=0` 换成 `dl=1` 就是单文件直链，所以**只下真正需要的那几个文件**。清单请求本身只有几十 KB，两页就完事。

**仍然不需要 Dropbox API、app key 或任何 Dropbox 凭证。**

## 变更检测

清单里每个文件都带 `revision_id` 和 `bytes`：

- `revision_id` 是 Dropbox 的文件修订号，内容一变就变（覆盖上传同内容也会变）
- 两者都没变 → 这一轮什么都不下，整个动作只有一次页面 GET + 两次 POST，约 8 秒
- 有一个变了 → 只下这一个文件（40~70 MB），不是整个目录

比对记录存在 `.sync-state.json`：

```json
{
  "source_url": "https://www.dropbox.com/scl/fo/...",
  "synced_at": "...",
  "files": {
    "direct": { "revision_id": "661bc6aa9594100e97e4d", "bytes": 50227527,
                "sha256": "...", "size": 50227527, "version": "6.8.1-beta",
                "mtime": "2026-12-03 23:26", "filename": "Tasker-6.8.1-beta-20261203_2326.apk",
                "synced_at": "..." }
  }
}
```

下载后再算 `sha256`，**只上传内容真正变了的对象**；内容没变（只是重新上传了一遍）就保留原来的下载文件名，不重新传 R2。

## 执行流程

```
List folder entries  → 一次 POST（+翻页）拿清单，约 8 秒
Check targets        → 按 targets.json 正则挑 4 个，比 revision_id/bytes，全没变就结束
Fetch changed APKs   → 只下变了的那几个（单文件直链），算 sha256 / versionName
Upload changed to R2 → 只传 sha256 变化的，写 Content-Disposition
Verify public URLs   → 4 个公开地址有一个不是 200 就中断
Update pages & state → 改 dl/index.html + Tasker/index.html + 写 state + 一次 commit
```

任何一步失败都会中断，不会发布指向坏链接的页面。

## 文件名

下载时通过 `Content-Disposition` 还原成 `<前缀>-<版本号>-<文件原始修改时间>.apk`，例如：

```
Tasker-6.8.1-beta-20261203_1530.apk
AppFactory-6.8.1-beta-20261203_1528.apk
```

版本号取自 APK 内 `AndroidManifest.xml` 的 `versionName`（`scripts/axml.py`，纯标准库解析二进制 AXML）；时间取 Dropbox 清单里该文件的 `ts`（服务器端修改时间，转 Asia/Shanghai），不是同步时间。取不到版本号时退化为 `<前缀>-<时间>.apk`。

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
| cron | `17 */2 * * *`（UTC，每 2 小时，:17 触发） |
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
| `Tasker/index.html` | 导航列表里对应条目的 href 与文字 | `id="latest-<slug>"`（文字格式见下） |

导航页文字按 `targets.json` 的 `nav_role` / `nav_date` 拼：`<前缀>_<版本>` + 可选 `_<角色>` + 可选 `（<日期>更新）`。当前只有直购版带日期，AppFactory 不带角色。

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

**Dropbox 会把流量过大的共享链接临时禁用。** 症状：文件夹页标题变成 `Dropbox - Link Temporarily Disabled`，清单接口返回 404（HTML）。这不是代码问题，`dbx.py list` 会识别出来并打 `::warning::`，整轮跳过（绿色，不刷失败邮件），链接恢复后自动继续同步，无需人工处理。2026-12-14 16:17 UTC 起出现过一次，已同步到的最新版仍是 12-10 的 6.8.2-beta。

**用的是 Dropbox 网页版的内部接口，不是公开 API。** `list_shared_link_folder_entries` 没有文档、随时可能改字段或加校验。真挂了会在 `List folder entries` / `Check targets` 步骤里直接报错（拿不到 token、返回非 JSON、`error` 字段），不会静默错发。备选方案是建 Dropbox app 拿 refresh token 走官方 API。

**首次同步（或 state 丢失）会把 4 个文件全部重下一遍**，约 213 MB；之后只有内容变化才下，通常一轮只下 1 个。

**`Tasker.35` 与 `Tasker.35.Trial.apk` 只差 41 字节。** 两个包内容不同（`sha256` 不同），大小接近是正常的，不是拿错文件。

**4 个包的 `versionName` 目前都是 `6.8.1-beta`**，包括 AppFactory（包名 `net.dinglisch.android.appfactory`）。这是开发者同一批构建统一打版本的结果，不是解析错。

**Pages 构建会间歇性 `errored`。** 连续提交时前面的构建被后来的取代并标记 failure，这类记录 `duration` 为 0，不是真失败。判断站点健康看 `pages.status == built`，别看构建历史里有没有红叉。仓库里有 453MB 静态文件，已提交 `.nojekyll` 跳过 Jekyll；单次构建约 50 秒。若卡在 `building`，手动触发：`POST /repos/hch838/hch838.github.io/pages/builds`。

**Cloudflare 会拦 Python 默认 UA。** `Python-urllib/3.x` 访问 `dl.273150.xyz` 返回 403（error 1010），浏览器、curl、wget、aria2 均正常。

**别开 R2 versioning。** 开了之后每次覆盖都保留旧对象，存储会像 git 历史一样累积。当前未开启。

**GitHub 自带的 schedule 不可靠。** 2026-11-09 ~ 12-04 实测：（当时设定 96 次/天）24 天只跑了 74 次，平均 7.9 小时一次，最坏间隔 25.8 小时，丢弃率 96.8%。现在频率已降到 2 小时一次，定时职责由 Cloudflare Worker 承担，GitHub 侧 `schedule` 只作兜底。

## 免费额度

R2 每月 10 GB-month 存储、100 万次 Class A、1000 万次 Class B，**出站流量永久免费**。当前 4 个对象合计约 218 MB，占免费额度 2.1%。

## 本地目录

```
dropbox-to-github/
├── .github/workflows/sync.yml
├── dl/index.html              # 下载页模板（4 个条目）
├── Tasker/index.html          # 导航页（4 个 latest-<slug> 条目）
├── worker/cron.js             # Cloudflare Worker 定时闹钟
├── scripts/
│   ├── targets.json           # 同步哪些文件（正则），加条目改这里
│   ├── dbx.py                 # 列清单 / 挑目标 / 只下变化的文件
│   └── axml.py                # 纯标准库读 APK versionName
└── README.md
```
