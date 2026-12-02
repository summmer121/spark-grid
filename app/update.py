from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import __version__


GITHUB_REPO_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?/?$"
)
GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
REMOTE_REF = "refs/spark-grid-update/remote"
PREVIOUS_REF = "refs/spark-grid-update/previous"


class UpdateError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def normalize_repo_url(value: str | None) -> str:
    raw = str(value or "").strip()
    parsed = urlparse(raw)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username
        or parsed.password
        or parsed.port
        or parsed.query
        or parsed.fragment
        or not GITHUB_REPO_RE.fullmatch(parsed.path)
    ):
        raise UpdateError("在线更新地址必须是公开的 GitHub HTTPS 仓库地址", 400)
    path = parsed.path.rstrip("/")
    if not path.endswith(".git"):
        path += ".git"
    return f"https://github.com{path}"


def normalize_branch(value: str | None) -> str:
    branch = str(value or "main").strip()
    if not GIT_BRANCH_RE.fullmatch(branch) or ".." in branch:
        raise UpdateError("在线更新分支名称无效", 400)
    return branch


def changed_paths_require_restart(paths: list[str]) -> bool:
    non_runtime_prefixes = (
        "app/static/",
        "tests/",
        ".github/",
        "docs/",
    )
    non_runtime_files = {
        "README.md",
        "LICENSE",
        "SECURITY.md",
        "CONTRIBUTING.md",
        ".gitignore",
        ".gitattributes",
    }
    return any(
        path
        and path not in non_runtime_files
        and not path.startswith(non_runtime_prefixes)
        for path in paths
    )


