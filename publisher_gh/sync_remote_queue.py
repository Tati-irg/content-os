#!/usr/bin/env python3
"""Download unseen approved bundles from the public media repository."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
QUEUE, DONE = ROOT / "queue", ROOT / "logs" / "done"
REPOSITORY = os.environ.get("CONTENT_MEDIA_REPOSITORY", "redkova13-ai/content-os")


def read_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "content-os-publisher"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def download(path, target):
    quoted = "/".join(urllib.parse.quote(part) for part in PurePosixPath(path).parts)
    url = f"https://raw.githubusercontent.com/{REPOSITORY}/main/{quoted}"
    request = urllib.request.Request(url, headers={"User-Agent": "content-os-publisher"})
    with urllib.request.urlopen(request, timeout=180) as response:
        data = response.read(100 * 1024 * 1024 + 1)
    if len(data) > 100 * 1024 * 1024:
        raise ValueError(f"remote queue file is too large: {path}")
    target.write_bytes(data)


def main():
    api = f"https://api.github.com/repos/{REPOSITORY}/git/trees/main?recursive=1"
    tree = read_json(api).get("tree", [])
    paths = [str(item.get("path") or "") for item in tree if item.get("type") == "blob"]
    manifests = [path for path in paths if path.startswith("queue/") and path.endswith("/manifest.json")]
    synced = 0
    for manifest in manifests:
        parts = PurePosixPath(manifest).parts
        if len(parts) != 3 or parts[0] != "queue":
            continue
        slot = parts[1]
        if (DONE / slot / "manifest.json").is_file():
            continue
        target_dir = QUEUE / slot
        target_dir.mkdir(parents=True, exist_ok=True)
        for path in (p for p in paths if p.startswith(f"queue/{slot}/")):
            relative = PurePosixPath(path).relative_to("queue", slot)
            if len(relative.parts) == 1 and not relative.name.startswith("."):
                download(path, target_dir / relative.name)
        synced += 1
    print(f"Remote publication bundles synced: {synced}")


if __name__ == "__main__":
    main()
