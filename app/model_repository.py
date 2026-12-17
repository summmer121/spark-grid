"""Model repository: source discovery, remote scans and CLI download tasks."""

from __future__ import annotations

import base64
import json
import os
import platform
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from .command_line import parse_command
from .model_control import ModelControlError
from .ssh_runner import SSHError, _ssh_base, run_remote_command


SETTINGS_KEY = "model_repository"
SOURCES = ("huggingface", "modelscope")
DEFAULT_SETTINGS: dict[str, Any] = {
    "hf_endpoint": "https://huggingface.co",
    "modelscope_endpoint": "https://www.modelscope.cn",
    "hf_cli": "hf",
    "modelscope_cli": "modelscope",
    "default_host": "",
    "default_port": 22,
    "default_user": "",
    "default_path": "/models",
    "allowed_roots": ["/models", "/home/spark/models", "/home/summer/models"],
    "scan_roots": ["/models", "/home/spark/models", "/home/summer/models"],
    "max_parallel_tasks": 1,
}
ALLOWED_SETTINGS = set(DEFAULT_SETTINGS)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
HOST_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


class RepositoryError(RuntimeError):
    """A model repository operation failed."""


REMOTE_SCAN_SCRIPT = r"""
import base64
import json
import os
import re
import shutil
import sys

payload = json.loads(base64.b64decode(sys.argv[1]))
roots = payload.get("roots", [])
result = {"roots": roots, "models": [], "storage": []}
markers = (
    "config.json",
    "model_index.json",
    "tokenizer.json",
    "tokenizer_config.json",
)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def config_value(config, keys):
    containers = [config]
    for nested in (
        "text_config",
        "llm_config",
        "language_config",
        "transformer_config",
        "vision_config",
    ):
        value = config.get(nested)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in keys:
            value = container.get(key)
            if isinstance(value, list):
                value = value[0] if value else None
            if value not in (None, ""):
                return value
    return None


for root in roots:
    if not root:
        continue
    if not os.path.isdir(root):
        result["storage"].append({
            "root": root,
            "total": 0,
            "used": 0,
            "free": 0,
            "exists": False,
        })
        continue
    try:
        usage = shutil.disk_usage(root)
        result["storage"].append({
            "root": root,
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "exists": True,
        })
    except OSError as exc:
        result["storage"].append({
            "root": root,
            "total": 0,
            "used": 0,
            "free": 0,
            "exists": False,
            "error": str(exc),
        })
        continue
    for current, dirs, files in os.walk(root):
        rel = os.path.relpath(current, root)
        if rel == ".":
            depth = 0
        else:
            depth = rel.count(os.sep) + 1
        if depth >= 4:
            dirs[:] = []
        dirs[:] = [
            name for name in dirs
            if name not in {".git", ".cache", ".cache_hub", "blobs"}
        ]
        names = set(files)
        lower_names = {name.lower() for name in files}
        has_model = (
            any(marker in names for marker in markers)
            or any(name.endswith((".safetensors", ".gguf", ".bin")) for name in lower_names)
        )
        if not has_model:
            continue
        size = 0
        file_count = 0
        latest_mtime = 0
        incomplete_count = 0
        incomplete_bytes = 0
        for item_root, _, item_files in os.walk(current):
            for name in item_files:
                try:
                    full_path = os.path.join(item_root, name)
                    stat = os.stat(full_path)
                    size += stat.st_size
                    file_count += 1
                    latest_mtime = max(latest_mtime, int(stat.st_mtime))
                    if name.lower().endswith((".incomplete", ".part", ".tmp", ".download")):
                        incomplete_count += 1
                        incomplete_bytes += stat.st_size
                except OSError:
                    pass
        tags = []
        for name in lower_names:
            if name.endswith(".safetensors"):
                tags.append("safetensors")
            if name.endswith(".gguf"):
                tags.append("gguf")
            if "awq" in name:
                tags.append("awq")
            if "gptq" in name:
                tags.append("gptq")
            if "fp8" in name:
                tags.append("fp8")
            if "nvfp4" in name:
                tags.append("nvfp4")
            if "exl3" in name:
                tags.append("exl3")
        config = {}
        for config_name in ("config.json", "model_index.json"):
            loaded = read_json(os.path.join(current, config_name))
            if loaded:
                config = loaded
                break
        nested_configs = []
        for component in ("transformer", "text_encoder", "vae"):
            loaded = read_json(os.path.join(current, component, "config.json"))
            if loaded:
                nested_configs.append(loaded)
        architecture = config_value(config, ("architectures",))
        if isinstance(architecture, list):
            architecture = architecture[0] if architecture else ""
        if not architecture:
            architecture = config_value(config, ("model_type", "_class_name")) or ""
        context_value = config_value(
            config,
            (
                "max_position_embeddings",
                "max_sequence_length",
                "context_length",
                "seq_length",
                "n_positions",
            ),
        )
        if context_value is None:
            for nested_config in nested_configs:
                context_value = config_value(
                    nested_config,
                    (
                        "max_position_embeddings",
                        "max_sequence_length",
                        "context_length",
                        "seq_length",
                        "n_positions",
                    ),
                )
                if context_value is not None:
                    break
        try:
            context_length = int(context_value) if context_value is not None else 0
        except (TypeError, ValueError):
            context_length = 0
        quant_config = config.get("quantization_config")
        if not isinstance(quant_config, dict):
            quant_config = {}
        quant_method = str(
            quant_config.get("quant_method")
            or quant_config.get("method")
            or ""
        )
        dtype_value = config_value(config, ("torch_dtype", "dtype"))
        if not dtype_value:
            for nested_config in nested_configs:
                dtype_value = config_value(
                    nested_config, ("torch_dtype", "dtype")
                )
                if dtype_value:
                    break
        dtype = str(dtype_value or "")
        search_text = " ".join(
            [os.path.basename(current).lower(), quant_method.lower(), dtype.lower()]
            + sorted(lower_names)
        )
        precision = ""
        for needle, label in (
            ("nvfp4", "NVFP4"),
            ("fp8", "FP8"),
            ("awq", "AWQ"),
            ("gptq", "GPTQ"),
            ("int4", "INT4"),
            ("int8", "INT8"),
            ("bfloat16", "BF16"),
            ("bf16", "BF16"),
            ("float16", "FP16"),
            ("fp16", "FP16"),
            ("float32", "FP32"),
            ("fp32", "FP32"),
        ):
            if needle in search_text:
                precision = label
                break
        missing_files = 0
        index_path = os.path.join(current, "model.safetensors.index.json")
        if os.path.isfile(index_path):
            index_data = read_json(index_path)
            weight_map = index_data.get("weight_map")
            if isinstance(weight_map, dict):
                expected = {
                    value
                    for value in weight_map.values()
                    if isinstance(value, str) and value
                }
                missing_files = sum(
                    1
                    for relative_path in expected
                    if not os.path.isfile(os.path.join(current, relative_path))
                )
        if missing_files == 0:
            pattern_totals = {}
            pattern_present = {}
            for name in names:
                lower_name = name.lower()
                if lower_name.endswith((".incomplete", ".part", ".tmp", ".download")):
                    continue
                match = re.match(
                    r"^(.+)-(\d+)-of-(\d+)(\.[^.]+)$",
                    name,
                    re.IGNORECASE,
                )
                if not match:
                    continue
                prefix, number, total, suffix = match.groups()
                key = (prefix, int(total), suffix.lower())
                pattern_totals[key] = max(pattern_totals.get(key, 0), int(total))
                pattern_present.setdefault(key, set()).add(int(number))
            for key, total in pattern_totals.items():
                present = pattern_present.get(key, set())
                missing_files += max(0, total - len(present))
        result["models"].append({
            "name": os.path.basename(current),
            "path": current,
            "size": size,
            "file_count": file_count,
            "files": sorted(lower_names)[:80],
            "tags": sorted(set(tags)),
            "architecture": str(architecture or ""),
            "precision": precision,
            "context_length": context_length,
            "complete": missing_files == 0 and incomplete_count == 0,
            "missing_files": missing_files,
            "incomplete_files": incomplete_count,
            "incomplete_bytes": incomplete_bytes,
            "updated_at": latest_mtime,
        })
        dirs[:] = []
print(json.dumps(result, ensure_ascii=False))
"""

