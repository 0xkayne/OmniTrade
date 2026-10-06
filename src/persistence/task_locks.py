"""Per-task exclusion for durable business progress, separate from order locks."""

import fcntl
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path


class TaskLockMixin:
    @asynccontextmanager
    async def task_lock(self, owner: str, task_id: str):
        """Reject a second active runner for the same database and task identity."""
        if not owner or not task_id:
            raise ValueError("Task locking requires owner and task_id")
        active = getattr(self, "_active_task_locks", None)
        if active is None:
            active = self._active_task_locks = set()
        identity = (owner, task_id)
        if identity in active:
            raise RuntimeError(f"Task {owner}/{task_id} is already running")
        active.add(identity)
        handle = None
        try:
            if self._sqlite_path != Path(":memory:"):
                digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                database = self._sqlite_path.resolve()
                path = database.with_name(f"{database.name}.task-{digest}.lock")
                handle = path.open("a")
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError(f"Task {owner}/{task_id} is already running") from exc
            yield
        finally:
            if handle is not None:
                handle.close()
            active.remove(identity)
