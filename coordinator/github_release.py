"""Atomically place an approved publication bundle in the GitHub Actions queue."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import urllib.error
import urllib.request


API = "https://api.github.com"


def _call(method, path, token, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "tatiana-content-os",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise ValueError(f"GitHub API HTTP {exc.code}") from None
    return json.loads(raw) if raw else {}


def queue_autopost(slot_id, video, cover, caption, gate2, token=None, repository=None):
    """Commit video, cover and manifest together, then dispatch the autopost workflow."""
    token = (token or os.environ.get("CONTENT_OS_GITHUB_TOKEN") or "").strip()
    repository = (repository or os.environ.get("CONTENT_OS_GITHUB_REPOSITORY")
                  or "redkova13-ai/content-os").strip()
    if not token:
        raise ValueError("В Railway не задан CONTENT_OS_GITHUB_TOKEN")
    video, cover = Path(video), Path(cover)
    if not video.is_file() or not cover.is_file():
        raise ValueError("Не найден утверждённый ролик или его обложка")
    prefix = f"queue/{slot_id}"
    video_name, cover_name = "video" + video.suffix.lower(), "cover" + cover.suffix.lower()
    shared = {"text": str(caption).strip(), "media": [video_name]}
    manifest = {
        "slot_id": slot_id,
        "publish_at": "2000-01-01T00:00:00+00:00",
        "approved": True,
        "gate2": gate2,
        "networks": {
            "ig": {**shared, "cover": cover_name},
            "tg": dict(shared),
            "fb": dict(shared),
        },
    }
    ref = _call("GET", f"/repos/{repository}/git/ref/heads/main", token)
    parent = ref["object"]["sha"]
    commit = _call("GET", f"/repos/{repository}/git/commits/{parent}", token)
    entries = []
    for name, content in (
        (video_name, video.read_bytes()),
        (cover_name, cover.read_bytes()),
        ("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")),
    ):
        blob = _call("POST", f"/repos/{repository}/git/blobs", token, {
            "content": base64.b64encode(content).decode("ascii"), "encoding": "base64",
        })
        entries.append({"path": f"{prefix}/{name}", "mode": "100644",
                        "type": "blob", "sha": blob["sha"]})
    tree = _call("POST", f"/repos/{repository}/git/trees", token, {
        "base_tree": commit["tree"]["sha"], "tree": entries,
    })
    queued = _call("POST", f"/repos/{repository}/git/commits", token, {
        "message": f"queue: approved Reels {slot_id}",
        "tree": tree["sha"], "parents": [parent],
    })
    _call("PATCH", f"/repos/{repository}/git/refs/heads/main", token, {
        "sha": queued["sha"], "force": False,
    })
    if repository != "redkova13-ai/content-os":
        _call("POST", f"/repos/{repository}/actions/workflows/autopost.yml/dispatches", token, {
            "ref": "main",
        })
    return {"slot_id": slot_id, "commit": queued["sha"], "manifest": manifest}