REMOTE_STORAGE_SCRIPT = r"""
import base64
import json
import os
import shutil
import sys

payload = json.loads(base64.b64decode(sys.argv[1]))
roots = payload.get("roots", [])
result = {"roots": roots, "storage": []}
for root in roots:
    if not root:
        continue
    if not os.path.isdir(root):
        result["storage"].append({
            "root": root,
            "total": 0,
            "used": 0,
            "free": 0,
            "exists": False,
        })
        continue
    try:
        usage = shutil.disk_usage(root)
        result["storage"].append({
            "root": root,
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "exists": True,
        })
    except OSError as exc:
        result["storage"].append({
            "root": root,
            "total": 0,
            "used": 0,
            "free": 0,
            "exists": False,
            "error": str(exc),
        })
print(json.dumps(result, ensure_ascii=False))
"""

REMOTE_DETAIL_SCRIPT = r"""
import base64
import json
import os
import sys

payload = json.loads(base64.b64decode(sys.argv[1]))
path = os.path.realpath(payload["path"])
roots = [os.path.realpath(root) for root in payload.get("roots", [])]
if not any(path == root or path.startswith(root + os.sep) for root in roots):
    print(json.dumps({"error": "path outside allowed roots"}))
    raise SystemExit(2)
if not os.path.isdir(path):
    print(json.dumps({"error": "path not found"}))
    raise SystemExit(3)
files = []
total = 0
for root, _, names in os.walk(path):
    for name in names:
        full = os.path.join(root, name)
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        total += size
        files.append({
            "name": os.path.relpath(full, path),
            "size": size,
        })
config = {}
try:
    with open(os.path.join(path, "config.json"), encoding="utf-8") as handle:
        config = json.load(handle)
except (OSError, ValueError):
    pass
print(json.dumps({
    "path": path,
    "size": total,
    "files": sorted(files, key=lambda item: item["name"])[:500],
    "config": config,
}, ensure_ascii=False))
"""

REMOTE_DELETE_SCRIPT = r"""
import base64
import json
import os
import shutil
import sys

payload = json.loads(base64.b64decode(sys.argv[1]))
path = os.path.realpath(payload["path"])
roots = [os.path.realpath(root) for root in payload.get("roots", [])]
if not any(path == root or path.startswith(root + os.sep) for root in roots):
    print(json.dumps({"error": "path outside allowed roots"}))
    raise SystemExit(2)
if not os.path.isdir(path):
    print(json.dumps({"error": "path not found"}))
    raise SystemExit(3)
names = set(os.listdir(path))
markers = {"config.json", "model_index.json", "tokenizer.json", "tokenizer_config.json"}
has_model = bool(names & markers) or any(
    name.lower().endswith((".safetensors", ".gguf", ".bin"))
    for name in names
)
if not has_model:
    print(json.dumps({"error": "directory is not a detected model"}))
    raise SystemExit(4)
shutil.rmtree(path)
print(json.dumps({"ok": True, "path": path}, ensure_ascii=False))
"""


REMOTE_DOWNLOAD_SCRIPT = r"""
import base64
import json
import os
import signal
import subprocess
import sys
import time

payload = json.loads(base64.b64decode(sys.argv[1]))
target = payload["target"]
state_path = payload["state"]
log_path = payload["log"]
total = int(payload.get("total_bytes") or 0)
source = payload.get("source", "")
endpoint = payload.get("endpoint", "")
os.makedirs(os.path.dirname(state_path), exist_ok=True)
os.makedirs(target, exist_ok=True)

def size_of(path):
    total_size = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total_size += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total_size

def write_state(status, **extra):
    data = {
        "status": status,
        "source": source,
        "target": target,
        "total_bytes": total,
        "downloaded_bytes": extra.pop("downloaded_bytes", size_of(target)),
        "speed_bps": extra.pop("speed_bps", 0),
        "eta_seconds": extra.pop("eta_seconds", None),
        "files_done": extra.pop("files_done", 0),
        "files_total": extra.pop("files_total", 0),
    }
    data.update(extra)
    temporary = state_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.replace(temporary, state_path)

env = os.environ.copy()
env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
if source == "huggingface" and endpoint:
    env["HF_ENDPOINT"] = endpoint
if source == "modelscope" and endpoint:
    env["MODELSCOPE_DOMAIN"] = endpoint
    env["MODELSCOPE_ENDPOINT"] = endpoint

command = payload["command"]
try:
    with open(log_path, "ab", buffering=0) as log_handle:
        process = subprocess.Popen(
            command,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        last_size = size_of(target)
        last_time = time.time()
        write_state("running", pid=process.pid)
        while process.poll() is None:
            time.sleep(1)
            current_size = size_of(target)
            now = time.time()
            elapsed = max(0.1, now - last_time)
            speed = max(0, current_size - last_size) / elapsed
            eta = int((total - current_size) / speed) if total > current_size and speed > 0 else None
            write_state(
                "running",
                pid=process.pid,
                downloaded_bytes=current_size,
                speed_bps=round(speed, 1),
                eta_seconds=eta,
            )
            last_size = current_size
            last_time = now
        code = process.poll()
        final_status = "completed" if code == 0 else "failed"
        write_state(
            final_status,
            pid=process.pid,
            downloaded_bytes=size_of(target),
            speed_bps=0,
            exit_code=code,
        )
except Exception as exc:
    write_state("failed", error=str(exc)[:500])
"""

