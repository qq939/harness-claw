#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Upload the built MSI to OCS (ocs.dimond.top) using the chunked protocol."""
import sys
import hashlib
import json
import urllib.request
import urllib.error
from pathlib import Path

BASE = "https://ocs.dimond.top"
CHUNK = 8 * 1024 * 1024  # 8 MiB

FILE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
    "AirPlay-Fullscreen-Receiver-2.0.0.1737-x64.msi")
FILENAME = FILE.name


def post_json(path, payload):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.status, r.read().decode(errors="replace")


def put_chunk(path, data, chunk_sha):
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"X-Chunk-SHA256": chunk_sha,
                                          "Content-Type": "application/octet-stream"},
                                 method="PUT")
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.status, r.read().decode(errors="replace")


def main():
    size = FILE.stat().st_size
    raw = FILE.read_bytes()
    total_chunks = (size + CHUNK - 1) // CHUNK

    # chunk_fingerprint: sha256 of concatenated per-chunk sha256 hex strings
    h = hashlib.sha256()
    chunk_hashes = []
    for i in range(total_chunks):
        part = raw[i * CHUNK:(i + 1) * CHUNK]
        ch = hashlib.sha256(part).hexdigest()
        chunk_hashes.append(ch)
        h.update(ch.encode())
    file_hash = h.hexdigest()
    print(f"file={FILENAME} size={size} chunks={total_chunks} fingerprint={file_hash[:16]}...")

    # init
    status, body = post_json("/upload/init", {
        "filename": FILENAME,
        "size": size,
        "hash_algo": "sha256",
        "hash": file_hash,
        "chunk_size": CHUNK,
        "total_chunks": total_chunks,
    })
    print(f"init: HTTP {status} {body[:300]}")
    info = json.loads(body)
    if info.get("skip"):
        print("秒传命中，跳过上传:", info.get("url"))
        return
    upload_id = info["uploadId"]
    uploaded = set(info.get("uploaded", []))

    # chunks
    for i in range(total_chunks):
        if i in uploaded:
            print(f"  chunk {i}/{total_chunks} already uploaded, skip")
            continue
        part = raw[i * CHUNK:(i + 1) * CHUNK]
        st, b = put_chunk(f"/upload/chunk/{upload_id}/{i}", part, chunk_hashes[i])
        if st != 201:
            raise RuntimeError(f"chunk {i} failed: HTTP {st} {b}")
        print(f"  chunk {i+1}/{total_chunks} OK")

    # complete
    status, body = post_json(f"/upload/complete/{upload_id}", {
        "filename": FILENAME,
        "size": size,
        "total_chunks": total_chunks,
        "chunk_size": CHUNK,
        "hash_algo": "sha256",
        "hash": file_hash,
    })
    print(f"complete: HTTP {status} {body[:500]}")
    url = body.strip()
    if not url.startswith("http"):
        url = BASE + url
    print("DOWNLOAD_URL=" + url)


if __name__ == "__main__":
    main()
