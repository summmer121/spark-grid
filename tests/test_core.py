from __future__ import annotations

import base64
import http.cookiejar
import importlib.util
import ipaddress
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.auth import hash_password, verify_password
from app.config import Settings, load_settings
from app.db import Database
from app.discovery import DiscoveryService, LocalIPv4Interface
from app.main import SESSION_COOKIE, SparkGridApp, SparkGridServer, _parse_bulk_lines
from app.model_chat import ChatError, ModelChat
from app.model_aigc import AigcError, ModelAIGC
from app.model_monitor import (
    ModelMonitor,
    _arg_value,
    _container_command,
    _docker_since,
    _model_base_url,
    _parse_sglang_runtime,
    _parse_vllm_logs,
    _prometheus_samples,
    _sum_metric,
)
from app.model_repository import (
    REMOTE_DOWNLOAD_SCRIPT,
    REMOTE_SCAN_SCRIPT,
    REMOTE_STORAGE_SCRIPT,
    REMOTE_STATE_SCRIPT,
    ModelRepository,
    RepositoryError,
    parse_reference,
    _safe_path,
)
from app.runtime_config import RuntimeConfig
from app.ssh_runner import (
    REMOTE_INFO_SCRIPT,
    REMOTE_METRICS_SCRIPT,
    _render_remote_script,
    _run_script,
    _ssh_base,
    probe_via_ssh,
)
from app.update import (
    UpdateError,
    changed_paths_require_restart,
    normalize_repo_url,
)


class AuthTests(unittest.TestCase):
    def test_password_hash_round_trip(self) -> None:
        encoded = hash_password("a-long-test-password")
        self.assertTrue(verify_password("a-long-test-password", encoded))
        self.assertFalse(verify_password("wrong-password", encoded))
        self.assertNotIn("a-long-test-password", encoded)


class UpdateTests(unittest.TestCase):
    def test_rejects_non_github_or_credentialed_urls(self) -> None:
        self.assertEqual(
            normalize_repo_url("https://github.com/summmer121/spark-grid"),
            "https://github.com/summmer121/spark-grid.git",
        )
        for value in (
            "http://github.com/summmer121/spark-grid.git",
            "https://token@github.com/summmer121/spark-grid.git",
            "https://example.com/summmer121/spark-grid.git",
            "git@github.com:summmer121/spark-grid.git",
        ):
            with self.assertRaises(UpdateError):
                normalize_repo_url(value)

    def test_restart_only_for_runtime_changes(self) -> None:
        self.assertFalse(
            changed_paths_require_restart(
                ["app/static/js/app.js", "README.md", "tests/test_core.py"]
            )
        )
        self.assertTrue(
            changed_paths_require_restart(["app/main.py"])
        )