REMOTE_STATE_SCRIPT = r"""
import json
import os
import sys

path = sys.argv[1]
try:
    stat = os.stat(path)
except OSError:
    print(json.dumps({"_state_missing": True}))
    raise SystemExit(0)
try:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
except (OSError, ValueError):
    print(json.dumps({"_state_missing": True, "_state_invalid": True}))
    raise SystemExit(0)
if not isinstance(data, dict):
    print(json.dumps({"_state_missing": True, "_state_invalid": True}))
    raise SystemExit(0)
data["_state_mtime"] = int(stat.st_mtime)
try:
    pid = int(data.get("pid") or 0)
except (TypeError, ValueError):
    pid = 0
if pid > 0:
    try:
        os.kill(pid, 0)
        data["_pid_alive"] = True
    except OSError:
        data["_pid_alive"] = False
else:
    data["_pid_alive"] = False
print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
"""

DOWNLOAD_STATE_MISSING_LIMIT = 10
DOWNLOAD_STATE_STALE_SECONDS = 15


def _source_key(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"hf", "huggingface", "hugging-face"}:
        return "huggingface"
    if normalized in {"ms", "modelscope", "model-scope"}:
        return "modelscope"
    raise RepositoryError("不支持的下载源")


def parse_reference(source: str, value: str) -> str:
    source_key = _source_key(source)
    text = str(value or "").strip()
    if not text:
        raise RepositoryError("模型 ID 不能为空")
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        path = parsed.path.strip("/")
        if source_key == "huggingface" and path.startswith("models/"):
            path = path[len("models/"):]
        if source_key == "modelscope" and path.startswith("models/"):
            path = path[len("models/"):]
        text = path
    text = text.strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    if not REPO_RE.fullmatch(text):
        raise RepositoryError("模型 ID 应为 organization/model")
    return text


