import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import comfy_panel_utils as utils


def _make_test_png(path, width=1024, height=768, prompt_dict=None):
    def chunk(ctype, data):
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I4s", len(data), ctype) + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    if prompt_dict is not None:
        parts.append(chunk(b"tEXt", b"prompt\x00" + json.dumps(prompt_dict).encode("utf-8")))
    parts.append(chunk(b"IEND", b""))
    path.write_bytes(b"".join(parts))


class PanelUtilsTests(unittest.TestCase):
    def test_extract_png_metadata_reads_resolution_and_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            png = Path(folder) / "sample.png"
            _make_test_png(
                png,
                width=1280,
                height=720,
                prompt_dict={
                    "2": {
                        "class_type": "CLIPTextEncode",
                        "inputs": {"text": "cinematic neon rain in Tokyo streets at night"},
                    }
                },
            )
            meta = utils.extract_png_metadata(str(png))
            self.assertEqual((meta["width"], meta["height"]), (1280, 720))
            self.assertEqual(meta["prompts"], ["cinematic neon rain in Tokyo streets at night"])
            md = utils.format_output_metadata_md(str(png), "sample.png")
            self.assertIn("1280×720", md)
            self.assertIn("Tokyo streets", md)

    def test_filter_and_sort_models(self):
        records = [
            {"path": "loras/a.safetensors", "folder": "loras", "status": "Загрузчик", "size_bytes": 100, "size_str": "100 B", "source": "https://hf.co/a", "date": "2026-01-01", "sort_mtime": 10.0},
            {"path": "checkpoints/big.safetensors", "folder": "checkpoints", "status": "Найден на диске", "size_bytes": 5000, "size_str": "4.9 KB", "source": "—", "date": "2026-01-02", "sort_mtime": 20.0},
            {"path": "vae/v.safetensors", "folder": "vae", "status": "Загрузчик", "size_bytes": 800, "size_str": "800 B", "source": "https://hf.co/v", "date": "2026-01-03", "sort_mtime": 30.0},
        ]
        by_size = utils.filter_and_sort_models(records, sort_by="Самые тяжёлые")
        self.assertEqual([r["path"] for r in by_size], ["checkpoints/big.safetensors", "vae/v.safetensors", "loras/a.safetensors"])

        dl_only = utils.filter_and_sort_models(records, source_filter="Только загрузчик", sort_by="Новые сверху")
        self.assertEqual([r["path"] for r in dl_only], ["vae/v.safetensors", "loras/a.safetensors"])

        searched = utils.filter_and_sort_models(records, search_query="big")
        self.assertEqual(len(searched), 1)
        self.assertEqual(searched[0]["path"], "checkpoints/big.safetensors")

    def test_scan_and_clear_cache_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            c1 = Path(folder) / "hub"
            c2 = Path(folder) / "tmp"
            (c1 / "sub").mkdir(parents=True)
            c2.mkdir()
            (c1 / "sub" / "blob.bin").write_bytes(b"x" * 2048)
            (c2 / "old.zip").write_bytes(b"y" * 1024)

            rows, total, _ = utils.scan_cache_usage([("HF", str(c1)), ("Temp", str(c2))])
            self.assertEqual(len(rows), 2)
            self.assertEqual(total, 3072)

            freed, removed, errors = utils.clear_cache_directories([str(c1), str(c2)])
            self.assertEqual(errors, 0)
            self.assertEqual(freed, 3072)
            self.assertEqual(removed, 2)
            self.assertEqual(list(c1.iterdir()), [])
            self.assertEqual(list(c2.iterdir()), [])

    def test_read_write_editable_text_and_json_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            jf = Path(folder) / "workflow.json"
            jf.write_text('{"a": 1}\n', encoding="utf-8")

            ok, text, _ = utils.read_editable_text_file(str(jf))
            self.assertTrue(ok)
            self.assertIn('"a": 1', text)

            ok_bad, msg_bad = utils.write_editable_text_file(str(jf), "{invalid json")
            self.assertFalse(ok_bad)
            self.assertIn("JSON", msg_bad)
            self.assertEqual(json.loads(jf.read_text(encoding="utf-8")), {"a": 1})

            ok_good, _ = utils.write_editable_text_file(str(jf), '{"a": 2}\n')
            self.assertTrue(ok_good)
            self.assertEqual(json.loads(jf.read_text(encoding="utf-8")), {"a": 2})

    def test_safe_rename_rejects_traversal_and_renames_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            f = Path(folder) / "old.txt"
            f.write_text("hi", encoding="utf-8")
            ok_bad, _ = utils.safe_rename_entry(folder, "old.txt", "../escape.txt")
            self.assertFalse(ok_bad)
            ok_good, _ = utils.safe_rename_entry(folder, "old.txt", "new.txt")
            self.assertTrue(ok_good)
            self.assertTrue((Path(folder) / "new.txt").is_file())
            self.assertFalse(f.exists())

    def test_filter_output_entries_and_create_filtered_zip(self):
        with tempfile.TemporaryDirectory() as folder:
            p1 = Path(folder) / "qwen_001.png"
            p2 = Path(folder) / "flux_002.png"
            p1.write_bytes(b"1111")
            p2.write_bytes(b"2222")
            entries = [
                (str(p1), "qwen_001.png", 4, 20.0),
                (str(p2), "flux_002.png", 4, 10.0),
            ]
            filtered = utils.filter_output_entries(entries, search_query="qwen", limit=10)
            self.assertEqual(len(filtered), 1)

            zip_path = Path(folder) / "out.zip"
            count, _ = utils.create_filtered_zip(filtered, str(zip_path), {".png"})
            self.assertEqual(count, 1)
            with zipfile.ZipFile(zip_path) as zf:
                self.assertEqual(zf.namelist(), ["qwen_001.png"])


if __name__ == "__main__":
    unittest.main()
