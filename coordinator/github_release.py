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


def queue_autopost_bundle(slot_id, media, caption, gate2, networks=None, cover=None,
                          publish_at="2000-01-01T00:00:00+00:00", token=None,
                          repository=None):
    """Commit one approved post, carousel or video bundle atomically."""
    token = (token or os.environ.get("CONTENT_OS_GITHUB_TOKEN") or "").strip()
    repository = (repository or os.environ.get("CONTENT_OS_GITHUB_REPOSITORY")
                  or "redkova13-ai/content-os").strip()
    if not token:
        raise ValueError("В Railway не задан CONTENT_OS_GITHUB_TOKEN")
    media = [Path(value) for value in media]
    cover = Path(cover) if cover else None
    if not media or any(not value.is_file() for value in media):
        raise ValueError("Не найдены утверждённые файлы публикации")
    if cover and not cover.is_file():
        raise ValueError("Не найдена утверждённая обложка")
    networks = list(networks or ("ig", "tg", "fb"))
    if not networks or set(networks) - {"ig", "tg", "fb", "max", "vk"}:
        raise ValueError("Указана неподдерживаемая сеть публикации")
    prefix = f"queue/{slot_id}"
    used = set()
    media_entries = []
    for index, path in enumerate(media, 1):
        base = path.name
        name = base if base not in used else f"{index:02d}-{base}"
        used.add(name); media_entries.append((name, path))
    cover_name = None
    if cover:
        cover_name = cover.name if cover.name not in used else "cover" + cover.suffix.lower()
    shared = {"text": str(caption).strip(), "media": [name for name, _ in media_entries]}
    if not shared["text"]:
        raise ValueError("Не найден утверждённый текст публикации")
    manifest = {
        "slot_id": slot_id,
        "publish_at": publish_at,
        "approved": True,
        "gate2": gate2,
        "networks": {name: dict(shared) for name in networks},
    }
    if cover_name and "ig" in manifest["networks"] and len(media) == 1 \
            and media[0].suffix.lower() in {".mp4", ".mov", ".m4v", ".webm", ".3gp"}:
        manifest["networks"]["ig"]["cover"] = cover_name
    ref = _call("GET", f"/repos/{repository}/git/ref/heads/main", token)
    parent = ref["object"]["sha"]
    commit = _call("GET", f"/repos/{repository}/git/commits/{parent}", token)
    entries = []
    files = [(name, path.read_bytes()) for name, path in media_entries]
    if cover_name:
        files.append((cover_name, cover.read_bytes()))
    files.append(("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")))
    for name, content in files:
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


def queue_autopost(slot_id, video, cover, caption, gate2, token=None, repository=None):
    """Backward-compatible ready-Reels wrapper."""
    return queue_autopost_bundle(slot_id, [video], caption, gate2, cover=cover,
                                 token=token, repository=repository)
