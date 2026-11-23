#!/usr/bin/env python3
"""Pre-warm the H5 static-asset disk cache at Docker build time.

A fresh container starts with an empty cache, so the first H5 open has to
fetch the 10.7MB main bundle from the hospital and compress it on the spot
in the request (fast quality, still a few seconds of CPU). This script
downloads the big static assets once, saves them under the same
sha256(path) cache names h5proxy.py uses, and pre-compresses them
(Brotli q11 + gzip -9), so even the first request serves the small
(2.6MB) Brotli copy from local disk with no on-demand compression.

The main bundle / CSS filenames carry a content hash, so they are
discovered by parsing rmsApp/index.html at build time instead of being
hardcoded. The framework files (Vue, antd) have stable versioned paths
and are listed explicitly.

Best-effort: any download failure is logged and skipped; the proxy will
fetch the missing file on demand at runtime. Never fail the build.

Usage:
    python3 warm_cache.py [CACHE_DIR] [HOSPITAL_BASE]
    Defaults: CACHE_DIR=/root/yixin-web/static-cache
              HOSPITAL_BASE=https://lysdsrmyy-net.msunhis.com
"""
import hashlib
import os
import re
import sys

import requests

CACHE_DIR = sys.argv[1] if len(sys.argv) > 1 else "/root/yixin-web/static-cache"
HOSPITAL = (sys.argv[2] if len(sys.argv) > 2
            else "https://lysdsrmyy-net.msunhis.com")

# Framework files the bundle loads dynamically (stable versioned paths,
# not referenced from index.html, so they are listed here).
EXTRA_ASSETS = [
    "static-resource/framework/vue@2.7.14/dist/vue.runtime.esm.min.js",
    "static-resource/framework/vue@2.7.14/dist/vue.min.js",
    "static-resource/framework/ant-design-vue@1.7.8/dist/antd.min.js",
    "static-resource/components/msun-print-view/dist/scopedAntd.min.css",
    "rmsApp/js/jsqr.js",
    "rmsApp/js/vconsole.min.js",
]

UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 16; 2211133C Build/UKQ1.231003.002; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/140.0.0.0 Mobile Safari/537.36"}


def cache_file(path):
    return os.path.join(CACHE_DIR, hashlib.sha256(path.encode()).hexdigest()[:16] + ".bin")


def atomic_write(path, data):
    # Temp file + atomic rename: a concurrent gunicorn worker reading the
    # cache never sees a half-written file.
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def compress(path, data):
    if len(data) < 1024:
        return
    try:
        import brotli
        br = brotli.compress(data, quality=11)
        if len(br) < len(data) * 0.9:
            atomic_write(path + ".br", br)
    except Exception as e:
        print(f"  brotli failed for {path}: {e}")
    try:
        import gzip
        gz = gzip.compress(data, compresslevel=9)
        if len(gz) < len(data) * 0.9:
            atomic_write(path + ".gz", gz)
    except Exception as e:
        print(f"  gzip failed for {path}: {e}")


def fetch(path, sess):
    url = HOSPITAL.rstrip("/") + "/" + path
    r = sess.get(url, headers=UA, timeout=60)
    if r.status_code != 200:
        print(f"  SKIP {path}: HTTP {r.status_code}")
        return None
    return r.content


def warm_one(path):
    """Download one asset, save it, and pre-compress it. Returns its size
    in bytes, or None on failure. Safe to run concurrently: the cache
    writes are atomic and each file has its own name. A fresh Session
    per file (no shared jar) keeps threads independent."""
    try:
        sess = requests.Session()
        data = fetch(path, sess)
    except Exception as e:
        print(f"  SKIP {path}: {e}")
        return None
    if data is None:
        return None
    cf = cache_file(path)
    atomic_write(cf, data)
    compress(cf, data)
    print(f"  cached {path} ({len(data)} bytes)")
    return len(data)


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)
    sess = requests.Session()
    paths = list(EXTRA_ASSETS)
    # Discover the hashed bundle / CSS from index.html.
    try:
        idx = sess.get(HOSPITAL.rstrip("/") + "/rmsApp/index.html",
                       headers=UA, timeout=30)
        if idx.status_code == 200:
            for m in re.finditer(r'(?:src|href)="(/[^"]+)"', idx.text):
                p = m.group(1).lstrip("/")
                if p.startswith(("rmsApp/assets/", "rmsApp/js/", "static-resource/")):
                    paths.append(p)
        else:
            print(f"index.html: HTTP {idx.status_code}, using hardcoded list only")
    except Exception as e:
        print(f"index.html fetch failed ({e}), using hardcoded list only")
    seen, done, total = set(), 0, 0
    unique = []
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    # Concurrent: the assets are independent, and serial download made the
    # warm take the sum of all download+compress times. 4 workers is a
    # balance (downloads are I/O-bound; Brotli releases the GIL while it
    # works, so compression parallelises too).
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as ex:
        for size in ex.map(warm_one, unique):
            if size is not None:
                done += 1
                total += size
    print(f"warm_cache: {done} files, {total} bytes -> {CACHE_DIR}")


if __name__ == "__main__":
    main()
