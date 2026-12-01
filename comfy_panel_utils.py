#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pure Python helpers for Control Panel UX: PNG metadata, model filtering,
cache inspection/cleanup, filtered output ZIPs, and safe text file editing."""

import json
import os
from pathlib import Path
import re
import shutil
import struct
import time
import zipfile
import zlib


EDITABLE_TEXT_EXTENSIONS = {
    ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".env", ".log", ".md", ".py", ".sh", ".csv",
}
MAX_EDITABLE_BYTES = 512 * 1024  # 512 KB


def format_size(size_bytes):
    value = float(max(0, size_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return "0 B"


def extract_png_metadata(file_path):
    """Extract resolution and ComfyUI prompt/workflow summary from a PNG without Pillow."""
    info = {"width": None, "height": None, "prompts": [], "has_workflow": False}
    try:
        with open(file_path, "rb") as stream:
            sig = stream.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return info
            text_chunks = {}
            while True:
                header = stream.read(8)
                if len(header) < 8:
                    break
                length, chunk_type = struct.unpack(">I4s", header)
                if chunk_type == b"IHDR" and length >= 8:
                    data = stream.read(length)
                    info["width"], info["height"] = struct.unpack(">II", data[:8])
                    stream.seek(4, os.SEEK_CUR)
                elif chunk_type in (b"tEXt", b"iTXt", b"zTXt") and length <= 4 * 1024 * 1024:
                    data = stream.read(length)
                    stream.seek(4, os.SEEK_CUR)
                    if chunk_type == b"tEXt" and b"\x00" in data:
                        key, val = data.split(b"\x00", 1)
                        text_chunks[key.decode("latin1", errors="ignore")] = val.decode("utf-8", errors="replace")
                    elif chunk_type == b"zTXt" and b"\x00" in data:
                        key, rest = data.split(b"\x00", 1)
                        if len(rest) > 1 and rest[0] == 0:
                            try:
                                raw = zlib.decompress(rest[1:])
                                text_chunks[key.decode("latin1", errors="ignore")] = raw.decode("utf-8", errors="replace")
                            except zlib.error:
                                pass
                    elif chunk_type == b"iTXt" and b"\x00" in data:
                        parts = data.split(b"\x00", 5)
                        if len(parts) >= 6:
                            key = parts[0].decode("latin1", errors="ignore")
                            text_chunks[key] = parts[5].decode("utf-8", errors="replace")
                elif chunk_type == b"IEND":
                    break
                else:
                    stream.seek(length + 4, os.SEEK_CUR)
    except OSError:
        return info

    if "workflow" in text_chunks:
        info["has_workflow"] = True
    if "prompt" in text_chunks:
        try:
            prompt_graph = json.loads(text_chunks["prompt"])
            if isinstance(prompt_graph, dict):
                seen = set()
                for node in prompt_graph.values():
                    if not isinstance(node, dict):
                        continue
                    ct = str(node.get("class_type", ""))
                    inputs = node.get("inputs", {})
                    if not isinstance(inputs, dict):
                        continue
                    for key in ("text", "prompt", "positive", "on_false", "on_true"):
                        val = inputs.get(key)
                        if isinstance(val, str):
                            cleaned = val.strip()
                            if len(cleaned) >= 12 and cleaned not in seen and "CLIP" in ct or key in ("prompt", "on_false"):
                                if len(cleaned) >= 12 and not cleaned.startswith("# Image Prompt Rewriting Expert"):
                                    seen.add(cleaned)
                                    info["prompts"].append(cleaned)
        except ValueError:
            pass
    return info


def format_output_metadata_md(file_path, relative_path):
    """Build a concise Markdown summary for a selected output image/video."""
    try:
        size_str = format_size(os.path.getsize(file_path))
    except OSError:
        size_str = "?"
    parts = [f"**Файл:** `{relative_path}` · **Размер:** {size_str}"]
    if file_path.lower().endswith(".png"):
        meta = extract_png_metadata(file_path)
        if meta["width"] and meta["height"]:
            parts[0] += f" · **Разрешение:** {meta['width']}×{meta['height']}"
        if meta["prompts"]:
            snippet = meta["prompts"][0]
            if len(snippet) > 360:
                snippet = snippet[:357] + "…"
            parts.append(f"**Промпт (PNG):** {snippet}")
    return "\n\n".join(parts)


def filter_output_entries(entries, search_query="", limit=0):
    """Filter output items by case-insensitive substring and optional count limit.

    ``entries`` is a list of tuples/lists where index 0 or caption contains the relative path.
    Each item is expected to be ``(full_path, relative_path, size_bytes, mtime)``.
    """
    query = (search_query or "").strip().lower()
    filtered = [
        item for item in entries
        if not query or query in item[1].lower()
    ]
    if limit and limit > 0:
        filtered = filtered[:int(limit)]
    return filtered


def filter_and_sort_models(records, search_query="", source_filter="Все", folder_filter="Все папки", sort_by="Самые тяжёлые"):
    """Filter and sort model inventory dicts.

    Each record has keys: ``path``, ``folder``, ``status``, ``size_bytes``,
    ``size_str``, ``source``, ``date``, ``sort_mtime``.
    """
    query = (search_query or "").strip().lower()
    result = []
    for item in records:
        if query and query not in item["path"].lower() and query not in item["source"].lower():
            continue
        if source_filter == "Только загрузчик" and item["status"] != "Загрузчик":
            continue
        if source_filter == "Найденные на диске" and item["status"] != "Найден на диске":
            continue
        if folder_filter and folder_filter != "Все папки" and item["folder"] != folder_filter:
            continue
        result.append(item)

    if sort_by == "Самые тяжёлые":
        result.sort(key=lambda r: (-r["size_bytes"], r["path"].lower()))
    elif sort_by == "По имени":
        result.sort(key=lambda r: r["path"].lower())
    else:  # Новые сверху
        result.sort(key=lambda r: (-r["sort_mtime"], r["path"].lower()))
    return result


def dir_size_bytes(path):
    """Compute total size of regular files inside path (ignoring symlinks)."""
    total = 0
    if not path or not os.path.isdir(path):
        return 0
    for root, _, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            try:
                if not os.path.islink(full):
                    total += os.path.getsize(full)
            except OSError:
                continue
    return total


def scan_cache_usage(cache_targets):
    """Return ``(rows, total_bytes, summary_md)`` for named cache directories.

    ``cache_targets`` is a list of ``(label, path)`` tuples.
    """
    rows = []
    total = 0
    for label, path in cache_targets:
        exists = bool(path and os.path.isdir(path))
        size = dir_size_bytes(path) if exists else 0
        total += size
        rows.append([label, path or "—", format_size(size) if exists else "0 B (нет)"])
    summary = f"Всего в кэшах и временных архивах: **{format_size(total)}**"
    return rows, total, summary


def clear_cache_directories(paths):
    """Delete contents of each existing directory in ``paths``; return ``(freed_bytes, removed_items, errors)``."""
    freed = 0
    removed = 0
    errors = 0
    for folder in paths:
        if not folder or not os.path.isdir(folder):
            continue
        for entry in os.scandir(folder):
            try:
                if entry.is_dir(follow_symlinks=False):
                    freed += dir_size_bytes(entry.path)
                    shutil.rmtree(entry.path)
                else:
                    if not entry.is_symlink():
                        freed += entry.stat(follow_symlinks=False).st_size
                    os.unlink(entry.path)
                removed += 1
            except OSError:
                errors += 1
    return freed, removed, errors


def read_editable_text_file(file_path):
    """Read a text/JSON/log file safely if within size limit and allowed extension."""
    if not file_path or not os.path.isfile(file_path):
        return False, "", "Файл не найден."
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in EDITABLE_TEXT_EXTENSIONS:
        return False, "", f"Просмотр/редактирование поддерживается для текстовых файлов ({', '.join(sorted(EDITABLE_TEXT_EXTENSIONS))})."
    try:
        size = os.path.getsize(file_path)
    except OSError as exc:
        return False, "", f"Ошибка доступа: {exc}"
    if size > MAX_EDITABLE_BYTES:
        return False, "", f"Файл слишком большой для встроенного редактора ({format_size(size)} > {format_size(MAX_EDITABLE_BYTES)})."
    try:
        with open(file_path, encoding="utf-8", errors="replace") as stream:
            content = stream.read()
        return True, content, f"Открыт для редактирования: `{os.path.basename(file_path)}` ({format_size(size)})"
    except OSError as exc:
        return False, "", f"Ошибка чтения: {exc}"


def write_editable_text_file(file_path, content):
    """Atomically write edited text content back to an existing or allowed text file."""
    if not file_path:
        return False, "Сначала выберите текстовый файл."
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in EDITABLE_TEXT_EXTENSIONS:
        return False, f"Нельзя сохранять файл с расширением `{ext}` через текстовый редактор."
    if ext == ".json":
        try:
            json.loads(content)
        except ValueError as exc:
            return False, f"❌ Ошибка синтаксиса JSON: {exc}"
    tmp_path = f"{file_path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(tmp_path, file_path)
        return True, f"✅ Сохранено: `{os.path.basename(file_path)}` ({format_size(os.path.getsize(file_path))})"
    except OSError as exc:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        return False, f"❌ Ошибка сохранения: {exc}"


def safe_rename_entry(parent_dir, old_name, new_name):
    """Rename a file or folder inside parent_dir without path traversal."""
    if not old_name:
        return False, "Сначала выберите файл или папку."
    cleaned = (new_name or "").strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        return False, "Некорректное новое имя."
    src = os.path.join(parent_dir, old_name)
    dst = os.path.join(parent_dir, cleaned)
    if not os.path.lexists(src):
        return False, f"Объект не найден: {old_name}"
    if os.path.lexists(dst):
        return False, f"Имя `{cleaned}` уже существует."
    try:
        os.rename(src, dst)
        return True, f"✅ Переименовано: `{old_name}` → `{cleaned}`"
    except OSError as exc:
        return False, f"❌ Ошибка переименования: {exc}"


def create_filtered_zip(entries, zip_path, stored_extensions, progress_cb=None):
    """Create a ZIP from a list of ``(full_path, relative_path, size_bytes, mtime)``."""
    total_files = len(entries)
    total_bytes = sum(item[2] for item in entries)
    processed_bytes = 0
    started = time.time()
    last_report = 0.0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for idx, (full_path, rel_path, size_bytes, _) in enumerate(entries, start=1):
            ext = os.path.splitext(full_path)[1].lower()
            comp = zipfile.ZIP_STORED if ext in stored_extensions else zipfile.ZIP_DEFLATED
            archive.write(full_path, rel_path, compress_type=comp)
            processed_bytes += size_bytes
            now = time.time()
            if progress_cb and (idx == total_files or now - last_report >= 0.8):
                pct = (processed_bytes / total_bytes * 100.0) if total_bytes else 100.0
                progress_cb(
                    f"⏳ Упаковка ZIP: {idx}/{total_files} ({pct:.0f}%, "
                    f"{format_size(processed_bytes)}/{format_size(total_bytes)}, {int(now - started)}с)"
                )
                last_report = now
    return total_files, os.path.getsize(zip_path) if os.path.isfile(zip_path) else 0


_ARIA2_RE = re.compile(
    r"\[#\S+\s+(?P<transferred>\S+?)\((?P<pct>\d+(?:\.\d+)?)%\)"
    r"(?:[^\]]*?\bDL:(?P<speed>[^\s\]]+))?"
    r"(?:[^\]]*?\bETA:(?P<eta>[^\s\]]+))?"
)
_CURL_RE = re.compile(
    r"^\s*(?P<pct>\d{1,3})\s+\S+\s+\d+\s+\S+\s+\d+\s+\S+\s+(?P<speed>\S+)\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s*$"
)
_HFXET_DONE_RE = re.compile(r"hf-xet:\s*получен файл размером\s+(\d+)\s+байт")


def parse_download_progress_line(line):
    """Extract live progress metrics (percent, speed, eta, transferred) from downloader logs."""
    if not line:
        return {}
    text = str(line)
    m = _ARIA2_RE.search(text)
    if m:
        info = {
            "percent": min(100.0, max(0.0, float(m.group("pct")))),
            "transferred": m.group("transferred"),
        }
        if m.group("speed"):
            spd = m.group("speed")
            info["speed"] = spd if spd.endswith("/s") else f"{spd}/s"
        if m.group("eta"):
            info["eta"] = m.group("eta")
        return info

    m_curl = _CURL_RE.match(text)
    if m_curl:
        pct = min(100.0, max(0.0, float(m_curl.group("pct"))))
        spd = m_curl.group("speed")
        return {
            "percent": pct,
            "speed": spd if spd in ("0", "--:--:--") or spd.endswith("/s") else f"{spd}/s",
        }

    if _HFXET_DONE_RE.search(text):
        return {"percent": 100.0}
    return {}