class UpdateManager:
    def __init__(self, settings):
        self.root_dir = Path(settings.root_dir)
        self.data_dir = Path(settings.data_dir)
        self.state_path = self.data_dir / "update-state.json"
        self.git_bin = str(getattr(settings, "git_bin", "git") or "git").strip()
        self.timeout = max(
            10.0, float(getattr(settings, "update_timeout_seconds", 120))
        )
        self.auto_restart = bool(
            getattr(settings, "update_auto_restart", True)
        )
        self.enabled = bool(getattr(settings, "update_enabled", True))
        self.config_error = ""
        try:
            self.repo_url = normalize_repo_url(
                getattr(
                    settings,
                    "update_repo_url",
                    "https://github.com/summmer121/spark-grid.git",
                )
            )
            self.branch = normalize_branch(
                getattr(settings, "update_branch", "main")
            )
        except UpdateError as exc:
            self.repo_url = ""
            self.branch = "main"
            self.enabled = False
            self.config_error = str(exc)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        try:
            self.current_commit = self._read_commit()
        except UpdateError as exc:
            self.current_commit = ""
            self.enabled = False
            self.config_error = str(exc)
        self._state = self._load_state()
        self._finish_interrupted_restart()

    def _default_state(self) -> dict[str, Any]:
        return {
            "last_checked_at": 0,
            "remote_commit": "",
            "update_available": False,
            "fast_forward": False,
            "check_error": "",
            "task": {
                "status": "idle",
                "phase": "空闲",
                "message": "",
                "started_at": 0,
                "finished_at": 0,
                "changed_files": [],
                "restart_required": False,
                "restart_completed": False,
            },
        }

    def _load_state(self) -> dict[str, Any]:
        state = self._default_state()
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return state
        if not isinstance(loaded, dict):
            return state
        for key, value in loaded.items():
            if key in state and isinstance(value, dict) and isinstance(state[key], dict):
                state[key].update(value)
            elif key in state:
                state[key] = value
        return state

    def _persist(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(self.state_path)

    def _finish_interrupted_restart(self) -> None:
        task = self._state.get("task") or {}
        if task.get("status") != "restarting":
            return
        task.update(
            {
                "status": "succeeded",
                "phase": "更新完成",
                "message": "新版本已启动并生效",
                "finished_at": int(time.time()),
                "restart_completed": True,
            }
        )
        self._persist()

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ)
        environment["GIT_TERMINAL_PROMPT"] = "0"
        try:
            return subprocess.run(
                [self.git_bin, "-C", str(self.root_dir), *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise UpdateError("找不到 git 命令，无法执行在线更新", 503) from exc
        except subprocess.TimeoutExpired as exc:
            raise UpdateError("GitHub 操作超时，请稍后重试", 504) from exc
        except OSError as exc:
            raise UpdateError(f"无法执行 Git 操作: {exc}", 503) from exc

    def _git(self, args: list[str], allow_failure: bool = False) -> str:
        result = self._run(args)
        if result.returncode != 0 and not allow_failure:
            detail = (result.stderr or result.stdout or "git 操作失败").strip()
            if len(detail) > 500:
                detail = detail[-500:]
            raise UpdateError(detail, 502)
        return (result.stdout or "").strip() if result.returncode == 0 else ""

    def _read_commit(self) -> str:
        if not self.root_dir.exists():
            return ""
        return self._git(["rev-parse", "HEAD"], allow_failure=True)

    def _tracked_dirty(self) -> bool:
        output = self._git(
            ["status", "--porcelain", "--untracked-files=no"],
            allow_failure=True,
        )
        return bool(output)

    def _fetch_remote(self) -> str:
        self._git(
            [
                "fetch",
                "--quiet",
                "--no-tags",
                self.repo_url,
                f"+refs/heads/{self.branch}:{REMOTE_REF}",
            ]
        )
        return self._git(["rev-parse", REMOTE_REF])

    def _is_ancestor(self, older: str, newer: str) -> bool:
        result = self._run(["merge-base", "--is-ancestor", older, newer])
        return result.returncode == 0

    def _status_unlocked(self) -> dict[str, Any]:
        if not self.current_commit:
            try:
                self.current_commit = self._read_commit()
            except UpdateError as exc:
                self.config_error = str(exc)
                self.enabled = False
        try:
            dirty = self._tracked_dirty() if self.current_commit else True
        except UpdateError as exc:
            dirty = True
            self.config_error = str(exc)
            self.enabled = False
        task = deepcopy(self._state.get("task") or {})
        running = task.get("status") in {"running", "restarting"}
        blocked_reason = ""
        if not self.enabled:
            blocked_reason = self.config_error or "在线更新未启用"
        elif not self.current_commit:
            blocked_reason = "当前目录不是可识别的 Git 工作区"
        elif dirty:
            blocked_reason = "工作区存在未提交的受版本控制修改"
        elif running:
            blocked_reason = "已有在线更新任务正在执行"
        return {
            "enabled": self.enabled,
            "version": __version__,
            "commit": self.current_commit,
            "commit_short": self.current_commit[:12],
            "branch": self.branch,
            "repo_url": self.repo_url,
            "remote_commit": self._state.get("remote_commit") or "",
            "remote_commit_short": str(
                self._state.get("remote_commit") or ""
            )[:12],
            "update_available": bool(self._state.get("update_available")),
            "fast_forward": bool(self._state.get("fast_forward")),
            "last_checked_at": int(self._state.get("last_checked_at") or 0),
            "check_error": str(self._state.get("check_error") or ""),
            "dirty": dirty,
            "can_update": not blocked_reason
            and bool(self._state.get("update_available")),
            "blocked_reason": blocked_reason,
            "task": task,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_unlocked()

    def check(self) -> dict[str, Any]:
        with self._lock:
            if not self.enabled:
                raise UpdateError(self.config_error or "在线更新未启用")
            task = self._state.get("task") or {}
            if task.get("status") in {"running", "restarting"}:
                raise UpdateError("已有在线更新任务正在执行")
            current = self._read_commit()
            if not current:
                raise UpdateError("当前目录不是可识别的 Git 工作区")
            if self._tracked_dirty():
                raise UpdateError("工作区存在未提交的受版本控制修改")
            try:
                remote = self._fetch_remote()
                self.current_commit = current
                self._state.update(
                    {
                        "last_checked_at": int(time.time()),
                        "remote_commit": remote,
                        "update_available": current != remote,
                        "fast_forward": current != remote
                        and self._is_ancestor(current, remote),
                        "check_error": "",
                    }
                )
            except UpdateError as exc:
                self._state["check_error"] = str(exc)
                self._state["last_checked_at"] = int(time.time())
                self._persist()
                raise
            self._persist()
            return self._status_unlocked()

    def start_apply(self) -> dict[str, Any]:
        with self._lock:
            if not self.enabled:
                raise UpdateError(self.config_error or "在线更新未启用")
            if self._thread and self._thread.is_alive():
                raise UpdateError("已有在线更新任务正在执行")
            if not self._read_commit():
                raise UpdateError("当前目录不是可识别的 Git 工作区")
            if self._tracked_dirty():
                raise UpdateError("工作区存在未提交的受版本控制修改")
            now = int(time.time())
            self._state["task"] = {
                "status": "running",
                "phase": "准备更新",
                "message": "正在连接 GitHub",
                "started_at": now,
                "finished_at": 0,
                "changed_files": [],
                "restart_required": False,
                "restart_completed": False,
            }
            self._persist()
            self._thread = threading.Thread(
                target=self._apply_worker,
                name="spark-grid-update",
                daemon=True,
            )
            self._thread.start()
            return self._status_unlocked()

    def _set_task(self, **values: Any) -> None:
        with self._lock:
            task = self._state.setdefault("task", {})
            task.update(values)
            self._persist()

    def _version_from_head(self) -> str:
        content = self._git(
            ["show", "HEAD:app/__init__.py"],
            allow_failure=True,
        )
        match = re.search(
            r'^__version__\s*=\s*["\']([^"\']+)["\']',
            content,
            flags=re.MULTILINE,
        )
        return match.group(1) if match else ""

    def _apply_worker(self) -> None:
        try:
            self._set_task(phase="检查工作区", message="正在校验本地版本")
            current = self._read_commit()
            if self._tracked_dirty():
                raise UpdateError("工作区存在未提交的受版本控制修改")
            self._set_task(phase="拉取 GitHub", message="正在获取最新提交")
            remote = self._fetch_remote()
            if current == remote:
                self._state.update(
                    {
                        "last_checked_at": int(time.time()),
                        "remote_commit": remote,
                        "update_available": False,
                        "fast_forward": False,
                        "check_error": "",
                    }
                )
                self._set_task(
                    status="up_to_date",
                    phase="已是最新",
                    message="当前已经是最新版本",
                    finished_at=int(time.time()),
                    changed_files=[],
                    restart_required=False,
                )
                return
            if not self._is_ancestor(current, remote):
                raise UpdateError("本地与远端提交已分叉，不能自动快进更新")
            changed_output = self._git(
                ["diff", "--name-only", current, remote]
            )
            changed_files = [
                line.strip() for line in changed_output.splitlines() if line.strip()
            ]
            if "requirements.txt" in changed_files:
                raise UpdateError(
                    "新版本修改了 requirements.txt，请先手动同步 Python 依赖"
                )
            restart_required = changed_paths_require_restart(changed_files)
            self._set_task(
                phase="应用更新",
                message="正在快进到 GitHub 最新提交",
            )
            self._git(["update-ref", PREVIOUS_REF, current])
            self._git(["merge", "--ff-only", REMOTE_REF])
            new_commit = self._read_commit()
            new_version = self._version_from_head()
            self.current_commit = new_commit
            self._state.update(
                {
                    "last_checked_at": int(time.time()),
                    "remote_commit": new_commit,
                    "update_available": False,
                    "fast_forward": False,
                    "check_error": "",
                }
            )
            task_status = (
                "restarting"
                if restart_required and self.auto_restart
                else "succeeded"
            )
            self._set_task(
                status=task_status,
                phase="等待服务重启"
                if task_status == "restarting"
                else "更新完成",
                message=(
                    "代码已更新，服务将在数秒内自动重启"
                    if task_status == "restarting"
                    else "更新已应用"
                ),
                finished_at=int(time.time()),
                previous_commit=current,
                current_commit=new_commit,
                new_version=new_version,
                changed_files=changed_files,
                restart_required=restart_required,
                restart_completed=not restart_required,
            )
            if task_status == "restarting":
                timer = threading.Timer(2.0, self._restart_process)
                timer.daemon = True
                timer.start()
        except Exception as exc:
            message = str(exc) or "在线更新失败"
            if len(message) > 800:
                message = message[-800:]
            self._set_task(
                status="failed",
                phase="更新失败",
                message=message,
                finished_at=int(time.time()),
                restart_required=False,
            )

    @staticmethod
    def _restart_process() -> None:
        os._exit(0)