def _safe_url(value: str) -> str:
    text = str(value or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RepositoryError("下载源地址必须是 http(s) URL")
    return text


def _safe_host(value: str) -> str:
    text = str(value or "").strip()
    if not text or not HOST_RE.fullmatch(text):
        raise RepositoryError("节点 IP 或主机名无效")
    return text


def _safe_path(value: str, allowed_roots: list[str]) -> str:
    text = str(value or "").strip()
    if not text.startswith("/"):
        raise RepositoryError("保存路径必须是绝对路径")
    normalized = posixpath.normpath(text)
    roots = [posixpath.normpath(root) for root in allowed_roots if root]
    if not any(normalized == root or normalized.startswith(root + "/") for root in roots):
        raise RepositoryError("保存路径不在允许的模型目录内")
    if normalized == "/":
        raise RepositoryError("不能使用根目录作为模型路径")
    return normalized


class ModelRepository:
    def __init__(self, db: Any, config: Any, control: Any):
        self.db = db
        self.config = config
        self.control = control
        self._lock = threading.Lock()
        self._bundle_lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    def settings(self) -> dict[str, Any]:
        stored = self.db.get_settings().get(SETTINGS_KEY)
        if not isinstance(stored, dict):
            stored = {}
        result = {**DEFAULT_SETTINGS, **stored}
        for key in ("allowed_roots", "scan_roots"):
            values = result.get(key)
            if not isinstance(values, list):
                values = DEFAULT_SETTINGS[key]
            result[key] = [
                posixpath.normpath(str(value))
                for value in values
                if str(value).strip().startswith("/")
            ]
        for key in ("hf_endpoint", "modelscope_endpoint"):
            try:
                result[key] = _safe_url(result.get(key, DEFAULT_SETTINGS[key]))
            except RepositoryError:
                result[key] = DEFAULT_SETTINGS[key]
        for key in ("hf_cli", "modelscope_cli", "default_path"):
            result[key] = str(result.get(key) or DEFAULT_SETTINGS[key]).strip()
        result["default_host"] = str(result.get("default_host") or "").strip()
        result["default_user"] = str(result.get("default_user") or "").strip()
        try:
            result["default_port"] = max(
                1, min(65535, int(result.get("default_port") or 22))
            )
        except (TypeError, ValueError):
            result["default_port"] = 22
        return result

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise RepositoryError("设置格式无效")
        current = self.settings()
        values = {key: payload[key] for key in ALLOWED_SETTINGS if key in payload}
        for key in ("hf_endpoint", "modelscope_endpoint"):
            if key in values:
                values[key] = _safe_url(values[key])
        for key in ("allowed_roots", "scan_roots"):
            if key in values:
                values[key] = [
                    posixpath.normpath(str(value))
                    for value in values[key]
                    if str(value).strip().startswith("/")
                ]
                if not values[key]:
                    raise RepositoryError("至少需要一个绝对模型目录")
        if "max_parallel_tasks" in values:
            values["max_parallel_tasks"] = max(
                1, min(4, int(values["max_parallel_tasks"]))
            )
        if "default_port" in values:
            values["default_port"] = max(
                1, min(65535, int(values["default_port"]))
            )
        current.update(values)
        self.db.update_settings({SETTINGS_KEY: current})
        return self.settings()

    def _node(self, host: str, port: int, user: str) -> dict[str, Any]:
        host = _safe_host(host)
        settings = self.config.current()
        nodes = self.db.list_nodes()
        matched = next((node for node in nodes if node["host"] == host), None)
        if matched:
            node = dict(matched)
            credentials = self.db.get_node_credentials(int(node["id"]))
            if credentials:
                node.update(credentials)
        else:
            node = {
                "host": host,
                "ssh_port": port or settings.ssh_port,
                "ssh_user": user or settings.ssh_user,
                "ssh_key_path": settings.ssh_key_path,
            }
        if port:
            node["ssh_port"] = port
        if user:
            node["ssh_user"] = user
        return node

    def _run(self, node: dict[str, Any], args: list[str], timeout: float = 30) -> str:
        try:
            return run_remote_command(node, self.config.current(), args, timeout=timeout)
        except SSHError as exc:
            raise RepositoryError(str(exc)) from exc

    def _ensure_cli_bundle(self) -> Path:
        data_dir = Path(self.config.current().data_dir)
        bundle_dir = data_dir / "model-cli-bundles"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        machine = platform.machine().lower()
        python_tag = f"py{sys.version_info.major}{sys.version_info.minor}"
        bundle_path = bundle_dir / f"model-cli-linux-{machine}-{python_tag}.tar.gz"
        with self._bundle_lock:
            if bundle_path.is_file() and bundle_path.stat().st_size > 0:
                valid = subprocess.run(
                    ["gzip", "-t", str(bundle_path)],
                    capture_output=True,
                    check=False,
                ).returncode == 0
                if valid:
                    return bundle_path
                bundle_path.unlink(missing_ok=True)
            work = bundle_dir / f".build-{uuid.uuid4().hex[:10]}"
            site_packages = work / "site-packages"
            bin_dir = work / "bin"
            site_packages.mkdir(parents=True, exist_ok=True)
            bin_dir.mkdir(parents=True, exist_ok=True)
            command = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--target",
                str(site_packages),
                "--upgrade",
                "--no-compile",
                "huggingface_hub>=2.2,<3",
                "modelscope>=1.40,<2",
            ]
            try:
                completed = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    timeout=1200,
                    check=False,
                    env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
                )
                if completed.returncode != 0:
                    detail = (completed.stderr or completed.stdout or "").strip()
                    raise RepositoryError(
                        "中心端无法生成离线 CLI 包，请检查 pip/网络或预置离线包："
                        + detail[-500:]
                    )
                hf_launcher = bin_dir / "hf"
                hf_launcher.write_text(
                    "#!/bin/sh\n"
                    'ROOT="${HOME}/.spark-grid/model-cli"\n'
                    'export PYTHONPATH="${ROOT}/site-packages${PYTHONPATH:+:${PYTHONPATH}}"\n'
                    "exec python3 -c 'from huggingface_hub.cli.hf import main; main()' \"$@\"\n",
                    encoding="utf-8",
                )
                ms_launcher = bin_dir / "modelscope"
                ms_launcher.write_text(
                    "#!/bin/sh\n"
                    'ROOT="${HOME}/.spark-grid/model-cli"\n'
                    'export PYTHONPATH="${ROOT}/site-packages${PYTHONPATH:+:${PYTHONPATH}}"\n'
                    "exec python3 -c 'from modelscope_hub.cli.main import run_cmd; run_cmd()' \"$@\"\n",
                    encoding="utf-8",
                )
                hf_launcher.chmod(0o755)
                ms_launcher.chmod(0o755)
                temporary_bundle = bundle_path.with_name(
                    f".{bundle_path.name}.{uuid.uuid4().hex[:8]}.tmp"
                )
                with tarfile.open(temporary_bundle, "w:gz") as archive:
                    archive.add(site_packages, arcname="site-packages")
                    archive.add(bin_dir, arcname="bin")
                completed = subprocess.run(
                    ["gzip", "-t", str(temporary_bundle)],
                    capture_output=True,
                    check=False,
                )
                if completed.returncode != 0:
                    temporary_bundle.unlink(missing_ok=True)
                    raise RepositoryError("生成的离线 CLI 包校验失败")
                os.replace(temporary_bundle, bundle_path)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        return bundle_path

    def _sftp_upload(
        self, node: dict[str, Any], local_path: Path, remote_path: str
    ) -> None:
        settings = self.config.current()
        try:
            command = _ssh_base(
                settings,
                str(node["host"]),
                int(node.get("ssh_port") or settings.ssh_port),
                str(node.get("ssh_user") or settings.ssh_user),
                str(node.get("ssh_key_path") or settings.ssh_key_path or ""),
            ) + [f"cat > {shlex.quote(remote_path)}"]
            with local_path.open("rb") as source:
                completed = subprocess.run(
                    command,
                    stdin=source,
                    capture_output=True,
                    timeout=600,
                    check=False,
                )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or b"").decode(
                    "utf-8", "replace"
                )
                raise RepositoryError(detail[-500:] or "SSH 文件传输失败")
        except RepositoryError:
            raise
        except Exception as exc:
            raise RepositoryError(f"离线 CLI 包传输失败: {exc}") from exc

    def install_cli(
        self,
        host: str = "",
        port: int = 22,
        user: str = "",
    ) -> dict[str, Any]:
        settings = self.settings()
        target_host = host or settings.get("default_host") or self.control._head()["host"]
        target_port = port or int(settings.get("default_port") or 22)
        target_user = user or str(settings.get("default_user") or "")
        node = self._node(target_host, target_port, target_user)
        remote_info = self._run(
            node,
            [
                "bash",
                "-lc",
                "uname -m; python3 -c 'import sys; print(f\"{sys.version_info.major}{sys.version_info.minor}\")'",
            ],
            timeout=20,
        )
        info_lines = [line.strip() for line in remote_info.splitlines() if line.strip()]
        remote_arch = info_lines[0].lower() if info_lines else ""
        remote_python = info_lines[1] if len(info_lines) > 1 else ""
        local_arch = platform.machine().lower()
        local_python = f"{sys.version_info.major}{sys.version_info.minor}"
        if remote_arch != local_arch or remote_python != local_python:
            raise RepositoryError(
                f"目标节点环境 {remote_arch}/py{remote_python} 与中心端 "
                f"{local_arch}/py{local_python} 不一致，不能复用当前离线包"
            )
        bundle = self._ensure_cli_bundle()
        remote_bundle = f"/tmp/spark-grid-model-cli-{uuid.uuid4().hex[:10]}.tar.gz"
        self._sftp_upload(node, bundle, remote_bundle)
        script = f"""
set -e
ROOT="$HOME/.spark-grid/model-cli"
STAGE="$ROOT.install-$$"
rm -rf "$STAGE"
mkdir -p "$STAGE"
tar -xzf {shlex.quote(remote_bundle)} -C "$STAGE"
rm -rf "$ROOT"
mv "$STAGE" "$ROOT"
mkdir -p "$HOME/.local/bin"
ln -sfn "$ROOT/bin/hf" "$HOME/.local/bin/hf"
ln -sfn "$ROOT/bin/modelscope" "$HOME/.local/bin/modelscope"
chmod +x "$ROOT/bin/hf" "$ROOT/bin/modelscope"
"$HOME/.local/bin/hf" --help >/dev/null
"$HOME/.local/bin/modelscope" download --help >/dev/null
echo "CLI_ROOT:$ROOT"
echo "HF_CLI:$HOME/.local/bin/hf"
echo "MODELSCOPE_CLI:$HOME/.local/bin/modelscope"
rm -f {shlex.quote(remote_bundle)}
"""
        output = self._run(node, ["bash", "-lc", script], timeout=1200)
        return {
            "ok": True,
            "host": target_host,
            "bundle": str(bundle),
            "output": output[-2000:],
        }

    def _json_http(self, url: str) -> Any:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
                return payload
        except urllib.error.HTTPError as exc:
            raise RepositoryError(f"模型源返回 HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise RepositoryError(f"无法访问模型源: {exc}") from exc

    def _endpoint(self, source: str, value: str | None = None) -> str:
        settings = self.settings()
        key = "hf_endpoint" if source == "huggingface" else "modelscope_endpoint"
        return _safe_url(value or settings[key])

    def _normalize_hf(self, payload: dict[str, Any], repo_id: str) -> dict[str, Any]:
        files = payload.get("siblings") if isinstance(payload.get("siblings"), list) else []
        size = 0
        for item in files:
            if isinstance(item, dict) and isinstance(item.get("size"), (int, float)):
                size += int(item["size"])
        tags = [str(item) for item in payload.get("tags") or [] if str(item)]
        name = str(payload.get("id") or repo_id)
        return {
            "source": "huggingface",
            "repo_id": str(payload.get("id") or repo_id),
            "name": name,
            "author": str(payload.get("author") or name.split("/", 1)[0]),
            "description": str(payload.get("cardData", {}).get("model_name") or ""),
            "license": str(payload.get("cardData", {}).get("license") or ""),
            "tags": sorted(set(tags + self._file_tags(files))),
            "pipeline_tag": str(payload.get("pipeline_tag") or ""),
            "downloads": int(payload.get("downloads") or 0),
            "likes": int(payload.get("likes") or 0),
            "last_updated": payload.get("lastModified") or "",
            "revision": str(payload.get("sha") or "main"),
            "size": size,
            "files": files[:200],
            "url": f"https://huggingface.co/{payload.get('id') or repo_id}",
        }

    def _normalize_ms(self, payload: dict[str, Any], repo_id: str) -> dict[str, Any]:
        data = payload.get("Data") or payload
        infos = data.get("ModelInfos") or {}
        safetensor = infos.get("safetensor") or {}
        files = safetensor.get("files") or []
        tags = [str(item) for item in data.get("Tags") or [] if str(item)]
        tasks = [str(item.get("Name")) for item in data.get("Tasks") or [] if item.get("Name")]
        return {
            "source": "modelscope",
            "repo_id": repo_id,
            "name": str(data.get("Name") or repo_id),
            "author": str((data.get("Organization") or {}).get("Name") or repo_id.split("/", 1)[0]),
            "description": "",
            "license": str(data.get("License") or ""),
            "tags": sorted(set(tags + tasks + self._file_tags(files))),
            "pipeline_tag": tasks[0] if tasks else "",
            "downloads": int(data.get("Downloads") or 0),
            "likes": int(data.get("Stars") or 0),
            "last_updated": data.get("LastUpdatedTime") or "",
            "revision": str(data.get("Revision") or "master"),
            "size": int(data.get("StorageSize") or safetensor.get("model_size") or 0),
            "files": files[:200],
            "url": f"https://www.modelscope.cn/models/{repo_id}",
        }

    @staticmethod
    def _file_tags(files: list[Any]) -> list[str]:
        tags: set[str] = set()
        for item in files:
            name = str(item.get("name") if isinstance(item, dict) else item).lower()
            for suffix, tag in (
                (".safetensors", "safetensors"),
                (".gguf", "gguf"),
                (".bin", "pytorch"),
            ):
                if name.endswith(suffix):
                    tags.add(tag)
            for marker, tag in (
                ("awq", "awq"),
                ("gptq", "gptq"),
                ("fp8", "fp8"),
                ("nvfp4", "nvfp4"),
                ("exl3", "exl3"),
                ("moe", "moe"),
                ("vision", "vision"),
                ("image", "image"),
                ("audio", "audio"),
            ):
                if marker in name:
                    tags.add(tag)
        return sorted(tags)

    def info(self, source: str, reference: str, endpoint: str | None = None) -> dict[str, Any]:
        source_key = _source_key(source)
        repo_id = parse_reference(source_key, reference)
        base = self._endpoint(source_key, endpoint)
        if source_key == "huggingface":
            payload = self._json_http(f"{base}/api/models/{urllib.parse.quote(repo_id, safe='/')}")
            if not isinstance(payload, dict):
                raise RepositoryError("模型源返回格式无效")
            return self._normalize_hf(payload, repo_id)
        payload = self._json_http(f"{base}/api/v1/models/{urllib.parse.quote(repo_id, safe='/')}")
        if not isinstance(payload, dict):
            raise RepositoryError("模型源返回格式无效")
        return self._normalize_ms(payload, repo_id)

    def search(self, source: str, query: str, endpoint: str | None = None) -> dict[str, Any]:
        source_key = _source_key(source)
        text = str(query or "").strip()
        if "/" in text or "://" in text:
            return {"source": source_key, "items": [self.info(source_key, text, endpoint)]}
        if source_key == "huggingface":
            base = self._endpoint(source_key, endpoint)
            payload = self._json_http(
                f"{base}/api/models?search={urllib.parse.quote(text)}&limit=20"
            )
            items = payload if isinstance(payload, list) else []
            return {
                "source": source_key,
                "items": [self._normalize_hf(item, str(item.get("id") or "")) for item in items if isinstance(item, dict)],
            }
        return {"source": source_key, "items": []}

    def scan(
        self,
        host: str,
        port: int = 22,
        user: str = "",
        roots: list[str] | None = None,
    ) -> dict[str, Any]:
        settings = self.settings()
        roots = roots or settings["scan_roots"]
        roots = [_safe_path(root, settings["allowed_roots"]) for root in roots]
        selected_host = host or settings.get("default_host") or self.control._head()["host"]
        selected_port = port or int(settings.get("default_port") or 22)
        selected_user = user or str(settings.get("default_user") or "")
        node = self._node(selected_host, selected_port, selected_user)
        payload = base64.b64encode(json.dumps({"roots": roots}).encode()).decode()
        script = base64.b64encode(REMOTE_SCAN_SCRIPT.encode()).decode()
        python = shlex.split(str(self.config.current().ssh_remote_python or "python3"))
        command = f"echo {shlex.quote(script)} | base64 -d | {shlex.join(python)} - {shlex.quote(payload)}"
        output = self._run(node, ["bash", "-lc", command], timeout=90)
        try:
            result = json.loads(output.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise RepositoryError("节点扫描返回格式无效") from exc
        if not isinstance(result, dict):
            raise RepositoryError("节点扫描返回格式无效")
        notes = self.notes()
        for model in result.get("models") or []:
            if not isinstance(model, dict):
                continue
            model["host"] = selected_host
            note = notes.get(f"{selected_host}:{model.get('path', '')}") or {}
            model["note"] = str(note.get("note") or "")
        generated_at = int(time.time())
        result["host"] = selected_host
        result["generated_at"] = generated_at
        cache = {
            "host": selected_host,
            "port": selected_port,
            "user": selected_user,
            "roots": roots,
            "models": result.get("models") or [],
            "storage": result.get("storage") or [],
            "generated_at": generated_at,
            "storage_host": selected_host,
            "storage_generated_at": generated_at,
        }
        self.db.update_settings({"model_repository_local_cache": cache})
        return result

    def storage(
        self,
        host: str = "",
        port: int = 22,
        user: str = "",
    ) -> dict[str, Any]:
        settings = self.settings()
        roots = [_safe_path(root, settings["allowed_roots"]) for root in settings["scan_roots"]]
        selected_host = host or settings.get("default_host") or self.control._head()["host"]
        selected_port = port or int(settings.get("default_port") or 22)
        selected_user = user or str(settings.get("default_user") or "")
        node = self._node(selected_host, selected_port, selected_user)
        payload = base64.b64encode(json.dumps({"roots": roots}).encode()).decode()
        script = base64.b64encode(REMOTE_STORAGE_SCRIPT.encode()).decode()
        python = shlex.split(str(self.config.current().ssh_remote_python or "python3"))
        command = f"echo {shlex.quote(script)} | base64 -d | {shlex.join(python)} - {shlex.quote(payload)}"
        output = self._run(node, ["bash", "-lc", command], timeout=30)
        try:
            result = json.loads(output.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise RepositoryError("节点容量查询返回格式无效") from exc
        if not isinstance(result, dict):
            raise RepositoryError("节点容量查询返回格式无效")
        generated_at = int(time.time())
        storage = result.get("storage") or []
        cache = self.cached_scan()
        cache["storage"] = storage
        cache["storage_host"] = selected_host
        cache["storage_generated_at"] = generated_at
        self.db.update_settings({"model_repository_local_cache": cache})
        return {
            "host": selected_host,
            "roots": roots,
            "storage": storage,
            "generated_at": generated_at,
        }

    def _download_command(self, source: str, repo_id: str, target: str, revision: str) -> list[str]:
        settings = self.settings()
        if source == "huggingface":
            command = parse_command(settings["hf_cli"], label="HuggingFace CLI", max_length=500)
            result = [*command, "download", repo_id, "--local-dir", target]
        else:
            command = parse_command(settings["modelscope_cli"], label="ModelScope CLI", max_length=500)
            result = [*command, "download", repo_id, "--local-dir", target]
        if revision:
            result.extend(["--revision", revision])
        return result

    def _read_state(self, node: dict[str, Any], state_path: str) -> dict[str, Any] | None:
        script = base64.b64encode(REMOTE_STATE_SCRIPT.encode()).decode()
        python = shlex.split(str(self.config.current().ssh_remote_python or "python3"))
        command = (
            f"echo {shlex.quote(script)} | base64 -d | "
            f"{shlex.join(python)} - {shlex.quote(state_path)}"
        )
        try:
            output = self._run(
                node,
                ["bash", "-lc", command],
                timeout=10,
            )
        except RepositoryError:
            return None
        try:
            return json.loads(output.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def _monitor(self, task_id: str, node: dict[str, Any], state_path: str) -> None:
        final_status = ""
        missing_reads = 0
        while True:
            try:
                current = self.db.get_model_download_task(task_id)
                if not current:
                    break
                current_status = str(current.get("status") or "")
                if current_status == "cancelled":
                    break
                state = self._read_state(node, state_path)
                if state and state.get("_state_missing"):
                    missing_reads += 1
                    if missing_reads >= DOWNLOAD_STATE_MISSING_LIMIT:
                        self.db.update_model_download_task(
                            task_id,
                            {
                                "status": "failed",
                                "speed_bps": 0,
                                "eta_seconds": None,
                                "error": "远端下载状态文件不存在，无法确认下载进程",
                                "finished_at": int(time.time()),
                            },
                        )
                        final_status = "failed"
                        break
                elif state:
                    missing_reads = 0
                    status = str(state.get("status") or "running")
                    error = str(state.get("error") or "")
                    if current_status == "paused" and status == "running":
                        status = "paused"
                    state_age = time.time() - float(state.get("_state_mtime") or 0)
                    if (
                        status == "running"
                        and state.get("_pid_alive") is False
                        and state_age >= DOWNLOAD_STATE_STALE_SECONDS
                    ):
                        status = "failed"
                        error = error or "远端下载进程已退出，未写入最终状态"
                    self.db.update_model_download_task(
                        task_id,
                        {
                            "status": status,
                            "downloaded_bytes": int(state.get("downloaded_bytes") or 0),
                            "total_bytes": int(state.get("total_bytes") or 0),
                            "speed_bps": float(state.get("speed_bps") or 0),
                            "eta_seconds": state.get("eta_seconds"),
                            "files_done": int(state.get("files_done") or 0),
                            "files_total": int(state.get("files_total") or 0),
                            "remote_pid": int(state.get("pid") or 0),
                            "error": error,
                            "finished_at": int(time.time()) if status in {"completed", "failed", "cancelled"} else None,
                        },
                    )
                    if status in {"completed", "failed", "cancelled"}:
                        final_status = status
                        break
            except Exception:
                # A single malformed state or transient database error must not end monitoring.
                pass
            time.sleep(1.5)
        if final_status == "completed":
            task = self.db.get_model_download_task(task_id) or {}
            threading.Thread(
                target=self._scan_after_download,
                args=(
                    str(task.get("target_host") or ""),
                    int(task.get("target_port") or 22),
                    str(task.get("target_user") or ""),
                ),
                name=f"model-download-scan-{task_id}",
                daemon=True,
            ).start()
        with self._lock:
            self._threads.pop(task_id, None)

    def _scan_after_download(self, host: str, port: int, user: str) -> None:
        for delay in (0, 5, 15):
            if delay:
                time.sleep(delay)
            try:
                self.scan(host, port, user)
                return
            except Exception:
                continue

    def start(self) -> None:
        """Resume monitoring of downloads that survived a webserver restart."""
        with self._lock:
            if self._threads:
                return
        for task in self.db.list_model_download_tasks(200):
            if task.get("status") not in {"running", "starting", "paused"}:
                continue
            try:
                node = self._node(
                    str(task["target_host"]),
                    int(task["target_port"]),
                    str(task["target_user"]),
                )
            except (RepositoryError, KeyError, ValueError):
                continue
            thread = threading.Thread(
                target=self._monitor,
                args=(str(task["id"]), node, str(task["remote_state"])),
                name=f"model-download-recover-{task['id']}",
                daemon=True,
            )
            with self._lock:
                self._threads[str(task["id"])] = thread
            thread.start()

    def start_download(self, payload: dict[str, Any], user: str = "") -> dict[str, Any]:
        source = _source_key(str(payload.get("source") or ""))
        repo_id = parse_reference(source, str(payload.get("repo_id") or payload.get("reference") or ""))
        settings = self.settings()
        target_path = _safe_path(
            str(payload.get("target_path") or settings["default_path"]),
            settings["allowed_roots"],
        )
        target_host = str(
            payload.get("target_host") or settings.get("default_host") or ""
        ).strip()
        if not target_host:
            target_host = self.control._head()["host"]
        port = int(
            payload.get("target_port")
            or settings.get("default_port")
            or self.config.current().ssh_port
        )
        target_user = str(
            payload.get("target_user") or settings.get("default_user") or ""
        ).strip()
        revision = str(payload.get("revision") or "").strip()
        endpoint = self._endpoint(source, payload.get("endpoint"))
        node = self._node(target_host, port, target_user)
        command = self._download_command(source, repo_id, target_path, revision)
        cli_name = command[0] if command else ""
        if not cli_name:
            raise RepositoryError("下载 CLI 未配置")
        try:
            self._run(
                node,
                [
                    "bash",
                    "-lc",
                    f"command -v {shlex.quote(cli_name)} >/dev/null 2>&1",
                ],
                timeout=15,
            )
        except RepositoryError as exc:
            raise RepositoryError(
                f"目标节点缺少 {cli_name} 官方 CLI，请先在 {target_host} 安装后再下载"
            ) from exc
        task_id = uuid.uuid4().hex[:12]
        state_path = f"/tmp/spark-grid-model-downloads/{task_id}.json"
        log_path = f"/tmp/spark-grid-model-downloads/{task_id}.log"
        wrapper_payload = {
            "source": source,
            "command": command,
            "target": target_path,
            "state": state_path,
            "log": log_path,
            "endpoint": endpoint,
            "total_bytes": int(payload.get("total_bytes") or 0),
        }
        wrapper = base64.b64encode(REMOTE_DOWNLOAD_SCRIPT.encode()).decode()
        wrapper_payload64 = base64.b64encode(
            json.dumps(wrapper_payload).encode()
        ).decode()
        python = shlex.split(str(self.config.current().ssh_remote_python or "python3"))
        remote_script = f"""
mkdir -p /tmp/spark-grid-model-downloads {shlex.quote(target_path)}
printf '%s' {shlex.quote(wrapper)} | base64 -d > {shlex.quote('/tmp/spark-grid-model-downloads/' + task_id + '.py')}
nohup {shlex.join(python)} {shlex.quote('/tmp/spark-grid-model-downloads/' + task_id + '.py')} {shlex.quote(wrapper_payload64)} > {shlex.quote(log_path)} 2>&1 &
echo $!
"""
        now = int(time.time())
        task = {
            "id": task_id,
            "source": source,
            "repo_id": repo_id,
            "revision": revision,
            "endpoint": endpoint,
            "target_host": target_host,
            "target_port": port,
            "target_user": node.get("ssh_user") or target_user,
            "target_path": target_path,
            "status": "starting",
            "total_bytes": int(payload.get("total_bytes") or 0),
            "downloaded_bytes": 0,
            "speed_bps": 0,
            "eta_seconds": None,
            "files_done": 0,
            "files_total": 0,
            "remote_pid": 0,
            "remote_state": state_path,
            "remote_log": log_path,
            "error": "",
            "created_by": user,
            "created_at": now,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
        }
        self.db.create_model_download_task(task)
        try:
            self._run(node, ["bash", "-lc", remote_script], timeout=30)
        except Exception as exc:
            self.db.update_model_download_task(
                task_id,
                {
                    "status": "failed",
                    "error": str(exc)[:500],
                    "finished_at": int(time.time()),
                },
            )
            raise RepositoryError(str(exc)) from exc
        self.db.update_model_download_task(task_id, {"status": "running"})
        thread = threading.Thread(
            target=self._monitor,
            args=(task_id, node, state_path),
            name=f"model-download-{task_id}",
            daemon=True,
        )
        with self._lock:
            self._threads[task_id] = thread
        thread.start()
        return self.db.get_model_download_task(task_id) or task

    def _remote_json(
        self,
        node: dict[str, Any],
        script: str,
        payload: dict[str, Any],
        timeout: float = 60,
    ) -> dict[str, Any]:
        script64 = base64.b64encode(script.encode()).decode()
        payload64 = base64.b64encode(json.dumps(payload).encode()).decode()
        python = shlex.split(str(self.config.current().ssh_remote_python or "python3"))
        command = (
            f"echo {shlex.quote(script64)} | base64 -d | "
            f"{shlex.join(python)} - {shlex.quote(payload64)}"
        )
        output = self._run(node, ["bash", "-lc", command], timeout=timeout)
        try:
            result = json.loads(output.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise RepositoryError("节点返回格式无效") from exc
        if not isinstance(result, dict):
            raise RepositoryError("节点返回格式无效")
        if result.get("error"):
            raise RepositoryError(str(result["error"]))
        return result

    def notes(self) -> dict[str, Any]:
        value = self.db.get_settings().get("model_repository_notes")
        return value if isinstance(value, dict) else {}

    def cached_scan(self) -> dict[str, Any]:
        value = self.db.get_settings().get("model_repository_local_cache")
        if not isinstance(value, dict):
            return {
                "host": "",
                "port": 22,
                "user": "",
                "roots": [],
                "models": [],
                "storage": [],
                "generated_at": 0,
                "storage_host": "",
                "storage_generated_at": 0,
            }
        result = dict(value)
        result.setdefault("storage", [])
        result.setdefault("storage_host", result.get("host") or "")
        result.setdefault("storage_generated_at", result.get("generated_at") or 0)
        return result

    def save_note(self, host: str, path: str, note: str) -> dict[str, Any]:
        seeded = self.settings()
        normalized = _safe_path(path, seeded["allowed_roots"])
        key = f"{host or 'head'}:{normalized}"
        values = self.notes()
        text = str(note or "").strip()[:2000]
        if text:
            values[key] = {
                "note": text,
                "updated_at": int(time.time()),
            }
        else:
            values.pop(key, None)
        self.db.update_settings({"model_repository_notes": values})
        cache = self.cached_scan()
        for model in cache.get("models") or []:
            if (
                isinstance(model, dict)
                and model.get("path") == normalized
                and str(model.get("host") or "") == str(host or "head")
            ):
                model["note"] = text
        self.db.update_settings({"model_repository_local_cache": cache})
        return {"key": key, "note": text}

    def local_detail(
        self,
        host: str,
        port: int = 22,
        user: str = "",
        path: str = "",
    ) -> dict[str, Any]:
        settings = self.settings()
        normalized = _safe_path(path, settings["allowed_roots"])
        node = self._node(
            host or settings.get("default_host") or self.control._head()["host"],
            port or int(settings.get("default_port") or 22),
            user or str(settings.get("default_user") or ""),
        )
        result = self._remote_json(
            node,
            REMOTE_DETAIL_SCRIPT,
            {"path": normalized, "roots": settings["allowed_roots"]},
        )
        note = self.notes().get(f"{host or 'head'}:{normalized}", {})
        result["note"] = str(note.get("note") or "")
        return result

    def delete_local(
        self,
        host: str,
        port: int = 22,
        user: str = "",
        path: str = "",
    ) -> dict[str, Any]:
        settings = self.settings()
        normalized = _safe_path(path, settings["allowed_roots"])
        node = self._node(
            host or settings.get("default_host") or self.control._head()["host"],
            port or int(settings.get("default_port") or 22),
            user or str(settings.get("default_user") or ""),
        )
        result = self._remote_json(
            node,
            REMOTE_DELETE_SCRIPT,
            {"path": normalized, "roots": settings["allowed_roots"]},
        )
        values = self.notes()
        values.pop(f"{host or 'head'}:{normalized}", None)
        self.db.update_settings({"model_repository_notes": values})
        cache = self.cached_scan()
        cache["models"] = [
            model
            for model in cache.get("models") or []
            if not (
                isinstance(model, dict)
                and model.get("path") == normalized
                and str(model.get("host") or "") == str(host or "head")
            )
        ]
        self.db.update_settings({"model_repository_local_cache": cache})
        return result

    def tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.list_model_download_tasks(limit)

    def _active_download_pid(
        self,
        node: dict[str, Any],
        state_path: str,
        stored_pid: int,
        attempts: int = 8,
    ) -> int:
        for attempt in range(max(1, attempts)):
            state = self._read_state(node, state_path)
            if state and not state.get("_state_missing"):
                pid = int(state.get("pid") or 0)
                if pid > 0 and state.get("_pid_alive") is True:
                    return pid
            if attempt + 1 < max(1, attempts):
                time.sleep(0.5)
        stored_pid = max(0, int(stored_pid or 0))
        if stored_pid <= 0:
            return 0
        try:
            self._run(
                node,
                [
                    "bash",
                    "-lc",
                    f"kill -0 {stored_pid} 2>/dev/null",
                ],
                timeout=5,
            )
        except RepositoryError:
            return 0
        return stored_pid

    def task_action(self, task_id: str, action: str) -> dict[str, Any]:
        task = self.db.get_model_download_task(task_id)
        if not task:
            raise RepositoryError("下载任务不存在")
        if action not in {"pause", "resume", "cancel"}:
            raise RepositoryError("不支持的下载任务操作")
        current_status = str(task.get("status") or "")
        allowed_statuses = {
            "pause": {"running"},
            "resume": {"paused"},
            "cancel": {"running", "starting", "paused"},
        }
        if current_status not in allowed_statuses[action]:
            raise RepositoryError("当前下载状态不支持该操作")
        node = self._node(
            str(task["target_host"]),
            int(task["target_port"]),
            str(task["target_user"]),
        )
        pid = self._active_download_pid(
            node,
            str(task["remote_state"]),
            int(task.get("remote_pid") or 0),
        )
        if pid <= 0:
            raise RepositoryError("远端下载进程尚未就绪或已经退出")
        if action == "cancel":
            script = f"""
pid={pid}
if kill -TERM -- -$pid 2>/dev/null || kill -TERM $pid 2>/dev/null; then
  for _ in $(seq 1 20); do
    kill -0 $pid 2>/dev/null || exit 0
    sleep 0.25
  done
  kill -KILL -- -$pid 2>/dev/null || kill -KILL $pid 2>/dev/null || true
fi
"""
            self._run(node, ["bash", "-lc", script], timeout=15)
            return self.db.update_model_download_task(
                task_id,
                {
                    "status": "cancelled",
                    "speed_bps": 0,
                    "eta_seconds": None,
                    "finished_at": int(time.time()),
                },
            )
        signal_name = {"pause": "STOP", "resume": "CONT", "cancel": "TERM"}[action]
        self._run(
            node,
            ["bash", "-lc", f"if [ {pid} -gt 0 ]; then kill -{signal_name} -- -{pid} 2>/dev/null || kill -{signal_name} {pid} 2>/dev/null || true; fi"],
            timeout=10,
        )
        status = {"pause": "paused", "resume": "running", "cancel": "cancelled"}[action]
        return self.db.update_model_download_task(task_id, {"status": status})

    def task_log(self, task_id: str, lines: int = 120) -> str:
        task = self.db.get_model_download_task(task_id)
        if not task:
            raise RepositoryError("下载任务不存在")
        node = self._node(
            str(task["target_host"]),
            int(task["target_port"]),
            str(task["target_user"]),
        )
        output = self._run(
            node,
            [
                "bash",
                "-lc",
                f"tail -n {max(1, min(500, int(lines)))} {shlex.quote(str(task['remote_log']))} 2>/dev/null || true",
            ],
            timeout=15,
        )
        return output[-12000:]
