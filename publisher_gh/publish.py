#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Content OS Autopublisher — робот публикации из очереди queue/.
Запускается GitHub Actions по расписанию (15:00 МСК) или вручную.
Берёт манифесты, чьё publish_at <= сейчас, и постит во все сети, для которых есть ключи.
Ничего не постит без "approved": true и "gate2" в манифесте.
v2: видео (Reels в IG, видеопост в FB, sendVideo в TG, video-attachment в MAX);
    после УСПЕШНОЙ публикации видео-исходники стираются из репозитория (D-49),
    чтобы не копился мусор. Картинки и манифест остаются в logs/done/.
"""
import json, os, sys, time, urllib.request, urllib.parse, mimetypes, uuid, subprocess
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent.parent
QUEUE = ROOT / "queue"
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".3gp"}

def is_video(p):
    return Path(str(p)).suffix.lower() in VIDEO_EXT

def video_meta(path):
    """Return Telegram's displayed dimensions, honoring phone rotation metadata."""
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
            "-of", "json", str(path),
        ], capture_output=True, text=True, check=True, timeout=30)
        payload = json.loads(result.stdout)
        stream = (payload.get("streams") or [{}])[0]
        width, height = int(stream["width"]), int(stream["height"])
        rotation = int(float((stream.get("tags") or {}).get("rotate") or 0))
        for item in stream.get("side_data_list") or []:
            if item.get("rotation") is not None:
                rotation = int(float(item["rotation"]))
        if abs(rotation) % 180 == 90:
            width, height = height, width
        duration = int(round(float((payload.get("format") or {}).get("duration") or 0)))
        return {"width": str(width), "height": str(height),
                **({"duration": str(duration)} if duration > 0 else {})}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}

def env(n): return (os.environ.get(n) or "").strip()

