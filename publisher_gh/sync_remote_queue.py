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
        completed_manifest = DONE / slot / "manifest.json"
        if completed_manifest.is_file():
            completed = json.loads(completed_manifest.read_text(encoding="utf-8"))
            existing_networks = completed.get("networks") or {}
            missing = [name for name in ("tg", "fb") if name not in existing_networks]
            supplement = DONE / f"{slot}-crosspost" / "manifest.json"
            if missing and not supplement.is_file():
                source = existing_networks.get("ig") or next(iter(existing_networks.values()), {})
                video_paths = [p for p in paths if p.startswith(f"queue/{slot}/")
                               and PurePosixPath(p).suffix.lower() in {".mp4", ".mov", ".m4v", ".webm"}]
                if video_paths:
                    # Keep the media under its original remote-relative path so
                    # Meta can fetch the already committed video.  The
                    # supplemental manifest lives separately to avoid replacing
                    # the completed Instagram receipt.
                    media_dir = QUEUE / slot
                    media_dir.mkdir(parents=True, exist_ok=True)
                    target_dir = QUEUE / f"{slot}-crosspost"
                    target_dir.mkdir(parents=True, exist_ok=True)
                    video_name = PurePosixPath(video_paths[0]).name
                    download(video_paths[0], media_dir / video_name)
                    crosspost = {
                        "slot_id": f"{slot}-crosspost",
                        "publish_at": "2000-01-01T00:00:00+00:00",
                        "approved": True,
                        "gate2": completed.get("gate2"),
                        "networks": {
                            name: {
                                "text": str(source.get("text") or ""),
                                "media": [f"../{slot}/{video_name}"],
                            }
                            for name in missing
                        },
                    }
                    (target_dir / "manifest.json").write_text(
                        json.dumps(crosspost, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    synced += 1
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
