"""Turn a visual-role JSON artifact into real carousel and Stories PNG files."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

try:
    from drive_assets import download_image, load_catalog
except ModuleNotFoundError:  # package import in tests
    from .drive_assets import download_image, load_catalog


ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "docs" / "content-os" / "visual" / "drive_photobank.json"
RENDERER = ROOT / "renderer"
SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
KNOWN_ICONS = {"moon", "heart", "bolt", "user", "users", "msg", "clock", "layers",
               "alert", "target", "home", "brain", "check", "shield", "eye", "book"}
VERIFIED_FACE_PHOTO = "1_k8VAjP_of1MKgzytj5PE19aZkkYC_wv"
STORY_FEED_LABEL = "НОВЫЙ ПОСТ УЖЕ В ЛЕНТЕ"
GENERIC_COVER_LABELS = {
    "женщины", "мужчины", "отношения", "секс", "кейсы", "кейс", "наука",
    "психология", "семья", "родительство", "тревога",
}


def parse_visual_payload(content: str) -> dict:
    text = content.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL | re.I)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("visual role did not return a JSON production specification")
        text = text[start:end + 1]
    payload = json.loads(text)
    if not isinstance(payload.get("visual_specs"), list) or not payload["visual_specs"]:
        raise ValueError("visual production specification has no visual_specs")
    return payload


def _safe_name(value: str, label: str) -> str:
    if not SAFE_NAME.fullmatch(value):
        raise ValueError(f"unsafe {label}")
    return value


def _photos(payload: dict) -> set[str]:
    result = set()
    for item in payload.get("visual_specs", []):
        for slide in (item.get("spec") or {}).get("slides", []):
            if slide.get("photo"):
                result.add(str(slide["photo"]))
    for item in payload.get("stories", []):
        if item.get("photo"):
            result.add(str(item["photo"]))
    return result


def synchronize_story_cover_photos(payload: dict) -> None:
    """Force each feed Story to reuse that day's exact cover photo."""
    cover_by_day: dict[int, str] = {}
    for item in payload.get("visual_specs") or []:
        match = re.search(r"(?:^|-)day-?([1-7])(?:-|$)", str(item.get("name", "")), re.I)
        if not match:
            continue
        for slide in (item.get("spec") or {}).get("slides") or []:
            if slide.get("layout") == "cover" and slide.get("photo"):
                cover_by_day[int(match.group(1))] = str(slide["photo"])
                break
    for story in payload.get("stories") or []:
        match = re.search(r"(?:^|-)day-?([1-7])(?:-|$)", str(story.get("file", "")), re.I)
        if match and int(match.group(1)) in cover_by_day:
            story["photo"] = cover_by_day[int(match.group(1))]


def apply_face_autofix(spec: dict, diagnostic: str, attempt: int = 0) -> bool:
    """Apply renderer face hints once, without asking Tata to move text by coordinates."""
    changed = False
    slides = spec.get("slides") or []
    for match in re.finditer(r"(?m)^slide_(\d+)\.png\s+cover\s+scale=[\d.]+\s+OVERFLOW\s*$", diagnostic):
        index = int(match.group(1)) - 1
        if index < 0 or index >= len(slides):
            continue
        slide = slides[index]
        if slide.get("layout") != "cover":
            continue
        old_size = int(slide.get("title_size") or 90)
        new_size = max(30, int(old_size * .78))
        updates = {"title_size": new_size, "title_top": 70, "title_bottom": 150,
                   "hide_cover_nav": True}
        for field, value in updates.items():
            changed = slide.get(field) != value or changed
            slide[field] = value
    for line in diagnostic.splitlines():
        if not line.startswith("AUTOFIX "):
            continue
        try:
            hint = json.loads(line.removeprefix("AUTOFIX "))
            slide = slides[int(hint["slide"]) - 1]
        except (ValueError, IndexError, KeyError, TypeError, json.JSONDecodeError):
            continue
        if hint.get("action") == "move_cover_text" and slide.get("layout") == "cover":
            before = {field: slide.get(field) for field in (
                "title_left", "title_width", "label_left", "label_width", "title_size"
            )}
            for field in ("title_left", "title_width", "label_left", "label_width"):
                value = int(hint[field])
                changed = slide.get(field) != value or changed
                slide[field] = value
            if hint.get("hide_cover_nav"):
                changed = not slide.get("hide_cover_nav") or changed
                slide["hide_cover_nav"] = True
            if hint.get("title_size"):
                value = int(hint["title_size"])
                changed = slide.get("title_size") != value or changed
                slide["title_size"] = value
            after = {field: slide.get(field) for field in before}
            if before == after:
                current_size = int(slide.get("title_size") or 76)
                smaller = max(40, int(current_size * .84))
                if smaller < current_size:
                    slide["title_size"] = smaller
                    changed = True
            if attempt >= 3 and slide.get("photo") != VERIFIED_FACE_PHOTO:
                slide["photo"] = VERIFIED_FACE_PHOTO
                slide["zoom"], slide["focus"] = 1.0, [50, 20]
                changed = True
        elif hint.get("action") == "remove_internal_photo" and slide.get("layout") != "cover":
            changed = bool(slide.pop("photo", None)) or changed
        elif hint.get("action") == "adjust_cover_crop" and slide.get("layout") == "cover":
            zoom, focus = float(hint.get("zoom", 1.0)), list(hint.get("focus") or [50, 20])
            changed = slide.get("zoom") != zoom or slide.get("focus") != focus or changed
            slide["zoom"], slide["focus"] = zoom, focus
        elif hint.get("action") == "replace_cover_photo" and slide.get("layout") == "cover":
            changed = slide.get("photo") != VERIFIED_FACE_PHOTO or changed
            slide["photo"] = VERIFIED_FACE_PHOTO
            slide["zoom"], slide["focus"] = 1.0, [50, 20]
    return changed


