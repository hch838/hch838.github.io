#!/usr/bin/env python3
"""
Dropbox 共享文件夹：列清单 + 只下需要的文件（不碰整个目录 zip）。

原理（借用网页版自己的接口，不需要 app key / access token）：
  1. GET 文件夹页 → cookie 里的 `t` 就是 CSRF token（值同 __Host-js_csrf）
  2. POST /list_shared_link_folder_entries（form-urlencoded, is_xhr=true）
     → entries[]：filename / bytes / revision_id / ts / href / file_id
     后端页大小固定 30，用 next_request_voucher 翻页
  3. href 把 dl=0 换成 dl=1 就是单文件直链，可以只下其中几个

子命令：
  list  <entries.json>                                       只列清单
  check <entries.json> <targets.json> <state.json> <plan.json>
                                                            匹配目标 + 判断哪些变了
                                                            有变化退出码 0，全没变退出码 10
  fetch <plan.json> <outdir>                                 只下“变了”的，写 manifest.json

环境变量：
  DBX_FOLDER_URL  文件夹分享链接（list 用）
  DBX_PROXY       可选，如 socks5h://127.0.0.1:10808（本机调试用，CI 不需要）
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0 Safari/537.36")
LIST_URL = "https://www.dropbox.com/list_shared_link_folder_entries"
CST = timezone(timedelta(hours=8))
CHUNK = 1 << 20


# ---------- 网络（统一走 curl，CI 与本机行为一致；支持 socks5 代理） ----------

def curl(args, timeout=180, text=True):
    cmd = ["curl", "-sS", "--max-time", str(timeout), "-A", UA]
    proxy = os.environ.get("DBX_PROXY")
    if proxy:
        cmd += ["--proxy", proxy]
    cmd += args
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=timeout + 30, check=False)
    except subprocess.TimeoutExpired:
        raise SystemExit("curl 超时：%s" % " ".join(args[-2:]))
    if out.returncode != 0:
        raise SystemExit("curl 失败(%d): %s" % (out.returncode, out.stderr.decode("utf-8", "replace")[:300]))
    return out.stdout.decode("utf-8", "replace") if text else out.stdout


def parse_link(url):
    u = urllib.parse.urlsplit(url)
    m = re.search(r"/scl/fo/([^/]+)/([^/]+)", u.path)
    if not m:
        raise SystemExit("链接格式不对，需要 .../scl/fo/<link_key>/<secure_hash>?rlkey=...")
    q = urllib.parse.parse_qs(u.query)
    return {
        "link_key": m.group(1),
        "secure_hash": m.group(2),
        "rlkey": (q.get("rlkey") or [""])[0],
    }


def read_token(jar):
    with open(jar, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5] in ("t", "__Host-js_csrf"):
                return parts[6].strip()
    return None


class LinkDisabled(Exception):
    """Dropbox 把共享链接临时禁用了（流量过大风控），页面标题为 Link Temporarily Disabled。"""


def list_entries(folder_url):
    info = parse_link(folder_url)
    tmpdir = tempfile.mkdtemp(prefix="dbxjar")
    jar = os.path.join(tmpdir, "cookies.txt")
    page_file = os.path.join(tmpdir, "page.html")
    try:
        # 访问文件夹页：拿 cookie 里的 t，同时看链接本身是否还活着
        curl(["-L", "-c", jar, "-o", page_file, folder_url])
        with open(page_file, encoding="utf-8", errors="replace") as f:
            page_html = f.read(200000)
        mt = re.search(r"<title>([^<]*)</title>", page_html)
        title = mt.group(1).strip() if mt else ""
        if "temporarily disabled" in title.lower():
            raise LinkDisabled(title)
        token = read_token(jar)
        if not token:
            raise SystemExit("拿不到 CSRF token（cookie 里没有 t），页面标题：%s" % (title or "（无）"))

        base = [
            ("is_xhr", "true"),
            ("t", token),
            ("link_key", info["link_key"]),
            ("link_type", "c"),
            ("secure_hash", info["secure_hash"]),
            ("sub_path", ""),
            ("rlkey", info["rlkey"]),
        ]
        headers = [
            "-H", "X-Requested-With: XMLHttpRequest",
            "-H", "Content-Type: application/x-www-form-urlencoded; charset=UTF-8",
            "-H", "Referer: " + folder_url,
            "-H", "Accept: application/json, text/javascript, */*; q=0.01",
        ]

        entries, voucher, pages = [], None, 0
        while True:
            body = list(base)
            if voucher:
                body.append(("voucher", voucher))
            args = ["-b", jar, *headers, "-X", "POST"]
            for k, v in body:
                args += ["--data-urlencode", "%s=%s" % (k, v)]
            args.append(LIST_URL)
            raw = curl(args, timeout=90)
            try:
                j = json.loads(raw)
            except Exception:
                raise SystemExit("接口返回的不是 JSON：%s" % raw[:200])
            if j.get("error"):
                raise SystemExit("接口报错: %s" % json.dumps(j["error"], ensure_ascii=False)[:300])
            page = j.get("entries") or []
            entries.extend(page)
            pages += 1
            print("  第 %d 页：%d 条（累计 %d）" % (pages, len(page), len(entries)))
            voucher = j.get("next_request_voucher")
            if not j.get("has_more_entries") or not voucher or pages >= 60:
                break
    finally:
        for p in (jar, page_file):
            try:
                os.unlink(p)
            except Exception:
                pass
        try:
            os.rmdir(tmpdir)
        except Exception:
            pass

    seen, uniq = set(), []
    for e in entries:
        key = (e.get("filename"), e.get("revision_id"))
        if key not in seen:
            seen.add(key)
            uniq.append(e)
    return uniq


# ---------- 目标匹配 ----------

def num_key(name):
    """Tasker.35.Trial.apk -> (35,)；同一目标有多个历史版本时用来挑最高的。"""
    m = re.match(r"^[A-Za-z]+\.([\d.]+)", name)
    if not m:
        return ()
    return tuple(int(x) for x in m.group(1).split(".") if x.isdigit())


def pick(target, files):
    rx = re.compile(target["match"], re.I)
    cands = [e for e in files if rx.search(e["filename"] or "")]
    if not cands:
        return None, []
    cands.sort(key=lambda e: (num_key(e["filename"]), e.get("ts") or 0), reverse=True)
    return cands[0], cands[1:]


def fmt_ts(ts):
    try:
        return datetime.fromtimestamp(int(ts), CST).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


# ---------- 子命令 ----------

def cmd_list(argv):
    if len(argv) < 2:
        raise SystemExit("用法: dbx.py list <entries.json>")
    folder_url, out = os.environ["DBX_FOLDER_URL"], argv[1]
    try:
        entries = list_entries(folder_url)
    except LinkDisabled as e:
        print("::warning::Dropbox 共享链接被临时禁用（%s），本轮跳过，等 Dropbox 自动恢复" % e)
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"url": folder_url, "disabled": True, "entries": []}, f, ensure_ascii=False, indent=1)
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write("disabled=true\n")
        return
    files = [e for e in entries if not e.get("is_dir")]
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"url": folder_url, "fetched_at": datetime.now(CST).isoformat(),
                   "entries": entries}, f, ensure_ascii=False, indent=1)
    total = sum(e.get("bytes") or 0 for e in files)
    print("清单：%d 个文件 / %d 个条目，共 %.1f MB" %
          (len(files), len(entries), total / 1048576))


def cmd_check(argv):
    if len(argv) < 4:
        raise SystemExit("用法: dbx.py check <entries.json> <targets.json> <state.json> <plan.json>")
    entries_p, targets_p, state_p, plan_p = argv[1:5]
    data = json.load(open(entries_p, encoding="utf-8"))
    targets = json.load(open(targets_p, encoding="utf-8"))
    files = [e for e in data["entries"] if not e.get("is_dir")]

    state = {}
    if os.path.exists(state_p):
        try:
            state = json.load(open(state_p, encoding="utf-8"))
        except Exception:
            state = {}
    prev = state.get("files") or {}

    items, changed, missing = [], False, []
    for t in targets:
        slug = t["slug"]
        entry, others = pick(t, files)
        old = prev.get(slug) or {}
        if not entry:
            missing.append(slug)
            print("!! %-10s 没找到匹配 %s 的文件" % (slug, t["match"]))
            if old:
                items.append(dict(old, slug=slug, unchanged=True, missing=True))
            continue
        if others:
            print("   %-10s 候选 %s，取版本最高的 %s" %
                  (slug, "/".join(x["filename"] for x in others), entry["filename"]))
        need = (str(old.get("revision_id")) != str(entry.get("revision_id"))
                or int(old.get("bytes") or -1) != int(entry.get("bytes") or 0))
        reason = "首次同步" if not old else ("revision 变了" if need else "")
        items.append({
            "slug": slug,
            "file": entry["filename"],
            "bytes": entry["bytes"],
            "revision_id": entry["revision_id"],
            "ts": entry.get("ts"),
            "mtime": fmt_ts(entry.get("ts")),
            "href": entry["href"],
            "need": need,
            "reason": reason,
            "prev": old,
        })
        changed = changed or need
        print("%s %-10s %-24s %7.2f MB  %s" %
              ("→" if need else "=", slug, entry["filename"],
               (entry.get("bytes") or 0) / 1048576, reason or "无变化"))

    plan = {"url": data.get("url"), "generated_at": datetime.now(CST).isoformat(),
            "changed": changed, "items": items, "missing": missing}
    with open(plan_p, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    n = sum(1 for i in items if i.get("need"))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("changed=%s\n" % ("true" if changed else "false"))
            f.write("todo=%d\n" % n)
    print("结论：", ("需要下载 %d 个" % n) if changed else "全部无变化，什么都不用做")
    return 0


def download(href, dst, expect, timeout=1800):
    url = re.sub(r"[?&]dl=0", "", href) + "&dl=1"
    tmp = dst + ".part"
    out = curl(["-L", "--retry", "2", "--retry-delay", "3", "-o", tmp,
                "-w", "%{http_code} %{size_download} %{content_type}", url],
               timeout=timeout).strip()
    if not os.path.exists(tmp):
        raise SystemExit("下载失败：%s" % out)
    size = os.path.getsize(tmp)
    if "text/html" in out.lower():
        os.unlink(tmp)
        raise SystemExit("拿到的是 HTML 而不是 APK（链接可能失效）: %s" % url)
    if expect and size != int(expect):
        os.unlink(tmp)
        raise SystemExit("大小不符：期望 %d，实际 %d" % (expect, size))
    with open(tmp, "rb") as f:
        if f.read(2) != b"PK":
            os.unlink(tmp)
            raise SystemExit("不是 zip/APK（magic 不对）")
    os.replace(tmp, dst)
    h = hashlib.sha256()
    with open(dst, "rb") as f:
        for buf in iter(lambda: f.read(CHUNK), b""):
            h.update(buf)
    return size, h.hexdigest()


def cmd_fetch(argv):
    if len(argv) < 3:
        raise SystemExit("用法: dbx.py fetch <plan.json> <outdir>")
    plan_p, outdir = argv[1], argv[2]
    os.makedirs(outdir, exist_ok=True)
    plan = json.load(open(plan_p, encoding="utf-8"))

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from axml import read_version_name  # noqa: E402

    manifest = {}
    for it in plan["items"]:
        slug = it["slug"]
        if it.get("unchanged") or it.get("missing"):
            prev = it.get("prev") or {}
            rec = {k: prev.get(k) for k in ("sha256", "version", "size", "mtime", "filename")}
            rec.update({"revision_id": it.get("revision_id"), "bytes": it.get("bytes")})
            manifest[slug] = {k: v for k, v in rec.items() if v not in (None, "")}
            continue

        dst = os.path.join(outdir, slug + ".apk")
        print("↓ %-10s %-24s %7.2f MB ..." %
              (slug, it["file"], (it.get("bytes") or 0) / 1048576), end=" ", flush=True)
        t0 = time.time()
        size, sha = download(it["href"], dst, it.get("bytes"))
        try:
            ver = read_version_name(dst) or ""
        except Exception:
            ver = ""
        print("%.1fs sha=%s v=%s" % (time.time() - t0, sha[:8], ver or "-"))
        manifest[slug] = {
            "source_name": it["file"],
            "revision_id": it["revision_id"],
            "bytes": it["bytes"],
            "size": size,
            "sha256": sha,
            "version": ver,
            "mtime": it.get("mtime") or "",
            "path": dst,
        }

    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "list":
        cmd_list(argv[1:])
        return 0
    if cmd == "check":
        return cmd_check(argv[1:])
    if cmd == "fetch":
        return cmd_fetch(argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