class DatabaseTests(unittest.TestCase):
    def test_aigc_config_encrypts_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            config = db.save_aigc_config(
                "http://192.0.2.60:9000/v1",
                "Qwen-Image-2.1",
                api_key="saved-aigc-secret",
            )
            self.assertTrue(config["has_api_key"])
            self.assertEqual(db.get_aigc_api_key(), "saved-aigc-secret")
            self.assertNotIn(
                b"saved-aigc-secret",
                db.path.read_bytes(),
            )
            cleared = db.save_aigc_config(
                "http://192.0.2.61:9000/v1",
                "Qwen-Image-2.1",
            )
            self.assertFalse(cleared["has_api_key"])

    def test_cluster_network_history_uses_bucket_maximum(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            first = db.add_node(host="192.0.2.11", name="spark1")
            second = db.add_node(host="192.0.2.12", name="spark2")
            now = 1_800_000_500
            rows = [
                (first["id"], now - 300, 1_000_000_000, 1_000_000_000),
                (second["id"], now - 300, 500_000_000, 500_000_000),
                (first["id"], now - 200, 2_000_000_000, 2_000_000_000),
                (second["id"], now - 200, 1_500_000_000, 1_500_000_000),
            ]
            with patch("app.db._now", return_value=now):
                with db.connect() as connection:
                    connection.executemany(
                        """
                        INSERT INTO metrics_history(
                            node_id, ts, cpu, memory, gpu, temperature, rx_rate, tx_rate
                        ) VALUES (?, ?, 0, 0, 0, 0, ?, ?)
                        """,
                        rows,
                    )
                history = db.load_cluster_network_history(30, max_points=1)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["sample_ts"], now - 200)
            self.assertEqual(history[0]["total"], 7_000_000_000)
            self.assertEqual(len(history[0]["byNode"]), 2)
            self.assertEqual(history[0]["byNode"][0]["total"], 4_000_000_000)

    def test_new_database_does_not_assume_a_spark_ssh_user(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            node = db.add_node(host="192.0.2.10", name="node-10")
            db.save_discovery(
                {"host": "192.0.2.10", "hostname": "node-10"},
                "192.0.2.10",
            )

            self.assertEqual(node["ssh_user"], "")
            self.assertEqual(
                db.get_discovered_credentials("192.0.2.10")["ssh_user"],
                "",
            )
            connection = sqlite3.connect(db.path)
            try:
                for table in ("nodes", "discovered_nodes"):
                    columns = {
                        row[1]: row[4]
                        for row in connection.execute(
                            f"PRAGMA table_info({table})"
                        )
                    }
                    self.assertEqual(columns["ssh_user"], "''")
            finally:
                connection.close()

    def test_node_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            node = db.add_node(
                host="192.0.2.11",
                name="spark1",
                ssh_port=22,
                ssh_user="spark",
                ssh_key_path="",
                group_name="G1",
                tags=["spark", "test"],
            )
            self.assertEqual(node["ssh_user"], "spark")
            self.assertEqual(node["tags"], ["spark", "test"])
            self.assertEqual(len(db.list_nodes()), 1)
            db.save_metrics(
                node["id"],
                {
                    "resources": {
                        "cpu_percent": 11.5,
                        "memory_percent": 22.5,
                        "temperature_max": 45,
                        "load_1": 1.25,
                        "rx_rate": 100,
                        "tx_rate": 200,
                    },
                    "gpus": [{"utilization": 96.0, "load_percent": 2.0}],
                    "compact": {
                        "cpu": 11.5,
                        "memory": 22.5,
                        "gpu": 2.0,
                        "temperature": 45,
                        "rx_rate": 100,
                        "tx_rate": 200,
                    },
                },
                12.0,
            )
            history = db.load_history(node["id"])
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["gpu"], 2.0)
            self.assertEqual(history[0]["load_1"], 1.25)
            ranged = db.load_history_range(node["id"], 30)
            self.assertEqual(len(ranged), 1)
            self.assertEqual(ranged[0]["cpu"], 11.5)
            self.assertEqual(ranged[0]["load_1"], 1.25)
            peak = db.load_network_peak(30)
            self.assertIsNotNone(peak)
            self.assertEqual(peak["total"], 300.0)
            self.assertEqual(peak["node_count"], 1)
            self.assertEqual(len(peak["nodes"]), 1)
            self.assertEqual(peak["nodes"][0]["name"], "spark1")
            self.assertEqual(peak["nodes"][0]["total"], 300.0)

    def test_model_throughput_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            started_at = "2026-11-20T08:50:42Z"
            now = 1_800_000_000
            for offset, prefill, decode in [
                (125, 10.0, 1.0),
                (65, 20.0, 2.0),
                (5, 30.0, 3.0),
            ]:
                db.record_model_throughput(
                    started_at,
                    "vllm",
                    prefill,
                    decode,
                    timestamp=now - offset,
                )
            history = db.load_model_throughput_history(
                started_at, minutes=30, buckets=30, now=now
            )
            self.assertEqual(len(history["points"]), 30)
            values = [
                point
                for point in history["points"]
                if point["prefill_tokens_per_sec"] is not None
            ]
            self.assertEqual(
                [point["prefill_tokens_per_sec"] for point in values],
                [10.0, 20.0, 30.0],
            )
            self.assertEqual(
                [point["decode_tokens_per_sec"] for point in values],
                [1.0, 2.0, 3.0],
            )
            old_process = db.load_model_throughput_history(
                "2026-11-20T07:00:00Z", minutes=30, buckets=30, now=now
            )
            self.assertTrue(
                all(
                    point["prefill_tokens_per_sec"] is None
                    for point in old_process["points"]
                )
            )

    def test_model_kpi_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            started_at = "2026-11-20T08:50:42Z"
            now = 1_800_000_000
            for offset, usage in [(125, 10.0), (65, 20.0), (5, 30.0)]:
                db.record_model_throughput(
                    started_at,
                    "vllm",
                    usage + 100,
                    usage + 10,
                    timestamp=now - offset,
                    metrics={
                        "running_requests": usage,
                        "queued_requests": usage * 2,
                        "pending_tokens": usage * 10,
                        "full_token_usage_pct": usage,
                        "accept_rate_pct": 100 - usage,
                        "prefix_cache_hit_rate_pct": usage + 50,
                    },
                )
            history = db.load_model_metric_history(
                started_at, "kv", minutes=30, buckets=30, now=now
            )
            self.assertEqual(history["metric"], "kv")
            self.assertEqual(len(history["points"]), 30)
            values = [
                point["value"]
                for point in history["points"]
                if point["value"] is not None
            ]
            self.assertEqual(values, [10.0, 20.0, 30.0])
            self.assertEqual(history["peak"], {"ts": now - 5, "value": 30.0})
            self.assertEqual(history["latest"], {"ts": now - 5, "value": 30.0})
            self.assertEqual(history["average"], 20.0)
            self.assertEqual(history["sample_count"], 3)
            expanded = db.load_model_throughput_history(
                started_at, minutes=30, buckets=30, now=now
            )
            populated = [
                point for point in expanded["points"] if point["running_requests"] is not None
            ]
            self.assertEqual(
                [point["running_requests"] for point in populated],
                [10.0, 20.0, 30.0],
            )
            old_process = db.load_model_metric_history(
                "2026-11-20T07:00:00Z",
                "kv",
                minutes=30,
                buckets=30,
                now=now,
            )
            self.assertEqual(old_process["sample_count"], 0)
            self.assertIsNone(old_process["peak"])
            with self.assertRaises(ValueError):
                db.load_model_metric_history(
                    started_at, "unknown", minutes=30, buckets=30, now=now
                )

    def test_model_metrics_migrate_existing_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.db"
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE model_throughput_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    process_started_at TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    prefill_tokens_per_sec REAL,
                    decode_tokens_per_sec REAL
                )
                """
            )
            connection.commit()
            connection.close()
            db = Database(path)
            started_at = "2026-11-20T08:50:42Z"
            now = 1_800_000_000
            db.record_model_throughput(
                started_at,
                "vllm",
                120.0,
                30.0,
                timestamp=now - 5,
                metrics={
                    "running_requests": 7,
                    "queued_requests": 0,
                    "pending_tokens": 1200,
                    "full_token_usage_pct": 6.3,
                    "accept_rate_pct": 97.1,
                    "prefix_cache_hit_rate_pct": 98.0,
                },
            )
            history = db.load_model_metric_history(
                started_at, "accept", minutes=30, buckets=30, now=now
            )
            self.assertEqual(history["latest"]["value"], 97.1)
            self.assertEqual(history["peak"]["value"], 97.1)

    def test_ssh_password_is_encrypted_and_never_returned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = Database(root / "test.db")
            password = "database-secret-42"
            node = db.add_node(
                host="192.0.2.21",
                name="spark-password",
                ssh_user="ops",
                ssh_password=password,
            )

            self.assertTrue(node["ssh_password_configured"])
            self.assertNotIn("ssh_password", node)
            self.assertEqual(
                db.get_node_credentials(node["id"])["ssh_password"],
                password,
            )
            for database_file in root.glob("test.db*"):
                self.assertNotIn(password.encode(), database_file.read_bytes())

            updated = db.update_node(node["id"], {"ssh_password": ""})
            self.assertTrue(updated["ssh_password_configured"])
            self.assertEqual(
                db.get_node_credentials(node["id"])["ssh_password"],
                password,
            )

            cleared = db.update_node(node["id"], {"clear_ssh_password": True})
            self.assertFalse(cleared["ssh_password_configured"])
            self.assertEqual(
                db.get_node_credentials(node["id"])["ssh_password"],
                "",
            )

    def test_model_download_task_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            now = int(time.time())
            db.create_model_download_task(
                {
                    "id": "download1",
                    "source": "huggingface",
                    "repo_id": "org/model",
                    "revision": "main",
                    "endpoint": "https://huggingface.co",
                    "target_host": "192.0.2.10",
                    "target_port": 22,
                    "target_user": "spark",
                    "target_path": "/models/org-model",
                    "status": "running",
                    "total_bytes": 1000,
                    "downloaded_bytes": 100,
                    "speed_bps": 10.0,
                    "eta_seconds": 90,
                    "files_done": 0,
                    "files_total": 0,
                    "remote_pid": 123,
                    "remote_state": "/tmp/state.json",
                    "remote_log": "/tmp/task.log",
                    "error": "",
                    "created_by": "admin",
                    "created_at": now,
                    "started_at": now,
                    "updated_at": now,
                    "finished_at": None,
                }
            )
            updated = db.update_model_download_task(
                "download1", {"downloaded_bytes": 500, "speed_bps": 20.0}
            )
            self.assertEqual(updated["downloaded_bytes"], 500)
            self.assertEqual(updated["speed_bps"], 20.0)
            self.assertEqual(db.list_model_download_tasks()[0]["id"], "download1")


class BulkParserTests(unittest.TestCase):
    def test_explicit_rows_and_range(self) -> None:
        rows, errors = _parse_bulk_lines(
            "192.0.2.12,spark2,G1,spark|prod\n192.0.2.13-15",
            "默认",
            ["lan"],
            22,
            "spark",
            "",
            "spark-{last_octet}",
            256,
            32,
        )
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["name"], "spark2")
        self.assertEqual(rows[0]["group_name"], "G1")
        self.assertEqual(rows[0]["tags"], ["spark", "prod"])
        self.assertEqual(rows[-1]["host"], "192.0.2.15")


class ModelRepositoryTests(unittest.TestCase):
    def test_parse_huggingface_and_modelscope_references(self) -> None:
        self.assertEqual(
            parse_reference(
                "huggingface",
                "https://huggingface.co/Qwen/Qwen-Image-2.1-Turbo",
            ),
            "Qwen/Qwen-Image-2.1-Turbo",
        )
        self.assertEqual(
            parse_reference(
                "modelscope",
                "https://www.modelscope.cn/models/Qwen/Qwen-Image-2.1-Turbo",
            ),
            "Qwen/Qwen-Image-2.1-Turbo",
        )
        with self.assertRaises(RepositoryError):
            parse_reference("huggingface", "not-a-repo")

    def test_file_tags_and_allowed_paths(self) -> None:
        self.assertEqual(
            ModelRepository._file_tags(
                [
                    {"name": "model.fp8.safetensors"},
                    {"name": "config.json"},
                    {"name": "weights.awq.gguf"},
                ]
            ),
            ["awq", "fp8", "gguf", "safetensors"],
        )
        self.assertEqual(
            _safe_path("/models/demo", ["/models", "/data/models"]),
            "/models/demo",
        )
        with self.assertRaises(RepositoryError):
            _safe_path("/etc/demo", ["/models"])

    def test_scan_script_reports_available_and_missing_storage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "models"
            root.mkdir()
            missing = Path(directory) / "missing"
            model_dir = root / "demo"
            model_dir.mkdir()
            (model_dir / "config.json").write_text(
                json.dumps(
                    {
                        "architectures": ["DemoForCausalLM"],
                        "torch_dtype": "bfloat16",
                        "max_position_embeddings": 131072,
                        "quantization_config": {"quant_method": "fp8"},
                    }
                ),
                encoding="utf-8",
            )
            (model_dir / "model.safetensors.index.json").write_text(
                json.dumps(
                    {
                        "weight_map": {
                            "layer.a": "model-00001-of-00002.safetensors",
                            "layer.b": "model-00002-of-00002.safetensors",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (model_dir / "model-00001-of-00002.safetensors").write_bytes(b"ok")
            (model_dir / "model-00002-of-00002.safetensors.incomplete").write_bytes(
                b"partial"
            )
            payload = base64.b64encode(
                json.dumps({"roots": [str(root), str(missing)]}).encode()
            ).decode()
            completed = subprocess.run(
                [sys.executable, "-c", REMOTE_SCAN_SCRIPT, payload],
                capture_output=True,
                text=True,
                check=True,
            )
            result = json.loads(completed.stdout.strip().splitlines()[-1])
            storage = {item["root"]: item for item in result["storage"]}
            self.assertTrue(storage[str(root)]["exists"])
            self.assertGreater(storage[str(root)]["total"], 0)
            self.assertFalse(storage[str(missing)]["exists"])
            self.assertEqual(storage[str(missing)]["total"], 0)
            models = {item["name"]: item for item in result["models"]}
            demo = models["demo"]
            self.assertEqual(demo["architecture"], "DemoForCausalLM")
            self.assertEqual(demo["precision"], "FP8")
            self.assertEqual(demo["context_length"], 131072)
            self.assertFalse(demo["complete"])
            self.assertEqual(demo["missing_files"], 1)
            self.assertEqual(demo["incomplete_files"], 1)
            self.assertGreater(demo["incomplete_bytes"], 0)
            storage_completed = subprocess.run(
                [sys.executable, "-c", REMOTE_STORAGE_SCRIPT, payload],
                capture_output=True,
                text=True,
                check=True,
            )
            storage_result = json.loads(
                storage_completed.stdout.strip().splitlines()[-1]
            )
            live_storage = {
                item["root"]: item for item in storage_result["storage"]
            }
            self.assertTrue(live_storage[str(root)]["exists"])
            self.assertGreater(live_storage[str(root)]["total"], 0)
            self.assertFalse(live_storage[str(missing)]["exists"])

    def test_official_cli_commands(self) -> None:
        repo = ModelRepository.__new__(ModelRepository)
        repo.settings = lambda: {
            "hf_cli": "hf",
            "modelscope_cli": "modelscope",
        }
        self.assertEqual(
            repo._download_command(
                "huggingface", "org/model", "/models/model", "main"
            ),
            [
                "hf",
                "download",
                "org/model",
                "--local-dir",
                "/models/model",
                "--revision",
                "main",
            ],
        )
        self.assertEqual(
            repo._download_command(
                "modelscope", "org/model", "/models/model", "master"
            ),
            [
                "modelscope",
                "download",
                "org/model",
                "--local-dir",
                "/models/model",
                "--revision",
                "master",
            ],
        )

    def test_download_cancel_waits_for_remote_process_and_sets_finished_at(self) -> None:
        repo = ModelRepository.__new__(ModelRepository)
        repo.db = Mock()
        task = {
            "id": "download-1",
            "status": "running",
            "target_host": "192.0.2.14",
            "target_port": 22,
            "target_user": "summer",
            "remote_pid": 0,
            "remote_state": "/tmp/download-1.json",
        }
        repo.db.get_model_download_task.return_value = task
        repo.db.update_model_download_task.return_value = {
            **task,
            "status": "cancelled",
        }
        with (
            patch.object(repo, "_node", return_value={}),
            patch.object(repo, "_active_download_pid", return_value=4321),
            patch.object(repo, "_run") as run,
        ):
            result = repo.task_action("download-1", "cancel")

        self.assertEqual(result["status"], "cancelled")
        script = run.call_args.args[1][2]
        self.assertIn("kill -TERM", script)
        self.assertIn("kill -KILL", script)
        changes = repo.db.update_model_download_task.call_args.args[1]
        self.assertEqual(changes["status"], "cancelled")
        self.assertEqual(changes["speed_bps"], 0)
        self.assertIsNone(changes["eta_seconds"])
        self.assertIsInstance(changes["finished_at"], int)

    def test_download_action_rejects_terminal_or_unresolved_tasks(self) -> None:
        repo = ModelRepository.__new__(ModelRepository)
        repo.db = Mock()
        repo.db.get_model_download_task.return_value = {
            "id": "download-1",
            "status": "completed",
        }
        with self.assertRaisesRegex(RepositoryError, "当前下载状态"):
            repo.task_action("download-1", "cancel")

        repo.db.get_model_download_task.return_value = {
            "id": "download-2",
            "status": "starting",
            "target_host": "192.0.2.14",
            "target_port": 22,
            "target_user": "summer",
            "remote_pid": 0,
            "remote_state": "/tmp/download-2.json",
        }
        with (
            patch.object(repo, "_node", return_value={}),
            patch.object(repo, "_active_download_pid", return_value=0),
            self.assertRaisesRegex(RepositoryError, "尚未就绪"),
        ):
            repo.task_action("download-2", "cancel")
        repo.db.update_model_download_task.assert_not_called()

    def test_post_download_scan_retries_transient_failures(self) -> None:
        repo = ModelRepository.__new__(ModelRepository)
        repo.scan = Mock(
            side_effect=[
                RepositoryError("temporary ssh failure"),
                {"models": [{"name": "downloaded-model"}]},
            ]
        )
        with patch("app.model_repository.time.sleep") as sleep:
            repo._scan_after_download("192.0.2.14", 22, "summer")

        self.assertEqual(repo.scan.call_count, 2)
        repo.scan.assert_called_with("192.0.2.14", 22, "summer")
        sleep.assert_called_once_with(5)


class DeploymentConfigTests(unittest.TestCase):
    @staticmethod
    def _load_tls_proxy_module():
        path = Path(__file__).resolve().parent.parent / "deploy" / "tls_proxy.py"
        spec = importlib.util.spec_from_file_location("spark_grid_tls_proxy", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load tls_proxy.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_tls_proxy_uses_environment_and_cli_overrides(self) -> None:
        module = self._load_tls_proxy_module()
        environment = {
            "SPARK_TLS_LISTEN": "192.0.2.30",
            "SPARK_TLS_PORT": "3443",
            "SPARK_TLS_TARGET": "127.0.0.1:16301",
            "SPARK_TLS_CERT": "/config/site.crt",
            "SPARK_TLS_KEY": "/config/site.key",
            "SPARK_TLS_CONNECT_TIMEOUT": "7.5",
            "SPARK_TLS_POLL_TIMEOUT": "45",
        }
        parser = module._build_parser(environment)
        config = module.resolve_config(parser.parse_args([]), environment)
        self.assertEqual(config.listen, "192.0.2.30")
        self.assertEqual(config.port, 3443)
        self.assertEqual(config.target, ("127.0.0.1", 16301))
        self.assertEqual(config.cert, "/config/site.crt")
        self.assertEqual(config.key, "/config/site.key")
        self.assertEqual(config.connect_timeout, 7.5)
        self.assertEqual(config.poll_timeout, 45.0)

        overridden = module.resolve_config(
            parser.parse_args(
                [
                    "--listen",
                    "::1",
                    "--port",
                    "9443",
                    "--target",
                    "[::1]:26301",
                    "--cert",
                    "/override/site.crt",
                    "--key",
                    "/override/site.key",
                ]
            ),
            environment,
        )
        self.assertEqual(overridden.listen, "::1")
        self.assertEqual(overridden.port, 9443)
        self.assertEqual(overridden.target, ("::1", 26301))
        self.assertEqual(overridden.cert, "/override/site.crt")
        self.assertEqual(overridden.key, "/override/site.key")

        with self.assertRaises(ValueError):
            module.resolve_config(parser.parse_args(["--cert", ""]), {})

    def test_runtime_paths_and_float_intervals_are_configurable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = {
                "SPARK_MONITOR_DATA": "runtime-data",
                "SPARK_DATABASE_PATH": "state/custom-grid.db",
                "SPARK_DATABASE_TIMEOUT": "7.5",
                "SPARK_CREDENTIAL_KEY_FILE": "secrets/custom-credential.key",
                "SPARK_SSH_KEY_PATH": "keys/cluster",
                "SPARK_SSH_BIN": "/opt/openssh/bin/ssh -F /etc/cluster/ssh_config",
                "SPARK_SSH_KNOWN_HOSTS_PATH": "state/known_hosts",
                "SPARK_SSH_CONTROL_PERSIST": "0",
                "SPARK_SSH_INTERFACE_QUERY_TIMEOUT": "1.25",
                "SPARK_SSH_GPU_INFO_TIMEOUT": "1.5",
                "SPARK_SSH_GPU_METRICS_TIMEOUT": "2.5",
                "SPARK_SSH_CPU_SAMPLE_INTERVAL": "0.75",
                "SPARK_GPU_QUERY_COMMAND": "/opt/gpu/bin/query --json",
                "SPARK_MODEL_SCHEME": "https",
                "SPARK_POLL_INTERVAL": "2.5",
                "SPARK_SSH_TIMEOUT": "4.5",
                "SPARK_NODE_TIMEOUT": "1.25",
            }
            with patch("app.config.ROOT_DIR", root), patch.dict(
                os.environ, environment, clear=True
            ):
                settings = load_settings()
                application = SparkGridApp(settings)
            self.assertEqual(settings.data_dir, (root / "runtime-data").resolve())
            self.assertEqual(settings.ssh_key_path, str((root / "keys" / "cluster").resolve()))
            self.assertEqual(
                settings.database_path,
                (root / "state" / "custom-grid.db").resolve(),
            )
            self.assertEqual(
                settings.credential_key_path,
                (root / "secrets" / "custom-credential.key").resolve(),
            )
            self.assertEqual(settings.ssh_control_persist, 0)
            self.assertEqual(settings.poll_interval, 2.5)
            self.assertEqual(settings.ssh_timeout, 4.5)
            self.assertEqual(settings.node_timeout, 1.25)
            self.assertEqual(settings.database_timeout_seconds, 7.5)
            self.assertEqual(application.db.path, settings.database_path)
            self.assertEqual(application.db.timeout_seconds, 7.5)
            values = application.config.values()
            self.assertEqual(
                values["ssh_bin"],
                "/opt/openssh/bin/ssh -F /etc/cluster/ssh_config",
            )
            self.assertEqual(values["ssh_known_hosts_path"], "state/known_hosts")
            self.assertEqual(values["ssh_interface_query_timeout_seconds"], 1.25)
            self.assertEqual(values["ssh_gpu_info_timeout_seconds"], 1.5)
            self.assertEqual(values["ssh_gpu_metrics_timeout_seconds"], 2.5)
            self.assertEqual(values["ssh_cpu_sample_interval_seconds"], 0.75)
            self.assertEqual(values["model_scheme"], "https")

    def test_ssh_user_defaults_to_the_running_service_account(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("app.config.ROOT_DIR", root), patch(
                "app.config.getpass.getuser", return_value="cluster-runner"
            ), patch.dict(
                os.environ,
                {"SPARK_MONITOR_DATA": "data"},
                clear=True,
            ):
                settings = load_settings()
            self.assertEqual(settings.ssh_user, "cluster-runner")

            with patch("app.config.ROOT_DIR", root), patch(
                "app.config.getpass.getuser", return_value="ignored"
            ), patch.dict(
                os.environ,
                {
                    "SPARK_MONITOR_DATA": "data",
                    "SPARK_SSH_USER": "cluster-ops",
                },
                clear=True,
            ):
                overridden = load_settings()
            self.assertEqual(overridden.ssh_user, "cluster-ops")

    def test_timezone_defaults_follow_system_and_allow_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = {
                "SPARK_MONITOR_DATA": "data",
                "SPARK_SSH_USER": "ops",
            }
            with patch("app.config.ROOT_DIR", root), patch.dict(
                os.environ, environment, clear=True
            ), patch(
                "app.runtime_config.system_timezone_name",
                return_value="Europe/Berlin",
            ):
                settings = load_settings()
                db = Database(root / "settings.db")
                runtime = RuntimeConfig(db, settings)
                values = runtime.values()
            self.assertEqual(values["ui_timezone"], "Europe/Berlin")
            self.assertEqual(values["model_timezone"], "Europe/Berlin")

            with patch("app.config.ROOT_DIR", root), patch.dict(
                os.environ,
                {
                    **environment,
                    "SPARK_UI_TIMEZONE": "UTC",
                    "SPARK_MODEL_TIMEZONE": "Europe/London",
                },
                clear=True,
            ), patch(
                "app.runtime_config.system_timezone_name",
                return_value="Europe/Berlin",
            ):
                settings = load_settings()
                db = Database(root / "override.db")
                runtime = RuntimeConfig(db, settings)
                values = runtime.values()
            self.assertEqual(values["ui_timezone"], "UTC")
            self.assertEqual(values["model_timezone"], "Europe/London")

    def test_deployment_assets_do_not_assume_one_environment(self) -> None:
        root = Path(__file__).resolve().parent.parent
        start = (root / "scripts" / "start.sh").read_text(encoding="utf-8")
        stop = (root / "scripts" / "stop.sh").read_text(encoding="utf-8")
        check_ssh = (root / "scripts" / "check_cluster_ssh.sh").read_text(
            encoding="utf-8"
        )
        system_unit = (root / "deploy" / "spark-grid.system.service").read_text(
            encoding="utf-8"
        )
        tls_unit = (root / "deploy" / "spark-grid-tls.service").read_text(
            encoding="utf-8"
        )
        system_installer = (
            root / "scripts" / "install_system_service.sh"
        ).read_text(encoding="utf-8")
        frontend = (root / "app" / "static" / "js" / "app.js").read_text(
            encoding="utf-8"
        )

        for variable in (
            "SPARK_PYTHON",
            "SPARK_PID_FILE",
            "SPARK_LOG_FILE",
            "SPARK_HEALTH_URL",
            "SPARK_HEALTH_TIMEOUT",
        ):
            self.assertIn(variable, start)
        self.assertNotIn("curl --fail", start)
        self.assertIn("SPARK_PID_FILE", stop)
        self.assertIn("SPARK_HOSTS", check_ssh)
        self.assertNotIn("DEFAULT_HOSTS=", check_ssh)
        self.assertNotIn("spark1 spark2", check_ssh)
        self.assertIn("@SPARK_ROOT@", system_unit)
        self.assertIn("@SPARK_PYTHON@", system_unit)
        self.assertIn("@SPARK_READ_WRITE_PATHS@", system_unit)
        self.assertIn("@SPARK_TLS_PROXY@", tls_unit)
        self.assertIn("SPARK_DATABASE_PATH", system_installer)
        self.assertIn("SPARK_CREDENTIAL_KEY_FILE", system_installer)
        self.assertIn("data-network-summary-chart", frontend)
        self.assertIn('action === "open-network-history"', frontend)
        self.assertIn('action === "network-history-range"', frontend)
        self.assertIn("networkHistorySelectionHtml", frontend)
        self.assertIn('action === "open-metric-history"', frontend)
        self.assertIn('action === "metric-history-range"', frontend)
        self.assertIn('action === "metric-select-peak"', frontend)
        self.assertIn("metricHistorySelectionHtml", frontend)
        self.assertIn('action === "open-model-kpi-history"', frontend)
        self.assertIn('action === "model-history-range"', frontend)
        self.assertIn('action === "model-select-peak"', frontend)
        self.assertIn("modelKpiTrendDefinitions", frontend)
        self.assertIn("modelKpiHistorySelectionHtml", frontend)
        self.assertIn("repositoryStorageInlineHtml", frontend)
        self.assertIn("repositoryStorageInlineItemHtml", frontend)
        self.assertIn("refreshRepositoryStorage", frontend)
        self.assertIn("localScan.storage", frontend)
        self.assertIn("repository-storage-inline-item", frontend)
        self.assertIn("spark-grid-view", frontend)
        self.assertIn("viewFromLocation", frontend)
        self.assertIn('addEventListener("popstate"', frontend)
        self.assertIn('addEventListener("hashchange"', frontend)
        self.assertIn("history.pushState", frontend)
        self.assertIn("updateRepositoryDownloadEstimate", frontend)
        self.assertIn("repository-download-estimate", frontend)
        self.assertIn("repository-card-integrity", frontend)
        self.assertIn("完整性异常", frontend)
        self.assertIn("下载后预计占用", frontend)
        self.assertIn("drawHistoryPeakMarker", frontend)
        self.assertIn("resolvedOptions().timeZone", frontend)
        self.assertNotIn('ui_timezone", "Asia/Shanghai"', frontend)
        self.assertNotIn("/home/spark/spark-monitor", system_unit)
        self.assertNotIn("/opt/spark-grid", tls_unit)

    def test_runtime_environment_variables_are_documented(self) -> None:
        root = Path(__file__).resolve().parent.parent
        documents = {
            path: (root / path).read_text(encoding="utf-8")
            for path in (".env.example", "deploy/example.env", "README.md")
        }
        for variable in (
            "SPARK_DATABASE_TIMEOUT",
            "SPARK_SSH_BIN",
            "SPARK_SSH_KNOWN_HOSTS_PATH",
            "SPARK_SSH_INTERFACE_QUERY_TIMEOUT",
            "SPARK_SSH_GPU_INFO_TIMEOUT",
            "SPARK_SSH_GPU_METRICS_TIMEOUT",
            "SPARK_SSH_CPU_SAMPLE_INTERVAL",
            "SPARK_MODEL_SCHEME",
        ):
            for path, content in documents.items():
                self.assertIn(variable, content, f"{variable} missing from {path}")


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        settings = SimpleNamespace(
            ssh_user="spark",
            ssh_port=22,
            ssh_key_path="",
            node_timeout=2,
            discovery_max_hosts=2048,
            discovery_port_concurrency=8,
            discovery_port_timeout_seconds=0.1,
            discovery_ssh_concurrency=2,
            discovery_saved_lookback_seconds=2592000,
            discovery_reuse_saved_ports=True,
        )
        self.discovery = DiscoveryService(None, settings)  # type: ignore[arg-type]
        self.interfaces = [
            LocalIPv4Interface(
                name="lan1",
                address="192.0.2.10",
                netmask="255.255.255.0",
                network=ipaddress.ip_network("192.0.2.0/24"),
                physical=True,
            ),
            LocalIPv4Interface(
                name="lan2",
                address="198.51.100.20",
                netmask="255.255.255.0",
                network=ipaddress.ip_network("198.51.100.0/24"),
                physical=True,
            ),
        ]

    @patch("app.discovery._local_ipv4_interfaces")
    def test_interfaces_are_reported_from_runtime(self, local_interfaces) -> None:
        local_interfaces.return_value = self.interfaces

        result = self.discovery.interfaces()

        self.assertEqual([item["name"] for item in result], ["lan1", "lan2"])
        self.assertEqual(result[0]["cidr"], "192.0.2.0/24")

    @patch("app.discovery.threading.Thread")
    @patch("app.discovery._local_ipv4_interfaces")
    def test_selected_interface_uses_its_network(
        self, local_interfaces, thread_class
    ) -> None:
        local_interfaces.return_value = self.interfaces

        state = self.discovery.start_scan(interface="lan2")

        self.assertEqual(state["interface"], "lan2")
        self.assertEqual(state["subnets"], ["198.51.100.0/24"])
        self.assertEqual(state["total"], 254)
        thread_class.return_value.start.assert_called_once()

    @patch("app.discovery._local_ipv4_interfaces")
    def test_cidr_must_belong_to_selected_interface(self, local_interfaces) -> None:
        local_interfaces.return_value = self.interfaces

        with self.assertRaisesRegex(ValueError, "不属于网卡"):
            self.discovery.start_scan(
                cidrs=["203.0.113.0/24"],
                interface="lan1",
            )

    @patch("app.discovery.threading.Thread")
    @patch("app.discovery._local_ipv4_interfaces")
    def test_manual_cidr_does_not_require_an_interface(
        self, local_interfaces, thread_class
    ) -> None:
        local_interfaces.return_value = self.interfaces

        state = self.discovery.start_scan(cidrs=["203.0.113.0/30"])

        self.assertIsNone(state["interface"])
        self.assertEqual(state["subnets"], ["203.0.113.0/30"])
        self.assertEqual(state["total"], 2)
        thread_class.return_value.start.assert_called_once()

    @patch("app.discovery.threading.Thread")
    @patch("app.discovery._local_ipv4_interfaces")
    def test_network_address_without_prefix_uses_interface_cidr(
        self, local_interfaces, thread_class
    ) -> None:
        local_interfaces.return_value = self.interfaces

        state = self.discovery.start_scan(
            cidrs=["192.0.2.0"],
            interface="lan1",
        )

        self.assertEqual(state["subnets"], ["192.0.2.0/24"])
        self.assertEqual(state["total"], 254)
        thread_class.return_value.start.assert_called_once()

    @patch("app.discovery._local_ipv4_interfaces")
    def test_unknown_interface_is_rejected(self, local_interfaces) -> None:
        local_interfaces.return_value = self.interfaces

        with self.assertRaisesRegex(ValueError, "不存在"):
            self.discovery.start_scan(interface="missing0")

    @patch("app.discovery.probe_via_ssh")
    @patch("app.discovery._port_open")
    def test_rescan_reuses_saved_password(
        self, port_open, probe_via_ssh
    ) -> None:
        port_open.return_value = True
        probe_via_ssh.return_value = {
            "service": "spark-ssh-probe",
            "host": "192.0.2.31",
            "hostname": "spark-password",
            "machine_id": "machine-31",
        }
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            db.save_discovery(
                {
                    "service": "spark-ssh-probe",
                    "host": "192.0.2.31",
                    "hostname": "spark-password",
                    "machine_id": "machine-31",
                },
                "192.0.2.31",
                ssh_user="ops",
                ssh_port=2222,
                ssh_key_path="",
                ssh_password="scan-secret-31",
                authenticated=True,
            )
            discovery = DiscoveryService(
                db,
                SimpleNamespace(
                    ssh_user="spark",
                    ssh_port=22,
                    ssh_key_path="",
                    node_timeout=2,
                    discovery_max_hosts=2048,
                    discovery_port_concurrency=8,
                    discovery_port_timeout_seconds=0.1,
                    discovery_ssh_concurrency=2,
                    discovery_saved_lookback_seconds=2592000,
                    discovery_reuse_saved_ports=True,
                ),
            )

            discovery._run_scan(
                [("192.0.2.31", None)],
                "spark",
                22,
                "",
                "",
                {
                    "port_concurrency": 8,
                    "port_timeout_seconds": 0.1,
                    "ssh_concurrency": 2,
                    "saved_lookback_seconds": 2592000,
                    "reuse_saved_ports": True,
                    "config": discovery._current(),
                },
            )

        called = probe_via_ssh.call_args.args
        self.assertEqual(called[2:6], (2222, "ops", "", "scan-secret-31"))


class RemoteScriptTests(unittest.TestCase):
    def test_remote_scripts_compile(self) -> None:
        compile(REMOTE_INFO_SCRIPT, "<remote-info>", "exec")
        compile(REMOTE_METRICS_SCRIPT, "<remote-metrics>", "exec")
        compile(REMOTE_DOWNLOAD_SCRIPT, "<remote-download>", "exec")
        compile(REMOTE_STATE_SCRIPT, "<remote-state>", "exec")
        self.assertIn('"metrics_schema": 5', REMOTE_METRICS_SCRIPT)
        self.assertIn("power estimate", REMOTE_METRICS_SCRIPT)
        self.assertNotIn("200000", REMOTE_METRICS_SCRIPT)
        self.assertNotIn("1.1.1.1", REMOTE_INFO_SCRIPT)
        self.assertNotIn("1.1.1.1", REMOTE_METRICS_SCRIPT)
        self.assertNotIn('ip.startswith("192.168.")', REMOTE_INFO_SCRIPT)
        self.assertNotIn('ip.startswith("192.168.")', REMOTE_METRICS_SCRIPT)

    def test_remote_scripts_use_configurable_gpu_command(self) -> None:
        settings = SimpleNamespace(
            network_interface_exclude_prefixes=("lo", "docker"),
            gpu_query_command="/opt/vendor/gpu-query --format csv",
            gpu_power_estimate_enabled=True,
            gpu_power_estimate_names=("Vendor GPU",),
            gpu_power_estimate_idle_watts=12,
            gpu_power_estimate_rated_watts=240,
            network_route_probe_host="192.0.2.1",
        )
        rendered = _render_remote_script(settings, REMOTE_INFO_SCRIPT)
        compile(rendered, "<remote-info-custom>", "exec")
        self.assertIn("('/opt/vendor/gpu-query', '--format', 'csv')", rendered)
        self.assertIn("'192.0.2.1'", rendered)
        self.assertNotIn("nvidia-smi", rendered)

        settings.gpu_query_command = ""
        disabled = _render_remote_script(settings, REMOTE_METRICS_SCRIPT)
        compile(disabled, "<remote-metrics-disabled>", "exec")
        self.assertIn("gpu_command = ()", disabled)
        self.assertNotIn("nvidia-smi", disabled)

    def test_ssh_control_persist_zero_and_remote_python_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            known_hosts = Path(directory) / "known-hosts" / "cluster"
            settings = SimpleNamespace(
                root_dir=Path(directory),
                data_dir=Path(directory),
                ssh_bin="/opt/openssh/bin/ssh -F /etc/cluster/ssh_config",
                ssh_known_hosts_path=str(known_hosts),
                ssh_connect_timeout=7.5,
                ssh_control_persist=0,
                ssh_strict_host_key_checking="accept-new",
                ssh_remote_python="/usr/bin/python3 -u",
                gpu_query_command="",
                gpu_power_estimate_enabled=False,
                gpu_power_estimate_names=(),
                gpu_power_estimate_idle_watts=0,
                gpu_power_estimate_rated_watts=0,
                network_interface_exclude_prefixes=("lo",),
            )
            command = _ssh_base(
                settings,
                "192.0.2.10",
                22,
                "ops",
                "",
            )
            self.assertEqual(
                command[:3],
                [
                    "/opt/openssh/bin/ssh",
                    "-F",
                    "/etc/cluster/ssh_config",
                ],
            )
            self.assertIn(f"UserKnownHostsFile={known_hosts}", command)
            self.assertIn("ConnectTimeout=8", command)
            self.assertIn("ControlPersist=no", command)

            response = json.dumps(
                {
                    "service": "spark-ssh-probe",
                    "host": "192.0.2.10",
                }
            )
            with patch(
                "app.ssh_runner._password_ssh_client",
                return_value=object(),
            ), patch(
                "app.ssh_runner._run_password_command",
                return_value=(0, response, ""),
            ) as password_command:
                payload = _run_script(
                    settings,
                    "192.0.2.10",
                    22,
                    "ops",
                    "",
                    REMOTE_INFO_SCRIPT,
                    5,
                    password="secret",
                )
            self.assertEqual(payload["service"], "spark-ssh-probe")
            self.assertEqual(
                password_command.call_args.args[1],
                "/usr/bin/python3 -u -",
            )

    def test_remote_script_timeouts_are_rendered(self) -> None:
        settings = SimpleNamespace(
            network_interface_exclude_prefixes=("lo",),
            gpu_query_command="",
            gpu_power_estimate_enabled=False,
            gpu_power_estimate_names=(),
            gpu_power_estimate_idle_watts=0,
            gpu_power_estimate_rated_watts=0,
            network_route_probe_host="",
            ssh_interface_query_timeout_seconds=1.25,
            ssh_gpu_info_timeout_seconds=1.5,
            ssh_gpu_metrics_timeout_seconds=2.5,
            ssh_cpu_sample_interval_seconds=0.75,
        )
        info_script = _render_remote_script(settings, REMOTE_INFO_SCRIPT)
        metrics_script = _render_remote_script(settings, REMOTE_METRICS_SCRIPT)
        compile(info_script, "<remote-info-timeouts>", "exec")
        compile(metrics_script, "<remote-metrics-timeouts>", "exec")
        self.assertIn("timeout=1.25", info_script)
        self.assertIn("timeout=1.5", info_script)
        self.assertIn("timeout=1.25", metrics_script)
        self.assertIn("timeout=2.5", metrics_script)
        self.assertIn("psutil.cpu_percent(interval=0.75)", metrics_script)

    def test_probe_uses_configured_ssh_timeout(self) -> None:
        settings = SimpleNamespace(
            ssh_port=2222,
            ssh_user="ops",
            ssh_key_path="",
            ssh_timeout=1.25,
        )
        with patch(
            "app.ssh_runner._run_script",
            return_value={"service": "spark-ssh-probe"},
        ) as run_script:
            payload = probe_via_ssh("192.0.2.50", settings)

        self.assertEqual(payload["service"], "spark-ssh-probe")
        called = run_script.call_args.args
        self.assertIs(called[0], settings)
        self.assertEqual(called[2], 2222)
        self.assertEqual(called[6], 1.25)


class ModelMonitorParserTests(unittest.TestCase):
    def test_runtime_log_parser(self) -> None:
        lines = [
            "[2026-11-19 08:29:10 TP0 EP0] Prefill batch, #new-seq: 1, "
            "#new-token: 4096, #cached-token: 128, full token usage: 0.05, "
            "swa token usage: 0.00, #running-req: 2, #queue-req: 3, "
            "#pending-token: 4096, cuda graph: False, input throughput (token/s): 5640.13",
            "[2026-11-19 08:29:11 TP0 EP0] Decode batch, #running-req: 2, "
            "#full token: 0, full token usage: 0.06, #swa token: 0, "
            "swa token usage: 0.00, accept len: 1.62, accept rate: 0.12, "
            "cuda graph: True, gen throughput (token/s): 35.5, #queue-req: 1",
        ]
        parsed = _parse_sglang_runtime(lines)
        self.assertEqual(parsed["running_requests"], 2)
        self.assertEqual(parsed["queued_requests"], 1)
        self.assertEqual(parsed["pending_tokens"], 4096)
        self.assertEqual(parsed["prefill_tokens_per_sec"], 5640.13)
        self.assertEqual(parsed["decode_tokens_per_sec"], 35.5)
        self.assertEqual(parsed["full_token_usage_pct"], 6.0)
        self.assertEqual(parsed["accept_rate_pct"], 12.0)

    def test_arg_value(self) -> None:
        args = ["--served-model-name", "model-a", "--tp", "8"]
        self.assertEqual(_arg_value(args, "--served-model-name"), "model-a")
        self.assertEqual(_arg_value(args, "--tp"), "8")

    def test_container_runtime_supports_arguments(self) -> None:
        config = SimpleNamespace(model_container_runtime="sudo -n docker")
        self.assertEqual(
            _container_command(config, "ps", "--format", "{{.Names}}"),
            ["sudo", "-n", "docker", "ps", "--format", "{{.Names}}"],
        )
        config.model_container_runtime = "docker 'unterminated"
        with self.assertRaisesRegex(ValueError, "格式无效"):
            _container_command(config, "ps")

    def test_model_url_supports_http_and_https(self) -> None:
        config = SimpleNamespace(model_scheme="http")
        self.assertEqual(
            _model_base_url(config, "192.0.2.60", 8000),
            "http://192.0.2.60:8000",
        )
        config.model_scheme = "https"
        self.assertEqual(
            _model_base_url(config, "192.0.2.60", 8443),
            "https://192.0.2.60:8443",
        )

    def test_docker_since(self) -> None:
        self.assertEqual(
            _docker_since("2026-11-20T08:50:42.123456789Z"),
            "2026-11-20T08:50:42.123456789Z",
        )
        self.assertIsNone(_docker_since("not-a-timestamp"))
        self.assertIsNone(_docker_since(None))

    def test_vllm_metrics_and_logs(self) -> None:
        text = """
