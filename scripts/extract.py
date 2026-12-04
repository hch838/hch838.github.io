#!/usr/bin/env python3
"""
从 Dropbox 文件夹 zip 里抽出目标 APK，算 sha256、读版本号、取原始修改时间。

用法：
  python3 scripts/extract.py <folder.zip> <输出目录> <targets.json>

输出 <输出目录>/manifest.json，形如：
  {"direct": {"zip_name": "...", "path": "...", "size": 50227527,
              "sha256": "...", "version": "6.8.1", "mtime": "2026-12-03 15:30"}}
"""

import hashlib
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from axml import read_version_name  # noqa: E402

CHUNK = 1 << 20


def fmt_mtime(info):
    try:
        y, mo, d, h, mi, _ = info.date_time
        if y < 2000:
            return ""
        return "%04d-%02d-%02d %02d:%02d" % (y, mo, d, h, mi)
    except Exception:
        return ""


def main(argv):
    if len(argv) < 4:
        print(__doc__)
        return 2
    zip_path, outdir, targets_path = argv[1], argv[2], argv[3]
    os.makedirs(outdir, exist_ok=True)

    with open(targets_path, encoding="utf-8") as f:
        targets = json.load(f)

    result = {}
    with zipfile.ZipFile(zip_path) as z:
        names = set(z.namelist())
        by_base = {}
        for n in z.namelist():
            by_base.setdefault(n.rstrip("/").split("/")[-1], n)

        for t in targets:
            slug = t["slug"]
            wanted = t["zip_name"]
            member = wanted if wanted in names else by_base.get(wanted)
            if not member:
                result[slug] = {"error": "zip 里没有 %s" % wanted}
                print("!! 缺失 %s" % wanted, file=sys.stderr)
                continue

            dst = os.path.join(outdir, slug + ".apk")
            h = hashlib.sha256()
            with z.open(member) as fi, open(dst, "wb") as fo:
                while True:
                    buf = fi.read(CHUNK)
                    if not buf:
                        break
                    fo.write(buf)
                    h.update(buf)

            info = z.getinfo(member)
            with open(dst, "rb") as f:
                magic = f.read(2)

            entry = {
                "zip_name": wanted,
                "member": member,
                "path": dst,
                "size": os.path.getsize(dst),
                "sha256": h.hexdigest(),
                "mtime": fmt_mtime(info),
                "magic": magic.decode("latin-1"),
                "version": "",
            }
            try:
                entry["version"] = read_version_name(dst) or ""
            except Exception as e:  # 版本号取不到不影响同步
                print("  （%s 版本号解析失败：%s）" % (wanted, e), file=sys.stderr)
            result[slug] = entry

    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if all("error" not in v for v in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
