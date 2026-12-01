#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Headless ComfyUI batch prompt engine (no GUI dependencies).

Shared core extracted from comfy_prompt_batcher for server-side execution
inside comfy_control_panel.py and reuse by CLI/desktop clients.
"""

from collections import deque
import copy
import datetime
import json
import math
import os
from pathlib import Path
import random
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid


MAX_CONSECUTIVE_FAILURES = 3
PROMPT_KEYWORDS = (
    "masterpiece", "detailed", "quality", "photorealistic", "beautiful",
    "highres", "highly", "portrait", "scenery", "background", "embedding:",
)
SYSTEM_KEYWORDS = (
    "you are an expert", "your task is", "system prompt", "instruction",
    "template", "user's input", "follow these rules", "think step by step",
)
NON_PROMPT_EXTENSIONS = (
    ".safetensors", ".ckpt", ".pt", ".png", ".jpg", ".jpeg", ".webp",
    ".yaml", ".json", ".txt", ".mp4", ".bin",
)
SEED_INPUT_KEYS = ("seed", "noise_seed")
ASPECT_RATIOS = {
    "1:1": (1, 1, "1:1 (Square)"),
    "3:2": (3, 2, "3:2 (Photo)"),
    "2:3": (2, 3, "2:3 (Portrait Photo)"),
    "4:3": (4, 3, "4:3 (Standard)"),
    "3:4": (3, 4, "3:4 (Portrait Standard)"),
    "16:9": (16, 9, "16:9 (Widescreen)"),
    "9:16": (9, 16, "9:16 (Portrait Widescreen)"),
    "21:9": (21, 9, "21:9 (Ultrawide)"),
}
LATENT_SIZE_NODE_MULTIPLES = {
    "EmptyLatentImage": 8,
    "EmptySD3LatentImage": 16,
    "EmptyFlux2LatentImage": 16,
    "EmptyQwenImageLayeredLatentImage": 16,
    "EmptyHunyuanLatentVideo": 16,
    "EmptyLTXVLatentVideo": 32,
}
SIZE_SYNC_NODE_TYPES = ("ModelSamplingFlux", "Flux2Scheduler", "Ideogram4Scheduler")


def clean_server_url(raw_url):
    """Normalize a ComfyUI server URL (strip whitespace, query, fragment, trailing slash)."""
    if not raw_url:
        return ""
    return raw_url.strip().split("#")[0].split("?")[0].rstrip("/")


def sanitize_folder_name(name):
    if not name:
        return "unknown_model"
    cleaned = "".join(c for c in name if c.isalnum() or c in ("-", "_", ".", " ")).strip()
    cleaned = cleaned.replace(" ", "_")
    return cleaned or "unknown_model"


def extract_model_name(workflow_data):
    """Return the primary model filename stem referenced by an API workflow."""
    if not isinstance(workflow_data, dict):
        return None
    priority_keys = ("ckpt_name", "unet_name", "model_name", "clip_name", "vae_name")
    found_inputs = {key: [] for key in priority_keys}
    for node_spec in workflow_data.values():
        if not isinstance(node_spec, dict):
            continue
        inputs = node_spec.get("inputs", {})
        if not isinstance(inputs, dict):
            continue
        for key in priority_keys:
            value = inputs.get(key)
            if isinstance(value, str) and value.strip():
                found_inputs[key].append(value.strip())
    for key in priority_keys:
        if found_inputs[key]:
            val = os.path.basename(found_inputs[key][0])
            base, _ = os.path.splitext(val)
            return base
    return None


def format_filename(pattern, original_filename, prompt_text, prompt_id, index, workflow_name):
    if not pattern or pattern == "{original}":
        return original_filename

    orig_base, ext = os.path.splitext(original_filename)
    index_str = f"{index + 1:03d}"
    short_id = prompt_id[:8] if prompt_id else "unknown"
    dt_str = datetime.datetime.now().strftime("%Y%m%d_%H%M")

    new_name = pattern
    new_name = new_name.replace("{original}", orig_base)
    new_name = new_name.replace("{index}", index_str)
    new_name = new_name.replace("{prompt_id}", short_id)
    new_name = new_name.replace("{datetime}", dt_str)
    new_name = new_name.replace("{workflow}", workflow_name or "workflow")

    if "{prompt_all}" in new_name or "{prompt}" in new_name:
        words = "".join(c for c in prompt_text if c.isalnum() or c.isspace()).lower().split()
        prompt_clean = "_".join(words) or "prompt"
        new_name = new_name.replace("{prompt_all}", prompt_clean).replace("{prompt}", prompt_clean)

    matches = re.findall(r"\{prompt_(\d+)\}", new_name)
    if matches:
        words = "".join(c for c in prompt_text if c.isalnum() or c.isspace()).lower().split()
        for num_str in matches:
            num = int(num_str)
            prompt_clean_n = "_".join(words[:num]) or "prompt"
            new_name = new_name.replace(f"{{prompt_{num_str}}}", prompt_clean_n)

    new_name = "".join(c for c in new_name if c not in ("/", "\\", ":", "*", "?", '"', "<", ">", "|"))
    return new_name + ext


def _analyze_switch_branches(workflow_data):
    """Identify active/inactive string fields and unreachable nodes behind ComfySwitchNode."""
    active_switch_fields = set()
    inactive_switch_fields = set()
    inactive_roots = set()
    active_targets = set()

    for node_id, node_spec in workflow_data.items():
        if not isinstance(node_spec, dict):
            continue
        inputs = node_spec.get("inputs")
        if not isinstance(inputs, dict):
            continue
        nid = str(node_id)
        is_switch = (
            node_spec.get("class_type") == "ComfySwitchNode"
            or (
                isinstance(inputs.get("switch"), bool)
                and "on_true" in inputs
                and "on_false" in inputs
            )
        )
        inactive_key = None
        if is_switch and isinstance(inputs.get("switch"), bool):
            active_key = "on_true" if inputs["switch"] else "on_false"
            inactive_key = "on_false" if inputs["switch"] else "on_true"
            active_switch_fields.add((nid, active_key))
            inactive_switch_fields.add((nid, inactive_key))
            inactive_val = inputs.get(inactive_key)
            if isinstance(inactive_val, list) and inactive_val and isinstance(inactive_val[0], (str, int)):
                inactive_roots.add(str(inactive_val[0]))

        for key, value in inputs.items():
            if key == inactive_key:
                continue
            if isinstance(value, list) and value and isinstance(value[0], (str, int)):
                active_targets.add(str(value[0]))

    # Any node referenced only by an inactive switch branch (and its exclusive upstream)
    # will not execute when the workflow runs.
    inactive_nodes = set()
    stack = [nid for nid in inactive_roots if nid not in active_targets]
    while stack:
        current = stack.pop()
        if current in inactive_nodes:
            continue
        inactive_nodes.add(current)
        spec = workflow_data.get(current)
        if not isinstance(spec, dict):
            continue
        for value in (spec.get("inputs") or {}).values():
            if isinstance(value, list) and value and isinstance(value[0], (str, int)):
                upstream = str(value[0])
                if upstream not in active_targets and upstream not in inactive_nodes:
                    stack.append(upstream)

    return active_switch_fields, inactive_switch_fields, inactive_nodes


def detect_prompt_nodes(workflow_data):
    """Score and rank string input fields in an API workflow to locate the prompt node.

    Returns a list of dicts sorted by descending heuristic score:
    ``{"node_id", "input_key", "class_type", "score", "label", "value"}``
    where ``value`` is ``f"{node_id}::{input_key}"``.
    """
    if not isinstance(workflow_data, dict):
        return []

    active_switch_fields, inactive_switch_fields, inactive_nodes = _analyze_switch_branches(workflow_data)

    candidates = []
    for node_id, node_spec in workflow_data.items():
        if not isinstance(node_spec, dict):
            continue
        inputs = node_spec.get("inputs", {})
        if not isinstance(inputs, dict):
            continue
        class_type = str(node_spec.get("class_type", "UnknownNode"))
        nid_str = str(node_id)

        for input_key, input_val in inputs.items():
            if not isinstance(input_val, str):
                continue

            score = 0
            if class_type == "CLIPTextEncode" and input_key == "text":
                score += 150
            elif "CLIPText" in class_type or "Prompt" in class_type or "TextToImage" in class_type:
                score += 80

            if input_key in ("text", "prompt", "text_g", "text_l", "positive"):
                score += 50
            elif input_key in ("negative", "text_w"):
                score -= 30

            if (nid_str, input_key) in active_switch_fields:
                score += 120
            elif (nid_str, input_key) in inactive_switch_fields:
                score -= 400
            if nid_str in inactive_nodes:
                score -= 400

            val_len = len(input_val)
            score += min(val_len, 150)
            score += min(len(input_val.split()) * 5, 100)
            score += min(input_val.count(",") * 15, 120)

            lower_val = input_val.lower()
            for kw in PROMPT_KEYWORDS:
                if kw in lower_val:
                    score += 15
            for skw in SYSTEM_KEYWORDS:
                if skw in lower_val:
                    score -= 300

            if any(lower_val.endswith(ext) for ext in NON_PROMPT_EXTENSIONS):
                score -= 300

            try:
                float(input_val.strip())
                score -= 200
            except ValueError:
                pass

            if " " not in input_val.strip() and "," not in input_val and val_len < 20:
                score -= 100

            truncated = (input_val[:30] + "...") if len(input_val) > 30 else input_val
            base_label = f"[{node_id}] {class_type} -> {input_key} (\"{truncated}\")"
            candidates.append({
                "node_id": str(node_id),
                "input_key": str(input_key),
                "class_type": class_type,
                "score": score,
                "label": base_label,
                "value": f"{node_id}::{input_key}",
            })

    candidates.sort(key=lambda item: item["score"], reverse=True)
    if candidates and candidates[0]["score"] > 0:
        candidates[0]["label"] = "⭐ " + candidates[0]["label"] + " (Авто)"
    return candidates


def parse_node_selection(selection):
    """Split a ``node_id::input_key`` selector into ``(node_id, input_key)``."""
    if not selection or "::" not in selection:
        return None, None
    node_id, input_key = selection.split("::", 1)
    return node_id, input_key


def parse_prompts_text(raw_text):
    """Extract non-empty prompt lines from raw multiline text."""
    if not raw_text:
        return []
    return [line.strip() for line in raw_text.splitlines() if line.strip()]


def randomize_workflow_seeds(workflow_data, rng=None):
    """Randomize integer seed/noise_seed inputs in place; returns count updated."""
    if not isinstance(workflow_data, dict):
        return 0
    generator = rng or random
    updated = 0
    for node_spec in workflow_data.values():
        if not isinstance(node_spec, dict):
            continue
        inputs = node_spec.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key in SEED_INPUT_KEYS:
            value = inputs.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                inputs[key] = generator.randint(1, (1 << 53) - 1)
                updated += 1
    return updated


def apply_filename_prefix(workflow_data, prefix):
    """Set filename_prefix on SaveImage/SaveVideo nodes when requested."""
    if not prefix or not isinstance(workflow_data, dict):
        return 0
    updated = 0
    for node_spec in workflow_data.values():
        if not isinstance(node_spec, dict):
            continue
        inputs = node_spec.get("inputs")
        if isinstance(inputs, dict) and isinstance(inputs.get("filename_prefix"), str):
            inputs["filename_prefix"] = prefix
            updated += 1
    return updated


def normalize_aspect_ratio(raw):
    """Extract canonical ``W:H`` ratio key from labels like ``16:9 (Widescreen)``."""
    match = re.search(r"(\d+)\s*:\s*(\d+)", str(raw or ""))
    if not match:
        return "custom"
    key = f"{int(match.group(1))}:{int(match.group(2))}"
    return key


def compute_dimensions_from_mp(megapixels, aspect_ratio, multiple=16):
    """Compute ``(width, height)`` aligned to ``multiple`` using ComfyUI's 1024^2 MP scale."""
    mult = max(1, int(multiple or 16))
    total = max(0.1, float(megapixels or 1.0)) * 1024 * 1024
    norm_ar = normalize_aspect_ratio(aspect_ratio)
    if norm_ar in ASPECT_RATIOS:
        rw, rh, _ = ASPECT_RATIOS[norm_ar]
    elif ":" in norm_ar:
        parts = norm_ar.split(":", 1)
        rw = max(1, int(parts[0]))
        rh = max(1, int(parts[1]))
    else:
        rw, rh = 1, 1
    w = max(mult, int(round(math.sqrt(total * rw / rh) / mult)) * mult)
    h = max(mult, int(round(math.sqrt(total * rh / rw) / mult)) * mult)
    return w, h