def normalize_visual_spec(spec: dict) -> None:
    """Replace harmless model formatting variations with renderer-safe equivalents."""
    for slide in spec.get("slides") or []:
        if slide.get("layout") == "list" and isinstance(slide.get("items"), list):
            slide["items"] = [item if isinstance(item, dict) else {"title": str(item)} for item in slide["items"]]
            for item in slide["items"]:
                if item.get("icon") not in KNOWN_ICONS:
                    item["icon"] = "check"


def validate_carousel_size(name: str, spec: dict) -> None:
    """Use only as many slides as the material can substantively support."""
    if "carousel" not in name.lower():
        return
    count = len(spec.get("slides") or [])
    if not 4 <= count <= 10:
        raise ValueError(
            f"carousel {name} must contain 4–10 meaningful slides; got {count}. "
            "Do not add filler to reach a fixed count or omit substance to fit the limit."
        )


def validate_visual_copy(name: str, spec: dict) -> None:
    """Reject rubric badges and visibly underfilled internal carousel slides."""
    slides = spec.get("slides") or []
    if not slides:
        raise ValueError(f"visual {name} has no slides")
    cover = slides[0]
    label = re.sub(r"[^a-zа-яё0-9 ]", "", str(cover.get("label", "")).lower()).strip()
    if label in GENERIC_COVER_LABELS:
        raise ValueError(
            f"cover {name} uses rubric '{cover.get('label')}' as its accent. "
            "The accent must carry a meaningful hook or tension, not name the topic."
        )
    if "carousel" not in name.lower():
        return
    for index, slide in enumerate(slides[1:-1], 2):
        if slide.get("layout") in {"list", "steps", "quote"}:
            continue
        copy = " ".join(str(slide.get(field, "")) for field in ("heading", "body", "intro"))
        copy = re.sub(r"\s+", " ", copy).strip()
        sentences = len(re.findall(r"[.!?](?:\s|$)", copy))
        if len(copy) < 115 or sentences < 2:
            raise ValueError(
                f"carousel {name} slide {index} is too sparse ({len(copy)} chars, "
                f"{sentences} complete thoughts). Merge it with a related slide or "
                "add a second substantive thought; do not stretch a slogan over a full slide."
            )


def validate_weekly_package(payload: dict, expected_days: set[int] | None = None) -> None:
    """Require a main visual and Story only for currently approved day blocks."""
    expected = set(expected_days or range(1, 8))
    visual_days = set()
    story_days = set()
    for item in payload.get("visual_specs") or []:
        match = re.search(r"(?:^|-)day-?([1-7])(?:-|$)", str(item.get("name", "")), re.I)
        if match:
            visual_days.add(int(match.group(1)))
    for item in payload.get("stories") or []:
        match = re.search(r"(?:^|-)day-?([1-7])(?:-|$)", str(item.get("file", "")), re.I)
        if match:
            story_days.add(int(match.group(1)))
    missing_visuals = sorted(expected - visual_days)
    missing_stories = sorted(expected - story_days)
    if missing_visuals or missing_stories:
        raise ValueError(
            "incomplete weekly visual package: "
            f"missing main visuals for days {missing_visuals or 'none'}; "
            f"missing Stories for days {missing_stories or 'none'}. "
            "Create the complete package for all seven days in one response."
        )


