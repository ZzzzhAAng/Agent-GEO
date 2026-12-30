"""本机项目检查点，保存冻结计划、审计和分阶段产物，凭据只保存引用。"""
from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
import os
import re
import tempfile
from pathlib import Path
from threading import RLock

from .contracts import TaskDocument


_SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class LocalFileStore:
    """任务和发布历史共用的本地文件锁及原子替换。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()

    def _path(self, task_id: str) -> Path:
        if not _SAFE_TASK_ID.fullmatch(task_id):
            raise ValueError("task_id 只能包含字母、数字、点、下划线和连字符")
        return self.root / f"{task_id}.json"

    @contextmanager
    def transaction(self, task_id: str):
        """锁覆盖读、校验和原子替换，跨实例和本机进程串行化同一任务。"""
        path = self._path(task_id).with_suffix(".lock")
        with self._lock, path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _write(self, path: Path, payload: str) -> None:
        with self._lock:
            handle = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.root,
                prefix=path.name + ".",
                suffix=".tmp",
                delete=False,
            )
            temporary = Path(handle.name)
            try:
                with handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                if temporary.exists():
                    temporary.unlink()


class ProjectTaskStore(LocalFileStore):
    def exists(self, task_id: str) -> bool:
        return self._path(task_id).is_file()

    def load(self, task_id: str) -> TaskDocument:
        path = self._path(task_id)
        if not path.is_file():
            raise KeyError(f"未知任务：{task_id}")
        return TaskDocument.model_validate_json(
            path.read_text(encoding="utf-8")
        )

    def save(self, document: TaskDocument) -> None:
        path = self._path(document.task.task_id)
        payload = json.dumps(
            document.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n"
        self._write(path, payload)
