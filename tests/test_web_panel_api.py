import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("COMFY_SECRET_FILE", str(ROOT / ".env.secrets.nonexistent-for-test"))

import comfy_control_panel as panel
import comfy_panel_utils as utils


class WebPanelApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.comfy_dir = self.root / "ComfyUI"
        self.output_dir = self.comfy_dir / "output"
        self.models_dir = self.comfy_dir / "models" / "loras"
        self.tpl_export_dir = self.comfy_dir / "template_apis"
        self.download_dir = self.root / ".downloads"
        for d in (self.output_dir, self.models_dir, self.tpl_export_dir, self.download_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Sample output image & model
        (self.output_dir / "render_001.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.models_dir / "demo_lora.safetensors").write_bytes(b"weights" * 100)
        (self.root / "notes.txt").write_text("hello", encoding="utf-8")
        (self.tpl_export_dir / "89.api.json").write_text('{"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "test"}}}')
        (self.tpl_export_dir / "manifest.json").write_text(json.dumps([
            {
                "id": 89,
                "name": "Test Template",
                "api_json": str(self.tpl_export_dir / "89.api.json"),
                "models": ["models/loras/demo_lora.safetensors"],
                "node_types": [],
            }
        ]))

        self.patches = [
            patch.dict(os.environ, {"PANEL_USER": "admin", "PANEL_PASS": "secret123"}),
            patch.object(panel, "COMFY_DIR", str(self.comfy_dir)),
            patch.object(panel, "OUTPUT_DIR", str(self.output_dir)),
            patch.object(panel, "FILE_MANAGER_ROOT", str(self.root)),
            patch.object(panel, "FILE_DOWNLOAD_DIR", str(self.download_dir)),
            patch.object(panel, "TEMPLATE_EXPORT_DIR", str(self.tpl_export_dir)),
            patch.object(panel, "MODEL_REGISTRY_PATH", str(self.comfy_dir / "models" / ".download-registry.sqlite3")),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

        self.client = TestClient(panel.panel_app)

    def _basic_headers(self):
        token = base64.b64encode(b"admin:secret123").decode("ascii")
        return {"Authorization": f"Basic {token}"}

    def test_healthcheck_openapi_and_root_html(self):
        r_openapi = self.client.get("/openapi.json")
        self.assertEqual(r_openapi.status_code, 200)

        r_root = self.client.get("/")
        self.assertEqual(r_root.status_code, 200)
        self.assertIn("ComfyUI", r_root.text)
        self.assertIn("alpine.min.js", r_root.text)

    def test_template_apis_basic_auth_contract(self):
        self.assertEqual(self.client.get("/template-apis").status_code, 401)
        with patch.object(panel, "comfy_node_types", return_value=set()):
            resp = self.client.get("/template-apis", headers=self._basic_headers())
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]["ready"])

        api_resp = self.client.get("/template-apis/89/api", headers=self._basic_headers())
        self.assertEqual(api_resp.status_code, 200)
        self.assertIn("1", api_resp.json())

    def test_cookie_login_endpoints_and_logout(self):
        self.assertFalse(self.client.get("/api/auth/me").json()["authenticated"])
        self.assertEqual(self.client.get("/api/overview").status_code, 401)

        bad = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        self.assertEqual(bad.status_code, 401)

        ok = self.client.post("/api/auth/login", json={"username": "admin", "password": "secret123"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["ok"])
        self.assertTrue(self.client.get("/api/auth/me").json()["authenticated"])

        ov = self.client.get("/api/overview")
        self.assertEqual(ov.status_code, 200)
        self.assertIn("system", ov.json())

        tpls = self.client.get("/api/templates")
        self.assertEqual(tpls.status_code, 200)
        self.assertIn("items", tpls.json())

        models = self.client.get("/api/models")
        self.assertEqual(models.status_code, 200)
        self.assertEqual(models.json()["total_count"], 1)

        out = self.client.get("/api/output")
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()["total_images"], 1)
        self.assertEqual(out.json()["signature"], ov.json()["output"]["signature"])

        (self.output_dir / "render_002.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        ov2 = self.client.get("/api/overview")
        self.assertEqual(ov2.json()["output"]["count"], 2)
        self.assertNotEqual(ov2.json()["output"]["signature"], ov.json()["output"]["signature"])

        ws = self.client.get("/api/workspace/list")
        self.assertEqual(ws.status_code, 200)
        names = [e["name"] for e in ws.json()["entries"]]
        self.assertIn("notes.txt", names)

        self.client.post("/api/auth/logout")
        self.assertFalse(self.client.get("/api/auth/me").json()["authenticated"])

    def test_workspace_edit_rename_and_deletions(self):
        self.client.post("/api/auth/login", json={"username": "admin", "password": "secret123"})

        txt_get = self.client.get("/api/workspace/text", params={"path": "notes.txt"})
        self.assertEqual(txt_get.status_code, 200)
        self.assertEqual(txt_get.json()["content"], "hello")

        txt_save = self.client.post("/api/workspace/text", json={"path": "notes.txt", "content": "updated"})
        self.assertEqual(txt_save.status_code, 200)
        self.assertEqual((self.root / "notes.txt").read_text(), "updated")

        ren = self.client.post("/api/workspace/rename", json={"path": "", "old_name": "notes.txt", "new_name": "notes2.txt"})
        self.assertEqual(ren.status_code, 200)
        self.assertTrue((self.root / "notes2.txt").is_file())

        del_out = self.client.post("/api/output/delete", json={"paths": ["render_001.png"]})
        self.assertEqual(del_out.status_code, 200)
        self.assertEqual(del_out.json()["removed"], 1)
        self.assertFalse((self.output_dir / "render_001.png").exists())

        del_mod = self.client.post("/api/models/delete", json={"paths": ["loras/demo_lora.safetensors"], "delete_hf_cache": False})
        self.assertEqual(del_mod.status_code, 200)
        self.assertEqual(del_mod.json()["removed"], 1)
        self.assertFalse((self.models_dir / "demo_lora.safetensors").exists())

    def test_thumbnail_traversal_rejected_and_progress_parser(self):
        self.client.post("/api/auth/login", json={"username": "admin", "password": "secret123"})
        bad_thumb = self.client.get("/api/templates/thumb/..%2Fetc%2Fpasswd")
        self.assertIn(bad_thumb.status_code, (400, 404))

        aria = utils.parse_download_progress_line("[#a1b2c3 1.2GiB/4.8GiB(25%) CN:8 DL:145MiB ETA:25s]")
        self.assertEqual(aria["percent"], 25.0)
        self.assertEqual(aria["transferred"], "1.2GiB/4.8GiB")
        self.assertEqual(aria["speed"], "145MiB/s")
        self.assertEqual(aria["eta"], "25s")

        hfx = utils.parse_download_progress_line("hf-xet: получен файл размером 1048576 байт")
        self.assertEqual(hfx["percent"], 100.0)

    def test_batch_load_json_returns_resolution_config(self):
        self.client.post("/api/auth/login", json={"username": "admin", "password": "secret123"})

        wf_mp = {
            "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "portrait"}},
            "49": {
                "class_type": "ResolutionSelector",
                "inputs": {"aspect_ratio": "16:9 (Widescreen)", "megapixels": 1.5, "multiple": 8},
            },
            "5": {"class_type": "EmptyLatentImage", "inputs": {"width": ["49", 0], "height": ["49", 1], "batch_size": 1}},
        }
        resp_mp = self.client.post("/api/batch/load-json", json={"name": "krea.json", "data": wf_mp})
        self.assertEqual(resp_mp.status_code, 200)
        res_mp = resp_mp.json()["resolution"]
        self.assertTrue(res_mp["supported"])
        self.assertEqual(res_mp["mode"], "megapixels")
        self.assertEqual(res_mp["aspect_ratio"], "16:9")

        wf_px = {
            "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "landscape"}},
            "2": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1328, "height": 1328, "batch_size": 1}},
        }
        resp_px = self.client.post("/api/batch/load-json", json={"name": "sd3.json", "data": wf_px})
        self.assertEqual(resp_px.status_code, 200)
        res_px = resp_px.json()["resolution"]
        self.assertTrue(res_px["supported"])
        self.assertEqual(res_px["mode"], "pixels")
        self.assertEqual(res_px["width"], 1328)


if __name__ == "__main__":
    unittest.main()