def _produce_visuals(content: str, revision_folder: Path,
                     catalog_path: Path = CATALOG, require_week: bool = False,
                     require_case_scenes: bool = False,
                     expected_days: set[int] | None = None) -> list[Path]:
    payload = parse_visual_payload(content)
    if require_case_scenes:
        scenes = payload.get("case_scenes") or []
        if len(scenes) < 3:
            raise ValueError(
                "CASE_SCENE_BRIEF_MISSING: the case has no complete storyboard. "
                "Return the case to writing first; do not request images from Klava yet."
            )
        real_scene_files = []
        for item in scenes:
            value = str(item.get("generated_file") or "")
            candidate = (revision_folder / value).resolve() if value else None
            if (candidate and revision_folder.resolve() in candidate.parents
                    and candidate.is_file()
                    and candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}):
                real_scene_files.append(candidate)
        if len(real_scene_files) != len(scenes):
            briefs = "; ".join(
                f"{item.get('scene_id', index + 1)}: "
                f"{str(item.get('prompt') or item.get('description') or '').strip()[:240]}"
                for index, item in enumerate(scenes[:5])
            )
            raise ValueError(
                "case visual package is incomplete: at least three separately generated "
                "story-scene images are required; Tata's portrait and ordinary text slides "
                "do not count. ROUTE: KLAVA_CHATGPT_IMAGE_HANDOFF. "
                "Create these images with Klava in ChatGPT, then return the real files to "
                f"Content OS. Scene brief: {briefs or 'the visual role did not provide scene prompts'}"
            )
    synchronize_story_cover_photos(payload)
    if require_week:
        validate_weekly_package(payload, expected_days)
    catalog = load_catalog(catalog_path)
    output = revision_folder / "visual_files"
    photos = output / "_photos"
    photos.mkdir(parents=True, exist_ok=True)
    requested_photos = _photos(payload)
    if VERIFIED_FACE_PHOTO in catalog and any(slide.get("layout") == "cover" and slide.get("photo")
           for item in payload.get("visual_specs", []) for slide in (item.get("spec") or {}).get("slides", [])):
        requested_photos.add(VERIFIED_FACE_PHOTO)
    for file_id in sorted(requested_photos):
        item = catalog.get(file_id)
        if item is None:
            raise ValueError("visual specification used a photo outside the approved catalog")
        suffix = ".jpg" if item.get("mime_type") == "image/jpeg" else ".png"
        download_image(file_id, catalog_path, photos / f"{file_id}_source{suffix}")

    made = []
    if require_case_scenes:
        scene_dir = output / "case-scenes"
        scene_dir.mkdir(parents=True, exist_ok=True)
        for index, source in enumerate(real_scene_files, 1):
            if source.suffix.lower() == ".gif":
                target = scene_dir / f"scene-{index:02d}.mp4"
                run = subprocess.run([
                    "ffmpeg", "-v", "error", "-y", "-i", str(source),
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                    "-movflags", "+faststart", str(target),
                ], text=True, capture_output=True, timeout=180)
                if run.returncode:
                    raise ValueError("could not convert case GIF to MP4: " + run.stderr[-500:])
            else:
                target = scene_dir / f"scene-{index:02d}{source.suffix.lower()}"
                shutil.copy2(source, target)
            made.append(target)
    env = {**os.environ, "PHOTO_DIR": str(photos)}
    for item in payload["visual_specs"]:
        name = _safe_name(str(item.get("name", "")), "visual name")
        spec = item.get("spec")
        if not isinstance(spec, dict):
            raise ValueError("visual spec must be an object")
        normalize_visual_spec(spec)
        validate_carousel_size(name, spec)
        validate_visual_copy(name, spec)
        spec["photo_dir"] = str(photos)
        target = output / name
        target.mkdir(parents=True, exist_ok=True)
        spec_path = target / "spec.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
        for _attempt in range(8):
            run = subprocess.run(
                ["node", str(RENDERER / "render.js"), str(spec_path), str(target)],
                text=True, capture_output=True, timeout=180, env=env,
            )
            if not run.returncode:
                break
            diagnostic = (run.stdout or "") + "\n" + (run.stderr or "")
            if not apply_face_autofix(spec, diagnostic, _attempt):
                break
            spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
        if run.returncode:
            raise ValueError("carousel renderer failed: " + (run.stderr or run.stdout)[-600:])
        made.extend(sorted(target.glob("slide_*.png")))

    stories = payload.get("stories") or []
    if stories:
        for item in stories:
            item["file"] = _safe_name(str(item.get("file", "")), "story filename") + ".png"
            item["label"] = STORY_FEED_LABEL
        story_dir = output / "stories"
        story_spec = output / "stories.json"
        story_spec.write_text(json.dumps(stories, ensure_ascii=False, indent=2), encoding="utf-8")
        run = subprocess.run(
            ["node", str(RENDERER / "story.js"), str(story_spec), str(story_dir)],
            text=True, capture_output=True, timeout=180, env=env,
        )
        if run.returncode:
            raise ValueError("Stories renderer failed: " + (run.stderr or run.stdout)[-600:])
        made.extend(sorted(story_dir.glob("*.png")))
    if not made:
        raise ValueError("visual production created no image files")
    return made


def produce_visuals(content: str, revision_folder: Path,
                    catalog_path: Path = CATALOG, require_week: bool = False,
                    require_case_scenes: bool = False,
                    expected_days: set[int] | None = None) -> list[Path]:
    """Render all files atomically: a failed slide never leaves an approvable partial set."""
    output = revision_folder / "visual_files"
    if output.exists():
        shutil.rmtree(output)
    try:
        return _produce_visuals(
            content, revision_folder, catalog_path, require_week, require_case_scenes,
            expected_days,
        )
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise

