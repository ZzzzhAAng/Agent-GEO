"""按项目和实体隔离沙箱发布记录，保留历史键名、JSON 格式和事务范围。"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from pydantic import TypeAdapter

from agentgeo.core import sha256_text

from .approval import ApprovalService
from .release import ReleaseRecord, ReleaseService
from .store import LocalFileStore, ProjectTaskStore


_HISTORY = TypeAdapter(tuple[ReleaseRecord, ...])


class SandboxReleaseStore(LocalFileStore):
    def __init__(self, store: ProjectTaskStore):
        super().__init__(store.root / "_sandbox")

    @contextmanager
    def releases(
        self, project_id: str, entity_id: str, approvals: ApprovalService, *,
        allowed_publishers: frozenset[str], live_probe: Callable[[str], bool] | None = None,
        initial_version_hash: str | None = None,
    ) -> Iterator[ReleaseService]:
        key = sha256_text(json.dumps([project_id, entity_id]))
        path = self._path(key)
        with self.transaction(key):
            history = _HISTORY.validate_json(path.read_bytes()) if path.exists() else ()
            service = ReleaseService(
                approvals=approvals, allowed_publishers=allowed_publishers,
                live_probe=live_probe, history=history, initial_version_hash=initial_version_hash,
            )
            try:
                yield service
            finally:
                # 发布或回滚已发生时，即使后续探测异常，也须保留指针供下次复核。
                records = service.releases()
                if records != history:
                    self._write(path, _HISTORY.dump_json(records).decode("utf-8"))
