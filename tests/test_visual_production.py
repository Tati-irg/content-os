import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from coordinator.visual_production import (
    apply_face_autofix, normalize_visual_spec, parse_visual_payload, produce_visuals,
    synchronize_story_cover_photos, validate_carousel_size, validate_weekly_package,
    validate_visual_copy,
)


class VisualProductionTest(unittest.TestCase):
    def test_story_uses_exact_photo_from_same_day_cover(self):
        payload = {
            "visual_specs": [{
                "name": "day-2-carousel",
                "spec": {"slides": [
                    {"layout": "cover", "photo": "cover-photo"},
                    {"layout": "text", "heading": "x"},
                ]},
            }],
            "stories": [{"file": "day-2-story", "photo": "other-photo"}],
        }
        synchronize_story_cover_photos(payload)
        self.assertEqual(payload["stories"][0]["photo"], "cover-photo")

    def test_parses_plain_or_fenced_json(self):
        value = {"visual_specs": [{"name": "day-1", "spec": {}}]}
        raw = json.dumps(value)
        self.assertEqual(parse_visual_payload(raw), value)
        self.assertEqual(parse_visual_payload("```json\n" + raw + "\n```"), value)

    def test_requires_real_specs(self):
        with self.assertRaisesRegex(ValueError, "no visual_specs"):
            parse_visual_payload('{"visual_specs": []}')

    def test_failed_render_removes_partial_visual_set(self):
        payload = json.dumps({"visual_specs": [{"name": "day-1", "spec": {
            "template": "T02", "slides": [{"layout": "cover", "title": "x", "photo": "p1"}]
        }}]})
        with TemporaryDirectory() as tmp, \
             patch("coordinator.visual_production.load_catalog", return_value={"p1": {"mime_type": "image/jpeg"}}), \
             patch("coordinator.visual_production.download_image", side_effect=lambda _id, _cat, target: Path(target).write_bytes(b"photo")), \
             patch("coordinator.visual_production.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "bad visual"
            run.return_value.stdout = ""
            with self.assertRaisesRegex(ValueError, "renderer failed"):
                produce_visuals(payload, Path(tmp), Path(tmp) / "catalog.json")
            self.assertFalse((Path(tmp) / "visual_files").exists())

    def test_case_requires_storyboard_before_requesting_images(self):
        payload = json.dumps({
            "visual_specs": [{"name": "day-1-case", "spec": {
                "template": "T02", "slides": [{"layout": "cover", "title": "x"}]
            }}],
            "case_scenes": [{"scene_id": "s1", "prompt": "description only"}],
        })
        with TemporaryDirectory() as tmp, self.assertRaisesRegex(
            ValueError, "CASE_SCENE_BRIEF_MISSING"
        ):
            produce_visuals(
                payload, Path(tmp), Path(tmp) / "catalog.json", require_case_scenes=True
            )

    def test_complete_storyboard_hands_real_image_work_to_klava(self):
        payload = json.dumps({
            "visual_specs": [{"name": "day-1-case", "spec": {
                "template": "T02", "slides": [{"layout": "cover", "title": "x"}]
            }}],
            "case_scenes": [
                {"scene_id": f"s{index}", "prompt": f"scene {index}"}
                for index in range(1, 4)
            ],
        })
        with TemporaryDirectory() as tmp, self.assertRaisesRegex(
            ValueError, "KLAVA_CHATGPT_IMAGE_HANDOFF"
        ):
            produce_visuals(
                payload, Path(tmp), Path(tmp) / "catalog.json", require_case_scenes=True
            )

    def test_face_autofix_moves_cover_and_removes_internal_photo(self):
        spec = {"slides": [
            {"layout": "cover", "photo": "p1", "title": "x"},
            {"layout": "quote", "photo": "p2", "quote": "y"},
        ]}
        diagnostic = "\n".join([
            'AUTOFIX {"slide":1,"action":"move_cover_text","side":"left","title_left":80,"title_width":430,"label_left":80,"label_width":430}',
            'AUTOFIX {"slide":2,"action":"remove_internal_photo"}',
        ])
        self.assertTrue(apply_face_autofix(spec, diagnostic))
        self.assertEqual(spec["slides"][0]["title_width"], 430)
        self.assertNotIn("photo", spec["slides"][1])

    def test_repeated_face_collision_shrinks_text_then_replaces_photo(self):
        spec = {"slides": [{
            "layout": "cover", "photo": "crowded", "title": "x",
            "title_left": 80, "title_width": 430, "label_left": 80,
            "label_width": 430, "title_size": 60,
        }]}
        diagnostic = 'AUTOFIX {"slide":1,"action":"move_cover_text","title_left":80,"title_width":430,"label_left":80,"label_width":430,"title_size":60}'
        self.assertTrue(apply_face_autofix(spec, diagnostic, 1))
        self.assertLess(spec["slides"][0]["title_size"], 60)
        spec["slides"][0]["title_size"] = 60
        self.assertTrue(apply_face_autofix(spec, diagnostic, 3))
        self.assertEqual(spec["slides"][0]["photo"], "1_k8VAjP_of1MKgzytj5PE19aZkkYC_wv")

    def test_normalizes_list_items_and_unknown_icons(self):
        spec = {"slides": [{"layout": "list", "items": ["Первый", {"title": "Второй", "icon": "sparkle"}]}]}
        normalize_visual_spec(spec)
        self.assertEqual(spec["slides"][0]["items"][0], {"title": "Первый", "icon": "check"})
        self.assertEqual(spec["slides"][0]["items"][1]["icon"], "check")

    def test_face_autofix_adjusts_crop_then_replaces_cover_photo(self):
        spec = {"slides": [{"layout": "cover", "photo": "bad", "title": "x"}]}
        crop = 'AUTOFIX {"slide":1,"action":"adjust_cover_crop","zoom":1.0,"focus":[50,20]}'
        self.assertTrue(apply_face_autofix(spec, crop))
        self.assertEqual(spec["slides"][0]["zoom"], 1.0)
        replace = 'AUTOFIX {"slide":1,"action":"replace_cover_photo"}'
        self.assertTrue(apply_face_autofix(spec, replace))
        self.assertEqual(spec["slides"][0]["photo"], "1_k8VAjP_of1MKgzytj5PE19aZkkYC_wv")

    def test_cover_overflow_reduces_title_and_expands_box(self):
        spec = {"slides": [{"layout": "cover", "title": "Очень длинный заголовок", "title_size": 90}]}
        diagnostic = "slide_01.png  cover  scale=0.72  OVERFLOW"
        self.assertTrue(apply_face_autofix(spec, diagnostic))
        slide = spec["slides"][0]
        self.assertEqual(slide["title_size"], 70)
        self.assertEqual(slide["title_bottom"], 150)
        self.assertTrue(slide["hide_cover_nav"])

    def test_carousel_uses_content_driven_four_to_ten_slides(self):
        with self.assertRaisesRegex(ValueError, "4–10 meaningful slides"):
            validate_carousel_size("day-1-carousel", {"slides": [{}] * 3})
        validate_carousel_size("day-1-carousel", {"slides": [{}] * 4})
        validate_carousel_size("day-1-carousel", {"slides": [{}] * 5})
        validate_carousel_size("day-1-carousel", {"slides": [{}] * 7})
        validate_carousel_size("day-1-carousel", {"slides": [{}] * 10})
        with self.assertRaisesRegex(ValueError, "4–10 meaningful slides"):
            validate_carousel_size("day-1-carousel", {"slides": [{}] * 11})

    def test_single_reels_cover_is_not_treated_as_carousel(self):
        validate_carousel_size("day-1-reels-cover", {"slides": [{}]})

    def test_rejects_rubric_as_cover_accent(self):
        with self.assertRaisesRegex(ValueError, "rubric 'СЕКС'"):
            validate_visual_copy("day-1-cover", {"slides": [
                {"layout": "cover", "title": "Почему пропало желание", "label": "СЕКС"}
            ]})

    def test_rejects_sparse_internal_text_slide(self):
        spec = {"slides": [
            {"layout": "cover", "title": "x", "label": "Скрытое напряжение"},
            {"layout": "text", "heading": "Тело не обманешь", "body": "Оно всё помнит."},
            {"layout": "cta", "heading": "Продолжим", "body": "x"},
        ]}
        with self.assertRaisesRegex(ValueError, "too sparse"):
            validate_visual_copy("day-1-carousel", spec)

    def test_accepts_two_substantive_thoughts_on_internal_slide(self):
        body = ("Тело может блокировать влечение, когда рядом долго копится фоновая злость. "
                "Это не приговор отношениям, а сигнал, что эмоциональный контакт требует внимания.")
        spec = {"slides": [
            {"layout": "cover", "title": "x", "label": "Скрытое напряжение"},
            {"layout": "text", "heading": "Тело не обманешь", "body": body},
            {"layout": "cta", "heading": "Продолжим", "body": "x"},
        ]}
        validate_visual_copy("day-1-carousel", spec)

    def test_weekly_package_requires_main_visual_and_story_for_every_day(self):
        complete = {
            "visual_specs": [{"name": f"day-{day}-cover", "spec": {}} for day in range(1, 8)],
            "stories": [{"file": f"day-{day}-story"} for day in range(1, 8)],
        }
        validate_weekly_package(complete)
        complete["stories"].pop()
        with self.assertRaisesRegex(ValueError, r"missing Stories for days \[7\]"):
            validate_weekly_package(complete)

    def test_partial_week_requires_only_approved_day_blocks(self):
        partial = {
            "visual_specs": [
                {"name": f"day-{day}-cover", "spec": {}} for day in range(2, 7)
            ],
            "stories": [{"file": f"day-{day}-story"} for day in range(2, 7)],
        }
        validate_weekly_package(partial, {2, 3, 4, 5, 6})
        partial["stories"].pop()
        with self.assertRaisesRegex(ValueError, r"missing Stories for days \[6\]"):
            validate_weekly_package(partial, {2, 3, 4, 5, 6})


if __name__ == "__main__":
    unittest.main()
