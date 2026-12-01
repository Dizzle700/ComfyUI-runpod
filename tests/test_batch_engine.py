import copy
from pathlib import Path
import random
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import comfy_batch_engine as engine


SAMPLE_WORKFLOW = {
    "1": {
        "class_type": "UNETLoader",
        "inputs": {"unet_name": "flux/krea2_turbo_fp8_scaled.safetensors"},
    },
    "2": {
        "class_type": "CLIPTextEncode",
        "inputs": {"text": "masterpiece, detailed portrait of a red fox in snow"},
    },
    "3": {
        "class_type": "CLIPTextEncode",
        "inputs": {"negative": "blurry, low quality, bad anatomy"},
    },
    "4": {
        "class_type": "KSampler",
        "inputs": {"seed": 42, "steps": 8, "sampler_name": "euler"},
    },
    "5": {
        "class_type": "SaveImage",
        "inputs": {"filename_prefix": "ComfyUI"},
    },
}


class BatchEngineTests(unittest.TestCase):
    def test_detect_prompt_nodes_prefers_positive_clip_encode(self):
        nodes = engine.detect_prompt_nodes(SAMPLE_WORKFLOW)
        self.assertGreaterEqual(len(nodes), 3)
        self.assertEqual(nodes[0]["node_id"], "2")
        self.assertEqual(nodes[0]["input_key"], "text")
        self.assertTrue(nodes[0]["label"].startswith("⭐"))

    def test_detect_prompt_nodes_respects_comfy_switch_node(self):
        qwen_switch_wf = {
            "459:471": {
                "class_type": "TextGenerate",
                "inputs": {
                    "prompt": "A young woman with long wavy brown hair stands against a studio wall",
                    "system_prompt": ["459:475", 0],
                },
            },
            "459:475": {
                "class_type": "PrimitiveStringMultiline",
                "inputs": {
                    "value": "# Image Prompt Rewriting Expert\nYou turn a user's image request into a detailed prompt",
                },
            },
            "459:474": {
                "class_type": "ComfySwitchNode",
                "inputs": {
                    "switch": False,
                    "on_false": "A photorealistic low-angle shot looking up at a young woman posing outdoors",
                    "on_true": ["459:471", 0],
                },
            },
        }
        nodes_false = engine.detect_prompt_nodes(qwen_switch_wf)
        self.assertEqual(nodes_false[0]["node_id"], "459:474")
        self.assertEqual(nodes_false[0]["input_key"], "on_false")

        qwen_switch_wf["459:474"]["inputs"]["switch"] = True
        nodes_true = engine.detect_prompt_nodes(qwen_switch_wf)
        self.assertEqual(nodes_true[0]["node_id"], "459:471")
        self.assertEqual(nodes_true[0]["input_key"], "prompt")

    def test_extract_model_name_and_sanitize(self):
        self.assertEqual(engine.extract_model_name(SAMPLE_WORKFLOW), "krea2_turbo_fp8_scaled")
        self.assertEqual(engine.sanitize_folder_name("My Model: v2/beta"), "My_Model_v2beta")

    def test_randomize_seeds_and_apply_prefix(self):
        wf = copy.deepcopy(SAMPLE_WORKFLOW)
        changed = engine.randomize_workflow_seeds(wf, rng=random.Random(123))
        self.assertEqual(changed, 1)
        self.assertNotEqual(wf["4"]["inputs"]["seed"], 42)
        self.assertEqual(engine.apply_filename_prefix(wf, "my_batch"), 1)
        self.assertEqual(wf["5"]["inputs"]["filename_prefix"], "my_batch")

    def test_parse_prompts_text_skips_blank_lines(self):
        prompts = engine.parse_prompts_text("  first prompt \n\n  \nsecond prompt\n")
        self.assertEqual(prompts, ["first prompt", "second prompt"])

    def test_runner_validates_target_node_before_starting(self):
        runner = engine.BatchRunner(poll_interval=0.01)
        ok, msg = runner.start("http://127.0.0.1:8188", SAMPLE_WORKFLOW, "999", "text", ["hello"])
        self.assertFalse(ok)
        self.assertIn("999", msg)

    def test_runner_sequential_completes_and_captures_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            out_dir = Path(folder)
            generated_file = out_dir / "batch_00001_.png"
            generated_file.write_bytes(b"\x89PNG\r\n\x1a\n")

            submitted_payloads = []

            def fake_http(url, payload=None, timeout=15):
                if url.endswith("/prompt"):
                    submitted_payloads.append(payload)
                    idx = len(submitted_payloads)
                    return 200, {"prompt_id": f"pid-{idx}"}
                if "/history/pid-" in url:
                    pid = url.rsplit("/", 1)[-1]
                    return 200, {
                        pid: {
                            "status": {"status_str": "success"},
                            "outputs": {
                                "5": {
                                    "images": [
                                        {"filename": "batch_00001_.png", "subfolder": "", "type": "output"}
                                    ]
                                }
                            },
                        }
                    }
                return 200, {"queue_running": [], "queue_pending": []}

            runner = engine.BatchRunner(poll_interval=0.01)
            with patch.object(engine, "_http_json", side_effect=fake_http):
                ok, _ = runner.start(
                    "http://127.0.0.1:8188/",
                    SAMPLE_WORKFLOW,
                    "2",
                    "text",
                    ["prompt one", "prompt two"],
                    sequential=True,
                    randomize_seeds=True,
                    filename_prefix="my_prefix",
                    output_dir=str(out_dir),
                )
                self.assertTrue(ok)
                deadline = time.time() + 5
                while runner.is_running() and time.time() < deadline:
                    time.sleep(0.02)

            snap = runner.snapshot()
            self.assertFalse(snap["running"])
            self.assertEqual(snap["succeeded"], 2)
            self.assertEqual(snap["failed"], 0)
            self.assertEqual(snap["last_image"], str(generated_file))
            self.assertEqual(snap["last_prompt"], "prompt two")
            self.assertEqual(len(submitted_payloads), 2)
            self.assertEqual(submitted_payloads[0]["prompt"]["2"]["inputs"]["text"], "prompt one")
            self.assertEqual(submitted_payloads[1]["prompt"]["2"]["inputs"]["text"], "prompt two")
            self.assertEqual(submitted_payloads[0]["prompt"]["5"]["inputs"]["filename_prefix"], "my_prefix")
            self.assertNotEqual(
                submitted_payloads[0]["prompt"]["4"]["inputs"]["seed"],
                submitted_payloads[1]["prompt"]["4"]["inputs"]["seed"],
            )

    def test_runner_burst_mode_queues_all_immediately(self):
        queued = []

        def fake_http(url, payload=None, timeout=15):
            if url.endswith("/prompt"):
                queued.append(payload["prompt"]["2"]["inputs"]["text"])
                return 200, {"prompt_id": f"pid-{len(queued)}"}
            raise AssertionError(f"Unexpected poll in burst mode: {url}")

        runner = engine.BatchRunner(poll_interval=0.01)
        with patch.object(engine, "_http_json", side_effect=fake_http):
            ok, _ = runner.start(
                "http://127.0.0.1:8188",
                SAMPLE_WORKFLOW,
                "2",
                "text",
                ["p1", "p2", "p3"],
                sequential=False,
            )
            self.assertTrue(ok)
            deadline = time.time() + 5
            while runner.is_running() and time.time() < deadline:
                time.sleep(0.02)

        snap = runner.snapshot()
        self.assertEqual(queued, ["p1", "p2", "p3"])
        self.assertEqual(snap["succeeded"], 3)

    def test_runner_aborts_after_consecutive_failures(self):
        calls = 0

        def fake_http(url, payload=None, timeout=15):
            nonlocal calls
            calls += 1
            raise OSError("connection refused")

        runner = engine.BatchRunner(poll_interval=0.01)
        with patch.object(engine, "_http_json", side_effect=fake_http):
            ok, _ = runner.start(
                "http://127.0.0.1:8188",
                SAMPLE_WORKFLOW,
                "2",
                "text",
                ["p1", "p2", "p3", "p4", "p5"],
                sequential=True,
            )
            self.assertTrue(ok)
            deadline = time.time() + 5
            while runner.is_running() and time.time() < deadline:
                time.sleep(0.02)

        snap = runner.snapshot()
        self.assertEqual(calls, engine.MAX_CONSECUTIVE_FAILURES)
        self.assertEqual(snap["failed"], engine.MAX_CONSECUTIVE_FAILURES)
        self.assertEqual(snap["succeeded"], 0)

    def test_fetch_latest_workflow_and_free_vram(self):
        history_payload = {
            "old-pid": {"prompt": [1, "old-pid", {"1": {"class_type": "Old"}}]},
            "new-pid": {"prompt": [5, "new-pid", SAMPLE_WORKFLOW]},
        }

        def fake_http(url, payload=None, timeout=10):
            if "/history" in url:
                return 200, history_payload
            if url.endswith("/free"):
                self.assertEqual(payload, {"unload_models": True, "free_memory": True})
                return 200, {}
            raise AssertionError(url)

        with patch.object(engine, "_http_json", side_effect=fake_http):
            wf, pid = engine.fetch_latest_workflow("http://127.0.0.1:8188")
            self.assertEqual(pid, "new-pid")
            self.assertEqual(wf, SAMPLE_WORKFLOW)

            ok, msg = engine.free_comfy_vram("http://127.0.0.1:8188")
            self.assertTrue(ok)
            self.assertIn("VRAM", msg)

    def test_runner_repeats_and_on_complete_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            out_dir = Path(folder)
            f1 = out_dir / "img1.png"
            f1.write_bytes(b"png")
            submitted = []
            callback_result = {}

            def fake_http(url, payload=None, timeout=15):
                if url.endswith("/prompt"):
                    submitted.append(payload["prompt"]["2"]["inputs"]["text"])
                    return 200, {"prompt_id": f"pid-{len(submitted)}"}
                if "/history/pid-" in url:
                    pid = url.rsplit("/", 1)[-1]
                    return 200, {
                        pid: {
                            "status": {"status_str": "success"},
                            "outputs": {"5": {"images": [{"filename": "img1.png", "subfolder": "", "type": "output"}]}},
                        }
                    }
                return 200, {"queue_running": [], "queue_pending": []}

            def on_done(files, summary):
                callback_result["files"] = files
                callback_result["summary"] = summary

            runner = engine.BatchRunner(poll_interval=0.01)
            with patch.object(engine, "_http_json", side_effect=fake_http):
                ok, _ = runner.start(
                    "http://127.0.0.1:8188",
                    SAMPLE_WORKFLOW,
                    "2",
                    "text",
                    ["alpha", "beta"],
                    sequential=True,
                    repeats=2,
                    output_dir=str(out_dir),
                    on_complete=on_done,
                )
                self.assertTrue(ok)
                deadline = time.time() + 5
                while runner.is_running() and time.time() < deadline:
                    time.sleep(0.02)

            self.assertEqual(submitted, ["alpha", "alpha", "beta", "beta"])
            self.assertEqual(callback_result.get("files"), [str(f1)])
            self.assertIn("4/4", callback_result.get("summary", ""))

    def test_detect_and_apply_resolution_selector_megapixels_and_pixels(self):
        wf = {
            "49": {
                "class_type": "ResolutionSelector",
                "inputs": {"aspect_ratio": "3:2 (Photo)", "megapixels": 7.0, "multiple": 8},
            },
            "30:5": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": ["49", 0], "height": ["49", 1], "batch_size": 1},
            },
        }
        cfg = engine.detect_resolution_config(wf)
        self.assertTrue(cfg["supported"])
        self.assertEqual(cfg["mode"], "megapixels")
        self.assertEqual(cfg["aspect_ratio"], "3:2")
        self.assertEqual(cfg["megapixels"], 7.0)
        self.assertEqual((cfg["width"], cfg["height"]), (3320, 2216))
        self.assertEqual(cfg["linked_nodes"], ["30:5"])

        wf_mp = copy.deepcopy(wf)
        changed = engine.apply_resolution_override(
            wf_mp,
            {"enabled": True, "input_mode": "megapixels", "aspect_ratio": "16:9", "megapixels": 1.5},
        )
        self.assertEqual(changed, 1)
        self.assertEqual(wf_mp["49"]["inputs"]["aspect_ratio"], "16:9 (Widescreen)")
        self.assertEqual(wf_mp["49"]["inputs"]["megapixels"], 1.5)

        wf_px = copy.deepcopy(wf)
        changed_px = engine.apply_resolution_override(
            wf_px,
            {"enabled": True, "input_mode": "pixels", "width": 1344, "height": 768},
        )
        self.assertEqual(changed_px, 1)
        self.assertEqual(wf_px["30:5"]["inputs"]["width"], 1344)
        self.assertEqual(wf_px["30:5"]["inputs"]["height"], 768)

    def test_detect_and_apply_latent_pixels_and_sync_scheduler(self):
        wf = {
            "10": {
                "class_type": "EmptyFlux2LatentImage",
                "inputs": {"width": 1024, "height": 1024, "batch_size": 1},
            },
            "11": {
                "class_type": "Flux2Scheduler",
                "inputs": {"width": 1024, "height": 1024, "steps": 20},
            },
        }
        cfg = engine.detect_resolution_config(wf)
        self.assertTrue(cfg["supported"])
        self.assertEqual(cfg["mode"], "pixels")
        self.assertEqual(cfg["multiple"], 16)
        self.assertEqual(cfg["linked_nodes"], ["11"])

        wf_px = copy.deepcopy(wf)
        changed = engine.apply_resolution_override(
            wf_px,
            {"enabled": True, "input_mode": "pixels", "width": 1925, "height": 1082},
        )
        self.assertEqual(changed, 2)
        self.assertEqual(wf_px["10"]["inputs"]["width"], 1920)
        self.assertEqual(wf_px["10"]["inputs"]["height"], 1088)
        self.assertEqual(wf_px["11"]["inputs"]["width"], 1920)
        self.assertEqual(wf_px["11"]["inputs"]["height"], 1088)

        wf_mp = copy.deepcopy(wf)
        engine.apply_resolution_override(
            wf_mp,
            {"enabled": True, "input_mode": "megapixels", "aspect_ratio": "16:9", "megapixels": 2.0},
        )
        self.assertEqual(wf_mp["10"]["inputs"]["width"], 1936)
        self.assertEqual(wf_mp["10"]["inputs"]["height"], 1088)

    def test_detect_and_apply_scale_to_total_pixels(self):
        wf = {
            "20": {
                "class_type": "ImageScaleToTotalPixels",
                "inputs": {"upscale_method": "lanczos", "megapixels": 1.0},
            }
        }
        cfg = engine.detect_resolution_config(wf)
        self.assertTrue(cfg["supported"])
        self.assertEqual(cfg["mode"], "scale_megapixels")

        changed = engine.apply_resolution_override(
            wf, {"enabled": True, "input_mode": "megapixels", "megapixels": 2.5}
        )
        self.assertEqual(changed, 1)
        self.assertEqual(wf["20"]["inputs"]["megapixels"], 2.5)

    def test_runner_applies_resolution_override_to_submitted_prompt(self):
        wf = copy.deepcopy(SAMPLE_WORKFLOW)
        wf["6"] = {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": 1024, "height": 1024, "batch_size": 1},
        }
        submitted = []

        def fake_http(url, payload=None, timeout=15):
            if url.endswith("/prompt"):
                submitted.append(payload["prompt"])
                return 200, {"prompt_id": "pid-res"}
            return 200, {"queue_running": [], "queue_pending": []}

        runner = engine.BatchRunner(poll_interval=0.01)
        with patch.object(engine, "_http_json", side_effect=fake_http):
            ok, _ = runner.start(
                "http://127.0.0.1:8188",
                wf,
                "2",
                "text",
                ["one portrait"],
                sequential=False,
                resolution_override={
                    "enabled": True,
                    "input_mode": "megapixels",
                    "aspect_ratio": "16:9",
                    "megapixels": 1.5,
                },
            )
            self.assertTrue(ok)
            deadline = time.time() + 5
            while runner.is_running() and time.time() < deadline:
                time.sleep(0.02)

        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["6"]["inputs"]["width"], 1680)
        self.assertEqual(submitted[0]["6"]["inputs"]["height"], 944)


if __name__ == "__main__":
    unittest.main()
