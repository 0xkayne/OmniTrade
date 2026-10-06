"""Task-safe access to one SQLite connection and explicit atomic transactions."""

import asyncio
from contextlib import asynccontextmanager
from functools import wraps


def serialized_store_operation(method):
    """Keep one coroutine's connection operations together, allowing nested calls."""

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self._store_operation():
            return await method(self, *args, **kwargs)

    return wrapped


class StoreTransactionMixin:
    @asynccontextmanager
    async def _store_operation(self):
        if getattr(self, "_operation_owner", None) is asyncio.current_task():
            yield
            return
        if not hasattr(self, "_operation_lock"):
            self._operation_lock = asyncio.Lock()
        async with self._operation_lock:
            self._operation_owner = asyncio.current_task()
            try:
                yield
            except BaseException:
                if self._db is not None:
                    await self._db.rollback()
                raise
            finally:
                self._operation_owner = None

    async def _commit(self) -> None:
        if not getattr(self, "_transaction_depth", 0):
            await self._db.commit()

    @asynccontextmanager
    async def transaction(self):
        """Serialize read/modify/write across tasks and database connections.

        Public store operations defer their commits until this scope succeeds.
        Nested scopes use savepoints, so an inner failure cannot publish partial
        changes even when the outer caller handles that failure.
        """
        async with self._store_operation():
            if self._db is None:
                raise RuntimeError("Store not initialized. Call initialize() first.")
            depth = getattr(self, "_transaction_depth", 0)
            savepoint = f"omnitrade_transaction_{depth}"
            await self._db.execute(f"SAVEPOINT {savepoint}" if depth else "BEGIN IMMEDIATE")
            self._transaction_depth = depth + 1
            try:
                yield
            except BaseException:
                if depth:
                    await self._db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    await self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    await self._db.rollback()
                raise
            else:
                if depth:
                    await self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    await self._db.commit()
            finally:
                self._transaction_depth = depth