def rel(p):
    """Из локального пути достаём путь относительно корня репо (queue/...)."""
    try:
        return Path(p).resolve().relative_to(ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        s = str(p); i = s.find("queue/")
        return s[i:] if i >= 0 else s

def http_json(url, data=None, headers=None, method=None, raw=False):
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items(): req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
        return body if raw else json.loads(body.decode("utf-8"))

def http_post_form(url, fields, files=None, headers=None):
    boundary = "----co" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for name, path in (files or {}).items():
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{Path(path).name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode())
        parts.append(Path(path).read_bytes()); parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    h = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    h.update(headers or {})
    return http_json(url, data=b"".join(parts), headers=h, method="POST")

RAW_BASE = None  # выставляется в main из env GITHUB_REPOSITORY

def raw_url(relpath):
    repository = env("GITHUB_REPOSITORY") if relpath.startswith("media/week-2026-12/") else RAW_BASE
    return f"https://raw.githubusercontent.com/{repository or RAW_BASE}/main/{relpath}"

def _warm_url(url, tries=12, pause=15):
    """Ждём, пока raw-кэш GitHub увидит свежий файл (иначе Meta получит 404)."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 200: return True
        except Exception:
            pass
        time.sleep(pause)
    return False

# ---------- Сети ----------

def pub_tg(text, media):
    tok, chat = env("TG_BOT_TOKEN"), env("TG_CHAT_ID")
    if not tok or not chat: return "SKIP: нет ключей"
    api = f"https://api.telegram.org/bot{tok}"
    if not media:
        r = http_json(api + "/sendMessage", data=json.dumps({"chat_id": chat, "text": text}).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    elif len(media) == 1 and is_video(media[0]):  # боты TG: видео до 50 МБ
        fields = {"chat_id": chat, "caption": text, "supports_streaming": "true"}
        fields.update(video_meta(media[0]))
        r = http_post_form(api + "/sendVideo", fields, {"video": media[0]})
    elif len(media) == 1:
        r = http_post_form(api + "/sendPhoto", {"chat_id": chat, "caption": text}, {"photo": media[0]})
    else:
        group = []
        for i, p in enumerate(media):
            group.append({"type": "photo", "media": f"attach://p{i}", **({"caption": text} if i == 0 else {})})
        files = {f"p{i}": p for i, p in enumerate(media)}
        r = http_post_form(api + "/sendMediaGroup", {"chat_id": chat, "media": json.dumps(group)}, files)
    if not r.get("ok"): raise RuntimeError(f"TG: {r}")
    return f"OK message_id={r['result'].get('message_id') if isinstance(r['result'], dict) else 'album'}"

def pub_max(text, media):
    tok, chat = env("MAX_BOT_TOKEN"), env("MAX_CHAT_ID")
    if not tok or not chat: return "SKIP: нет ключей"
    body = {"text": text[:4000]}
    if media:  # upload-хост MAX из Actions обычно доступен, но надёжнее публичная ссылка
        mtype = "video" if is_video(media[0]) else "image"
        body["attachments"] = [{"type": mtype, "payload": {"url": raw_url(rel(media[0]))}}]
    r = http_json(f"https://platform-api.max.ru/messages?chat_id={chat}",
                  data=json.dumps(body).encode(),
                  headers={"Authorization": tok, "Content-Type": "application/json"}, method="POST")
    return f"OK mid={r.get('message', {}).get('body', {}).get('mid', '?')}"

def pub_vk(text, media):
    tok, gid = env("VK_TOKEN"), env("VK_GROUP_ID")
    if not tok or not gid: return "SKIP: нет ключей (VK идёт репостом из IG через om-repost)"
    def call(method, **params):
        params.update({"access_token": tok, "v": "5.199"})
        r = http_json(f"https://api.vk.com/method/{method}", data=urllib.parse.urlencode(params).encode(), method="POST")
        if "error" in r: raise RuntimeError(f"VK {method}: {r['error'].get('error_msg')}")
        return r["response"]
    attachments = []
    for p in media:
        srv = call("photos.getWallUploadServer", group_id=gid)
        up = http_post_form(srv["upload_url"], {}, {"photo": p})
        saved = call("photos.saveWallPhoto", group_id=gid, photo=up["photo"], server=up["server"], hash=up["hash"])
        attachments.append(f"photo{saved[0]['owner_id']}_{saved[0]['id']}")
    r = call("wall.post", owner_id=f"-{gid}", from_group=1, message=text, attachments=",".join(attachments))
    return f"OK post_id={r.get('post_id')}"

def pub_ig(text, media, cover=None):
    tok, ig = env("META_PAGE_TOKEN"), env("IG_USER_ID")
    if not tok or not ig: return "SKIP: нет ключей"
    media = [rel(p) for p in media]
    for p in media:
        if not _warm_url(raw_url(p)): raise RuntimeError(f"файл не появился в raw-кэше: {p}")
    g = "https://graph.facebook.com/v21.0"
    def post(url, **params):
        import urllib.error
        params["access_token"] = tok
        try:
            r = http_json(g + url, data=urllib.parse.urlencode(params).encode(), method="POST")
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:400]
            raise RuntimeError(f"IG HTTP {e.code}: {body}")
        if "error" in r: raise RuntimeError(f"IG: {r['error'].get('message')}")
        return r
    def wait(cid, tries=20):
        for _ in range(tries):
            s = http_json(f"{g}/{cid}?fields=status_code&access_token={tok}")
            if s.get("status_code") == "FINISHED": return
            if s.get("status_code") == "ERROR": raise RuntimeError("IG container ERROR")
            time.sleep(5)
        raise RuntimeError("IG container timeout")
    if len(media) == 1 and is_video(media[0]):
        # Reels: вертикальное видео; обработка дольше, чем у картинки
        params = {"media_type": "REELS", "video_url": raw_url(media[0]),
                  "caption": text, "share_to_feed": "true"}
        if cover:
            cover_path = rel(cover)
            if not _warm_url(raw_url(cover_path)):
                raise RuntimeError(f"обложка не появилась в raw-кэше: {cover_path}")
            params["cover_url"] = raw_url(cover_path)
        cont = post(f"/{ig}/media", **params)
        wait(cont["id"], tries=48)  # до 4 минут на перекодирование
    elif len(media) > 1:
        kids = []
        for p in media:
            c = post(f"/{ig}/media", image_url=raw_url(p), is_carousel_item="true"); kids.append(c["id"])
        cont = post(f"/{ig}/media", media_type="CAROUSEL", children=",".join(kids), caption=text)
        wait(cont["id"])
    else:
        cont = post(f"/{ig}/media", image_url=raw_url(media[0]), caption=text)
        wait(cont["id"])
    time.sleep(15)  # инсте нужно «дойти» после FINISHED
    last = None
    for attempt in range(6):
        try:
            r = post(f"/{ig}/media_publish", creation_id=cont["id"])
            return f"OK media_id={r.get('id')}"
        except RuntimeError as e:
            last = e
            if "2207027" in str(e) or "not available" in str(e).lower():
                time.sleep(20); continue
            raise
    raise RuntimeError(f"не опубликовалось после ожидания: {last}")

def pub_fb(text, media):
    tok, page = env("META_PAGE_TOKEN"), env("FB_PAGE_ID")
    if not tok or not page: return "SKIP: нет ключей"
    g = "https://graph.facebook.com/v21.0"
    if len(media) == 1 and is_video(media[0]):  # видеопост на страницу по публичной ссылке
        rp = rel(media[0])
        if not _warm_url(raw_url(rp)): raise RuntimeError(f"видео не появилось в raw-кэше: {rp}")
        r = http_json(f"{g}/{page}/videos", data=urllib.parse.urlencode(
            {"file_url": raw_url(rp), "description": text, "access_token": tok}).encode(), method="POST")
        if "error" in r: raise RuntimeError(f"FB video: {r['error'].get('message')}")
        return f"OK video_id={r.get('id')}"
    fields = {"message": text, "access_token": tok}
    fbids = []
    for p in media:
        r = http_post_form(f"{g}/{page}/photos", {**fields, "published": "false"}, {"source": p})
        if "error" in r: raise RuntimeError(f"FB photo: {r['error'].get('message')}")
        fbids.append(r["id"])
    for i, fid in enumerate(fbids):
        fields[f"attached_media[{i}]"] = json.dumps({"media_fbid": fid})
    r = http_json(f"{g}/{page}/feed", data=urllib.parse.urlencode(fields).encode(), method="POST")
    if "error" in r: raise RuntimeError(f"FB feed: {r['error'].get('message')}")
    return f"OK post_id={r.get('id')}"

NETWORKS = {"tg": pub_tg, "max": pub_max, "vk": pub_vk, "ig": pub_ig, "fb": pub_fb}

# ---------- Основной цикл ----------

def main():
    global RAW_BASE
    RAW_BASE = env("CONTENT_MEDIA_REPOSITORY") or env("GITHUB_REPOSITORY") or "Tati-irg/content-os"
    now = datetime.now(timezone.utc)
    log = {"run_at": now.isoformat(), "results": []}
    manifests = sorted(QUEUE.glob("*/manifest.json"))
    if not manifests: print("Очередь пуста — делать нечего.")
    for mp in manifests:
        m = json.loads(mp.read_text(encoding="utf-8"))
        slot = m.get("slot_id", mp.parent.name)
        entry = {"slot": slot, "networks": {}}
        try:
            pub_at = datetime.fromisoformat(m["publish_at"])
            if pub_at > now:
                entry["status"] = f"NOT DUE (ждёт {m['publish_at']})"; log["results"].append(entry); continue
            if not m.get("approved") or not m.get("gate2"):
                entry["status"] = "STOP: нет одобрения Таты (approved/gate2)"; log["results"].append(entry); continue
            for net, payload in m.get("networks", {}).items():
                fn = NETWORKS.get(net)
                if not fn:
                    entry["networks"][net] = "SKIP: неизвестная сеть"; continue
                media = [str(mp.parent / p) for p in payload.get("media", [])]
                try:
                    cover = str(mp.parent / payload["cover"]) if payload.get("cover") else None
                    entry["networks"][net] = (
                        fn(payload.get("text", ""), media, cover)
                        if net == "ig" else fn(payload.get("text", ""), media)
                    )
                except Exception as e:
                    entry["networks"][net] = f"ERROR: {e}"
            entry["status"] = "DONE"
            # D-49: если всё вышло без ошибок — видео-исходники СТИРАЕМ (не храним мусор),
            # манифест и картинки уезжают в logs/done/ как обычно.
            # SKIP is not a successful delivery. Keep the package for a later
            # retry when a channel is temporarily unavailable or unconfigured.
            no_err = bool(entry["networks"]) and all(
                str(v).startswith("OK") for v in entry["networks"].values()
            )
            if not no_err:
                entry["status"] = "ERROR: публикация не завершена; пакет оставлен для повтора"
                log["results"].append(entry)
                continue
            done = LOGS / "done" / mp.parent.name
            done.mkdir(parents=True, exist_ok=True)
            for f in mp.parent.iterdir():
                if no_err and is_video(f.name):
                    f.unlink()
                    continue
                f.rename(done / f.name)
            mp.parent.rmdir()
        except Exception as e:
            entry["status"] = f"ERROR: {e}"
        log["results"].append(entry)
    out = LOGS / f"{now.date().isoformat()}.json"
    prev = []
    if out.exists(): prev = json.loads(out.read_text(encoding="utf-8")).get("runs", [])
    prev.append(log)
    out.write_text(json.dumps({"runs": prev}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(log, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    sys.exit(main())
