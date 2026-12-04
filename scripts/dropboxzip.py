#!/usr/bin/env python3
"""
按需读取 Dropbox 共享文件夹 zip 里的单个成员，不下载整个压缩包。

背景：开发者把整个 AutoApps 发行目录放在一个共享文件夹里（2.38 GB），
加 ?dl=1 会得到整个目录的 zip。每 15 分钟全量下载不可行。

做法：
  1. 跟随 302 拿到 zip 的最终直链（dropboxusercontent，支持 Range）
  2. 只读文件末尾 64 KB，解析 EOCD，拿到中央目录的位置
  3. 只读中央目录（几 KB），得到每个成员的 CRC32 / 大小 / 本地头偏移
  4. 需要某个文件时，再按 [offset, offset+size) 精确取那一段

全程开销：探测约 70 KB，取一个 50 MB 的 APK 只下 50 MB。
只用标准库。
"""

import json
import re
import struct
import sys
import urllib.request
import zlib

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"

EOCD_SIG = b"PK\x05\x06"
ZIP64_LOCATOR_SIG = b"PK\x06\x07"
ZIP64_EOCD_SIG = b"PK\x06\x06"
CD_SIG = b"PK\x01\x02"
LH_SIG = b"PK\x03\x04"


class ZipRemoteError(RuntimeError):
    pass


