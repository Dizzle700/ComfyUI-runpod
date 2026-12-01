#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified ComfyUI template catalog: reads both installed comfyui_workflow_templates_json
(official ComfyUI templates with dates, media types, tags, and embedded model URLs)
and local templates_models.db (SQLite catalog with pre-exported API JSONs)."""

from contextlib import closing
import importlib
import json
import os
from pathlib import Path
import re
import site
import sqlite3
import sys
from urllib.parse import urlparse


TYPE_LABELS = {
    "image": "🖼️ Изображение",
    "video": "🎬 Видео",
    "audio": "🎵 Аудио",
    "3d": "🧊 3D",
    "other": "⚙️ Другое",
}

TYPE_FILTER_CHOICES = [
    "Все типы",
    "🖼️ Изображение",
    "🎬 Видео",
    "🎵 Аудио",
    "🧊 3D",
    "⚙️ Другое",
]

SORT_CHOICES = [
    "📅 Новые сверху (по дате)",
    "🔥 Популярные",
    "💾 По размеру",
    "📅 Старые сверху",
    "🔤 По названию",
    "📦 По кол-ву моделей",
]

SOURCE_FILTER_CHOICES = [
    "Все источники",
    "Официальные ComfyUI",
    "База API (SQLite)",
]

_SAFE_THUMB_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_THUMBNAIL_CACHE = {}
_MEDIA_INDEX_CACHE = None


def _build_media_index():
    """Index preview image files across installed comfyui_workflow_templates_media_* packages."""
    global _MEDIA_INDEX_CACHE
    if _MEDIA_INDEX_CACHE is not None:
        return _MEDIA_INDEX_CACHE

    search_roots = []
    override = os.environ.get("COMFY_OFFICIAL_MEDIA_DIRS", "")
    for part in override.split(os.pathsep):
        if part and os.path.isdir(part):
            search_roots.append(Path(part))

    candidate_bases = []
    try:
        candidate_bases.extend(site.getsitepackages())
    except Exception:
        pass
    candidate_bases.extend(sys.path)

    seen_dirs = set()
    for base in candidate_bases:
        if not base or not os.path.isdir(base):
            continue
        base_path = Path(base)
        for pkg_dir in base_path.glob("comfyui_workflow_templates_media*"):
            if pkg_dir.is_dir() and pkg_dir.suffix != ".dist-info":
                real = str(pkg_dir.resolve())
                if real not in seen_dirs:
                    seen_dirs.add(real)
                    search_roots.append(pkg_dir)

    index = {}
    for root in search_roots:
        for ext in ("*.webp", "*.jpg", "*.jpeg", "*.png"):
            for img_path in root.rglob(ext):
                if img_path.is_file():
                    index.setdefault(img_path.name, str(img_path))
    _THUMBNAIL_CACHE.clear()
    _MEDIA_INDEX_CACHE = index
    return index


def find_template_thumbnail(template_name):
    """Return local path to a template preview image, or None if unavailable."""
    if not template_name or not _SAFE_THUMB_ID_RE.match(str(template_name)):
        return None
    key = str(template_name)
    if key in _THUMBNAIL_CACHE:
        return _THUMBNAIL_CACHE[key]

    resolved = None
    try:
        cwt = importlib.import_module("comfyui_workflow_templates")
        entry = cwt.get_template_entry(key)
        assets = getattr(entry, "assets", None) if entry else None
        if assets:
            image_assets = [
                a for a in assets
                if str(getattr(a, "filename", "")).lower().endswith((".webp", ".png", ".jpg", ".jpeg"))
            ]
            image_assets.sort(key=lambda a: (0 if "-1." in str(a.filename) else 1, str(a.filename)))
            for asset in image_assets:
                candidate = cwt.get_asset_path(entry.template_id, asset.filename)
                if candidate and os.path.isfile(candidate):
                    resolved = candidate
                    break
    except Exception:
        resolved = None

    if not resolved:
        index = _build_media_index()
        for suffix in ("-1.webp", ".webp", "-1.jpg", "-1.png", ".jpg", ".png"):
            candidate = index.get(f"{key}{suffix}")
            if candidate and os.path.isfile(candidate):
                resolved = candidate
                break

    _THUMBNAIL_CACHE[key] = resolved
    return resolved


def resolve_thumbnail_by_id(thumb_id):
    """Validate thumb_id safely (no traversal) and resolve thumbnail path."""
    if not thumb_id or not isinstance(thumb_id, str) or not _SAFE_THUMB_ID_RE.match(thumb_id) or ".." in thumb_id:
        return None
    return find_template_thumbnail(thumb_id)


def infer_template_type(name="", category="", tags=None, media_type=""):
    """Classify template into image / video / audio / 3d / other."""
    lname = (name or "").lower()
    lcat = (category or "").lower()
    ltags = " ".join(str(t).lower() for t in (tags or []))
    combined = f"{lname} {lcat} {ltags}"

    if lname.startswith("video_") or any(w in combined for w in ("video", "видео", "t2v", "i2v", "v2v", "ltx", "wan2", "lipsync", "hunyuanvideo")):
        return "video"
    if lname.startswith("audio_") or media_type == "audio" or any(w in combined for w in ("audio", "аудио", "music", "speech", "tts", "voice", "sound")):
        return "audio"
    if lname.startswith("3d_") or any(w in combined for w in (" 3d", "3d ", "mesh", "hunyuan3d", "trellis", "tripo")):
        return "3d"
    if lname.startswith("image_") or any(w in combined for w in (
        "image", "изображ", "text to image", "inpaint", "flux", "qwen", "sdxl",
        "controlnet", "canny", "upscale", "portrait", "edit", "t2i", "i2i",
    )):
        return "image"
    return "other"


def extract_models_from_workflow(workflow_obj):
    """Recursively extract unique model download dicts from a ComfyUI workflow JSON."""
    found = []
    seen = set()

    def walk(obj):
        if isinstance(obj, dict):
            props = obj.get("properties")
            if isinstance(props, dict) and isinstance(props.get("models"), list):
                for item in props["models"]:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name", "")).strip()
                    url = str(item.get("url", "")).strip()
                    directory = str(item.get("directory", "")).strip()
                    if not (name and url and directory):
                        continue
                    parsed = urlparse(url)
                    if parsed.scheme not in ("http", "https") or not parsed.netloc:
                        continue
                    key = (directory, name)
                    if key not in seen:
                        seen.add(key)
                        found.append({
                            "name": name,
                            "directory": directory,
                            "url": url,
                        })
            for val in obj.values():
                walk(val)
        elif isinstance(obj, list):
            for val in obj:
                walk(val)

    walk(workflow_obj)
    return found


def find_official_templates_dir():
    """Locate comfyui_workflow_templates_json/templates in the active Python environment."""
    override = os.environ.get("COMFY_OFFICIAL_TEMPLATES_DIR")
    if override and os.path.isdir(override):
        return Path(override)
    try:
        mod = importlib.import_module("comfyui_workflow_templates_json")
        candidate = Path(mod.__file__).resolve().parent / "templates"
        if candidate.is_dir():
            return candidate
    except ImportError:
        pass
    return None


def load_official_templates(templates_dir=None, lang="ru"):
    """Load official ComfyUI templates from index.ru.json / index.json."""
    base = Path(templates_dir) if templates_dir else find_official_templates_dir()
    if not base or not base.is_dir():
        return []

    index_file = base / f"index.{lang}.json"
    if not index_file.is_file():
        index_file = base / "index.json"
    if not index_file.is_file():
        return []

    try:
        categories = json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(categories, list):
        return []

    entries = []
    seen_names = set()
    for cat in categories:
        if not isinstance(cat, dict):
            continue
        cat_title = str(cat.get("title") or cat.get("moduleName") or "")
        for tpl in cat.get("templates", []):
            if not isinstance(tpl, dict):
                continue
            name = str(tpl.get("name", "")).strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            wf_file = base / f"{name}.json"
            title = str(tpl.get("title") or name)
            date_str = str(tpl.get("date") or "")
            tags = [str(t) for t in (tpl.get("tags") or []) if t]
            model_labels = [str(m) for m in (tpl.get("models") or []) if m]
            media_type = str(tpl.get("mediaType") or "")
            kind = infer_template_type(name=name, category=cat_title, tags=tags, media_type=media_type)
            is_cloud_api = name.startswith("api_") or "API" in tags
            size_bytes = int(tpl.get("size") or 0)
            usage = int(tpl.get("usage") or 0)
            has_thumb = bool(find_template_thumbnail(name))

            entries.append({
                "key": f"official:{name}",
                "short_id": name,
                "title": title,
                "category": cat_title,
                "type_code": kind,
                "type_label": TYPE_LABELS.get(kind, TYPE_LABELS["other"]),
                "date": date_str,
                "tags": tags,
                "model_labels": model_labels,
                "source": "Официальные ComfyUI",
                "workflow_path": str(wf_file) if wf_file.is_file() else None,
                "has_api_json": False,
                "is_cloud_api": is_cloud_api,
                "models": None,  # lazy-loaded from workflow_path when inspected
                "model_count_hint": len(model_labels),
                "size_bytes": size_bytes,
                "usage": usage,
                "thumb_id": name,
                "has_thumb": has_thumb,
                "description": str(tpl.get("description") or ""),
            })
    return entries


def load_sqlite_templates(db_path):
    """Load templates and their models from templates_models.db."""
    path = Path(db_path) if db_path else None
    if not path or not path.is_file():
        return []

    entries = []
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, name, category, blueprint_file, model_count, api_json, workflow_json FROM templates ORDER BY id"
            ).fetchall()
            models_by_tpl = {}
            for mrow in conn.execute("SELECT template_id, name, directory, url FROM models ORDER BY id"):
                models_by_tpl.setdefault(mrow["template_id"], []).append({
                    "name": mrow["name"],
                    "directory": mrow["directory"],
                    "url": mrow["url"],
                })
            for row in rows:
                tid = row["id"]
                name = str(row["name"] or "")
                cat = str(row["category"] or "")
                bp_file = str(row["blueprint_file"] or "")
                thumb_id = Path(bp_file).stem if bp_file else ""
                has_thumb = bool(find_template_thumbnail(thumb_id)) if thumb_id else False
                kind = infer_template_type(name=name, category=cat)
                models = models_by_tpl.get(tid, [])
                entries.append({
                    "key": f"db:{tid}",
                    "short_id": f"#{tid}",
                    "db_id": tid,
                    "title": name,
                    "category": cat,
                    "type_code": kind,
                    "type_label": TYPE_LABELS.get(kind, TYPE_LABELS["other"]),
                    "date": "",
                    "tags": [cat] if cat else [],
                    "model_labels": [m["name"] for m in models],
                    "source": "База API (SQLite)",
                    "workflow_path": None,
                    "has_api_json": bool(row["api_json"]),
                    "is_cloud_api": False,
                    "models": models,
                    "model_count_hint": len(models),
                    "size_bytes": 0,
                    "usage": 0,
                    "thumb_id": thumb_id,
                    "has_thumb": has_thumb,
                    "description": "",
                })
    except sqlite3.Error:
        return []
    return entries


def resolve_template_models(entry):
    """Return list of model dicts ({name, directory, url}) for an entry (lazy-loading JSON if needed)."""
    if entry.get("models") is not None:
        return entry["models"]
    wf_path = entry.get("workflow_path")
    if not wf_path or not os.path.isfile(wf_path):
        entry["models"] = []
        return []
    try:
        wf_data = json.loads(Path(wf_path).read_text(encoding="utf-8"))
        models = extract_models_from_workflow(wf_data)
    except (OSError, ValueError):
        models = []
    entry["models"] = models
    entry["model_count_hint"] = len(models)
    return models


def check_models_presence(models, comfy_dir):
    """Annotate each model dict with 'present' bool based on COMFY_DIR/models/<dir>/<name>."""
    annotated = []
    present_count = 0
    for m in models:
        target = Path(comfy_dir) / "models" / m["directory"] / m["name"]
        exists = target.is_file() and target.stat().st_size > 0
        if exists:
            present_count += 1
        annotated.append({**m, "present": exists, "target": str(target)})
    return annotated, present_count


def filter_and_sort_templates(
    entries,
    *,
    search_query="",
    type_filter="Все типы",
    source_filter="Все источники",
    hide_cloud_api=True,
    sort_by="📅 Новые сверху (по дате)",
):
    """Filter and sort unified template entries."""
    query = (search_query or "").strip().lower()
    result = []
    for item in entries:
        if hide_cloud_api and item.get("is_cloud_api"):
            continue
        if source_filter and source_filter != "Все источники" and item["source"] != source_filter:
            continue
        if type_filter and type_filter != "Все типы" and item["type_label"] != type_filter:
            continue
        if query:
            haystack = " ".join([
                item["short_id"],
                item["title"],
                item["category"],
                " ".join(item.get("tags") or []),
                " ".join(item.get("model_labels") or []),
            ]).lower()
            if query not in haystack:
                continue
        result.append(item)

    if sort_by == "📅 Старые сверху":
        result.sort(key=lambda x: (x["date"] == "", x["date"], x["title"].lower()))
    elif sort_by == "🔥 Популярные":
        result.sort(key=lambda x: (-x.get("usage", 0), x["date"] == "", x["title"].lower()))
    elif sort_by == "💾 По размеру":
        result.sort(key=lambda x: (-x.get("size_bytes", 0), x["title"].lower()))
    elif sort_by == "🔤 По названию":
        result.sort(key=lambda x: x["title"].lower())
    elif sort_by == "📦 По кол-ву моделей":
        result.sort(key=lambda x: (-x["model_count_hint"], x["title"].lower()))
    else:  # 📅 Новые сверху (по дате)
        result.sort(key=lambda x: (x["date"] or "0000-00-00", x["title"].lower()), reverse=True)
    return result
