#!/usr/bin/env python3
"""Download only allow-listed Content OS media from Google Drive."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import urllib.parse
import urllib.request


DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,100}$")
DOWNLOAD_URL = "https://drive.usercontent.google.com/download"
IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")


def load_catalog(path: Path) -> dict[str, dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    files = payload.get("files")
    if not isinstance(files, list):
        raise ValueError("photobank catalog has no files list")
    catalog = {}
    for item in files:
        file_id = str(item.get("id", ""))
        if not DRIVE_ID.fullmatch(file_id):
            raise ValueError("photobank catalog contains an invalid file id")
        if item.get("mime_type") not in {"image/png", "image/jpeg"}:
            continue
        catalog[file_id] = item
    return catalog


def download_image(file_id: str, catalog_path: Path, destination: Path,
                   max_bytes: int = 20 * 1024 * 1024) -> Path:
    item = load_catalog(catalog_path).get(file_id)
    if item is None:
        raise ValueError("file is not in the approved photobank catalog")
    query = urllib.parse.urlencode({"id": file_id, "export": "download"})
    request = urllib.request.Request(
        f"{DOWNLOAD_URL}?{query}",
        headers={"User-Agent": "ContentOS/1.0"},
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
                temporary = Path(output.name)
                total = 0
                while chunk := response.read(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("photobank file exceeds the download limit")
                    output.write(chunk)
        header = temporary.read_bytes()[:8]
        if not any(header.startswith(magic) for magic in IMAGE_MAGIC):
            raise ValueError("downloaded file is not a PNG or JPEG image")
        temporary.replace(destination)
        temporary = None
        return destination
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