class RemoteZip:
    def __init__(self, url, timeout=120):
        self.timeout = timeout
        self.url = self._resolve(url)
        self.total = self._probe_total()
        self.entries = None

    # ---------- 底层 I/O ----------
    def _open(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def _resolve(self, url):
        """跟随 302 拿到 zip 最终直链。GET 响应是 chunked，没有 Content-Length，不读 body。"""
        r = self._open(url)
        try:
            return r.geturl()
        finally:
            r.close()

    def _probe_total(self):
        """用 1 字节的 Range 请求换回总长度（Content-Range 里带）。"""
        req = urllib.request.Request(
            self.url, headers={"User-Agent": UA, "Range": "bytes=0-0"}
        )
        r = urllib.request.urlopen(req, timeout=self.timeout)
        try:
            status = r.status
            crange = r.headers.get("Content-Range", "")
            r.read()
        finally:
            r.close()
        if status != 206:
            raise ZipRemoteError(
                "服务端不支持 Range（返回 %s），无法按需取文件" % status
            )
        m = re.search(r"/(\d+)\s*$", crange)
        if not m:
            raise ZipRemoteError("Content-Range 里没有总长：%r" % crange)
        return int(m.group(1))

    def read_range(self, start, end):
        """闭区间读取。要求服务端支持 Range，否则直接报错，避免误下整个大文件。"""
        if start < 0:
            start = self.total + start
        if end is None or end >= self.total:
            end = self.total - 1
        req = urllib.request.Request(
            self.url,
            headers={"User-Agent": UA, "Range": "bytes=%d-%d" % (start, end)},
        )
        r = urllib.request.urlopen(req, timeout=self.timeout)
        try:
            if r.status != 206:
                r.read(1024)  # 丢弃一点点，立刻放弃
                raise ZipRemoteError(
                    "服务端不支持 Range（返回 %s），放弃以免下载整个 %d 字节"
                    % (r.status, self.total)
                )
            data = r.read()
        finally:
            r.close()
        want = end - start + 1
        if len(data) != want:
            raise ZipRemoteError("Range 返回长度不符：期望 %d 实得 %d" % (want, len(data)))
        return data

    # ---------- zip 结构 ----------
    def load_directory(self):
        if self.entries is not None:
            return self.entries

        tail_len = min(65536, self.total)
        tail = self.read_range(self.total - tail_len, self.total - 1)
        pos = tail.rfind(EOCD_SIG)
        if pos < 0:
            raise ZipRemoteError("找不到 EOCD，不是标准 zip")

        (_, _, _, _, n_total, cd_size, cd_offset, _) = struct.unpack_from(
            "<4sHHHHIIH", tail, pos
        )

        if n_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
            loc = tail.rfind(ZIP64_LOCATOR_SIG, 0, pos)
            if loc < 0:
                raise ZipRemoteError("EOCD 标记为 ZIP64 但找不到 locator")
            z64_off = struct.unpack_from("<Q", tail, loc + 8)[0]
            rec = self.read_range(z64_off, z64_off + 55)
            if rec[:4] != ZIP64_EOCD_SIG:
                raise ZipRemoteError("ZIP64 EOCD 签名不符")
            n_total = struct.unpack_from("<Q", rec, 32)[0]
            cd_size = struct.unpack_from("<Q", rec, 40)[0]
            cd_offset = struct.unpack_from("<Q", rec, 48)[0]

        cd = self.read_range(cd_offset, cd_offset + cd_size - 1)

        entries = {}
        p = 0
        while p + 46 <= len(cd) and cd[p : p + 4] == CD_SIG:
            (_, _, _, _, method, _, _, crc, csize, usize,
             nlen, elen, clen, _, _, _, lho) = struct.unpack_from("<4sHHHHHHIIIHHHHHII", cd, p)
            name = cd[p + 46 : p + 46 + nlen].decode("utf-8", "replace")
            extra = cd[p + 46 + nlen : p + 46 + nlen + elen]

            # ZIP64 扩展字段补全 >4GB 的数值
            if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF or lho == 0xFFFFFFFF:
                q = 0
                while q + 4 <= len(extra):
                    tag, sz = struct.unpack_from("<HH", extra, q)
                    if tag == 0x0001:
                        v = q + 4
                        if usize == 0xFFFFFFFF:
                            usize = struct.unpack_from("<Q", extra, v)[0]; v += 8
                        if csize == 0xFFFFFFFF:
                            csize = struct.unpack_from("<Q", extra, v)[0]; v += 8
                        if lho == 0xFFFFFFFF:
                            lho = struct.unpack_from("<Q", extra, v)[0]
                        break
                    q += 4 + sz

            entries[name] = {
                "method": method,
                "crc": crc,
                "compressed": csize,
                "size": usize,
                "header_offset": lho,
            }
            p += 46 + nlen + elen + clen

        if len(entries) != n_total:
            sys.stderr.write(
                "警告：中央目录条目数 %d 与 EOCD 记录 %d 不符\n" % (len(entries), n_total)
            )
        self.entries = entries
        return entries

    def data_offset(self, name):
        """读本地文件头，算出成员数据实际起点。"""
        ent = self.load_directory()[name]
        lh = self.read_range(ent["header_offset"], ent["header_offset"] + 29)
        if lh[:4] != LH_SIG:
            raise ZipRemoteError("本地文件头签名不符：%s" % name)
        nlen, elen = struct.unpack_from("<HH", lh, 26)
        return ent["header_offset"] + 30 + nlen + elen

    def read_member(self, name):
        ent = self.load_directory()[name]
        start = self.data_offset(name)
        raw = self.read_range(start, start + ent["compressed"] - 1)
        if ent["method"] == 0:
            data = raw
        elif ent["method"] == 8:
            data = zlib.decompress(raw, -15)
        else:
            raise ZipRemoteError("不支持的压缩方式 %d：%s" % (ent["method"], name))
        if len(data) != ent["size"]:
            raise ZipRemoteError("解压后长度不符：%s（%d != %d）" % (name, len(data), ent["size"]))
        if zlib.crc32(data) & 0xFFFFFFFF != ent["crc"]:
            raise ZipRemoteError("CRC 校验失败：%s" % name)
        return data


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2

    cmd, url = argv[1], argv[2]
    rz = RemoteZip(url)

    if cmd == "probe":
        names = argv[3:] or None
        ents = rz.load_directory()
        out = {
            "total_bytes": rz.total,
            "entry_count": len(ents),
            "targets": {
                k: v for k, v in ents.items() if (names is None or k in names)
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if cmd == "extract":
        name, dest = argv[3], argv[4]
        data = rz.read_member(name)
        with open(dest, "wb") as f:
            f.write(data)
        print("ok %s %d bytes crc=%08x" % (dest, len(data), zlib.crc32(data) & 0xFFFFFFFF))
        return 0

    print("未知命令：%s" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
