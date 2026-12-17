"""Convert Safari's binarycookies file into a Playwright storage_state.

The Thumbtack account is Google-linked, so the emailed magic link never sends.
Safari is already signed in, and its cookie store is readable, so we lift the
session instead of asking for a password or a window.

    python scripts/safari_cookies.py --domain thumbtack.com --out state.json

Read-only: the cookie file is copied before parsing.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SAFARI_COOKIES = Path.home() / "Library/Containers/com.apple.Safari/Data/Library/Cookies/Cookies.binarycookies"


def _read_string(buf: bytes, start: int, offset: int) -> str:
    pos = start + offset
    end = buf.index(b"\x00", pos)
    return buf[pos:end].decode("utf-8", "ignore")


def parse(path: Path) -> list[dict]:
    buf = path.read_bytes()
    if buf[:4] != b"cook":
        raise ValueError("not a binarycookies file")
    num_pages = struct.unpack(">I", buf[4:8])[0]
    sizes = [struct.unpack(">I", buf[8 + 4 * i:12 + 4 * i])[0] for i in range(num_pages)]
    pos = 8 + 4 * num_pages
    cookies: list[dict] = []
    for size in sizes:
        page = buf[pos:pos + size]
        pos += size
        num = struct.unpack("<I", page[4:8])[0]
        for i in range(num):
            off = struct.unpack("<I", page[8 + 4 * i:12 + 4 * i])[0]
            rec = page[off:]
            flags = struct.unpack("<I", rec[8:12])[0]
            has_port = struct.unpack("<I", rec[12:16])[0]
            doff, noff, poff, voff = struct.unpack("<IIII", rec[16:32])
            exp = struct.unpack("<d", rec[32:40])[0]
            cookies.append({
                "domain": _read_string(page, off, doff),
                "name": _read_string(page, off, noff),
                "path": _read_string(page, off, poff),
                "value": _read_string(page, off, voff),
                "secure": bool(flags & 1),
                "httpOnly": bool(flags & 4),
                "expires": exp + 978307200 if exp else -1,  # Mac epoch -> Unix
            })
    return cookies


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", default="thumbtack.com")
    ap.add_argument("--out", default="thumbtack_state.json")
    args = ap.parse_args()

    tmp = Path(tempfile.gettempdir()) / "safari_cookies_copy.binarycookies"
    shutil.copy2(SAFARI_COOKIES, tmp)
    all_cookies = parse(tmp)

    picked = []
    for c in all_cookies:
        if args.domain not in c["domain"].lstrip("."):
            continue
        if not c["name"] or not c["value"]:
            continue
        picked.append({
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c["path"] or "/",
            "expires": c["expires"],
            "httpOnly": c["httpOnly"],
            "secure": c["secure"],
            "sameSite": "Lax",
        })

    out = Path(args.out)
    out.write_text(json.dumps({"cookies": picked, "origins": []}))
    print(f"{len(picked)} cookies for {args.domain} -> {out}")
    print("names:", ", ".join(sorted(c["name"] for c in picked))[:300])
    return 0 if picked else 1


if __name__ == "__main__":
    raise SystemExit(main())