# HELP vllm:num_requests_running Running requests.
vllm:num_requests_running{engine="0",model_name="model-a"} 3.0
vllm:num_requests_waiting{engine="0",model_name="model-a"} 2.0
vllm:kv_cache_usage_perc{engine="0",model_name="model-a"} 0.25
vllm:prompt_tokens_total{engine="0",model_name="model-a"} 1000.0
vllm:generation_tokens_total{engine="0",model_name="model-a"} 500.0
"""
        samples = _prometheus_samples(text)
        self.assertEqual(_sum_metric(samples, "vllm:num_requests_running"), 3.0)
        self.assertEqual(
            _sum_metric(samples, "vllm:num_requests_waiting"), 2.0
        )
        logs = [
            "(APIServer pid=1) INFO 11-20 04:07:32 [loggers.py:336] "
            "Engine 000: Avg prompt throughput: 176.2 tokens/s, "
            "Avg generation throughput: 281.4 tokens/s, Running: 1 reqs, "
            "Waiting: 0 reqs, GPU KV cache usage: 0.1%, "
            "Prefix cache hit rate: 70.9%",
            "Avg Draft acceptance rate: 56.0%",
        ]
        parsed = _parse_vllm_logs(logs)
        self.assertEqual(parsed["log_throughput"]["prompt"], 176.2)
        self.assertEqual(parsed["log_throughput"]["generation"], 281.4)
        self.assertEqual(parsed["accept_rate_pct"], 56.0)


class HttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parent.parent
        self.settings = Settings(
            root_dir=root,
            data_dir=Path(self.temp.name),
            static_dir=root / "app" / "static",
            host="127.0.0.1",
            port=0,
            ssh_user="spark",
            ssh_port=22,
            ssh_key_path="",
            ssh_timeout=5,
            discovery_interval=600,
            poll_interval=3,
            node_timeout=2,
            session_ttl_hours=12,
            cookie_secure=False,
            history_points=120,
            history_retention_hours=24,
        )
        self.application = SparkGridApp(self.settings)
        self.server = SparkGridServer(("127.0.0.1", 0), self.application)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )
        self.csrf = ""

    def login(self) -> None:
        status, setup = self.request(
            "/api/setup",
            "POST",
            {"username": "admin", "password": "test-password-123"},
        )
        self.assertEqual(status, 201)
        self.csrf = setup["csrf_token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def request(
        self,
        path: str,
        method: str = "GET",
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request_headers = {"Accept": "application/json", **(headers or {})}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if self.csrf:
            request_headers["X-CSRF-Token"] = self.csrf
        request = urllib.request.Request(
            self.base + path, data=data, headers=request_headers, method=method
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_setup_login_session_and_bulk_add(self) -> None:
        status, bootstrap = self.request("/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertTrue(bootstrap["setup_required"])

        status, setup = self.request(
            "/api/setup",
            "POST",
            {"username": "admin", "password": "test-password-123"},
        )
        self.assertEqual(status, 201)
        self.csrf = setup["csrf_token"]
        session_cookies = [
            cookie for cookie in self.cookies if cookie.name == SESSION_COOKIE
        ]
        self.assertTrue(session_cookies)
        self.assertFalse(session_cookies[-1].secure)

        status, session = self.request("/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(session["user"]["username"], "admin")

        status, discovery = self.request("/api/discovery")
        self.assertEqual(status, 200)
        self.assertIsInstance(discovery["interfaces"], list)
        self.assertIsInstance(discovery["scan"], dict)

        status, _ = self.request(
            "/api/discovery/scan",
            "POST",
            {"interface": 123},
        )
        self.assertEqual(status, 400)

        status, result = self.request(
            "/api/nodes/bulk",
            "POST",
            {
                "input": "192.0.2.11,spark1,G1,spark",
                "group_name": "自动发现",
                "tags": "lan",
                "ssh_user": "spark",
                "ssh_port": 22,
                "ssh_key_path": "",
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(result["added"], 1)

        status, dashboard = self.request("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertEqual(dashboard["summary"]["total"], 1)
        node_id = dashboard["nodes"][0]["id"]
        status, history = self.request(f"/api/nodes/{node_id}/history?minutes=30")
        self.assertEqual(status, 200)
        self.assertEqual(history["minutes"], 30)
        self.assertEqual(history["series"], [])
        status, cluster_history = self.request("/api/history/cluster?minutes=30")
        self.assertEqual(status, 200)
        self.assertEqual(cluster_history["minutes"], 30)
        self.assertEqual(cluster_history["series"][str(node_id)], [])
        self.assertIsNone(cluster_history["network_peak"])
        self.assertEqual(cluster_history["network_series"], [])

        status, _ = self.request("/api/logout", "POST", {})
        self.assertEqual(status, 200)
        status, _ = self.request("/api/session")
        self.assertEqual(status, 401)

    def test_update_status_requires_auth_and_reports_version(self) -> None:
        status, _ = self.request("/api/update")
        self.assertEqual(status, 401)

        self.login()
        status, info = self.request("/api/update")
        self.assertEqual(status, 200)
        self.assertEqual(info["version"], "0.6.16")
        self.assertEqual(info["branch"], "main")
        self.assertIn("repo_url", info)
        self.assertIn("task", info)

    def test_model_history_endpoint_returns_current_process_series(self) -> None:
        self.login()
        started_at = "2026-12-16T08:00:00Z"
        now = int(time.time())
        self.application.db.record_model_throughput(
            started_at,
            "vllm",
            120.0,
            35.0,
            timestamp=now - 30,
            metrics={
                "running_requests": 4,
                "queued_requests": 0,
                "pending_tokens": 1024,
                "full_token_usage_pct": 18.5,
                "accept_rate_pct": 91.2,
                "prefix_cache_hit_rate_pct": 77.0,
            },
        )
        self.application.db.record_model_throughput(
            started_at,
            "vllm",
            80.0,
            20.0,
            timestamp=now - 10,
            metrics={
                "running_requests": 2,
                "queued_requests": 1,
                "pending_tokens": 512,
                "full_token_usage_pct": 22.5,
                "accept_rate_pct": 88.0,
                "prefix_cache_hit_rate_pct": 81.0,
            },
        )
        overview = {
            "throughput_history": {"process_started_at": started_at},
            "container": {"started_at": started_at},
            "inference": {},
        }
        with patch.object(
            self.application.model_monitor, "overview", return_value=overview
        ):
            status, payload = self.request(
                "/api/model/history?metric=prefill&minutes=30"
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["metric"], "prefill")
            self.assertEqual(payload["process_started_at"], started_at)
            self.assertEqual(payload["sample_count"], 2)
            self.assertEqual(payload["peak"]["value"], 120.0)
            self.assertEqual(payload["latest"]["value"], 80.0)
            self.assertEqual(payload["average"], 100.0)
            self.assertTrue(any(point["value"] is not None for point in payload["points"]))

            status, payload = self.request(
                "/api/model/history?metric=kv&minutes=30"
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["peak"]["value"], 22.5)
            self.assertEqual(payload["latest"]["value"], 22.5)

            status, error = self.request(
                "/api/model/history?metric=unknown&minutes=30"
            )
            self.assertEqual(status, 400)
            self.assertIn("不支持", error["error"])

    def test_model_key_management_is_read_only(self) -> None:
        self.login()
        key = "sk-manual-model-key-for-test"
        with (
            patch.object(
                self.application.model_chat,
                "_read_container_key",
                side_effect=ChatError("container key unavailable"),
            ),
            patch.object(
                self.application.model_chat,
                "_endpoint",
                return_value=("192.0.2.50", 8000),
            ),
            patch.object(
                self.application.model_chat,
                "info",
                return_value={
                    "available": True,
                    "models": ["deepseek-v4.1-flash"],
                    "aliases": {},
                    "error": "",
                },
            ),
        ):
            status, info = self.request("/api/model/key")
            self.assertEqual(status, 200)
            self.assertFalse(info["has_key"])
            self.assertEqual(info["source"], "")

            connection = sqlite3.connect(self.application.db.path)
            try:
                stored = connection.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    ("model_api_key_override",),
                ).fetchone()
            finally:
                connection.close()
            self.assertIsNone(stored)

            status, _ = self.request(
                "/api/model/key",
                "PATCH",
                {"key": key},
            )
            self.assertEqual(status, 404)

    def test_model_key_probe_failure_returns_normal_read_only_payload(self) -> None:
        self.login()
        with (
            patch.object(
                self.application.model_chat,
                "_read_container_key",
                side_effect=RuntimeError("no running container"),
            ),
            patch.object(
                self.application.model_chat,
                "_endpoint",
                side_effect=RuntimeError("no head node"),
            ),
        ):
            status, info = self.request("/api/model/key")
        self.assertEqual(status, 200)
        self.assertFalse(info["has_key"])
        self.assertIn("no running container", info["error"])

    def test_chat_info_accepts_ephemeral_key_without_persisting_it(self) -> None:
        self.login()
        key = "sk-session-info-test-key"
        with patch.object(
            self.application.model_chat,
            "info",
            return_value={
                "available": True,
                "endpoint": "http://192.0.2.50:8000",
                "models": ["deepseek-v4.1-flash"],
                "aliases": {},
                "error": "",
            },
        ) as info:
            status, payload = self.request(
                "/api/model/chat/info",
                headers={"X-Model-API-Key": key},
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["models"], ["deepseek-v4.1-flash"])
        info.assert_called_once_with(api_key=key)

        connection = sqlite3.connect(self.application.db.path)
        try:
            stored = connection.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("model_api_key_override",),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNone(stored)

    def test_aigc_info_uses_custom_endpoint_and_key(self) -> None:
        self.login()
        endpoint = "http://192.0.2.60:9000/v1"
        key = "custom-aigc-key"
        with patch.object(
            self.application.model_aigc,
            "info",
            return_value={
                "available": True,
                "endpoint": endpoint,
                "models": ["Qwen-Image-2.1"],
                "error": "",
            },
        ) as info:
            status, payload = self.request(
                "/api/model/aigc/info",
                "POST",
                {"endpoint": endpoint, "api_key": key},
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["models"], ["Qwen-Image-2.1"])
        info.assert_called_once_with(endpoint, api_key=key)

    def test_aigc_generation_returns_images(self) -> None:
        self.login()
        image = {
            "b64_json": "iVBORw0KGgo=",
            "mime_type": "image/png",
            "bytes": 8,
            "revised_prompt": "",
        }
        with patch.object(
            self.application.model_aigc,
            "generate",
            return_value={
                "ok": True,
                "endpoint": "http://192.0.2.60:9000/v1",
                "model": "Qwen-Image-2.1",
                "images": [image],
                "metrics": {"count": 1, "size": "1024x1024", "total_ms": 1200},
            },
        ) as generate:
            status, payload = self.request(
                "/api/model/aigc",
                "POST",
                {
                    "endpoint": "http://192.0.2.60:9000/v1",
                    "api_key": "custom-aigc-key",
                    "prompt": "a glass cluster",
                    "size": "1024x1024",
                    "n": 1,
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["images"], [image])
        self.assertEqual(
            generate.call_args.args[0]["prompt"], "a glass cluster"
        )
        for database_file in Path(self.temp.name).glob("spark-grid.db*"):
            self.assertNotIn(
                b"custom-aigc-key",
                database_file.read_bytes(),
            )

    def test_aigc_edit_dispatches_multipart_request(self) -> None:
        self.login()
        image = {
            "b64_json": "iVBORw0KGgo=",
            "mime_type": "image/png",
            "bytes": 8,
            "revised_prompt": "",
        }
        with patch.object(
            self.application.model_aigc,
            "generate_edit",
            return_value={
                "ok": True,
                "endpoint": "http://192.0.2.60:9000/v1",
                "model": "Qwen-Image-Edit",
                "images": [image],
                "mode": "edit",
                "metrics": {"count": 1, "size": "1024x1024", "total_ms": 2200},
            },
        ) as edit:
            status, payload = self.request(
                "/api/model/aigc",
                "POST",
                {
                    "mode": "edit",
                    "endpoint": "http://192.0.2.60:9000/v1",
                    "api_key": "custom-aigc-key",
                    "prompt": "Convert to watercolor",
                    "size": "1024x1024",
                    "n": 1,
                    "images": [
                        {
                            "name": "reference.png",
                            "data_url": "data:image/png;base64,iVBORw0KGgo=",
                        }
                    ],
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["mode"], "edit")
        self.assertEqual(edit.call_args.args[0]["prompt"], "Convert to watercolor")

    def test_aigc_saved_config_reuses_encrypted_key(self) -> None:
        self.login()
        endpoint = "http://192.0.2.60:9000/v1"
        saved_key = "persisted-aigc-key"
        status, saved = self.request(
            "/api/model/aigc/config",
            "POST",
            {
                "endpoint": endpoint,
                "model": "Qwen-Image-2.1",
                "api_key": saved_key,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(saved["has_api_key"])
        self.assertNotIn(saved_key, json.dumps(saved))

        status, loaded = self.request("/api/model/aigc/config")
        self.assertEqual(status, 200)
        self.assertTrue(loaded["has_api_key"])
        self.assertNotIn("api_key", loaded)

        with patch.object(
            self.application.model_aigc,
            "generate",
            return_value={
                "ok": True,
                "endpoint": endpoint,
                "model": "Qwen-Image-2.1",
                "images": [{"b64_json": "iVBORw0KGgo="}],
                "metrics": {"count": 1, "size": "1024x1024", "total_ms": 1000},
            },
        ) as generate:
            status, _ = self.request(
                "/api/model/aigc",
                "POST",
                {
                    "endpoint": endpoint,
                    "prompt": "a saved-key image",
                    "size": "1024x1024",
                    "n": 1,
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(generate.call_args.kwargs["api_key"], saved_key)

    def test_password_auth_for_scan_bulk_add_and_edit(self) -> None:
        self.login()
        password = "api-secret-pass-77"

        with patch.object(
            self.application.discovery,
            "start_scan",
            return_value={"scanning": True},
        ) as start_scan:
            status, scan = self.request(
                "/api/discovery/scan",
                "POST",
                {
                    "interface": "lan-test",
                    "cidrs": ["198.51.100.0/28"],
                    "ssh_user": "ops",
                    "ssh_port": 2222,
                    "ssh_key_path": "",
                    "ssh_password": password,
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(scan, {"scan": {"scanning": True}})
        start_scan.assert_called_once_with(
            cidrs=["198.51.100.0/28"],
            interface="lan-test",
            ssh_user="ops",
            ssh_port=2222,
            ssh_key_path="",
            ssh_password=password,
        )

        status, result = self.request(
            "/api/nodes/bulk",
            "POST",
            {
                "input": "192.0.2.41,spark-password",
                "ssh_user": "ops",
                "ssh_port": 2222,
                "ssh_password": password,
            },
        )
        self.assertEqual(status, 201)
        node = result["nodes"][0]
        self.assertTrue(node["ssh_password_configured"])
        self.assertNotIn("ssh_password", node)
        self.assertNotIn(password, json.dumps(result))

        status, dashboard = self.request("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertNotIn(password, json.dumps(dashboard))
        node_id = dashboard["nodes"][0]["id"]

        status, unchanged = self.request(
            f"/api/nodes/{node_id}",
            "PATCH",
            {"ssh_password": ""},
        )
        self.assertEqual(status, 200)
        self.assertTrue(unchanged["node"]["ssh_password_configured"])

        status, cleared = self.request(
            f"/api/nodes/{node_id}",
            "PATCH",
            {"ssh_password": "", "clear_ssh_password": True},
        )
        self.assertEqual(status, 200)
        self.assertFalse(cleared["node"]["ssh_password_configured"])

        status, audit = self.request("/api/audit")
        self.assertEqual(status, 200)
        self.assertNotIn(password, json.dumps(audit))
        for database_file in Path(self.temp.name).glob("spark-grid.db*"):
            self.assertNotIn(password.encode(), database_file.read_bytes())

    def test_runtime_settings_are_typed_configurable_and_safe(self) -> None:
        self.login()
        self.application.db.update_settings(
            {
                "ui_history_ranges": [5, 30, 60, 360, 1440],
                "history_retention_hours": 24,
            }
        )

        status, payload = self.request("/api/settings")
        self.assertEqual(status, 200)
        for key in ("settings", "fields", "groups", "process", "ssh_defaults"):
            self.assertIn(key, payload)
        self.assertTrue(payload["ssh_defaults"]["password_supported"])
        self.assertIn(4320, payload["settings"]["ui_history_ranges"])
        self.assertIn(10080, payload["settings"]["ui_history_ranges"])
        self.assertGreaterEqual(payload["settings"]["history_retention_hours"], 168)

        status, long_history = self.request("/api/history/cluster?minutes=10080")
        self.assertEqual(status, 200)
        self.assertEqual(long_history["minutes"], 10080)

        status, updated = self.request(
            "/api/settings",
            "PATCH",
            {
                "cpu_warning": 91,
                "discovery_auto_enabled": False,
                "ssh_timeout": 6.5,
                "max_tags_per_node": 3,
                "default_tags": ["edge", "managed"],
                "ui_history_ranges": [5, 15, 30],
                "ui_timezone": "UTC",
                "model_default_port": 18080,
                "model_scheme": "https",
                "ssh_remote_python": "/usr/bin/python3 -u",
                "ssh_bin": "/opt/openssh/bin/ssh -F /etc/cluster/ssh_config",
                "ssh_known_hosts_path": "/etc/spark-grid/known_hosts",
                "ssh_control_persist": 0,
                "ssh_interface_query_timeout_seconds": 1.25,
                "ssh_gpu_info_timeout_seconds": 1.5,
                "ssh_gpu_metrics_timeout_seconds": 2.5,
                "ssh_cpu_sample_interval_seconds": 0.75,
                "gpu_query_command": "/opt/gpu/bin/query --json",
                "gpu_power_estimate_enabled": True,
                "gpu_power_estimate_names": ["Vendor GPU"],
                "gpu_power_estimate_idle_watts": 12.5,
                "gpu_power_estimate_rated_watts": 250,
                "model_container_runtime": "sudo -n docker",
                "database_timeout_seconds": 2.75,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["settings"]["cpu_warning"], 91)
        self.assertFalse(updated["settings"]["discovery_auto_enabled"])
        self.assertEqual(updated["settings"]["ssh_timeout"], 6.5)
        self.assertEqual(updated["settings"]["ui_history_ranges"], [5, 15, 30])
        self.assertGreaterEqual(updated["settings"]["history_retention_hours"], 168)
        self.assertEqual(updated["settings"]["ui_timezone"], "UTC")
        self.assertEqual(updated["settings"]["model_default_port"], 18080)
        self.assertEqual(updated["settings"]["model_scheme"], "https")
        self.assertEqual(
            updated["settings"]["ssh_remote_python"],
            "/usr/bin/python3 -u",
        )
        self.assertEqual(
            updated["settings"]["ssh_bin"],
            "/opt/openssh/bin/ssh -F /etc/cluster/ssh_config",
        )
        self.assertEqual(
            updated["settings"]["ssh_known_hosts_path"],
            "/etc/spark-grid/known_hosts",
        )
        self.assertEqual(updated["settings"]["ssh_control_persist"], 0)
        self.assertEqual(
            updated["settings"]["ssh_interface_query_timeout_seconds"],
            1.25,
        )
        self.assertEqual(
            updated["settings"]["ssh_gpu_info_timeout_seconds"],
            1.5,
        )
        self.assertEqual(
            updated["settings"]["ssh_gpu_metrics_timeout_seconds"],
            2.5,
        )

        self.assertEqual(
            updated["settings"]["ssh_cpu_sample_interval_seconds"],
            0.75,
        )
        self.assertEqual(
            updated["settings"]["gpu_query_command"],
            "/opt/gpu/bin/query --json",
        )
        self.assertTrue(updated["settings"]["gpu_power_estimate_enabled"])
        self.assertEqual(
            updated["settings"]["gpu_power_estimate_names"],
            ["Vendor GPU"],
        )
        self.assertEqual(
            updated["settings"]["model_container_runtime"],
            "sudo -n docker",
        )
        self.assertEqual(updated["settings"]["database_timeout_seconds"], 2.75)
        self.assertEqual(self.application.db.timeout_seconds, 2.75)

        status, history = self.request("/api/history/cluster?minutes=60")
        self.assertEqual(status, 200)
        self.assertEqual(history["minutes"], 30)

        invalid_payloads = (
            {"unknown_setting": True},
            {"cpu_warning": 0},
            {"ui_history_ranges": []},
            {"ui_timezone": "Invalid/Timezone"},
            {"model_scheme": "ftp"},
            {"ssh_bin": "ssh 'unterminated"},
            {"gpu_query_command": "nvidia-smi 'unterminated"},
            {"ssh_remote_python": "python3 'unterminated"},
            {"model_container_runtime": "docker 'unterminated"},
        )
        for invalid in invalid_payloads:
            status, error = self.request("/api/settings", "PATCH", invalid)
            self.assertEqual(status, 400)
            self.assertIn("error", error)

        status, disabled = self.request(
            "/api/settings",
            "PATCH",
            {"gpu_query_command": ""},
        )
        self.assertEqual(status, 200)
        self.assertEqual(disabled["settings"]["gpu_query_command"], "")

        status, audit = self.request("/api/audit")
        self.assertEqual(status, 200)
        serialized = json.dumps(updated, ensure_ascii=False) + json.dumps(
            audit, ensure_ascii=False
        )
        self.assertNotIn("ssh_password", serialized)

    def test_long_history_ranges_extend_retention(self) -> None:
        self.login()
        status, payload = self.request("/api/settings")
        self.assertEqual(status, 200)
        self.assertIn(10080, payload["settings"]["ui_history_ranges"])
        self.assertGreaterEqual(payload["settings"]["history_retention_hours"], 168)
        stored = self.application.db.get_settings()
        self.assertGreaterEqual(stored["history_retention_hours"], 168)

    def test_model_repository_settings_and_empty_tasks(self) -> None:
        self.login()
        status, payload = self.request("/api/model/repository/settings")
        self.assertEqual(status, 200)
        self.assertIn("huggingface", [item["key"] for item in payload["sources"]])
        self.assertIn("allowed_roots", payload["settings"])

        status, updated = self.request(
            "/api/model/repository/settings",
            "PATCH",
            {
                "hf_endpoint": "https://hf-mirror.com",
                "allowed_roots": ["/models"],
                "scan_roots": ["/models"],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["settings"]["hf_endpoint"], "https://hf-mirror.com")
        self.assertEqual(updated["settings"]["allowed_roots"], ["/models"])

        status, tasks = self.request("/api/model/repository/tasks")
        self.assertEqual(status, 200)
        self.assertEqual(tasks["tasks"], [])

        status, note = self.request(
            "/api/model/repository/notes",
            "PATCH",
            {
                "target_host": "192.0.2.10",
                "path": "/models/demo",
                "note": "production",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(note["note"], "production")
        self.assertEqual(
            self.application.db.get_settings()["model_repository_notes"][
                "192.0.2.10:/models/demo"
            ]["note"],
            "production",
        )

    def test_model_repository_scan_cache_survives_settings_save(self) -> None:
        self.login()
        cache = {
            "host": "192.0.2.14",
            "port": 22,
            "user": "spark",
            "roots": ["/models"],
            "models": [{"name": "cached-model", "path": "/models/cached-model"}],
            "storage": [
                {
                    "root": "/models",
                    "total": 1000,
                    "used": 250,
                    "free": 750,
                    "exists": True,
                }
            ],
            "generated_at": 1765756800,
        }
        self.application.db.update_settings(
            {"model_repository_local_cache": cache}
        )

        status, updated = self.request(
            "/api/model/repository/settings",
            "PATCH",
            {
                "default_host": "192.0.2.14",
                "default_port": 22,
                "default_user": "spark",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["settings"]["default_host"], "192.0.2.14")

        status, payload = self.request("/api/model/repository/settings")
        self.assertEqual(status, 200)
        self.assertEqual(payload["local_scan"]["generated_at"], 1765756800)
        self.assertEqual(payload["local_scan"]["models"][0]["name"], "cached-model")
        self.assertEqual(payload["local_scan"]["storage"][0]["root"], "/models")

        with patch.object(
            self.application.model_repository,
            "storage",
            return_value={
                "host": "192.0.2.14",
                "roots": ["/models"],
                "storage": [
                    {
                        "root": "/models",
                        "total": 2000,
                        "used": 500,
                        "free": 1500,
                        "exists": True,
                    }
                ],
                "generated_at": 1765756900,
            },
        ) as storage:
            status, live = self.request(
                "/api/model/repository/storage?host=192.0.2.14&port=22&user=spark"
            )
            self.assertEqual(status, 200)
            self.assertEqual(live["host"], "192.0.2.14")
            self.assertEqual(live["storage"][0]["used"], 500)
            storage.assert_called_once_with("192.0.2.14", 22, "spark")


class ModelAIGCValidationTests(unittest.TestCase):
    def setUp(self):
        self.aigc = ModelAIGC()

    def test_normalizes_custom_api_endpoint(self):
        self.assertEqual(
            self.aigc.normalize_endpoint("http://192.0.2.50:8000"),
            "http://192.0.2.50:8000/v1",
        )
        self.assertEqual(
            self.aigc.normalize_endpoint(
                "https://images.example.test/v1/images/generations"
            ),
            "https://images.example.test/v1",
        )
        for value in (
            "",
            "ftp://images.example.test",
            "http://user:pass@images.example.test/v1",
        ):
            with self.assertRaises(AigcError):
                self.aigc.normalize_endpoint(value)

    def test_generates_with_custom_url_and_key(self):
        png = b"\x89PNG\r\n\x1a\n" + b"test-image"
        encoded = base64.b64encode(png).decode()

        class FakeResponse:
            def read(self, _limit):
                return json.dumps(
                    {"created": 1, "data": [{"b64_json": encoded}]}
                ).encode()

            def close(self):
                return None

        with patch(
            "app.model_aigc.urllib.request.urlopen",
            return_value=FakeResponse(),
        ) as urlopen:
            result = self.aigc.generate(
                {
                    "endpoint": "http://192.0.2.50:8000/v1",
                    "prompt": "a glass server room",
                    "size": "1024x1024",
                    "n": 1,
                },
                api_key="custom-image-key",
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://192.0.2.50:8000/v1/images/generations")
        self.assertEqual(request.get_header("Authorization"), "Bearer custom-image-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["prompt"], "a glass server room")
        self.assertEqual(payload["response_format"], "b64_json")
        self.assertEqual(result["images"][0]["mime_type"], "image/png")
        self.assertEqual(result["endpoint"], "http://192.0.2.50:8000/v1")

    def test_rejects_invalid_image_parameters(self):
        with self.assertRaises(AigcError):
            self.aigc._build_payload({"prompt": ""})
        with self.assertRaises(AigcError):
            self.aigc._build_payload({"prompt": "x", "size": "4096x4096"})
        with self.assertRaises(AigcError):
            self.aigc._build_payload({"prompt": "x", "n": 9})

    def test_image_edit_uses_multipart_endpoint(self):
        png = b"\x89PNG\r\n\x1a\n" + b"reference"
        encoded = base64.b64encode(png).decode()
        result_png = base64.b64encode(
            b"\x89PNG\r\n\x1a\n" + b"result"
        ).decode()

        class FakeResponse:
            def read(self, _limit):
                return json.dumps(
                    {"created": 1, "data": [{"b64_json": result_png}]}
                ).encode()

            def close(self):
                return None

        with patch(
            "app.model_aigc.urllib.request.urlopen",
            return_value=FakeResponse(),
        ) as urlopen:
            result = self.aigc.generate_edit(
                {
                    "endpoint": "http://192.0.2.50:8000/v1",
                    "prompt": "Convert to watercolor",
                    "size": "1024x1024",
                    "n": 1,
                    "images": [
                        {
                            "name": "reference.png",
                            "data_url": f"data:image/png;base64,{encoded}",
                        }
                    ],
                },
                api_key="custom-edit-key",
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://192.0.2.50:8000/v1/images/edits",
        )
        self.assertTrue(
            request.get_header("Content-type").startswith(
                "multipart/form-data; boundary="
            )
        )
        self.assertIn(b'name="image"', request.data)
        self.assertIn(b"Convert to watercolor", request.data)
        self.assertEqual(result["mode"], "edit")
        self.assertEqual(result["reference_count"], 1)


class ModelChatValidationTests(unittest.TestCase):
    """Input validation for the chat playground proxy."""

    def setUp(self):
        self.chat = ModelChat.__new__(ModelChat)
        self.chat._lock = threading.Lock()
        self.chat._key_cache = (0.0, "")

    def test_rejects_empty_messages(self):
        from app.model_chat import ChatError

        with self.assertRaises(ChatError):
            self.chat.chat({"messages": []})
        with self.assertRaises(ChatError):
            self.chat.chat({})

    def test_rejects_messages_without_valid_role(self):
        from app.model_chat import ChatError

        with self.assertRaises(ChatError):
            self.chat.chat({"messages": [{"role": "tool", "content": "x"}]})
        with self.assertRaises(ChatError):
            self.chat.chat({"messages": [{"role": "user", "content": ""}]})

    def test_session_manual_key_bypasses_container_key_only_explicitly(self):
        key = "sk-session-only-test-key"
        with patch.object(
            self.chat,
            "_read_container_key",
            return_value="container-key",
        ) as read_container:
            self.assertEqual(self.chat._api_key(key), key)
            read_container.assert_not_called()

        with self.assertRaises(ChatError):
            self.chat._api_key("short")

    def test_endpoint_probes_ports_and_skips_closed_service(self):
        self.chat.config = SimpleNamespace(
            current=lambda: SimpleNamespace(
                model_ports=(8888, 8000),
                model_scheme="http",
                model_health_path="/health",
            )
        )
        self.chat.control = SimpleNamespace(
            _head=lambda: {"host": "192.0.2.50"}
        )
        self.chat._endpoint_lock = threading.Lock()
        self.chat._endpoint_cache = (0.0, "", (), 0)

        with patch.object(
            self.chat,
            "_endpoint_ready",
            side_effect=lambda host, port: port == 8000,
        ):
            self.assertEqual(self.chat._endpoint(), ("192.0.2.50", 8000))

    def test_request_allows_models_probe_without_container_key(self):
        self.chat.config = SimpleNamespace(
            current=lambda: SimpleNamespace(model_scheme="http")
        )
        with (
            patch.object(
                self.chat,
                "_endpoint",
                return_value=("192.0.2.50", 8000),
            ),
            patch.object(
                self.chat,
                "_api_key",
                side_effect=ChatError("container key missing"),
            ),
            patch("app.model_chat.urllib.request.urlopen") as urlopen,
        ):
            self.chat._request("/v1/models")

        request = urlopen.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))

    def test_chat_forwards_session_key_to_request(self):
        key = "sk-session-only-test-key"

        class FakeResponse:
            def __iter__(self):
                yield (
                    b'data: {"choices":[{"delta":{"content":"OK"},'
                    b'"finish_reason":"stop"}],"usage":{"prompt_tokens":1,'
                    b'"completion_tokens":1}}\n\n'
                )
                yield b"data: [DONE]\n\n"

            def close(self):
                return None

        with patch.object(
            self.chat,
            "_request",
            return_value=FakeResponse(),
        ) as request:
            result = self.chat.chat(
                {"messages": [{"role": "user", "content": "hello"}]},
                api_key=key,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "OK")
        self.assertEqual(request.call_args.kwargs["api_key"], key)


class ModelControlParsingTests(unittest.TestCase):
    """Parsing and validation for HEAD model_* service control."""

    def setUp(self):
        from app.model_control import ModelControl

        self.control = ModelControl.__new__(ModelControl)

    def test_parse_units(self):
        raw = (
            "UNIT:model_a.service\n"
            "ActiveState=active\nSubState=running\n"
            "UnitFileState=enabled\nDescription=A model\nEND_UNIT\n"
            "UNIT:model_b.service\n"
            "ActiveState=inactive\nSubState=dead\n"
            "UnitFileState=disabled\nDescription=B model\nEND_UNIT\n"
        )
        units = self.control._parse_units(raw)
        self.assertEqual(
            [unit["unit"] for unit in units],
            ["model_a.service", "model_b.service"],
        )
        self.assertTrue(units[0]["active"])
        self.assertFalse(units[1]["active"])
        self.assertEqual(units[0]["description"], "A model")
        self.assertEqual(units[0]["name"], "model_a")

    def test_parse_units_empty(self):
        self.assertEqual(self.control._parse_units("NO_UNITS"), [])

    def test_parse_guards_keeps_every_entry(self):
        # The remote script emits END_GUARD so consecutive records never merge.
        raw = (
            "GUARD:model-glm53-guard.service\nActiveState=active\nSubState=running\nEND_GUARD\n"
            "GUARD:spark-ds41f-guard.service\nActiveState=inactive\nSubState=dead\nEND_GUARD\n"
        )
        guards = self.control._parse_guards(raw)
        self.assertEqual(
            [guard["unit"] for guard in guards],
            ["model-glm53-guard.service", "spark-ds41f-guard.service"],
        )
        self.assertEqual(guards[0]["active_state"], "active")

    def test_parse_guards_without_end_marker(self):
        raw = "GUARD:model-glm53-guard.service\nActiveState=active\nSubState=running\nGUARD:spark-ds41f-guard.service\nActiveState=inactive\nSubState=dead\n"
        guards = self.control._parse_guards(raw)
        self.assertEqual(len(guards), 2)

    def test_validate_unit_rejects_injection(self):
        from app.model_control import ModelControlError

        for bad in ("rm -rf /", "model_x.service; reboot", "../model_x.service", ""):
            with self.assertRaises(ModelControlError):
                self.control._validate_unit(bad)
        self.assertEqual(
            self.control._validate_unit("model_glm53.service"),
            "model_glm53.service",
        )

    def test_related_guards_match_by_model_token(self):
        guards = [
            {"unit": "model-glm53-guard.service"},
            {"unit": "spark-ds41f-guard.service"},
        ]
        self.assertEqual(
            self.control._related_guards("model_glm53.service", guards),
            ["model-glm53-guard.service"],
        )

    def test_list_script_separates_ports_with_spaces(self):
        from types import SimpleNamespace

        class _Runtime:
            def current(self):
                return SimpleNamespace(model_ports=[8888, 8000])

        self.control.config = _Runtime()
        script = self.control._list_script()
        self.assertIn("for p in 8888 8000; do", script)
        self.assertNotIn("8888,8000", script)

    def test_parse_duration_usec(self):
        from app.model_control import _parse_duration_usec

        self.assertEqual(_parse_duration_usec("3000s"), 3000)
        self.assertEqual(_parse_duration_usec("50min"), 3000)
        self.assertEqual(_parse_duration_usec("1h 30min"), 5400)
        self.assertIsNone(_parse_duration_usec(""))
        self.assertIsNone(_parse_duration_usec("infinity"))

    def test_parse_timestamp(self):
        from app.model_control import _parse_timestamp

        self.assertIsNotNone(_parse_timestamp("Tue 2026-11-24 16:01:23 CST"))
        self.assertIsNone(_parse_timestamp(""))
        self.assertIsNone(_parse_timestamp("n/a"))

    def _classify(self, **overrides):
        service = {
            "unit": "model_demo.service",
            "Description": "Demo model service",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "disabled",
            "Result": "success",
            "ExecMainStatus": "0",
            "ExecMainStartTimestamp": "Tue 2026-11-24 16:00:00 CST",
            "ExecMainExitTimestamp": "",
            "TimeoutStartUSec": "3000s",
        }
        service.update(overrides)
        now = service.pop("__now__", 1795510000.0)
        return self.control._classify(
            service, now, service.pop("__containers__", []), service.pop("__health__", {}), [8888]
        )

    def test_classify_starting_with_progress(self):
        from app.model_control import _parse_timestamp

        start = _parse_timestamp("Tue 2026-11-24 16:00:00 CST")
        out = self._classify(
            ActiveState="activating",
            SubState="start",
            __now__=start + 600,
        )
        self.assertEqual(out["phase"], "starting")
        self.assertEqual(out["phase_label"], "启动中")
        self.assertAlmostEqual(out["progress"], 20.0, places=1)
        self.assertEqual(out["elapsed_seconds"], 600)
        self.assertEqual(out["timeout_seconds"], 3000)

    def test_classify_ready_needs_health(self):
        out = self._classify(
            ActiveState="active",
            SubState="exited",
            __containers__=["demo|running"],
            __health__={8888: 200},
        )
        self.assertEqual(out["phase"], "ready")
        self.assertEqual(out["healthy_port"], 8888)

    def test_classify_activating_with_health_is_ready(self):
        out = self._classify(
            ActiveState="activating",
            SubState="start",
            __containers__=["spark-ds41f|running"],
            __health__={8888: 200},
        )
        self.assertEqual(out["phase"], "ready")
        self.assertEqual(out["healthy_port"], 8888)

    def test_classify_activating_with_container_is_warming(self):
        out = self._classify(
            ActiveState="activating",
            SubState="start",
            __containers__=["spark-ds41f|running"],
            __health__={8888: 503},
        )
        self.assertEqual(out["phase"], "warming")
        self.assertIn("\u7b49\u5f85 /health", out["phase_detail"])

    def test_classify_warming_when_container_up_without_health(self):
        out = self._classify(
            ActiveState="active",
            SubState="exited",
            __containers__=["demo|running"],
            __health__={8888: 503},
        )
        self.assertEqual(out["phase"], "warming")
        self.assertIn("等待 /health", out["phase_detail"])

    def test_classify_failed_exit_code(self):
        out = self._classify(
            ActiveState="failed",
            SubState="failed",
            Result="exit-code",
            ExecMainStatus="137",
        )
        self.assertEqual(out["phase"], "failed")
        self.assertIn("退出码 137", out["phase_detail"])

    def test_classify_stopped(self):
        out = self._classify()
        self.assertEqual(out["phase"], "stopped")
        self.assertEqual(out["phase_label"], "已停止")

    def test_related_guards_match_by_unit_dependency(self):
        # v41f and ds41f-guard share no name token; the unit's Before= does.
        guards = [
            {"unit": "model-glm53-guard.service"},
            {"unit": "spark-ds41f-guard.service"},
        ]
        self.assertEqual(
            self.control._related_guards(
                "model_v41f.service", guards, ["spark-ds41f-guard.service"]
            ),
            ["spark-ds41f-guard.service"],
        )


if __name__ == "__main__":
    unittest.main()