def infer_aspect_ratio(width, height):
    """Return canonical aspect ratio key if ``width/height`` is within 3%, else ``custom``."""
    try:
        w = float(width)
        h = float(height)
    except (TypeError, ValueError):
        return "custom"
    if w <= 0 or h <= 0:
        return "custom"
    target = w / h
    best_key = "custom"
    best_diff = 0.031
    for key, (rw, rh, _) in ASPECT_RATIOS.items():
        ratio = rw / rh
        diff = abs(target - ratio) / ratio
        if diff <= 0.03 and diff < best_diff:
            best_diff = diff
            best_key = key
    return best_key


def _resolve_int_input(workflow_data, value):
    """Resolve direct int or upstream ``PrimitiveInt``/``INTConstant`` value."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) >= 64:
        return int(value), None
    if isinstance(value, list) and value and isinstance(value[0], (str, int)):
        src_id = str(value[0])
        src_spec = workflow_data.get(src_id)
        if isinstance(src_spec, dict) and src_spec.get("class_type") in ("PrimitiveInt", "INTConstant"):
            src_val = (src_spec.get("inputs") or {}).get("value")
            if isinstance(src_val, (int, float)) and not isinstance(src_val, bool) and int(src_val) >= 64:
                return int(src_val), src_id
    return None, None


def detect_resolution_config(workflow_data):
    """Inspect an API workflow to detect megapixel-based or pixel-based resolution controls."""
    if not isinstance(workflow_data, dict):
        return {"supported": False, "mode": None, "label": "Узел разрешения не найден в workflow"}

    _, _, inactive_nodes = _analyze_switch_branches(workflow_data)
    active_items = [
        (str(nid), spec)
        for nid, spec in workflow_data.items()
        if isinstance(spec, dict) and str(nid) not in inactive_nodes
    ]

    # Priority 1: ResolutionSelector (megapixels + aspect_ratio)
    for nid, spec in active_items:
        ct = str(spec.get("class_type", ""))
        inp = spec.get("inputs") or {}
        if not isinstance(inp, dict):
            continue
        if ct == "ResolutionSelector" or ("megapixels" in inp and "aspect_ratio" in inp):
            ar_raw = str(inp.get("aspect_ratio", "1:1 (Square)"))
            ar_norm = normalize_aspect_ratio(ar_raw)
            try:
                mp = round(float(inp.get("megapixels", 1.0)), 2)
            except (TypeError, ValueError):
                mp = 1.0
            try:
                mult = max(1, int(inp.get("multiple", 8)))
            except (TypeError, ValueError):
                mult = 8
            linked_nodes = []
            for d_nid, d_spec in active_items:
                d_inp = d_spec.get("inputs") or {}
                if not isinstance(d_inp, dict):
                    continue
                if "width" in d_inp and "height" in d_inp:
                    w_link = d_inp.get("width")
                    h_link = d_inp.get("height")
                    if (
                        isinstance(w_link, list) and len(w_link) >= 2 and str(w_link[0]) == nid
                        and isinstance(h_link, list) and len(h_link) >= 2 and str(h_link[0]) == nid
                    ):
                        linked_nodes.append(d_nid)
                        d_ct = str(d_spec.get("class_type", ""))
                        if d_ct in LATENT_SIZE_NODE_MULTIPLES:
                            mult = max(mult, LATENT_SIZE_NODE_MULTIPLES[d_ct])
            w, h = compute_dimensions_from_mp(mp, ar_norm, multiple=mult)
            return {
                "supported": True,
                "mode": "megapixels",
                "node_id": nid,
                "class_type": ct,
                "aspect_ratio": ar_norm if ar_norm != "custom" else "1:1",
                "aspect_ratio_raw": ar_raw,
                "megapixels": mp,
                "width": w,
                "height": h,
                "multiple": mult,
                "linked_nodes": linked_nodes,
                "label": f"[{nid}] {ct}: {ar_norm} · {mp:.2f} MP ({w}×{h})",
                "warning": None,
            }

    # Priority 2: Latent image/video nodes with explicit width & height
    for nid, spec in active_items:
        ct = str(spec.get("class_type", ""))
        inp = spec.get("inputs") or {}
        if not isinstance(inp, dict):
            continue
        if ct in LATENT_SIZE_NODE_MULTIPLES or ("Latent" in ct and "width" in inp and "height" in inp):
            mult = LATENT_SIZE_NODE_MULTIPLES.get(ct, 16)
            w_val, w_src = _resolve_int_input(workflow_data, inp.get("width"))
            h_val, h_src = _resolve_int_input(workflow_data, inp.get("height"))
            warning = None
            if w_val is None or h_val is None:
                w_val = w_val or 1024
                h_val = h_val or 1024
                warning = (
                    "Размер в workflow привязан к входному изображению (GetImageSize). "
                    "При переопределении связь будет заменена фиксированным размером."
                )
            linked_nodes = [
                s_nid
                for s_nid, s_spec in active_items
                if s_spec.get("class_type") in SIZE_SYNC_NODE_TYPES
                and isinstance(s_spec.get("inputs"), dict)
                and "width" in s_spec["inputs"]
                and "height" in s_spec["inputs"]
            ]
            mp = round((w_val * h_val) / (1024 * 1024), 2)
            ar = infer_aspect_ratio(w_val, h_val)
            return {
                "supported": True,
                "mode": "pixels",
                "node_id": nid,
                "class_type": ct,
                "aspect_ratio": ar,
                "megapixels": mp,
                "width": w_val,
                "height": h_val,
                "multiple": mult,
                "linked_nodes": linked_nodes,
                "width_source_node": w_src,
                "height_source_node": h_src,
                "label": f"[{nid}] {ct}: {w_val}×{h_val} ({mp:.2f} MP)",
                "warning": warning,
            }

    # Priority 3: ImageScaleToTotalPixels or generic numeric megapixels node
    for nid, spec in active_items:
        ct = str(spec.get("class_type", ""))
        inp = spec.get("inputs") or {}
        if not isinstance(inp, dict):
            continue
        if ct == "ImageScaleToTotalPixels" or (
            isinstance(inp.get("megapixels"), (int, float))
            and not isinstance(inp.get("megapixels"), bool)
        ):
            mp = round(float(inp.get("megapixels", 1.0)), 2)
            return {
                "supported": True,
                "mode": "scale_megapixels",
                "node_id": nid,
                "class_type": ct,
                "aspect_ratio": "1:1",
                "megapixels": mp,
                "width": None,
                "height": None,
                "multiple": 8,
                "linked_nodes": [],
                "label": f"[{nid}] {ct}: {mp:.2f} MP (масштабирование)",
                "warning": None,
            }

    return {"supported": False, "mode": None, "label": "Узел разрешения не найден в workflow"}


def apply_resolution_override(workflow_data, resolution_override):
    """Apply megapixel/aspect-ratio or pixel resolution override to an API workflow copy."""
    if not isinstance(workflow_data, dict) or not isinstance(resolution_override, dict):
        return 0
    if not resolution_override.get("enabled"):
        return 0

    info = detect_resolution_config(workflow_data)
    if not info.get("supported"):
        return 0

    mult = max(1, int(info.get("multiple") or 16))
    input_mode = str(resolution_override.get("input_mode") or info.get("mode") or "pixels")

    if input_mode in ("megapixels", "scale_megapixels"):
        try:
            raw_mp = float(resolution_override.get("megapixels") or info.get("megapixels") or 1.0)
        except (TypeError, ValueError):
            raw_mp = 1.0
        target_mp = round(max(0.1, min(raw_mp, 16.0)), 2)
        target_ar = normalize_aspect_ratio(
            resolution_override.get("aspect_ratio") or info.get("aspect_ratio") or "1:1"
        )
        if target_ar == "custom":
            target_ar = "1:1"
        target_w, target_h = compute_dimensions_from_mp(target_mp, target_ar, multiple=mult)
    else:
        try:
            raw_w = int(resolution_override.get("width") or info.get("width") or 1024)
        except (TypeError, ValueError):
            raw_w = int(info.get("width") or 1024)
        try:
            raw_h = int(resolution_override.get("height") or info.get("height") or 1024)
        except (TypeError, ValueError):
            raw_h = int(info.get("height") or 1024)
        target_w = max(mult, min(8192, int(round(raw_w / mult)) * mult))
        target_h = max(mult, min(8192, int(round(raw_h / mult)) * mult))
        target_mp = round((target_w * target_h) / (1024 * 1024), 2)
        target_ar = infer_aspect_ratio(target_w, target_h)

    mode = info["mode"]
    nid = info["node_id"]
    primary_inputs = workflow_data[nid].setdefault("inputs", {})
    updated = 0

    if mode == "megapixels":
        if input_mode == "megapixels" and target_ar in ASPECT_RATIOS:
            primary_inputs["aspect_ratio"] = ASPECT_RATIOS[target_ar][2]
            primary_inputs["megapixels"] = target_mp
            return 1
        primary_inputs["megapixels"] = target_mp
        if target_ar in ASPECT_RATIOS:
            primary_inputs["aspect_ratio"] = ASPECT_RATIOS[target_ar][2]
        for linked_id in info.get("linked_nodes") or []:
            linked_spec = workflow_data.get(linked_id)
            if isinstance(linked_spec, dict) and isinstance(linked_spec.get("inputs"), dict):
                linked_spec["inputs"]["width"] = target_w
                linked_spec["inputs"]["height"] = target_h
                updated += 1
        return max(1, updated)

    if mode == "pixels":
        w_src = info.get("width_source_node")
        h_src = info.get("height_source_node")
        if w_src and isinstance(workflow_data.get(w_src), dict):
            workflow_data[w_src].setdefault("inputs", {})["value"] = target_w
        else:
            primary_inputs["width"] = target_w
        if h_src and isinstance(workflow_data.get(h_src), dict):
            workflow_data[h_src].setdefault("inputs", {})["value"] = target_h
        else:
            primary_inputs["height"] = target_h
        updated += 1

        for linked_id in info.get("linked_nodes") or []:
            linked_spec = workflow_data.get(linked_id)
            if isinstance(linked_spec, dict) and isinstance(linked_spec.get("inputs"), dict):
                linked_spec["inputs"]["width"] = target_w
                linked_spec["inputs"]["height"] = target_h
                updated += 1
        return updated

    if mode == "scale_megapixels":
        primary_inputs["megapixels"] = target_mp
        return 1

    return 0


def _http_json(url, payload=None, timeout=15):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
        return response.status, json.loads(body) if body.strip() else {}


def fetch_latest_workflow(server_url, timeout=10):
    """Fetch the most recent executed API workflow dict from ComfyUI /history."""
    clean_url = clean_server_url(server_url)
    if not clean_url:
        raise RuntimeError("Не указан URL сервера ComfyUI.")
    try:
        _, history = _http_json(f"{clean_url}/history?max_items=20", timeout=timeout)
    except (HTTPError, URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"Не удалось подключиться к ComfyUI ({clean_url}): {exc}") from exc
    if not isinstance(history, dict) or not history:
        raise RuntimeError("История ComfyUI пуста. Сначала выполните хотя бы 1 генерацию в ComfyUI.")

    best_pid = None
    best_wf = None
    best_num = -1
    for pid, entry in history.items():
        if not isinstance(entry, dict):
            continue
        prompt_tuple = entry.get("prompt")
        if not (isinstance(prompt_tuple, list) and len(prompt_tuple) >= 3 and isinstance(prompt_tuple[2], dict)):
            continue
        order_num = prompt_tuple[0] if isinstance(prompt_tuple[0], (int, float)) else 0
        if order_num >= best_num:
            best_num = order_num
            best_pid = str(pid)
            best_wf = prompt_tuple[2]
    if not best_wf:
        raise RuntimeError("В истории ComfyUI не найден валидный API workflow.")
    return best_wf, best_pid


def free_comfy_vram(server_url, timeout=10):
    """Ask ComfyUI to unload models and free GPU/RAM caches via POST /free."""
    clean_url = clean_server_url(server_url)
    if not clean_url:
        return False, "Не указан URL сервера ComfyUI."
    try:
        status, _ = _http_json(
            f"{clean_url}/free",
            payload={"unload_models": True, "free_memory": True},
            timeout=timeout,
        )
        if status == 200:
            return True, "⚡ Модели выгружены, VRAM и кэш ComfyUI очищены."
        return False, f"ComfyUI вернул HTTP {status}."
    except (HTTPError, URLError, OSError, ValueError) as exc:
        return False, f"❌ Не удалось очистить VRAM (ComfyUI запущен?): {exc}"


def _extract_output_files(history_entry, output_dir=None):
    """Extract generated image/media file paths from a ComfyUI /history entry."""
    found = []
    outputs = history_entry.get("outputs", {}) if isinstance(history_entry, dict) else {}
    if not isinstance(outputs, dict):
        return found
    for node_output in outputs.values():
        if not isinstance(node_output, dict):
            continue
        for media_key in ("images", "gifs", "videos"):
            items = node_output.get(media_key, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or not item.get("filename"):
                    continue
                if item.get("type", "output") != "output":
                    continue
                subfolder = item.get("subfolder", "")
                filename = item["filename"]
                if output_dir:
                    candidate = Path(output_dir) / subfolder / filename if subfolder else Path(output_dir) / filename
                    found.append(str(candidate))
                else:
                    found.append(os.path.join(subfolder, filename) if subfolder else filename)
    return found


class BatchRunner:
    """Thread-safe server-side batch prompt runner talking directly to ComfyUI HTTP API."""

    def __init__(self, poll_interval=0.8):
        self.poll_interval = poll_interval
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._state = self._empty_state()

    @staticmethod
    def _empty_state():
        return {
            "running": False,
            "stop_requested": False,
            "total": 0,
            "completed": 0,
            "succeeded": 0,
            "failed": 0,
            "current_index": -1,
            "started_at": 0.0,
            "finished_at": 0.0,
            "last_image": None,
            "last_prompt": "",
            "generated_files": [],
            "summary": "Готов к запуску пакетной генерации.",
            "rows": [],
            "logs": deque(maxlen=500),
            "server_url": "",
        }

    def _log(self, message):
        timestamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._state["logs"].append(f"[{timestamp}] {message}")

    def _set_row(self, index, status, details):
        with self._lock:
            if 0 <= index < len(self._state["rows"]):
                self._state["rows"][index][1] = status
                self._state["rows"][index][3] = details

    def is_running(self):
        with self._lock:
            return self._state["running"]

    def snapshot(self):
        with self._lock:
            return {
                "running": self._state["running"],
                "stop_requested": self._state["stop_requested"],
                "total": self._state["total"],
                "completed": self._state["completed"],
                "succeeded": self._state["succeeded"],
                "failed": self._state["failed"],
                "current_index": self._state["current_index"],
                "started_at": self._state["started_at"],
                "finished_at": self._state["finished_at"],
                "last_image": self._state["last_image"],
                "last_prompt": self._state["last_prompt"],
                "summary": self._state["summary"],
                "rows": [list(row) for row in self._state["rows"]],
                "logs": "\n".join(self._state["logs"]),
            }

    def start(
        self,
        server_url,
        workflow_data,
        node_id,
        input_key,
        prompts,
        *,
        sequential=True,
        randomize_seeds=True,
        filename_prefix="",
        output_dir=None,
        repeats=1,
        on_complete=None,
        resolution_override=None,
    ):
        clean_url = clean_server_url(server_url)
        if not clean_url:
            return False, "Не указан URL сервера ComfyUI."
        if not isinstance(workflow_data, dict) or not workflow_data:
            return False, "Workflow JSON не загружен или пуст."
        node_spec = workflow_data.get(node_id)
        if not isinstance(node_spec, dict) or input_key not in node_spec.get("inputs", {}):
            return False, f"Узел [{node_id}] с полем '{input_key}' не найден в workflow."
        cleaned_prompts = [p.strip() for p in prompts if p and p.strip()]
        if not cleaned_prompts:
            return False, "Список промптов пуст."
        rep_count = max(1, min(int(repeats or 1), 10))
        expanded = []
        for text in cleaned_prompts:
            for rep_idx in range(1, rep_count + 1):
                expanded.append((text, rep_idx, rep_count))

        with self._lock:
            if self._state["running"]:
                return False, "Пакетная генерация уже выполняется."
            self._stop_event.clear()
            self._state = self._empty_state()
            self._state.update({
                "running": True,
                "total": len(expanded),
                "started_at": time.time(),
                "summary": f"Запуск пакетной генерации: 0/{len(expanded)}...",
                "server_url": clean_url,
                "rows": [
                    [
                        idx + 1,
                        "⏳ В очереди",
                        ((text[:74] + "…") if len(text) > 74 else text)
                        + (f" [{r}/{rc}]" if rc > 1 else ""),
                        "",
                    ]
                    for idx, (text, r, rc) in enumerate(expanded)
                ],
            })

        worker = threading.Thread(
            target=self._run_loop,
            args=(
                clean_url,
                copy.deepcopy(workflow_data),
                node_id,
                input_key,
                [text for text, _, _ in expanded],
                bool(sequential),
                bool(randomize_seeds),
                (filename_prefix or "").strip(),
                output_dir,
                on_complete,
                copy.deepcopy(resolution_override) if isinstance(resolution_override, dict) else None,
            ),
            daemon=True,
        )
        self._thread = worker
        worker.start()
        return True, f"Запущено {len(expanded)} генераций ({len(cleaned_prompts)} промптов × {rep_count})."

    def stop(self, interrupt_server=False):
        with self._lock:
            if not self._state["running"]:
                return "Нет активной пакетной генерации."
            self._state["stop_requested"] = True
            server_url = self._state["server_url"]
        self._stop_event.set()
        self._log("Запрошена остановка пакетной генерации...")
        if interrupt_server and server_url:
            try:
                _http_json(f"{server_url}/interrupt", payload={}, timeout=5)
                self._log("Отправлена команда прерывания текущей генерации (/interrupt).")
            except (HTTPError, URLError, OSError, ValueError) as exc:
                self._log(f"Не удалось отправить /interrupt: {exc}")
        return "Остановка запрошена; новые промпты отправляться не будут."

    def _wait_for_prompt(self, server_url, prompt_id):
        """Poll ComfyUI /history/{prompt_id} until finished or stopped."""
        history_url = f"{server_url}/history/{prompt_id}"
        queue_url = f"{server_url}/queue"
        checks = 0
        while not self._stop_event.is_set():
            try:
                _, data = _http_json(history_url, timeout=10)
                if isinstance(data, dict) and prompt_id in data:
                    return data[prompt_id], None
            except (HTTPError, URLError, OSError, ValueError) as exc:
                return None, f"Ошибка опроса /history: {exc}"

            checks += 1
            # Every ~5 polls, verify prompt wasn't cancelled/dropped from queue.
            if checks % 5 == 0:
                try:
                    _, qdata = _http_json(queue_url, timeout=10)
                    running_ids = {item[1] for item in qdata.get("queue_running", []) if len(item) > 1}
                    pending_ids = {item[1] for item in qdata.get("queue_pending", []) if len(item) > 1}
                    if prompt_id not in running_ids and prompt_id not in pending_ids:
                        _, data = _http_json(history_url, timeout=10)
                        if isinstance(data, dict) and prompt_id in data:
                            return data[prompt_id], None
                        return None, "Задание исчезло из очереди ComfyUI (возможно, прервано)."
                except (HTTPError, URLError, OSError, ValueError):
                    pass

            self._stop_event.wait(self.poll_interval)
        return None, "Остановлено пользователем"

    def _run_loop(
        self,
        server_url,
        workflow_data,
        node_id,
        input_key,
        prompts,
        sequential,
        randomize_seeds,
        filename_prefix,
        output_dir,
        on_complete=None,
        resolution_override=None,
    ):
        client_id = str(uuid.uuid4())
        prompt_url = f"{server_url}/prompt"
        total = len(prompts)
        consecutive_failures = 0
        mode_label = "последовательный" if sequential else "быстрая очередь"
        self._log(f"Старт батча: {total} промптов -> {prompt_url} (режим: {mode_label})")
        if isinstance(resolution_override, dict) and resolution_override.get("enabled"):
            preview_wf = copy.deepcopy(workflow_data)
            if apply_resolution_override(preview_wf, resolution_override):
                res_info = detect_resolution_config(preview_wf)
                self._log(f"Переопределение разрешения: {res_info.get('label')}")

        try:
            for idx, prompt_text in enumerate(prompts):
                if self._stop_event.is_set():
                    self._set_row(idx, "⏹️ Отменено", "Остановлено пользователем")
                    continue

                with self._lock:
                    self._state["current_index"] = idx
                    self._state["summary"] = (
                        f"Выполняется {idx + 1}/{total} "
                        f"(готово: {self._state['succeeded']}, ошибок: {self._state['failed']})"
                    )

                self._set_row(idx, "🚀 Отправка", "Подготовка workflow...")
                local_wf = copy.deepcopy(workflow_data)
                local_wf[node_id]["inputs"][input_key] = prompt_text
                if randomize_seeds:
                    randomize_workflow_seeds(local_wf)
                if filename_prefix:
                    apply_filename_prefix(local_wf, filename_prefix)
                if resolution_override:
                    apply_resolution_override(local_wf, resolution_override)

                try:
                    status_code, response_json = _http_json(
                        prompt_url,
                        payload={"prompt": local_wf, "client_id": client_id},
                        timeout=15,
                    )
                except (HTTPError, URLError, OSError, ValueError) as exc:
                    consecutive_failures += 1
                    self._set_row(idx, "❌ Ошибка", str(exc)[:120])
                    self._log(f"[{idx + 1}/{total}] Ошибка отправки: {exc}")
                    with self._lock:
                        self._state["completed"] += 1
                        self._state["failed"] += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        self._log("Превышен лимит последовательных ошибок — батч остановлен.")
                        break
                    continue

                prompt_id = response_json.get("prompt_id") if isinstance(response_json, dict) else None
                if status_code != 200 or not prompt_id:
                    consecutive_failures += 1
                    err_detail = f"HTTP {status_code}: нет prompt_id"
                    self._set_row(idx, "❌ Ошибка", err_detail)
                    self._log(f"[{idx + 1}/{total}] {err_detail}")
                    with self._lock:
                        self._state["completed"] += 1
                        self._state["failed"] += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        self._log("Превышен лимит последовательных ошибок — батч остановлен.")
                        break
                    continue

                consecutive_failures = 0
                short_id = prompt_id[:8]
                self._log(f"[{idx + 1}/{total}] В очереди ({short_id}): {prompt_text[:60]}")

                if not sequential:
                    self._set_row(idx, "✅ В очереди ComfyUI", f"ID: {short_id}")
                    with self._lock:
                        self._state["completed"] += 1
                        self._state["succeeded"] += 1
                    continue

                self._set_row(idx, "⚙️ Генерация", f"ID: {short_id}")
                history_entry, wait_err = self._wait_for_prompt(server_url, prompt_id)
                if wait_err:
                    label = "⏹️ Остановлено" if self._stop_event.is_set() else "❌ Ошибка"
                    self._set_row(idx, label, wait_err)
                    self._log(f"[{idx + 1}/{total}] {wait_err}")
                    with self._lock:
                        self._state["completed"] += 1
                        if not self._stop_event.is_set():
                            self._state["failed"] += 1
                    continue

                status_info = history_entry.get("status", {}) if isinstance(history_entry, dict) else {}
                if status_info.get("status_str") == "error":
                    self._set_row(idx, "❌ Ошибка ComfyUI", f"ID: {short_id}")
                    self._log(f"[{idx + 1}/{total}] ComfyUI вернул ошибку для {short_id}")
                    with self._lock:
                        self._state["completed"] += 1
                        self._state["failed"] += 1
                    continue

                files = _extract_output_files(history_entry, output_dir=output_dir)
                image_preview = None
                for path in files:
                    if os.path.isfile(path) and path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                        image_preview = path
                details = os.path.basename(files[-1]) if files else f"ID: {short_id}"
                self._set_row(idx, "✅ Готово", details)
                self._log(f"[{idx + 1}/{total}] Готово -> {details}")
                with self._lock:
                    self._state["completed"] += 1
                    self._state["succeeded"] += 1
                    for path in files:
                        if os.path.isfile(path) and path not in self._state["generated_files"]:
                            self._state["generated_files"].append(path)
                    if image_preview:
                        self._state["last_image"] = image_preview
                        self._state["last_prompt"] = prompt_text
        finally:
            with self._lock:
                self._state["running"] = False
                self._state["finished_at"] = time.time()
                stopped = self._state["stop_requested"]
                succ = self._state["succeeded"]
                fail = self._state["failed"]
                if stopped:
                    self._state["summary"] = f"⏹️ Остановлено: успешно {succ}/{total}, ошибок: {fail}"
                else:
                    self._state["summary"] = f"✅ Завершено: успешно {succ}/{total}, ошибок: {fail}"
                gen_files = list(self._state["generated_files"])
                final_summary = self._state["summary"]
            self._log(final_summary)
            if callable(on_complete):
                try:
                    on_complete(gen_files, final_summary)
                except Exception as exc:
                    self._log(f"Ошибка post-hook: {exc}")
