#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ComfyUI Runpod Control Panel — FastAPI backend + Luxury Minimalism Alpine.js UI."""

import asyncio
import base64
import binascii
from collections import deque
import concurrent.futures
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
import queue
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import List
from urllib.parse import quote, unquote, urlsplit
from urllib.request import urlopen
import zipfile

import psutil
import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

# Определение путей
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
SECRET_ENV_FILE = os.environ.get(
    "COMFY_SECRET_FILE",
    os.path.join(BASE_DIR, ".env.secrets"),
)
SECRET_ENV_KEYS = {
    "PANEL_USER",
    "PANEL_PASS",
    "HF_TOKEN",
    "CIVITAI_API_TOKEN",
    "NANO_BANANA_API_KEY",
    "FAL_KEY",
}


def load_secret_environment():
    """Load a restricted dotenv file; existing environment variables win."""
    if not os.path.isfile(SECRET_ENV_FILE):
        return
    os.chmod(SECRET_ENV_FILE, 0o600)
    with open(SECRET_ENV_FILE, encoding="utf-8") as stream:
        for number, raw_line in enumerate(stream, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, raw_value = line.partition("=")
            key = key.strip()
            if not separator or key not in SECRET_ENV_KEYS:
                raise RuntimeError(
                    f"Некорректная строка {number} в {SECRET_ENV_FILE}"
                )
            values = shlex.split(raw_value, comments=True, posix=True)
            if len(values) > 1:
                raise RuntimeError(
                    f"Значение в строке {number} нужно заключить в кавычки"
                )
            if not os.environ.get(key):
                os.environ[key] = values[0] if values else ""


load_secret_environment()

COMFY_DIR = os.environ.get(
    "COMFY_DIR",
    "/workspace/ComfyUI" if os.path.exists("/workspace") else os.path.join(BASE_DIR, "ComfyUI"),
)
LOG_FILE = os.path.join(COMFY_DIR, "comfyui.log")
OUTPUT_DIR = os.path.join(COMFY_DIR, "output")
DOWNLOADER_SCRIPT = os.path.join(BASE_DIR, "comfy_model_downloader.sh")
FILE_MANAGER_ROOT = "/workspace" if os.path.exists("/workspace") else BASE_DIR
FILE_DOWNLOAD_DIR = os.environ.get(
    "COMFY_DOWNLOAD_DIR",
    os.path.join(FILE_MANAGER_ROOT, ".comfy-control-downloads"),
)
os.makedirs(FILE_DOWNLOAD_DIR, exist_ok=True)
os.chmod(FILE_DOWNLOAD_DIR, 0o700)

CHUNK_UPLOAD_TOKEN = secrets.token_urlsafe(32)
CHUNK_UPLOAD_MAX_BYTES = 8 * 1024 * 1024
chunk_upload_sessions = {}
chunk_upload_lock = threading.Lock()

SESSION_COOKIE_NAME = "comfy_panel_session"
SESSION_SECRET = secrets.token_bytes(32)
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60

DEFAULT_COMFY_ARGS = os.environ.get(
    "COMFY_ARGS",
    "--listen 0.0.0.0 --port 8188 --highvram",
)

# Состояние процесса ComfyUI
comfy_process = None
process_lock = threading.Lock()

# Состояние установки
is_installing = False
install_lock = threading.Lock()

# Лог скачивания моделей
download_logs = deque(maxlen=1000)
download_lock = threading.Lock()
download_job_lock = threading.Lock()

# Состояние отмены загрузок
active_download_processes = []
active_download_processes_lock = threading.Lock()
download_cancelled = False

# Фоновые задачи подготовки файлов для скачивания.
archive_job_lock = threading.Lock()
archive_jobs = {
    "output": {"state": "idle", "path": None, "message": "", "started": 0.0},
    "output_single": {"state": "idle", "path": None, "message": "", "started": 0.0},
    "workspace": {"state": "idle", "path": None, "message": "", "started": 0.0},
}

# Структурированный прогресс скачивания моделей (включая прогресс по каждому файлу)
_dl_progress = {
    "active": False,
    "mode": "",
    "started": 0.0,
    "total": 0,
    "completed": 0,
    "failed": 0,
    "last_line": "",
    "items": [],
}
_dl_progress_lock = threading.Lock()


class _SSESubscriber:
    """Per-connection SSE wake-up handle and dirty-topic accumulator."""

    __slots__ = ("loop", "event", "topics")

    def __init__(self, loop):
        self.loop = loop
        self.event = asyncio.Event()
        self.topics = set()


_sse_lock = threading.Lock()
_sse_subscribers = set()


def _notify_sse(*topics):
    """Thread-safe wake-up for connected SSE clients for the given topic names."""
    if not topics:
        return
    with _sse_lock:
        subscribers = list(_sse_subscribers)
        for sub in subscribers:
            sub.topics.update(topics)
    for sub in subscribers:
        try:
            sub.loop.call_soon_threadsafe(sub.event.set)
        except RuntimeError:
            pass


def set_download_progress(**kwargs):
    with _dl_progress_lock:
        _dl_progress.update(kwargs)
    _notify_sse("downloads", "overview")


def reset_download_progress():
    with _dl_progress_lock:
        _dl_progress["active"] = False
        _dl_progress["mode"] = ""
        _dl_progress["started"] = 0.0
    _notify_sse("downloads", "overview")


def init_download_items(items):
    with _dl_progress_lock:
        _dl_progress["items"] = [
            {
                "id": item["id"],
                "name": item["name"],
                "folder": item.get("folder", ""),
                "url": item.get("url", ""),
                "status": item.get("status", "queued"),
                "percent": float(item.get("percent", 0.0)),
                "speed": "",
                "eta": "",
                "transferred": "",
                "last_line": "",
            }
            for item in items
        ]
    _notify_sse("downloads")


def update_download_item(item_id, **kwargs):
    if not item_id:
        return
    with _dl_progress_lock:
        for item in _dl_progress["items"]:
            if item["id"] == item_id:
                item.update(kwargs)
                break
    _notify_sse("downloads")


def add_download_log(text):
    with download_lock:
        download_logs.append(text)
    with _dl_progress_lock:
        _dl_progress["last_line"] = text
    _notify_sse("downloads")


def get_download_logs():
    with download_lock:
        return "\n".join(download_logs)


def build_pip_cmd(*args):
    return [sys.executable, "-m", "pip", "install", *args]


def _is_comfy_process(proc):
    """Return True if proc is ComfyUI's main.py running from COMFY_DIR."""
    cmd = proc.info.get("cmdline") or []
    if not cmd:
        return False
    has_python = any("python" in os.path.basename(part).lower() for part in cmd[:2])
    main_args = [part for part in cmd[1:] if os.path.basename(part) == "main.py"]
    if not (has_python and main_args):
        return False
    comfy_real = os.path.realpath(COMFY_DIR)
    for part in main_args:
        if os.path.isabs(part) and os.path.realpath(os.path.dirname(part)) == comfy_real:
            return True
    try:
        return os.path.realpath(proc.cwd()) == comfy_real
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False


def get_comfy_status():
    global comfy_process, is_installing

    with install_lock:
        if is_installing:
            return "⏳ Установка (Installing...)", "Выполняется сборка окружения"

    if not os.path.exists(COMFY_DIR):
        return "🔴 Не установлено (Not Installed)", f"Папка {COMFY_DIR} отсутствует"

    with process_lock:
        if comfy_process is not None:
            poll = comfy_process.poll()
            if poll is None:
                return "🟢 Запущен (Running)", f"PID: {comfy_process.pid}"
            comfy_process = None

        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if _is_comfy_process(proc):
                    return "🟢 Запущен извне (Running externally)", f"PID: {proc.info['pid']}"
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        return "🔴 Остановлен (Stopped)", "Нет активного процесса"


def start_comfy(args, wait_seconds=2):
    global comfy_process
    status, _ = get_comfy_status()
    if "Запущен" in status:
        return "ComfyUI уже запущен!"

    if not os.path.exists(COMFY_DIR):
        return f"Папка ComfyUI не найдена по пути: {COMFY_DIR}. Сначала выполните установку."

    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    try:
        arg_list = shlex.split(args or "")
    except ValueError as exc:
        return f"Ошибка в аргументах запуска: {exc}"

    python_exe = sys.executable
    try:
        log_file_obj = open(LOG_FILE, "a")
        log_file_obj.write(f"\n--- ЗАПУСК CONTROL PANEL: {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log_file_obj.flush()

        with process_lock:
            proc = subprocess.Popen(
                [python_exe, "main.py"] + arg_list,
                cwd=COMFY_DIR,
                stdout=log_file_obj,
                stderr=log_file_obj,
                preexec_fn=os.setsid,
            )
            comfy_process = proc

        log_file_obj.close()

        if wait_seconds > 0:
            time.sleep(wait_seconds)
        with process_lock:
            if proc.poll() is not None:
                return_code = proc.returncode
                if comfy_process is proc:
                    comfy_process = None
                return f"ComfyUI завершился сразу после запуска (код {return_code}). Проверьте {LOG_FILE}"
        return f"Запущено! Логи пишутся в {LOG_FILE}"
    except Exception as exc:
        return f"Ошибка при запуске: {exc}"


def stop_comfy():
    global comfy_process
    status, _ = get_comfy_status()
    if "Остановлен" in status:
        return "ComfyUI уже остановлен."

    try:
        with process_lock:
            if comfy_process is not None:
                os.killpg(os.getpgid(comfy_process.pid), signal.SIGTERM)
                comfy_process.wait(timeout=5)
                comfy_process = None
                return "Процесс остановлен."

        killed = 0
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if _is_comfy_process(proc):
                    os.kill(proc.info["pid"], signal.SIGTERM)
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if killed > 0:
            return f"Завершено {killed} внешних процессов ComfyUI."
        return "Не удалось найти активный процесс для остановки."
    except Exception as exc:
        try:
            with process_lock:
                if comfy_process is not None:
                    os.killpg(os.getpgid(comfy_process.pid), signal.SIGKILL)
                    comfy_process = None
                    return "Процесс принудительно убит (SIGKILL)."
        except Exception:
            pass
        return f"Ошибка при остановке: {exc}"


def restart_comfy(args):
    stop_result = stop_comfy()
    time.sleep(2)
    start_result = start_comfy(args)
    return f"{stop_result} {start_result}"


# Ранний старт ComfyUI до подъёма веб-сервера:
# ComfyUI инициализирует PyTorch/CUDA параллельно с запуском панели.
if __name__ == "__main__":
    _early_user = os.environ.get("PANEL_USER", "").strip()
    _early_pass = os.environ.get("PANEL_PASS", "")
    if not _early_user or not _early_pass:
        print(
            "ОШИБКА: задайте PANEL_USER и PANEL_PASS через RunPod Secrets "
            "или .env.secrets. "
            "Панель с Terminal не запускается без аутентификации.",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(2)
    _early_auto_start = os.environ.get("AUTO_START_COMFY", "1").strip().lower()
    if _early_auto_start not in {"0", "false", "no", "off"}:
        print(
            f"Автозапуск ComfyUI: {start_comfy(DEFAULT_COMFY_ARGS, wait_seconds=0)}",
            flush=True,
        )

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import comfy_batch_engine as batch_engine
import comfy_panel_utils as panel_utils
import comfy_template_browser as template_browser

batch_runner = batch_engine.BatchRunner()
_batch_loaded_workflow = {}
_batch_workflow_lock = threading.Lock()


def get_structured_system_stats():
    cpu_percent = psutil.cpu_percent()
    ram = psutil.virtual_memory()
    disk_path = "/workspace" if os.path.exists("/workspace") else "/"
    disk = shutil.disk_usage(disk_path)
    gpu_info = {"available": False, "name": None, "temp_c": None, "util_percent": None, "mem_used_mb": None, "mem_total_mb": None}
    try:
        gpu_out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            encoding="utf-8",
            timeout=3,
        ).strip()
        first_line = gpu_out.splitlines()[0] if gpu_out else ""
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) >= 5:
            gpu_info = {
                "available": True,
                "name": parts[0],
                "temp_c": float(parts[1]),
                "util_percent": float(parts[2]),
                "mem_used_mb": float(parts[3]),
                "mem_total_mb": float(parts[4]),
            }
    except Exception:
        pass

    return {
        "cpu_percent": round(cpu_percent, 1),
        "ram": {
            "percent": round(ram.percent, 1),
            "used_gb": round(ram.used / (1024 ** 3), 2),
            "total_gb": round(ram.total / (1024 ** 3), 2),
        },
        "disk": {
            "path": disk_path,
            "free_gb": round(disk.free / (1024 ** 3), 2),
            "total_gb": round(disk.total / (1024 ** 3), 2),
            "used_percent": round(((disk.total - disk.free) / disk.total * 100.0) if disk.total else 0.0, 1),
        },
        "gpu": gpu_info,
    }


def run_installation():
    global is_installing
    if os.environ.get("COMFY_PREBUILT") == "1":
        return False, "ComfyUI и зависимости установлены в image. Для обновления соберите новый образ и пересоздайте Pod."
    with install_lock:
        if is_installing:
            return False, "Установка уже запущена и выполняется в фоновом режиме!"
        is_installing = True

    install_script = os.path.join(BASE_DIR, "comfy_install_runpod.sh")
    if not os.path.exists(install_script):
        with install_lock:
            is_installing = False
        return False, f"Скрипт установки не найден: {install_script}"

    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

    def worker():
        global is_installing
        try:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.write(f"=== СТАРТ УСТАНОВКИ: {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
                f.flush()
                proc = subprocess.Popen(
                    ["/usr/bin/env", "bash", install_script, "--no-start", "--update"],
                    stdout=f, stderr=f, text=True,
                )
                proc.wait()
                f.write(f"\n=== УСТАНОВКА ЗАВЕРШЕНА С КОДОМ: {proc.returncode} ===\n")
        except Exception as exc:
            try:
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(f"\nОшибка при установке: {exc}\n")
            except Exception:
                pass
        finally:
            with install_lock:
                is_installing = False

    threading.Thread(target=worker, daemon=True).start()
    return True, "Установка запущена в фоне. Следите за логом консоли."


def read_logs(num_lines=100):
    if not os.path.exists(LOG_FILE):
        return "Файл логов пуст или ещё не создан."
    n = max(1, min(int(num_lines or 100), 2000))
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            tail = deque(f, maxlen=n)
            return "".join(tail)
    except Exception as exc:
        return f"Не удалось прочитать логи: {exc}"


# Установка кастомных нод
node_logs = deque(maxlen=1000)
node_lock = threading.Lock()


def add_node_log(text):
    with node_lock:
        node_logs.append(text)
    _notify_sse("node_logs")


def get_node_logs():
    with node_lock:
        return "\n".join(node_logs)


def run_node_command(cmd, cwd=None):
    """Run an installer command and mirror combined output to the node log."""
    add_node_log(f"$ {shlex.join(cmd)}")
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    if proc.stdout is not None:
        for line in proc.stdout:
            clean_line = line.rstrip()
            if clean_line:
                add_node_log(clean_line)
    proc.wait()
    return proc.returncode


def install_custom_node(repo_url):
    if not (repo_url or "").strip():
        return False, "Введите URL git-репозитория ноды."
    custom_nodes_dir = os.path.join(COMFY_DIR, "custom_nodes")
    if not os.path.exists(custom_nodes_dir):
        return False, "Папка custom_nodes не найдена. Убедитесь, что ComfyUI установлен."

    repo_url = repo_url.strip()
    folder_name = repo_url.rstrip("/").split("/")[-1]
    if folder_name.endswith(".git"):
        folder_name = folder_name[:-4]
    target_node_dir = os.path.join(custom_nodes_dir, folder_name)

    def worker():
        add_node_log(f"--- Старт установки кастомной ноды: {time.strftime('%H:%M:%S')} ---")
        add_node_log(f"Репозиторий: {repo_url}")
        if os.path.exists(target_node_dir):
            add_node_log(f"Нода {folder_name} уже существует. Пробуем обновить (git pull)...")
            rc = run_node_command(["git", "-C", target_node_dir, "pull", "--ff-only"])
        else:
            add_node_log(f"Клонируем в {target_node_dir}...")
            rc = run_node_command(["git", "clone", "--depth", "1", repo_url, target_node_dir])
        if rc != 0:
            add_node_log(f"⚠️ Ошибка при работе с Git (код {rc})")
            return
        req_file = os.path.join(target_node_dir, "requirements.txt")
        if os.path.exists(req_file):
            add_node_log("Обнаружен requirements.txt. Устанавливаем зависимости...")
            rc_pip = run_node_command(build_pip_cmd("-r", req_file))
            add_node_log(f"Установка зависимостей завершена с кодом {rc_pip}")
        add_node_log(f"--- Установка ноды {folder_name} завершена! Перезапустите ComfyUI. ---")

    threading.Thread(target=worker, daemon=True).start()
    return True, f"Установка ноды `{folder_name}` запущена."


def install_sparkvsr():
    custom_nodes_dir = os.path.join(COMFY_DIR, "custom_nodes")
    if not os.path.exists(custom_nodes_dir):
        return False, "Папка custom_nodes не найдена. Сначала установите ComfyUI."

    def copy_sparkvsr_workflow(source_workflow):
        if not os.path.exists(source_workflow):
            add_node_log(f"⚠️ Workflow не найден: {source_workflow}")
            return
        destinations = [
            os.path.join(COMFY_DIR, "input", "sparkvsr_all_modes_preview.json"),
            os.path.join(COMFY_DIR, "user", "default", "workflows", "sparkvsr_all_modes_preview.json"),
        ]
        for destination in destinations:
            try:
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.copy2(source_workflow, destination)
                add_node_log(f"Workflow скопирован: {destination}")
            except Exception as exc:
                add_node_log(f"⚠️ Не удалось скопировать workflow в {destination}: {exc}")

    def worker():
        add_node_log("=== НАЧАЛО УСТАНОВКИ SparkVSR ===")
        spark_repo_dir = os.path.join(custom_nodes_dir, "SparkVSR")
        spark_plugin_symlink = os.path.join(custom_nodes_dir, "ComfyUI-Spark")
        if not os.path.exists(spark_repo_dir):
            add_node_log("Клонируем репозиторий SparkVSR с sparse checkout...")
            if run_node_command(
                ["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "https://github.com/taco-group/SparkVSR.git", "SparkVSR"],
                cwd=custom_nodes_dir,
            ) != 0:
                add_node_log("⚠️ Ошибка клонирования SparkVSR.")
                return
            if run_node_command(["git", "sparse-checkout", "set", "ComfyUI-Spark"], cwd=spark_repo_dir) != 0:
                add_node_log("⚠️ Ошибка sparse-checkout SparkVSR.")
                return
        else:
            run_node_command(["git", "pull", "--ff-only"], cwd=spark_repo_dir)

        if not os.path.exists(spark_plugin_symlink):
            try:
                os.symlink("SparkVSR/ComfyUI-Spark", spark_plugin_symlink)
            except Exception as exc:
                add_node_log(f"⚠️ Не удалось создать симлинк: {exc}")

        vhs_dir = os.path.join(custom_nodes_dir, "ComfyUI-VideoHelperSuite")
        if not os.path.exists(vhs_dir):
            if run_node_command(
                ["git", "clone", "--depth", "1", "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git"],
                cwd=custom_nodes_dir,
            ) != 0:
                add_node_log("⚠️ Ошибка клонирования VideoHelperSuite.")
                return

        copy_sparkvsr_workflow(os.path.join(spark_plugin_symlink, "example_workflows", "sparkvsr_all_modes_preview.json"))

        for req in (
            os.path.join(spark_plugin_symlink, "requirements.txt"),
            os.path.join(vhs_dir, "requirements.txt"),
        ):
            if os.path.exists(req):
                run_node_command(build_pip_cmd("-r", req))
        run_node_command(build_pip_cmd("peft>=0.9.0", "einops>=0.6.0", "fal-client", "requests"))

        loras_dir = os.path.join(COMFY_DIR, "models", "loras")
        os.makedirs(loras_dir, exist_ok=True)
        local_pisa = os.path.join(BASE_DIR, "pisa_sr.pkl")
        if os.path.exists(local_pisa):
            shutil.copy(local_pisa, os.path.join(loras_dir, "pisa_sr.pkl"))
            add_node_log("pisa_sr.pkl скопирован!")
        else:
            hf_token, _ = load_tokens()
            if hf_token:
                env = os.environ.copy()
                env["HF_TOKEN"] = hf_token
                try:
                    subprocess.run(
                        ["huggingface-cli", "download", "jiangyzy/PiSA-SR", "pisa_sr.pkl", "--local-dir", loras_dir],
                        env=env, check=True,
                    )
                    add_node_log("pisa_sr.pkl успешно скачан!")
                except Exception as exc:
                    add_node_log(f"⚠️ Не удалось скачать pisa_sr.pkl: {exc}")
        add_node_log("=== УСТАНОВКА SparkVSR ЗАВЕРШЕНА! ===")

    threading.Thread(target=worker, daemon=True).start()
    return True, "Установка SparkVSR + VideoHelperSuite запущена в фоне."


def install_seedvr2():
    custom_nodes_dir = os.path.join(COMFY_DIR, "custom_nodes")
    if not os.path.isdir(custom_nodes_dir):
        return False, "Папка custom_nodes не найдена. Сначала установите ComfyUI."

    repo_url = "https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler.git"
    candidate_dirs = [
        os.path.join(custom_nodes_dir, "seedvr2_videoupscaler"),
        os.path.join(custom_nodes_dir, "ComfyUI-SeedVR2_VideoUpscaler"),
    ]

    def worker():
        add_node_log(f"=== УСТАНОВКА SEEDVR2: {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
        try:
            existing_dir = next((p for p in candidate_dirs if os.path.exists(p)), None)
            node_dir = existing_dir or candidate_dirs[0]
            if existing_dir:
                if not os.path.isdir(os.path.join(node_dir, ".git")):
                    add_node_log(f"⚠️ Путь не является Git-репозиторием: {node_dir}")
                    return
                if run_node_command(["git", "pull", "--ff-only"], cwd=node_dir) != 0:
                    return
            else:
                if run_node_command(["git", "clone", "--depth", "1", repo_url, node_dir]) != 0:
                    return

            requirements_path = os.path.join(node_dir, "requirements.txt")
            if os.path.isfile(requirements_path):
                run_node_command(build_pip_cmd("-r", requirements_path))

            os.makedirs(os.path.join(COMFY_DIR, "models", "SEEDVR2"), exist_ok=True)
            source_dir = os.path.join(node_dir, "example_workflows")
            if os.path.isdir(source_dir):
                dest_dir = os.path.join(COMFY_DIR, "user", "default", "workflows", "SeedVR2")
                os.makedirs(dest_dir, exist_ok=True)
                for fn in os.listdir(source_dir):
                    sp = os.path.join(source_dir, fn)
                    if os.path.isfile(sp) and fn.lower().endswith(".json"):
                        shutil.copy2(sp, os.path.join(dest_dir, fn))
            add_node_log("=== SEEDVR2 УСПЕШНО УСТАНОВЛЕН ===")
        except Exception as exc:
            add_node_log(f"⚠️ Ошибка установки SeedVR2: {exc}")

    threading.Thread(target=worker, daemon=True).start()
    return True, "Установка/обновление SeedVR2 запущена в фоне."


# Управление токенами и окружением загрузчика
def load_tokens():
    """Read loaded credentials without exposing their values in the UI."""
    return (
        os.environ.get("HF_TOKEN", "").strip(),
        os.environ.get("CIVITAI_API_TOKEN", "").strip(),
    )


def get_secret_flags():
    secret_names = (
        "HF_TOKEN",
        "CIVITAI_API_TOKEN",
        "NANO_BANANA_API_KEY",
        "FAL_KEY",
    )
    return {name: bool(os.environ.get(name, "").strip()) for name in secret_names}


def build_downloader_env():
    env = os.environ.copy()
    env["COMFY_DIR"] = COMFY_DIR
    hf_token, civitai_token = load_tokens()
    if hf_token:
        env["HF_TOKEN"] = hf_token
    if civitai_token:
        env["CIVITAI_API_TOKEN"] = civitai_token
    return env, hf_token, civitai_token


def parse_batch_download_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    fields = shlex.split(line)
    if not fields:
        return None
    url = fields[0]
    folder = ""
    i = 1
    while i < len(fields):
        option = fields[i]
        if option == "--folder":
            if i + 1 >= len(fields):
                raise ValueError("после --folder нужна папка")
            folder = fields[i + 1]
            i += 2
        elif option.startswith("--folder="):
            folder = option.split("=", 1)[1]
            i += 1
        elif option.startswith("--"):
            folder = option[2:]
            i += 1
        else:
            raise ValueError(f"неизвестный аргумент '{option}'")
    return url, folder


def read_batch_download_entries(list_path):
    entries = []
    with open(list_path, "r", encoding="utf-8", errors="ignore") as file:
        for line_number, line in enumerate(file, start=1):
            parsed = parse_batch_download_line(line)
            if parsed is None:
                continue
            entries.append((line_number, parsed[0], parsed[1]))
    return entries


def stream_download_process(cmd, env, log_prefix="", item_id=None):
    global download_cancelled
    with active_download_processes_lock:
        if download_cancelled:
            add_download_log(f"{log_prefix}Загрузка отменена до старта.")
            update_download_item(item_id, status="cancelled", last_line="Отменено до старта")
            return -1

    update_download_item(item_id, status="downloading")
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        preexec_fn=os.setsid,
    )

    with active_download_processes_lock:
        active_download_processes.append(proc)

    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            clean_line = line.strip()
            if clean_line:
                add_download_log(f"{log_prefix}{clean_line}")
                parsed = panel_utils.parse_download_progress_line(clean_line)
                updates = {"last_line": clean_line}
                updates.update(parsed)
                update_download_item(item_id, **updates)
    finally:
        with active_download_processes_lock:
            if proc in active_download_processes:
                active_download_processes.remove(proc)
        proc.wait()

    if proc.returncode == 0:
        update_download_item(item_id, status="done", percent=100.0)
    elif download_cancelled:
        update_download_item(item_id, status="cancelled")
    else:
        update_download_item(item_id, status="error")
    return proc.returncode


def run_download_model(url, folder, filename):
    url = (url or "").strip()
    if not url:
        return False, "Пожалуйста, введите URL модели."
    if not os.path.exists(DOWNLOADER_SCRIPT):
        return False, f"Загрузчик не найден: {DOWNLOADER_SCRIPT}"
    if not download_job_lock.acquire(blocking=False):
        return False, "Другая загрузка уже выполняется. Дождитесь ее завершения."

    global download_cancelled
    with active_download_processes_lock:
        download_cancelled = False

    item_name = (filename or "").strip() or os.path.basename(urlsplit(url).path) or "model"
    item_folder = folder if folder and folder != "Автоопределение (Auto-detect)" else "auto"
    item_id = f"single-{int(time.time() * 1000)}"

    def worker():
        set_download_progress(
            active=True, mode="single", started=time.time(),
            total=1, completed=0, failed=0, last_line=f"Старт: {item_name}",
        )
        init_download_items([{
            "id": item_id, "name": item_name, "folder": item_folder,
            "url": url, "status": "queued", "percent": 0.0,
        }])
        try:
            add_download_log(f"--- Старт загрузки: {time.strftime('%H:%M:%S')} ---")
            add_download_log(f"Ссылка: {url}")
            cmd = ["bash", DOWNLOADER_SCRIPT, "--download", url, "--yes"]
            if folder and folder != "Автоопределение (Auto-detect)":
                cmd += ["--folder", folder]
            if (filename or "").strip():
                cmd += ["--filename", filename.strip()]
            env, hf_token, civitai_token = build_downloader_env()
            add_download_log(f"Hugging Face token: {'настроен' if hf_token else 'не настроен'}")
            add_download_log(f"Civitai token: {'настроен' if civitai_token else 'не настроен'}")
            rc = stream_download_process(cmd, dict(env), item_id=item_id)
            with _dl_progress_lock:
                if rc == 0:
                    _dl_progress["completed"] = 1
                else:
                    _dl_progress["failed"] = 1
            add_download_log(f"--- Загрузка завершена с кодом {rc} ---")
        except Exception as exc:
            add_download_log(f"Ошибка фоновой загрузки: {exc}")
            update_download_item(item_id, status="error", last_line=str(exc))
        finally:
            reset_download_progress()
            download_job_lock.release()

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception:
        download_job_lock.release()
        raise
    return True, f"Загрузка `{item_name}` запущена."


def run_download_batch_text(raw_text, parallel_count=2):
    if not (raw_text or "").strip():
        return False, "Список ссылок пуст."
    if not os.path.exists(DOWNLOADER_SCRIPT):
        return False, f"Загрузчик не найден: {DOWNLOADER_SCRIPT}"

    fd, list_path = tempfile.mkstemp(prefix="comfy-batch-dl-", suffix=".txt", dir=FILE_DOWNLOAD_DIR)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(raw_text)

    try:
        entries = read_batch_download_entries(list_path)
    except ValueError as exc:
        os.remove(list_path)
        return False, f"Ошибка в списке ссылок: {exc}"
    if not entries:
        os.remove(list_path)
        return False, "В списке не найдено ссылок для загрузки."

    if not download_job_lock.acquire(blocking=False):
        os.remove(list_path)
        return False, "Другая загрузка уже выполняется. Дождитесь ее завершения."

    global download_cancelled
    with active_download_processes_lock:
        download_cancelled = False

    parallel = max(1, min(int(parallel_count or 1), 4))
    items = [
        {
            "id": f"txt-{line_num}",
            "name": os.path.basename(urlsplit(url).path) or f"file_{line_num}",
            "folder": folder or "auto",
            "url": url,
            "status": "queued",
            "percent": 0.0,
        }
        for line_num, url, folder in entries
    ]

    def worker():
        set_download_progress(
            active=True, mode="batch", started=time.time(),
            total=len(entries), completed=0, failed=0, last_line="",
        )
        init_download_items(items)
        try:
            env, hf_token, civitai_token = build_downloader_env()
            add_download_log(f"--- Пакетная загрузка из списка: {len(entries)} моделей (потоков: {parallel}) ---")
            add_download_log(f"Hugging Face token: {'настроен' if hf_token else 'не настроен'}")
            add_download_log(f"Civitai token: {'настроен' if civitai_token else 'не настроен'}")

            tasks = queue.Queue()
            for entry in entries:
                tasks.put(entry)

            def _worker():
                w_env, _, _ = build_downloader_env()
                while True:
                    with active_download_processes_lock:
                        if download_cancelled:
                            return
                    try:
                        line_num, url, folder = tasks.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        cmd = ["bash", DOWNLOADER_SCRIPT, "--download", url, "--yes"]
                        if folder:
                            cmd += ["--folder", folder]
                        rc = stream_download_process(
                            cmd, dict(w_env), log_prefix=f"[#{line_num}] ", item_id=f"txt-{line_num}"
                        )
                        with _dl_progress_lock:
                            if rc == 0:
                                _dl_progress["completed"] += 1
                            else:
                                _dl_progress["failed"] += 1
                    finally:
                        tasks.task_done()

            threads = [threading.Thread(target=_worker, daemon=True) for _ in range(min(parallel, len(entries)))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            add_download_log("=== Пакетная загрузка завершена ===")
        except Exception as exc:
            add_download_log(f"Ошибка пакетной загрузки: {exc}")
        finally:
            try:
                os.remove(list_path)
            except OSError:
                pass
            reset_download_progress()
            download_job_lock.release()

    threading.Thread(target=worker, daemon=True).start()
    return True, f"Запущена загрузка {len(entries)} моделей (потоков: {parallel})."


def cancel_download():
    global download_cancelled
    with active_download_processes_lock:
        download_cancelled = True
        procs = list(active_download_processes)
    count = 0
    for proc in procs:
        try:
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                count += 1
        except Exception:
            pass
    add_download_log(f"--- Загрузка отменена пользователем (остановлено процессов: {count}) ---")
    return f"Отмена загрузки (остановлено процессов: {count})."


# Модели и реестр загрузок
def list_model_folders():
    models_root = os.path.join(COMFY_DIR, "models")
    if not os.path.exists(models_root):
        return []
    return sorted(f for f in os.listdir(models_root) if os.path.isdir(os.path.join(models_root, f)))


MODEL_REGISTRY_PATH = os.path.join(COMFY_DIR, "models", ".download-registry.sqlite3")
MODEL_FILE_EXTENSIONS = {
    ".bin", ".ckpt", ".gguf", ".onnx", ".pkl", ".pt", ".pth", ".safetensors",
}


def open_model_registry():
    os.makedirs(os.path.dirname(MODEL_REGISTRY_PATH), exist_ok=True)
    connection = sqlite3.connect(MODEL_REGISTRY_PATH, timeout=30)
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS downloads (
            path TEXT PRIMARY KEY,
            source_url TEXT NOT NULL,
            folder TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            backend TEXT NOT NULL,
            downloaded_at TEXT NOT NULL
        )
        """
    )
    connection.commit()
    os.chmod(MODEL_REGISTRY_PATH, 0o600)
    return connection


def read_model_registry():
    with open_model_registry() as connection:
        rows = connection.execute(
            "SELECT path, source_url, size_bytes, backend, downloaded_at FROM downloads"
        ).fetchall()
    return {
        row[0]: {
            "source_url": row[1],
            "size_bytes": row[2],
            "backend": row[3],
            "downloaded_at": row[4],
        }
        for row in rows
    }


def resolve_model_inventory_path(relative_path):
    normalized = os.path.normpath((relative_path or "").strip())
    if normalized in ("", ".", "..") or normalized.startswith(f"..{os.sep}") or os.path.isabs(normalized):
        raise ValueError("Некорректный путь модели")
    models_root = os.path.realpath(os.path.join(COMFY_DIR, "models"))
    target_path = os.path.realpath(os.path.join(models_root, normalized))
    if not target_path.startswith(models_root + os.sep):
        raise ValueError("Путь вне models запрещен")
    return target_path, normalized


def remove_registry_record(relative_path):
    with open_model_registry() as connection:
        connection.execute("DELETE FROM downloads WHERE path = ?", (relative_path,))
        connection.commit()


def remove_huggingface_repo_cache(source_url):
    parts = urlsplit(source_url)
    path_parts = [part for part in parts.path.split("/") if part]
    if parts.hostname not in {"huggingface.co", "www.huggingface.co"} or len(path_parts) < 2:
        return False
    owner, repo = path_parts[:2]
    if any(not value or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for char in value) for value in (owner, repo)):
        return False
    cache_root = os.path.realpath(
        os.environ.get("HF_HUB_CACHE", os.path.join(os.environ.get("HF_HOME", os.path.expanduser("~/.cache/huggingface")), "hub"))
    )
    repo_cache = os.path.realpath(os.path.join(cache_root, f"models--{owner}--{repo}"))
    if not repo_cache.startswith(cache_root + os.sep):
        return False
    if os.path.isdir(repo_cache):
        shutil.rmtree(repo_cache)
        return True
    return False


# Workspace / Архивы / Output helpers
def normalize_workspace_path(path):
    raw_path = (path or "").strip()
    if raw_path in ("", ".", "/"):
        return ""
    if os.path.isabs(raw_path):
        root_real = os.path.realpath(FILE_MANAGER_ROOT)
        candidate = os.path.realpath(raw_path)
        if candidate == root_real:
            return ""
        if candidate.startswith(root_real + os.sep):
            return os.path.relpath(candidate, root_real)
        raise ValueError("Путь вне /workspace запрещен")
    normalized = os.path.normpath(raw_path)
    return "" if normalized == "." else normalized


def resolve_workspace_path(path):
    relative_path = normalize_workspace_path(path)
    root_real = os.path.realpath(FILE_MANAGER_ROOT)
    target = os.path.realpath(os.path.join(root_real, relative_path))
    if target != root_real and not target.startswith(root_real + os.sep):
        raise ValueError("Путь вне /workspace запрещен")
    return target, relative_path


def format_file_size(size_bytes):
    return panel_utils.format_size(size_bytes)


def list_workspace_files(path):
    absolute_path, relative_path = resolve_workspace_path(path)
    if not os.path.isdir(absolute_path):
        raise ValueError("Указанный путь не является папкой")

    entries = []
    for entry in os.scandir(absolute_path):
        try:
            stat = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=False)
            entry_type = "Папка" if is_dir else ("Ссылка" if entry.is_symlink() else "Файл")
            ext = os.path.splitext(entry.name)[1].lower()
            entries.append({
                "name": entry.name,
                "type": entry_type,
                "is_dir": is_dir,
                "size_bytes": 0 if is_dir else stat.st_size,
                "size_str": "-" if is_dir else format_file_size(stat.st_size),
                "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                "editable": (not is_dir) and (ext in panel_utils.EDITABLE_TEXT_EXTENSIONS) and (stat.st_size <= panel_utils.MAX_EDITABLE_BYTES),
            })
        except OSError:
            continue
    entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return relative_path, entries


STORED_ZIP_EXTENSIONS = {
    ".7z", ".avi", ".bz2", ".ckpt", ".flac", ".gif", ".gz", ".jpeg",
    ".jpg", ".m4a", ".mkv", ".mov", ".mp3", ".mp4", ".ogg", ".png",
    ".rar", ".safetensors", ".tar", ".webm", ".webp", ".xz", ".zip",
}


def cleanup_old_download_artifacts():
    try:
        ttl_hours = max(1, int(os.environ.get("COMFY_DOWNLOAD_TTL_HOURS", "24")))
    except ValueError:
        ttl_hours = 24
    cutoff = time.time() - ttl_hours * 3600
    try:
        for entry in os.scandir(FILE_DOWNLOAD_DIR):
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                    os.remove(entry.path)
            except (FileNotFoundError, OSError):
                continue
    except OSError:
        pass


cleanup_old_download_artifacts()


def update_archive_job(job_name, message):
    with archive_job_lock:
        archive_jobs[job_name]["message"] = message
    _notify_sse("archives")


def format_elapsed_time(seconds):
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}ч {minutes:02d}м {seconds:02d}с"
    if minutes:
        return f"{minutes}м {seconds:02d}с"
    return f"{seconds}с"


def get_archive_job_info(job_name):
    with archive_job_lock:
        job = dict(archive_jobs[job_name])
    ready = bool(job["state"] == "ready" and job["path"] and os.path.isfile(job["path"]))
    msg = job["message"]
    if job["state"] == "running":
        msg = f"{msg} ({format_elapsed_time(time.time() - job['started'])})"
    return {
        "state": job["state"],
        "ready": ready,
        "message": msg,
        "download_url": f"/api/archives/download/{job_name}" if ready else None,
        "filename": os.path.basename(job["path"]) if ready else None,
    }


def start_archive_job(job_name, initial_message, worker):
    with archive_job_lock:
        if any(job["state"] == "running" for job in archive_jobs.values()):
            return False, "Другая подготовка архива уже выполняется. Дождитесь завершения."
        archive_jobs[job_name] = {
            "state": "running",
            "path": None,
            "message": initial_message,
            "started": time.time(),
        }
    _notify_sse("archives")

    def run_worker():
        try:
            result_path, ready_message = worker(lambda msg: update_archive_job(job_name, msg))
            with archive_job_lock:
                archive_jobs[job_name].update(state="ready", path=result_path, message=ready_message)
            _notify_sse("archives")
        except Exception as exc:
            with archive_job_lock:
                archive_jobs[job_name].update(state="error", path=None, message=f"Ошибка подготовки: {exc}")
            _notify_sse("archives")

    threading.Thread(target=run_worker, daemon=True).start()
    return True, initial_message


def make_download_path(base_name, suffix=""):
    safe_name = os.path.basename(base_name) or "download"
    unique = f"{int(time.time())}-{secrets.token_hex(4)}"
    return os.path.join(FILE_DOWNLOAD_DIR, f"{safe_name}-{unique}{suffix}")


def make_zip_from_folder(folder_path, progress):
    files = []
    total_size = 0
    folder_parent = os.path.dirname(folder_path.rstrip(os.sep))
    for root, _, names in os.walk(folder_path):
        for file_name in names:
            full_path = os.path.join(root, file_name)
            if os.path.islink(full_path) or not os.path.isfile(full_path):
                continue
            size = os.path.getsize(full_path)
            files.append((full_path, os.path.relpath(full_path, folder_parent), size))
            total_size += size
    if not files:
        raise ValueError("Папка не содержит файлов")

    base_name = os.path.basename(folder_path.rstrip(os.sep)) or "workspace"
    archive_path = make_download_path(base_name, ".zip")
    partial_path = f"{archive_path}.part"
    processed = 0
    last_update = 0.0
    progress(f"Подготовка ZIP: {len(files)} файлов, {format_file_size(total_size)}.")
    try:
        with zipfile.ZipFile(
            partial_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True,
        ) as archive:
            for full_path, archive_name, _ in files:
                info = zipfile.ZipInfo.from_file(full_path, arcname=archive_name)
                extension = os.path.splitext(full_path)[1].lower()
                info.compress_type = (
                    zipfile.ZIP_STORED if extension in STORED_ZIP_EXTENSIONS else zipfile.ZIP_DEFLATED
                )
                with open(full_path, "rb") as source, archive.open(info, "w", force_zip64=True) as destination:
                    while True:
                        chunk = source.read(8 * 1024 * 1024)
                        if not chunk:
                            break
                        destination.write(chunk)
                        processed += len(chunk)
                        now = time.monotonic()
                        if now - last_update >= 1:
                            pct = processed / total_size * 100 if total_size else 100
                            progress(f"ZIP: {pct:.1f}% ({format_file_size(processed)} / {format_file_size(total_size)})")
                            last_update = now
        os.replace(partial_path, archive_path)
    except Exception:
        try:
            os.remove(partial_path)
        except FileNotFoundError:
            pass
        raise
    return archive_path


OUTPUT_IMAGE_EXTENSIONS = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
OUTPUT_VIDEO_EXTENSIONS = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"}
OUTPUT_AUDIO_EXTENSIONS = {".flac", ".m4a", ".mp3", ".ogg", ".wav"}
OUTPUT_MEDIA_EXTENSIONS = OUTPUT_IMAGE_EXTENSIONS | OUTPUT_VIDEO_EXTENSIONS


def _get_output_signature():
    if not os.path.isdir(OUTPUT_DIR):
        return {"count": 0, "latest_mtime": 0.0, "signature": "0:0.0"}
    count = 0
    max_mtime = 0.0
    for root, dirs, files in os.walk(OUTPUT_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in OUTPUT_MEDIA_EXTENSIONS:
                continue
            try:
                mt = os.stat(os.path.join(root, fname)).st_mtime
            except OSError:
                continue
            count += 1
            if mt > max_mtime:
                max_mtime = mt
    mt_rounded = round(max_mtime, 3)
    return {"count": count, "latest_mtime": mt_rounded, "signature": f"{count}:{mt_rounded}"}


def resolve_output_path(relative_path):
    normalized = os.path.normpath((relative_path or "").strip())
    if normalized in ("", "."):
        raise ValueError("Файл не выбран")
    if normalized == ".." or normalized.startswith(f"..{os.sep}") or os.path.isabs(normalized):
        raise ValueError("Путь вне output запрещен")
    output_root = os.path.realpath(OUTPUT_DIR)
    target_path = os.path.realpath(os.path.join(OUTPUT_DIR, normalized))
    if target_path == output_root or not target_path.startswith(output_root + os.sep):
        raise ValueError("Путь вне output запрещен")
    return target_path, normalized


def _collect_output_entries():
    images, videos = [], []
    if not os.path.isdir(OUTPUT_DIR):
        return images, videos
    for root, _, files in os.walk(OUTPUT_DIR):
        for file_name in files:
            full_path = os.path.join(root, file_name)
            if os.path.islink(full_path) or not os.path.isfile(full_path):
                continue
            ext = os.path.splitext(file_name)[1].lower()
            try:
                stat = os.stat(full_path)
            except OSError:
                continue
            rel = os.path.relpath(full_path, OUTPUT_DIR)
            entry = (full_path, rel, stat.st_size, stat.st_mtime)
            if ext in OUTPUT_IMAGE_EXTENSIONS:
                images.append(entry)
            elif ext in OUTPUT_VIDEO_EXTENSIONS:
                videos.append(entry)
    images.sort(key=lambda item: (-item[3], item[1].lower()))
    videos.sort(key=lambda item: (-item[3], item[1].lower()))
    return images, videos


def _collect_model_records():
    models_root = os.path.join(COMFY_DIR, "models")
    registry = read_model_registry()
    records = {}
    if os.path.isdir(models_root):
        for root, _, files in os.walk(models_root):
            for file_name in files:
                if os.path.splitext(file_name)[1].lower() not in MODEL_FILE_EXTENSIONS:
                    continue
                full_path = os.path.join(root, file_name)
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
                rel = os.path.relpath(full_path, models_root)
                folder = rel.split(os.sep, 1)[0] if os.sep in rel else "."
                try:
                    stat = os.stat(full_path)
                except OSError:
                    continue
                rec = registry.get(rel)
                records[rel] = {
                    "path": rel,
                    "folder": folder,
                    "status": "Загрузчик" if rec else "Найден на диске",
                    "size_bytes": stat.st_size,
                    "size_str": format_file_size(stat.st_size),
                    "source": rec["source_url"] if rec else "—",
                    "date": rec["downloaded_at"] if rec else time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
                    "sort_mtime": stat.st_mtime,
                }
    for rel, rec in registry.items():
        if rel not in records:
            folder = rel.split(os.sep, 1)[0] if os.sep in rel else "."
            records[rel] = {
                "path": rel,
                "folder": folder,
                "status": "Отсутствует",
                "size_bytes": rec.get("size_bytes", 0),
                "size_str": format_file_size(rec.get("size_bytes", 0)),
                "source": rec.get("source_url", "—"),
                "date": rec.get("downloaded_at", ""),
                "sort_mtime": 0.0,
            }
    return list(records.values())


def _get_cache_targets():
    hf_home = os.environ.get("HF_HOME", os.path.join(FILE_MANAGER_ROOT, ".cache", "huggingface"))
    return [
        ("Hugging Face Hub cache", os.environ.get("HF_HUB_CACHE", os.path.join(hf_home, "hub"))),
        ("HF Xet cache", os.environ.get("HF_XET_CACHE", os.path.join(hf_home, "xet"))),
        ("PyTorch cache", os.environ.get("TORCH_HOME", os.path.join(FILE_MANAGER_ROOT, ".cache", "torch"))),
        ("Временные ZIP-архивы панели", FILE_DOWNLOAD_DIR),
    ]


# Шаблоны (официальные ComfyUI + SQLite)
_template_catalog_lock = threading.Lock()
_template_catalog_cache = None


def _resolve_templates_db_path():
    override = os.environ.get("COMFY_TEMPLATES_DB")
    if override and os.path.isfile(override):
        return override
    for candidate in (
        os.path.join(BASE_DIR, "templates_models.db"),
        os.path.join(BASE_DIR, "faq", "templates_models.db"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def _get_template_catalog(force_reload=False):
    global _template_catalog_cache
    with _template_catalog_lock:
        if _template_catalog_cache is not None and not force_reload:
            return _template_catalog_cache
        official = template_browser.load_official_templates(lang="ru")
        sqlite_items = template_browser.load_sqlite_templates(_resolve_templates_db_path())
        combined = official + sqlite_items
        _template_catalog_cache = {item["key"]: item for item in combined}
        return _template_catalog_cache


def _run_template_models_download(missing_models, parallel_count):
    env, hf_token, civitai_token = build_downloader_env()
    total = len(missing_models)
    workers = max(1, min(int(parallel_count), 4, total))
    set_download_progress(
        active=True, mode="batch", started=time.time(),
        total=total, completed=0, failed=0,
        last_line=f"Загрузка моделей шаблона ({total} шт., потоков: {workers})...",
    )
    init_download_items([
        {
            "id": f"tpl-{idx}",
            "name": m["name"],
            "folder": m["directory"],
            "url": m["url"],
            "status": "queued",
            "percent": 0.0,
        }
        for idx, m in enumerate(missing_models, start=1)
    ])
    add_download_log(f"\n=== Загрузка моделей шаблона: {total} файлов (потоков: {workers}) ===")
    add_download_log(f"Hugging Face token: {'настроен' if hf_token else 'не настроен'}")
    add_download_log(f"Civitai token: {'настроен' if civitai_token else 'не настроен'}")

    def _dl_one(idx, model):
        if download_cancelled:
            update_download_item(f"tpl-{idx}", status="cancelled")
            return False
        cmd = [
            "bash", DOWNLOADER_SCRIPT,
            "--download", model["url"],
            "--folder", model["directory"],
            "--filename", model["name"],
            "--yes",
        ]
        add_download_log(f"[{idx}/{total}] models/{model['directory']}/{model['name']}")
        rc = stream_download_process(cmd, dict(env), log_prefix=f"[{idx}/{total}] ", item_id=f"tpl-{idx}")
        with _dl_progress_lock:
            if rc == 0:
                _dl_progress["completed"] += 1
            else:
                _dl_progress["failed"] += 1
        return rc == 0

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_dl_one, idx, m) for idx, m in enumerate(missing_models, start=1)]
            for f in futures:
                f.result()
        add_download_log("=== Загрузка моделей шаблона завершена ===")
    finally:
        reset_download_progress()
        download_job_lock.release()


# Batch workflow helpers
def read_template_manifest():
    manifest_path = os.path.join(TEMPLATE_EXPORT_DIR, "manifest.json")
    if not os.path.isfile(manifest_path):
        return []
    with open(manifest_path, encoding="utf-8") as stream:
        return json.load(stream)


def comfy_node_types():
    try:
        local_url = os.environ.get("COMFY_API_LOCAL_URL", "http://127.0.0.1:8188")
        with urlopen(f"{local_url.rstrip('/')}/object_info", timeout=1.5) as response:
            return set(json.load(response))
    except (OSError, ValueError):
        return None


def template_status(template, available_nodes):
    missing = []
    for relative in template["models"]:
        target = os.path.join(COMFY_DIR, relative)
        if not os.path.isfile(target) or os.path.getsize(target) == 0:
            missing.append(relative)
    missing_nodes = sorted(set(template.get("node_types", [])) - available_nodes) if available_nodes is not None else []
    return {
        "id": template["id"], "name": template["name"],
        "models_ready": not missing, "missing_models": missing,
        "comfy_api_ready": available_nodes is not None,
        "missing_nodes": missing_nodes,
        "ready": not missing and available_nodes is not None and not missing_nodes,
        "api_url": f"/template-apis/{template['id']}/api",
    }


def list_batch_workflow_items():
    items = []
    seen_paths = set()
    for item in read_template_manifest():
        api_path = item.get("api_json")
        if api_path and os.path.isfile(api_path):
            seen_paths.add(os.path.realpath(api_path))
            missing = [
                rel for rel in item.get("models", [])
                if not os.path.isfile(os.path.join(COMFY_DIR, rel))
                or os.path.getsize(os.path.join(COMFY_DIR, rel)) == 0
            ]
            items.append({
                "label": f"{'🟢' if not missing else '⏳'} Шаблон #{item['id']}: {item.get('name', '')}",
                "path": api_path,
                "ready": not missing,
            })

    extra_dirs = [
        TEMPLATE_EXPORT_DIR,
        os.path.join(BASE_DIR, "comfy_prompt_batcher", "workflow"),
    ]
    for folder in extra_dirs:
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json") or name in ("manifest.json", "server_history.json") or name.endswith(".workflow.json"):
                continue
            full_path = os.path.join(folder, name)
            real_path = os.path.realpath(full_path)
            if os.path.isfile(full_path) and real_path not in seen_paths:
                seen_paths.add(real_path)
                items.append({"label": f"📄 {name}", "path": full_path, "ready": True})
    return items


def _load_batch_workflow_dict(wf_data, source_label):
    if not isinstance(wf_data, dict) or not wf_data:
        raise ValueError("JSON не похож на ComfyUI API Workflow (ожидается объект узлов).")
    if "nodes" in wf_data and "links" in wf_data:
        raise ValueError("Загружен визуальный workflow, а нужен API Format (Export API или шаблон из template_apis).")
    nodes = batch_engine.detect_prompt_nodes(wf_data)
    with _batch_workflow_lock:
        _batch_loaded_workflow.clear()
        _batch_loaded_workflow.update(wf_data)
    model_name = batch_engine.extract_model_name(wf_data) or ""
    suggested_prefix = batch_engine.sanitize_folder_name(model_name) if model_name else ""
    return {
        "nodes": nodes,
        "default_node": nodes[0]["value"] if nodes else None,
        "prefix": suggested_prefix,
        "model_name": model_name,
        "node_count": len(wf_data),
        "resolution": batch_engine.detect_resolution_config(wf_data),
        "status": (
            f"Загружен {source_label} ({len(wf_data)} узлов, найдено текстовых полей: {len(nodes)})"
            if nodes else f"Загружен {source_label}, но текстовые поля промпта не найдены."
        ),
    }


# FastAPI lifecycle & app
@asynccontextmanager
async def panel_lifespan(app):
    try:
        yield
    finally:
        if batch_runner.is_running():
            batch_runner.stop(interrupt_server=False)
        if comfy_process is not None:
            stop_comfy()


panel_app = FastAPI(title="ComfyUI Runpod Control Panel", lifespan=panel_lifespan)

TEMPLATE_EXPORT_DIR = os.environ.get(
    "COMFY_TEMPLATE_EXPORT_DIR", os.path.join(COMFY_DIR, "template_apis")
)


# Authentication (HMAC Session Cookie + HTTP Basic Auth)
def _sign_session(username: str) -> str:
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{username}:{exp}".encode("utf-8")
    sig = hmac.new(SESSION_SECRET, payload, hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(f"{username}:{exp}:{sig}".encode("utf-8")).decode("ascii")
    return token


def _verify_session(cookie_value: str):
    if not cookie_value:
        return None
    try:
        decoded = base64.urlsafe_b64decode(cookie_value.encode("ascii")).decode("utf-8")
        username, exp_str, sig = decoded.rsplit(":", 2)
        if int(exp_str) < int(time.time()):
            return None
        expected_user = os.environ.get("PANEL_USER", "").strip()
        if not expected_user or not secrets.compare_digest(username, expected_user):
            return None
        expected_sig = hmac.new(
            SESSION_SECRET, f"{username}:{exp_str}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if secrets.compare_digest(sig, expected_sig):
            return username
    except Exception:
        return None
    return None


def _check_basic_auth(request: Request):
    header = request.headers.get("authorization", "")
    try:
        scheme, encoded = header.split(" ", 1)
        credentials = base64.b64decode(encoded, validate=True).decode("utf-8")
        username, password = credentials.split(":", 1)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    expected_user = os.environ.get("PANEL_USER", "").strip()
    expected_pass = os.environ.get("PANEL_PASS", "")
    if (
        scheme.lower() == "basic"
        and expected_user
        and expected_pass
        and secrets.compare_digest(username, expected_user)
        and secrets.compare_digest(password, expected_pass)
    ):
        return username
    return None


def get_authenticated_user(request: Request):
    user = _verify_session(request.cookies.get(SESSION_COOKIE_NAME, ""))
    if user:
        return user
    return _check_basic_auth(request)


def verify_panel_auth(request: Request):
    user = get_authenticated_user(request)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Требуется авторизация панели",
            headers={"WWW-Authenticate": 'Basic realm="ComfyUI Control Panel"'},
        )
    return user


def verify_template_api_auth(request: Request):
    return verify_panel_auth(request)


def verify_chunk_upload_token(request: Request):
    provided = request.headers.get("x-upload-token", "")
    if secrets.compare_digest(provided, CHUNK_UPLOAD_TOKEN):
        return
    if get_authenticated_user(request):
        return
    raise HTTPException(status_code=403, detail="Недействительный токен загрузки")


# Static UI & Root
if os.path.isdir(STATIC_DIR):
    panel_app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@panel_app.get("/")
def serve_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.isfile(index_path):
        raise HTTPException(status_code=404, detail="UI не найден")
    return FileResponse(index_path)


# Auth API
@panel_app.get("/api/auth/me")
def api_auth_me(request: Request):
    user = get_authenticated_user(request)
    if not user:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": user, "chunk_upload_token": CHUNK_UPLOAD_TOKEN}


@panel_app.post("/api/auth/login")
async def api_auth_login(request: Request):
    payload = await request.json()
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    expected_user = os.environ.get("PANEL_USER", "").strip()
    expected_pass = os.environ.get("PANEL_PASS", "")
    if (
        not expected_user
        or not expected_pass
        or not secrets.compare_digest(username, expected_user)
        or not secrets.compare_digest(password, expected_pass)
    ):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    response = JSONResponse({"ok": True, "user": username, "chunk_upload_token": CHUNK_UPLOAD_TOKEN})
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_sign_session(username),
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return response


@panel_app.post("/api/auth/logout")
def api_auth_logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response


# Overview & ComfyUI Control
@panel_app.get("/api/overview")
def api_overview(_user: str = Depends(verify_panel_auth)):
    status_text, pid_text = get_comfy_status()
    stats = get_structured_system_stats()
    snap = batch_runner.snapshot()
    with _dl_progress_lock:
        dl = {
            "active": _dl_progress["active"],
            "mode": _dl_progress["mode"],
            "total": _dl_progress["total"],
            "completed": _dl_progress["completed"],
            "failed": _dl_progress["failed"],
            "last_line": _dl_progress["last_line"],
        }
    return {
        "comfy": {
            "running": "Запущен" in status_text,
            "external": "извне" in status_text,
            "status_text": status_text,
            "pid": pid_text,
            "default_args": DEFAULT_COMFY_ARGS,
            "prebuilt": os.environ.get("COMFY_PREBUILT") == "1",
        },
        "system": stats,
        "batch": {
            "running": snap["running"],
            "completed": snap["completed"],
            "total": snap["total"],
            "summary": snap["summary"],
        },
        "downloads": dl,
        "output": _get_output_signature(),
        "secrets": get_secret_flags(),
    }


@panel_app.post("/api/comfy/start")
async def api_comfy_start(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    args = str(body.get("args", DEFAULT_COMFY_ARGS))
    return {"message": start_comfy(args)}


@panel_app.post("/api/comfy/stop")
def api_comfy_stop(_user: str = Depends(verify_panel_auth)):
    return {"message": stop_comfy()}


@panel_app.post("/api/comfy/restart")
async def api_comfy_restart(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    args = str(body.get("args", DEFAULT_COMFY_ARGS))
    return {"message": restart_comfy(args)}


@panel_app.post("/api/comfy/free-vram")
def api_comfy_free_vram(_user: str = Depends(verify_panel_auth)):
    local_url = os.environ.get("COMFY_API_LOCAL_URL", "http://127.0.0.1:8188")
    ok, msg = batch_engine.free_comfy_vram(local_url)
    return {"ok": ok, "message": msg}


@panel_app.post("/api/comfy/install")
def api_comfy_install(_user: str = Depends(verify_panel_auth)):
    ok, msg = run_installation()
    return {"ok": ok, "message": msg}


@panel_app.get("/api/comfy/logs")
def api_comfy_logs(lines: int = 120, _user: str = Depends(verify_panel_auth)):
    return {"logs": read_logs(lines)}


# Template Catalog API
@panel_app.get("/api/templates")
def api_templates_list(
    q: str = "",
    type: str = "Все типы",
    source: str = "Все источники",
    hide_cloud: int = 1,
    sort: str = "📅 Новые сверху (по дате)",
    page: int = 1,
    page_size: int = 48,
    reload: int = 0,
    _user: str = Depends(verify_panel_auth),
):
    catalog = _get_template_catalog(force_reload=bool(reload))
    all_entries = list(catalog.values())
    filtered = template_browser.filter_and_sort_templates(
        all_entries,
        search_query=q,
        type_filter=type,
        source_filter=source,
        hide_cloud_api=bool(hide_cloud),
        sort_by=sort,
    )
    page = max(1, int(page))
    page_size = max(12, min(int(page_size), 120))
    start = (page - 1) * page_size
    slice_items = filtered[start:start + page_size]

    items = []
    for item in slice_items:
        thumb_id = item.get("thumb_id") or ""
        items.append({
            "key": item["key"],
            "short_id": item["short_id"],
            "title": item["title"],
            "category": item["category"],
            "type_code": item["type_code"],
            "type_label": item["type_label"],
            "date": item["date"],
            "tags": item.get("tags", []),
            "model_labels": item.get("model_labels", []),
            "source": item["source"],
            "model_count_hint": item["model_count_hint"],
            "size_bytes": item.get("size_bytes", 0),
            "size_str": format_file_size(item["size_bytes"]) if item.get("size_bytes") else "",
            "usage": item.get("usage", 0),
            "has_api_json": item.get("has_api_json", False),
            "thumb_url": f"/api/templates/thumb/{quote(thumb_id, safe='/')}" if item.get("has_thumb") and thumb_id else None,
        })

    return {
        "items": items,
        "total": len(filtered),
        "all_total": len(all_entries),
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (len(filtered) + page_size - 1) // page_size),
        "types": template_browser.TYPE_FILTER_CHOICES,
        "sources": template_browser.SOURCE_FILTER_CHOICES,
        "sorts": template_browser.SORT_CHOICES,
    }


@panel_app.get("/api/templates/detail")
def api_template_detail(key: str, _user: str = Depends(verify_panel_auth)):
    catalog = _get_template_catalog()
    entry = catalog.get(key)
    if not entry:
        raise HTTPException(status_code=404, detail="Шаблон не найден")
    models = template_browser.resolve_template_models(entry)
    annotated, present_count = template_browser.check_models_presence(models, COMFY_DIR)
    thumb_id = entry.get("thumb_id") or ""
    return {
        "key": entry["key"],
        "short_id": entry["short_id"],
        "db_id": entry.get("db_id"),
        "title": entry["title"],
        "category": entry["category"],
        "type_code": entry["type_code"],
        "type_label": entry["type_label"],
        "date": entry["date"],
        "tags": entry.get("tags", []),
        "source": entry["source"],
        "description": entry.get("description", ""),
        "size_bytes": entry.get("size_bytes", 0),
        "size_str": format_file_size(entry["size_bytes"]) if entry.get("size_bytes") else "",
        "usage": entry.get("usage", 0),
        "has_api_json": entry.get("has_api_json", False),
        "thumb_url": f"/api/templates/thumb/{quote(thumb_id, safe='/')}" if entry.get("has_thumb") and thumb_id else None,
        "present_count": present_count,
        "total_count": len(annotated),
        "models": [
            {
                "id": f"{m['directory']}/{m['name']}",
                "name": m["name"],
                "directory": m["directory"],
                "url": m["url"],
                "present": m["present"],
            }
            for m in annotated
        ],
    }


@panel_app.get("/api/templates/thumb/{thumb_id:path}")
def api_template_thumb(thumb_id: str, _user: str = Depends(verify_panel_auth)):
    resolved = template_browser.resolve_thumbnail_by_id(unquote(thumb_id))
    if not resolved or not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="Превью не найдено")
    return FileResponse(resolved, headers={"Cache-Control": "public, max-age=86400"})


@panel_app.post("/api/templates/download")
async def api_template_download(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    key = str(body.get("key", ""))
    selected_ids = set(body.get("models") or [])
    parallel = int(body.get("parallel", 2))
    catalog = _get_template_catalog()
    entry = catalog.get(key)
    if not entry:
        raise HTTPException(status_code=404, detail="Шаблон не найден")
    models = template_browser.resolve_template_models(entry)
    if not models:
        return {"ok": False, "message": "У этого шаблона нет моделей для скачивания."}
    annotated, _ = template_browser.check_models_presence(models, COMFY_DIR)
    missing = [
        m for m in annotated
        if not m["present"] and (not selected_ids or f"{m['directory']}/{m['name']}" in selected_ids)
    ]
    if not missing:
        return {"ok": False, "message": "Все выбранные модели уже скачаны на диск!"}
    if not os.path.exists(DOWNLOADER_SCRIPT):
        return {"ok": False, "message": f"Не найден загрузчик {DOWNLOADER_SCRIPT}"}
    if not download_job_lock.acquire(blocking=False):
        return {"ok": False, "message": "Уже выполняется другая загрузка. Дождитесь завершения или отмените её."}

    global download_cancelled
    with active_download_processes_lock:
        download_cancelled = False
    threading.Thread(
        target=_run_template_models_download,
        args=(missing, parallel),
        daemon=True,
    ).start()
    return {"ok": True, "message": f"Запущена загрузка {len(missing)} моделей для «{entry['title']}»."}


@panel_app.post("/api/templates/save-workflow")
async def api_template_save_workflow(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    key = str(body.get("key", ""))
    catalog = _get_template_catalog()
    entry = catalog.get(key)
    if not entry:
        raise HTTPException(status_code=404, detail="Шаблон не найден")

    workflows_dir = os.path.join(COMFY_DIR, "user", "default", "workflows")
    os.makedirs(workflows_dir, exist_ok=True)
    if entry.get("workflow_path") and os.path.isfile(entry["workflow_path"]):
        target_name = os.path.basename(entry["workflow_path"])
        dest = os.path.join(workflows_dir, target_name)
        shutil.copy2(entry["workflow_path"], dest)
        return {"ok": True, "message": f"Workflow сохранён: user/default/workflows/{target_name}"}

    if entry.get("db_id") is not None:
        helper = os.path.join(BASE_DIR, "comfy_template_startup.py")
        completed = subprocess.run(
            [sys.executable, helper, "prepare", "--templates", str(entry["db_id"])],
            capture_output=True, text=True, check=False, env=os.environ.copy(),
        )
        if completed.returncode != 0:
            return {"ok": False, "message": completed.stderr or completed.stdout}
        wf_src = os.path.join(TEMPLATE_EXPORT_DIR, f"{entry['db_id']}.workflow.json")
        if os.path.isfile(wf_src):
            safe_name = batch_engine.sanitize_folder_name(entry["title"]) + ".json"
            shutil.copy2(wf_src, os.path.join(workflows_dir, safe_name))
        api_path = os.path.join(TEMPLATE_EXPORT_DIR, f"{entry['db_id']}.api.json")
        return {
            "ok": True,
            "api_path": api_path if os.path.isfile(api_path) else None,
            "message": f"Экспортирован API JSON template_apis/{entry['db_id']}.api.json и сохранён workflow в ComfyUI.",
        }
    return {"ok": False, "message": "Файл workflow для этого шаблона недоступен."}


# Global Downloads API
@panel_app.get("/api/downloads/status")
def api_downloads_status(_user: str = Depends(verify_panel_auth)):
    with _dl_progress_lock:
        state = {
            "active": _dl_progress["active"],
            "mode": _dl_progress["mode"],
            "started": _dl_progress["started"],
            "elapsed": format_elapsed_time(time.time() - _dl_progress["started"]) if _dl_progress["active"] and _dl_progress["started"] else "",
            "total": _dl_progress["total"],
            "completed": _dl_progress["completed"],
            "failed": _dl_progress["failed"],
            "last_line": _dl_progress["last_line"],
            "items": [dict(item) for item in _dl_progress["items"]],
        }
    state["logs"] = get_download_logs()
    return state


@panel_app.post("/api/downloads/url")
async def api_downloads_url(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    ok, msg = run_download_model(body.get("url", ""), body.get("folder", ""), body.get("filename", ""))
    return {"ok": ok, "message": msg}


@panel_app.post("/api/downloads/batch-text")
async def api_downloads_batch_text(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    ok, msg = run_download_batch_text(body.get("text", ""), body.get("parallel", 2))
    return {"ok": ok, "message": msg}


@panel_app.post("/api/downloads/cancel")
def api_downloads_cancel(_user: str = Depends(verify_panel_auth)):
    return {"ok": True, "message": cancel_download()}


# Batch API
@panel_app.get("/api/batch/workflows")
def api_batch_workflows(_user: str = Depends(verify_panel_auth)):
    return {"items": list_batch_workflow_items()}


@panel_app.post("/api/batch/load-path")
async def api_batch_load_path(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    wf_path = str(body.get("path", ""))
    if not wf_path or not os.path.isfile(wf_path):
        raise HTTPException(status_code=404, detail="Файл workflow не найден")
    try:
        with open(wf_path, encoding="utf-8") as stream:
            data = json.load(stream)
        return _load_batch_workflow_dict(data, os.path.basename(wf_path))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@panel_app.post("/api/batch/load-json")
async def api_batch_load_json(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    name = str(body.get("name", "uploaded.json"))
    data = body.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Некорректный JSON: {exc}") from exc
    try:
        return _load_batch_workflow_dict(data, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@panel_app.post("/api/batch/fetch-latest")
def api_batch_fetch_latest(_user: str = Depends(verify_panel_auth)):
    local_url = os.environ.get("COMFY_API_LOCAL_URL", "http://127.0.0.1:8188")
    try:
        wf_data, prompt_id = batch_engine.fetch_latest_workflow(local_url)
        return _load_batch_workflow_dict(wf_data, f"ComfyUI /history ({prompt_id[:8]})")
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@panel_app.post("/api/batch/start")
async def api_batch_start(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    node_id, input_key = batch_engine.parse_node_selection(str(body.get("node_selection", "")))
    if not node_id or not input_key:
        raise HTTPException(status_code=400, detail="Сначала загрузите API Workflow и выберите узел промпта.")
    prompts = batch_engine.parse_prompts_text(str(body.get("prompts_text", "")))
    if not prompts:
        raise HTTPException(status_code=400, detail="Список промптов пуст.")
    with _batch_workflow_lock:
        wf_copy = json.loads(json.dumps(_batch_loaded_workflow)) if _batch_loaded_workflow else {}
    if not wf_copy:
        raise HTTPException(status_code=400, detail="Workflow не загружен.")

    auto_zip = bool(body.get("auto_zip", False))
    repeats = int(body.get("repeats", 1) or 1)
    sequential = bool(body.get("sequential", True))
    randomize_seeds = bool(body.get("randomize_seeds", True))
    filename_prefix = str(body.get("filename_prefix", ""))
    resolution_override = body.get("resolution_override")
    local_url = os.environ.get("COMFY_API_LOCAL_URL", "http://127.0.0.1:8188")

    def _on_batch_complete(generated_files, _summary):
        if not (auto_zip and generated_files):
            return
        entries = []
        for full_path in generated_files:
            if not os.path.isfile(full_path):
                continue
            try:
                rel = os.path.relpath(full_path, OUTPUT_DIR)
                stat = os.stat(full_path)
                entries.append((full_path, rel, stat.st_size, stat.st_mtime))
            except OSError:
                continue
        if not entries:
            return

        def worker(progress):
            zip_path = make_download_path("comfyui_batch_output", suffix=".zip")
            count, zip_size = panel_utils.create_filtered_zip(
                entries, zip_path, STORED_ZIP_EXTENSIONS, progress_cb=progress
            )
            return zip_path, f"Авто-ZIP батча готов: {count} файлов ({format_file_size(zip_size)})."

        start_archive_job("output", f"Авто-ZIP батча ({len(entries)} файлов)...", worker)

    ok, msg = batch_runner.start(
        server_url=local_url,
        workflow_data=wf_copy,
        node_id=node_id,
        input_key=input_key,
        prompts=prompts,
        sequential=sequential,
        randomize_seeds=randomize_seeds,
        filename_prefix=filename_prefix,
        output_dir=OUTPUT_DIR,
        repeats=repeats,
        on_complete=_on_batch_complete if auto_zip else None,
        resolution_override=resolution_override if isinstance(resolution_override, dict) else None,
    )
    return {"ok": ok, "message": msg}


@panel_app.post("/api/batch/stop")
async def api_batch_stop(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    msg = batch_runner.stop(interrupt_server=bool(body.get("interrupt", False)))
    return {"ok": True, "message": msg}


@panel_app.get("/api/batch/status")
def api_batch_status(_user: str = Depends(verify_panel_auth)):
    snap = batch_runner.snapshot()
    last_img = snap.get("last_image")
    last_url = None
    last_rel = None
    if last_img and os.path.isfile(last_img):
        try:
            rel = os.path.relpath(last_img, OUTPUT_DIR)
            if not rel.startswith(".."):
                last_rel = rel
                last_url = f"/api/output/file?path={quote(rel, safe='/')}"
        except ValueError:
            pass
    snap["last_image_url"] = last_url
    snap["last_image_rel"] = last_rel
    snap["elapsed"] = (
        format_elapsed_time((snap["finished_at"] or time.time()) - snap["started_at"])
        if snap["started_at"] else ""
    )
    return snap


# Output Gallery API
@panel_app.get("/api/output")
def api_output_list(q: str = "", limit: int = 50, kind: str = "all", _user: str = Depends(verify_panel_auth)):
    images, videos = _collect_output_entries()
    f_images = panel_utils.filter_output_entries(images, search_query=q, limit=limit if kind in ("all", "image") else 0)
    f_videos = panel_utils.filter_output_entries(videos, search_query=q, limit=limit if kind in ("all", "video") else 0)

    items = []
    if kind in ("all", "image"):
        for full_path, rel, sz, mt in f_images:
            items.append({
                "rel_path": rel,
                "name": os.path.basename(rel),
                "kind": "image",
                "size_bytes": sz,
                "size_str": format_file_size(sz),
                "mtime": mt,
                "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt)),
                "url": f"/api/output/file?path={quote(rel, safe='/')}",
            })
    if kind in ("all", "video"):
        for full_path, rel, sz, mt in f_videos:
            items.append({
                "rel_path": rel,
                "name": os.path.basename(rel),
                "kind": "video",
                "size_bytes": sz,
                "size_str": format_file_size(sz),
                "mtime": mt,
                "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mt)),
                "url": f"/api/output/file?path={quote(rel, safe='/')}",
            })
    items.sort(key=lambda item: (-item["mtime"], item["rel_path"].lower()))
    if limit and limit > 0:
        items = items[:int(limit)]
    total_size = sum(i["size_bytes"] for i in items)
    max_mtime = max(
        [entry[3] for entry in images] + [entry[3] for entry in videos],
        default=0.0,
    )
    mt_rounded = round(max_mtime, 3)
    total_media = len(images) + len(videos)
    return {
        "items": items,
        "total_images": len(images),
        "total_videos": len(videos),
        "shown": len(items),
        "total_size_str": format_file_size(total_size),
        "signature": f"{total_media}:{mt_rounded}",
    }


@panel_app.get("/api/output/file")
def api_output_file(path: str, download: int = 0, _user: str = Depends(verify_panel_auth)):
    try:
        target_path, _ = resolve_output_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="Файл не найден")
    if download:
        return FileResponse(target_path, filename=os.path.basename(target_path))
    return FileResponse(target_path)


@panel_app.get("/api/output/meta")
def api_output_meta(path: str, _user: str = Depends(verify_panel_auth)):
    try:
        target_path, rel = resolve_output_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="Файл не найден")
    size_bytes = os.path.getsize(target_path)
    meta = panel_utils.extract_png_metadata(target_path) if target_path.lower().endswith(".png") else {
        "width": None, "height": None, "prompts": [], "has_workflow": False,
    }
    return {
        "rel_path": rel,
        "size_bytes": size_bytes,
        "size_str": format_file_size(size_bytes),
        "width": meta["width"],
        "height": meta["height"],
        "prompts": meta["prompts"],
        "has_workflow": meta["has_workflow"],
    }


@panel_app.post("/api/output/delete")
async def api_output_delete(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    paths = body.get("paths") or []
    removed = 0
    freed = 0
    for rel in paths:
        try:
            target_path, _ = resolve_output_path(str(rel))
            if os.path.isfile(target_path):
                freed += os.path.getsize(target_path)
                os.remove(target_path)
                removed += 1
        except Exception:
            continue
    return {"ok": True, "removed": removed, "freed_str": format_file_size(freed)}


@panel_app.post("/api/output/zip")
async def api_output_zip(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    selected_paths = body.get("paths") or []
    entries = []
    if selected_paths:
        for rel in selected_paths:
            try:
                target_path, norm = resolve_output_path(str(rel))
                if os.path.isfile(target_path):
                    st = os.stat(target_path)
                    entries.append((target_path, norm, st.st_size, st.st_mtime))
            except ValueError:
                continue
    else:
        q = str(body.get("q", ""))
        limit = int(body.get("limit", 50) or 0)
        images, videos = _collect_output_entries()
        entries = (
            panel_utils.filter_output_entries(images, search_query=q, limit=limit)
            + panel_utils.filter_output_entries(videos, search_query=q, limit=limit)
        )
    if not entries:
        return {"ok": False, "message": "Нет файлов для упаковки в ZIP."}

    def worker(progress):
        zip_path = make_download_path("comfyui_output", suffix=".zip")
        count, zip_size = panel_utils.create_filtered_zip(
            entries, zip_path, STORED_ZIP_EXTENSIONS, progress_cb=progress
        )
        return zip_path, f"ZIP готов: {count} файлов ({format_file_size(zip_size)})."

    ok, msg = start_archive_job("output", f"Собираем ZIP ({len(entries)} файлов)...", worker)
    return {"ok": ok, "message": msg}


@panel_app.get("/api/archives/status")
def api_archives_status(_user: str = Depends(verify_panel_auth)):
    return {
        "output": get_archive_job_info("output"),
        "workspace": get_archive_job_info("workspace"),
    }


@panel_app.get("/api/archives/download/{job_name}")
def api_archives_download(job_name: str, _user: str = Depends(verify_panel_auth)):
    if job_name not in archive_jobs:
        raise HTTPException(status_code=404, detail="Задача архивации не найдена")
    with archive_job_lock:
        job = dict(archive_jobs[job_name])
    if job["state"] != "ready" or not job["path"] or not os.path.isfile(job["path"]):
        raise HTTPException(status_code=404, detail="Архив еще не готов")
    return FileResponse(job["path"], filename=os.path.basename(job["path"]))


# Models & Cache API
@panel_app.get("/api/models")
def api_models_list(
    q: str = "",
    source: str = "Все",
    folder: str = "Все папки",
    sort: str = "Самые тяжёлые",
    _user: str = Depends(verify_panel_auth),
):
    all_records = _collect_model_records()
    filtered = panel_utils.filter_and_sort_models(
        all_records,
        search_query=q,
        source_filter=source,
        folder_filter=folder,
        sort_by=sort,
    )
    total_size = sum(r["size_bytes"] for r in filtered)
    return {
        "items": filtered,
        "folders": ["Все папки"] + list_model_folders(),
        "total_count": len(all_records),
        "filtered_count": len(filtered),
        "total_size_bytes": total_size,
        "total_size_str": format_file_size(total_size),
    }


@panel_app.post("/api/models/delete")
async def api_models_delete(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    paths = body.get("paths") or []
    delete_hf_cache = bool(body.get("delete_hf_cache", True))
    if not paths:
        return {"ok": False, "message": "Не выбрано ни одной модели."}
    if download_job_lock.locked():
        return {"ok": False, "message": "Дождитесь завершения активной загрузки моделей."}

    registry = read_model_registry()
    removed = 0
    freed = 0
    caches = 0
    errors = 0
    for rel in paths:
        try:
            rec = registry.get(rel)
            target_path, normalized = resolve_model_inventory_path(str(rel))
            if os.path.isfile(target_path) and not os.path.islink(target_path):
                freed += os.path.getsize(target_path)
                os.remove(target_path)
                removed += 1
            remove_registry_record(normalized)
            if delete_hf_cache and rec and remove_huggingface_repo_cache(rec["source_url"]):
                caches += 1
        except Exception:
            errors += 1

    msg = f"Удалено моделей: {removed} (освобождено {format_file_size(freed)})"
    if caches:
        msg += f", HF cache: {caches}"
    if errors:
        msg += f", ошибок: {errors}"
    return {"ok": True, "removed": removed, "freed_str": format_file_size(freed), "message": msg}


@panel_app.get("/api/cache")
def api_cache_overview(_user: str = Depends(verify_panel_auth)):
    rows, total, summary = panel_utils.scan_cache_usage(_get_cache_targets())
    items = [{"label": r[0], "path": r[1], "size_str": r[2]} for r in rows]
    return {"items": items, "total_bytes": total, "total_size_str": format_file_size(total), "summary": summary}


@panel_app.post("/api/cache/clear")
async def api_cache_clear(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    labels = set(body.get("labels") or [])
    if not labels:
        return {"ok": False, "message": "Выберите хотя бы один кэш."}
    target_map = dict(_get_cache_targets())
    paths = [target_map[label] for label in labels if label in target_map]
    freed, removed, errors = panel_utils.clear_cache_directories(paths)
    return {
        "ok": True,
        "freed_str": format_file_size(freed),
        "removed": removed,
        "errors": errors,
        "message": f"Очищено объектов: {removed}, освобождено {format_file_size(freed)}.",
    }


# Workspace API
@panel_app.get("/api/workspace/list")
def api_workspace_list(path: str = "", q: str = "", _user: str = Depends(verify_panel_auth)):
    try:
        rel_path, entries = list_workspace_files(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    query = (q or "").strip().lower()
    if query:
        entries = [e for e in entries if query in e["name"].lower()]
    parent = os.path.dirname(rel_path) if rel_path else ""
    return {
        "path": rel_path,
        "parent": parent,
        "display_path": f"/workspace/{rel_path}".rstrip("/") or "/workspace",
        "entries": entries,
    }


@panel_app.get("/api/workspace/file")
def api_workspace_file(path: str, download: int = 1, _user: str = Depends(verify_panel_auth)):
    try:
        abs_path, _ = resolve_workspace_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="Файл не найден")
    if download:
        return FileResponse(abs_path, filename=os.path.basename(abs_path))
    return FileResponse(abs_path)


@panel_app.get("/api/workspace/text")
def api_workspace_read_text(path: str, _user: str = Depends(verify_panel_auth)):
    try:
        abs_path, rel = resolve_workspace_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ok, content, msg = panel_utils.read_editable_text_file(abs_path)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "path": rel, "content": content, "message": msg}


@panel_app.post("/api/workspace/text")
async def api_workspace_write_text(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    try:
        abs_path, _ = resolve_workspace_path(str(body.get("path", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ok, msg = panel_utils.write_editable_text_file(abs_path, str(body.get("content", "")))
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@panel_app.post("/api/workspace/mkdir")
async def api_workspace_mkdir(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    try:
        current_dir, _ = resolve_workspace_path(str(body.get("path", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    clean_name = os.path.basename(str(body.get("name", "")).strip())
    if not clean_name or clean_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Введите корректное имя папки.")
    os.makedirs(os.path.join(current_dir, clean_name), exist_ok=True)
    return {"ok": True, "message": f"Папка создана: {clean_name}"}


@panel_app.post("/api/workspace/rename")
async def api_workspace_rename(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    try:
        abs_dir, _ = resolve_workspace_path(str(body.get("path", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ok, msg = panel_utils.safe_rename_entry(abs_dir, str(body.get("old_name", "")), str(body.get("new_name", "")))
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@panel_app.post("/api/workspace/delete")
async def api_workspace_delete(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="Не указан объект для удаления.")
    try:
        _, rel_dir = resolve_workspace_path(str(body.get("path", "")))
        target_path, _ = resolve_workspace_path(os.path.join(rel_dir, name))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.lexists(target_path):
        raise HTTPException(status_code=404, detail="Файл или папка не найдены.")
    if os.path.isdir(target_path):
        shutil.rmtree(target_path)
    else:
        os.remove(target_path)
    return {"ok": True, "message": f"Удалено: {name}"}


@panel_app.post("/api/workspace/zip")
async def api_workspace_zip(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    path = str(body.get("path", ""))
    name = str(body.get("name", "")).strip()
    try:
        _, rel_dir = resolve_workspace_path(path)
        target_path, _ = resolve_workspace_path(os.path.join(rel_dir, name) if name else rel_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isdir(target_path):
        raise HTTPException(status_code=400, detail="Укажите существующую папку для упаковки в ZIP.")

    def worker(progress):
        archive_path = make_zip_from_folder(target_path, progress)
        return archive_path, f"Папка `{name or 'workspace'}` упакована."

    ok, msg = start_archive_job("workspace", f"Упаковка `{name or 'workspace'}` в ZIP...", worker)
    return {"ok": ok, "message": msg}


@panel_app.post("/api/workspace/upload")
async def api_workspace_upload(
    path: str = Form(""),
    files: List[UploadFile] = File(...),
    _user: str = Depends(verify_panel_auth),
):
    try:
        dest_dir, _ = resolve_workspace_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isdir(dest_dir):
        raise HTTPException(status_code=400, detail="Целевая папка не найдена.")
    saved = 0
    for up in files:
        fname = os.path.basename(up.filename or "")
        if not fname or fname in (".", ".."):
            continue
        dest_file = os.path.join(dest_dir, fname)
        with open(dest_file, "wb") as out:
            while True:
                chunk = await up.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        saved += 1
    return {"ok": True, "saved": saved, "message": f"Загружено файлов: {saved}"}


@panel_app.post("/api/workspace/terminal")
async def api_workspace_terminal(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    path = str(body.get("path", ""))
    command = str(body.get("command", "")).strip()
    if not command:
        return {"output": "Введите команду."}
    try:
        working_dir, _ = resolve_workspace_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isdir(working_dir):
        raise HTTPException(status_code=400, detail="Рабочая папка не найдена.")
    try:
        completed = subprocess.run(
            command, cwd=working_dir, shell=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
        )
        out = completed.stdout or ""
        if len(out) > 20000:
            out = out[-20000:]
        return {"output": f"$ {command}\n[exit {completed.returncode}]\n{out}"}
    except subprocess.TimeoutExpired as exc:
        return {"output": f"$ {command}\n[timeout]\n{exc.stdout or ''}"}
    except Exception as exc:
        return {"output": f"Ошибка: {exc}"}


# Extensions (Custom Nodes) API
@panel_app.post("/api/nodes/install")
async def api_nodes_install(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    ok, msg = install_custom_node(str(body.get("url", "")))
    return {"ok": ok, "message": msg}


@panel_app.post("/api/nodes/preset")
async def api_nodes_preset(request: Request, _user: str = Depends(verify_panel_auth)):
    body = await request.json()
    preset = str(body.get("preset", "")).lower()
    if preset == "sparkvsr":
        ok, msg = install_sparkvsr()
    elif preset == "seedvr2":
        ok, msg = install_seedvr2()
    else:
        raise HTTPException(status_code=400, detail=f"Неизвестный пресет: {preset}")
    return {"ok": ok, "message": msg}


@panel_app.get("/api/nodes/logs")
def api_nodes_logs(_user: str = Depends(verify_panel_auth)):
    return {"logs": get_node_logs()}


# Legacy Template Export API (Basic Auth compatible for smoke-test & external scripts)
@panel_app.get("/template-apis")
def list_template_apis(request: Request):
    verify_template_api_auth(request)
    nodes = comfy_node_types()
    return [template_status(item, nodes) for item in read_template_manifest()]


@panel_app.get("/template-apis/{template_id}/api")
def get_template_api(template_id: int, request: Request):
    verify_template_api_auth(request)
    for item in read_template_manifest():
        if item["id"] == template_id:
            with open(item["api_json"], encoding="utf-8") as stream:
                return json.load(stream)
    raise HTTPException(status_code=404, detail="Шаблон не найден")


# Chunked Upload API (bypasses Runpod Proxy body limits)
def cleanup_stale_chunk_uploads():
    cutoff = time.time() - 24 * 60 * 60
    with chunk_upload_lock:
        stale_ids = [
            upload_id
            for upload_id, session in chunk_upload_sessions.items()
            if session["created"] < cutoff
        ]
        for upload_id in stale_ids:
            session = chunk_upload_sessions.pop(upload_id)
            try:
                os.remove(session["part_path"])
            except FileNotFoundError:
                pass


@panel_app.post("/chunk-upload/start")
async def chunk_upload_start(request: Request):
    verify_chunk_upload_token(request)
    cleanup_stale_chunk_uploads()
    payload = await request.json()
    file_name = os.path.basename(str(payload.get("name", "")).strip())
    destination = str(payload.get("destination", "ComfyUI/input")).strip()
    try:
        expected_size = int(payload.get("size", 0))
    except (TypeError, ValueError):
        expected_size = 0
    if not file_name or file_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    if expected_size <= 0:
        raise HTTPException(status_code=400, detail="Файл пуст или размер неизвестен")

    try:
        destination_dir, relative_path = resolve_workspace_path(destination)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not os.path.isdir(destination_dir):
        raise HTTPException(status_code=400, detail="Папка назначения не существует")
    if shutil.disk_usage(destination_dir).free < expected_size:
        raise HTTPException(status_code=507, detail="Недостаточно свободного места")

    upload_id = secrets.token_hex(16)
    part_path = os.path.join(destination_dir, f".upload-{upload_id}.part")
    target_path = os.path.join(destination_dir, file_name)
    with open(part_path, "wb"):
        pass
    with chunk_upload_lock:
        chunk_upload_sessions[upload_id] = {
            "created": time.time(),
            "expected_size": expected_size,
            "received": 0,
            "next_index": 0,
            "part_path": part_path,
            "target_path": target_path,
        }
    return {"upload_id": upload_id, "destination": relative_path, "name": file_name}


@panel_app.post("/chunk-upload/chunk/{upload_id}/{index}")
async def chunk_upload_chunk(upload_id: str, index: int, request: Request):
    verify_chunk_upload_token(request)
    chunk = await request.body()
    if not chunk or len(chunk) > CHUNK_UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Некорректный размер части")

    with chunk_upload_lock:
        session = chunk_upload_sessions.get(upload_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Сессия загрузки не найдена")
        if index < session["next_index"]:
            return {"received": session["received"], "already_received": True}
        if index != session["next_index"]:
            raise HTTPException(status_code=409, detail="Нарушен порядок частей")
        if session["received"] + len(chunk) > session["expected_size"]:
            raise HTTPException(status_code=400, detail="Получено больше данных, чем ожидалось")
        with open(session["part_path"], "ab") as output:
            output.write(chunk)
            output.flush()
        session["received"] += len(chunk)
        session["next_index"] += 1
        return {"received": session["received"]}


@panel_app.post("/chunk-upload/finish/{upload_id}")
async def chunk_upload_finish(upload_id: str, request: Request):
    verify_chunk_upload_token(request)
    with chunk_upload_lock:
        session = chunk_upload_sessions.get(upload_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Сессия загрузки не найдена")
        if session["received"] != session["expected_size"]:
            raise HTTPException(
                status_code=400,
                detail=f"Получено {session['received']} из {session['expected_size']} байт",
            )
        os.replace(session["part_path"], session["target_path"])
        target_path = session["target_path"]
        chunk_upload_sessions.pop(upload_id, None)
    return {"ok": True, "path": target_path}


if __name__ == "__main__":
    uvicorn.run(panel_app, host="0.0.0.0", port=7860)
