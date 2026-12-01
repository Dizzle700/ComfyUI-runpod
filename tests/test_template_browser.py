import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import comfy_template_browser as browser

ROOT = Path(__file__).resolve().parents[1]


class TemplateBrowserTests(unittest.TestCase):
    def test_load_official_templates_filter_sort_and_extract_models(self):
        with tempfile.TemporaryDirectory() as folder:
            tpl_dir = Path(folder)
            index_data = [
                {
                    "title": "Image Generation",
                    "templates": [
                        {
                            "name": "image_qwen_2_1",
                            "title": "Qwen Image 2.1",
                            "date": "2026-09-20",
                            "mediaType": "image",
                            "tags": ["Int8", "Image"],
                            "models": ["Qwen 2.1"],
                        },
                        {
                            "name": "api_paid_kling",
                            "title": "Kling API Video",
                            "date": "2026-10-01",
                            "mediaType": "image",
                            "tags": ["API", "Video"],
                            "models": ["Kling"],
                        },
                    ],
                },
                {
                    "title": "Video Generation",
                    "templates": [
                        {
                            "name": "video_ltx2_t2v",
                            "title": "LTX 2.0 Text to Video",
                            "date": "2026-08-15",
                            "mediaType": "image",
                            "tags": ["Video"],
                            "models": ["LTX 2.0", "T5"],
                        }
                    ],
                },
            ]
            (tpl_dir / "index.ru.json").write_text(json.dumps(index_data), encoding="utf-8")
            (tpl_dir / "image_qwen_2_1.json").write_text(
                json.dumps({
                    "definitions": {
                        "subgraphs": [
                            {
                                "nodes": [
                                    {
                                        "properties": {
                                            "models": [
                                                {
                                                    "name": "qwen.safetensors",
                                                    "directory": "diffusion_models",
                                                    "url": "https://huggingface.co/Comfy-Org/Qwen/resolve/main/qwen.safetensors",
                                                }
                                            ]
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                }),
                encoding="utf-8",
            )

            entries = browser.load_official_templates(templates_dir=tpl_dir, lang="ru")
            self.assertEqual(len(entries), 3)

            # Default hides cloud API and sorts newest first
            visible = browser.filter_and_sort_templates(entries, hide_cloud_api=True, sort_by="📅 Новые сверху (по дате)")
            self.assertEqual([e["short_id"] for e in visible], ["image_qwen_2_1", "video_ltx2_t2v"])

            # Filter by video type
            videos = browser.filter_and_sort_templates(entries, type_filter="🎬 Видео", hide_cloud_api=True)
            self.assertEqual([e["short_id"] for e in videos], ["video_ltx2_t2v"])

            # Sort oldest first
            oldest = browser.filter_and_sort_templates(entries, hide_cloud_api=True, sort_by="📅 Старые сверху")
            self.assertEqual([e["short_id"] for e in oldest], ["video_ltx2_t2v", "image_qwen_2_1"])

            # Lazy model extraction from subgraph + presence check
            qwen_entry = next(e for e in entries if e["short_id"] == "image_qwen_2_1")
            models = browser.resolve_template_models(qwen_entry)
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0]["name"], "qwen.safetensors")

            comfy_dir = Path(folder) / "ComfyUI"
            annotated, present = browser.check_models_presence(models, comfy_dir)
            self.assertEqual(present, 0)
            self.assertFalse(annotated[0]["present"])

            target = comfy_dir / "models" / "diffusion_models" / "qwen.safetensors"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"weights")
            annotated, present = browser.check_models_presence(models, comfy_dir)
            self.assertEqual(present, 1)
            self.assertTrue(annotated[0]["present"])

    def test_load_sqlite_templates_from_project_db(self):
        db = ROOT / "faq" / "templates_models.db"
        entries = browser.load_sqlite_templates(db)
        self.assertGreater(len(entries), 100)
        qwen_hits = browser.filter_and_sort_templates(entries, search_query="Qwen", type_filter="🖼️ Изображение")
        self.assertGreater(len(qwen_hits), 0)
        self.assertTrue(all(item["has_api_json"] for item in qwen_hits))

    def test_template_models_download_passes_env_dict_not_tuple(self):
        import ast

        source = (ROOT / "comfy_control_panel.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                if (
                    isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "build_downloader_env"
                ):
                    self.assertEqual(len(node.targets), 1)
                    self.assertIsInstance(
                        node.targets[0],
                        ast.Tuple,
                        "build_downloader_env() returns a 3-tuple (env, hf_token, civitai_token) and must be unpacked",
                    )

    def test_thumbnail_lookup_and_size_popularity_sorting(self):
        with tempfile.TemporaryDirectory() as folder:
            media_dir = Path(folder) / "media"
            media_dir.mkdir()
            thumb_file = media_dir / "image_flux-1.webp"
            thumb_file.write_bytes(b"RIFFwebp")

            browser._MEDIA_INDEX_CACHE = None
            browser._THUMBNAIL_CACHE.clear()
            with patch.dict(os.environ, {"COMFY_OFFICIAL_MEDIA_DIRS": str(media_dir)}):
                self.assertEqual(browser.resolve_thumbnail_by_id("image_flux"), str(thumb_file))
                self.assertIsNone(browser.resolve_thumbnail_by_id("../secret"))

        entries = [
            {"key": "1", "short_id": "a", "title": "A", "category": "", "type_label": "🖼️ Изображение", "date": "2026-01-01", "source": "Официальные ComfyUI", "is_cloud_api": False, "model_count_hint": 1, "size_bytes": 500, "usage": 10},
            {"key": "2", "short_id": "b", "title": "B", "category": "", "type_label": "🖼️ Изображение", "date": "2026-02-01", "source": "Официальные ComfyUI", "is_cloud_api": False, "model_count_hint": 2, "size_bytes": 2000, "usage": 999},
        ]
        by_pop = browser.filter_and_sort_templates(entries, sort_by="🔥 Популярные")
        self.assertEqual([e["short_id"] for e in by_pop], ["b", "a"])
        by_size = browser.filter_and_sort_templates(entries, sort_by="💾 По размеру")
        self.assertEqual([e["short_id"] for e in by_size], ["b", "a"])


if __name__ == "__main__":
    unittest.main()
