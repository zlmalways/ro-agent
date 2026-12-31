"""Deployment ownership and scheduler lifecycle."""

import asyncio
import os
from pathlib import Path
import stat
import logging
from uuid import uuid4

import asyncpg
from robot_agent.domain.models import DependencyUnavailable, PreflightBlocked
from robot_agent.adapters.postgres import is_storage_connection_error


_OWNERSHIP_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, asyncpg.InternalClientError)


def _lock_file_stat(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("expected a regular deployment lock file")
    return info


def _open_lock_file(path):
    # Never truncate a persistent lock or create a missing target through a link.
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        _lock_file_stat(path)
        fd = os.open(path, flags)
    return os.fdopen(fd, "r+b", buffering=0)


def _lock_exclusive(file):
    if os.name == "nt":
        import msvcrt
        # A byte-range lock can extend beyond EOF, including on a new empty file.
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    elif os.name == "posix":
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise OSError("native deployment file locking is unavailable")


class RuntimeOwnership:
    def __init__(self, *, dsn, deployment_id, host_id, lock_path, advisory_key, schema="public"):
        self.dsn = dsn
        self.deployment_id = deployment_id
        self.host_id = host_id
        self.lock_path = lock_path
        self.advisory_key = advisory_key
        self.schema = schema
        self.run_id = str(uuid4())
        self.connection = None
        self.file = None
        self.disabled = False
        self.attempted = False
        self.query_lock = asyncio.Lock()

    async def acquire(self):
        async with self.query_lock:
            return await self._acquire_unlocked()

    async def _acquire_unlocked(self):
        if self.attempted or self.disabled:
            return False
        self.attempted = True
        target = Path(self.lock_path)
        if not target.is_absolute() or not target.parent.is_dir():
            self.disabled = True
            return False
        try:
            self.file = _open_lock_file(target)
            _lock_exclusive(self.file)
            if not os.path.samestat(os.fstat(self.file.fileno()), _lock_file_stat(target)):
                raise OSError("deployment lock file was replaced")
            self.connection = await asyncpg.connect(self.dsn, server_settings={"search_path": self.schema})
            if not await self.connection.fetchval("SELECT pg_try_advisory_lock($1::bigint)", self.advisory_key):
                await self._close_unlocked()
                return False
            async with self.connection.transaction():
                prior_host = await self.connection.fetchval("SELECT owner_host_id FROM ra_runtime_owner WHERE deployment_id=$1 FOR UPDATE",
                                                           self.deployment_id)
                if prior_host is not None and prior_host != self.host_id:
                    raise PermissionError("deployment belongs to another approved host")
                await self.connection.execute("""INSERT INTO ra_runtime_owner
                    (deployment_id,owner_host_id,owner_run_id,state) VALUES ($1,$2,$3,'RECOVERING')
                    ON CONFLICT (deployment_id) DO UPDATE SET owner_run_id=EXCLUDED.owner_run_id,
                    state='RECOVERING',started_at=clock_timestamp()""", self.deployment_id, self.host_id, self.run_id)
            self.connection.add_termination_listener(lambda connection: self._disable())
            return True
        except _OWNERSHIP_ERRORS:
            await self._close_unlocked()
            return False

    def _disable(self):
        self.disabled = True

    async def healthy(self):
        async with self.query_lock:
            if self.disabled or self.connection is None or self.connection.is_closed() or self.file is None:
                self.disabled = True
                return False
            try:
                if not os.path.samestat(os.fstat(self.file.fileno()), _lock_file_stat(Path(self.lock_path))):
                    self.disabled = True
                    return False
                healthy = await self.connection.fetchval("""SELECT EXISTS (
                    SELECT 1 FROM ra_runtime_owner WHERE deployment_id=$1 AND owner_host_id=$2 AND owner_run_id=$3
                    AND state IN ('RECOVERING','RUNNING')) AND EXISTS (
                    SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted
                    AND classid=$4::bigint AND objid=$5::bigint AND objsubid=1)""", self.deployment_id, self.host_id,
                    self.run_id, (self.advisory_key >> 32) & 0xFFFFFFFF, self.advisory_key & 0xFFFFFFFF)
                if not healthy:
                    self.disabled = True
                return not self.disabled
            except _OWNERSHIP_ERRORS:
                self.disabled = True
                return False

    async def close(self):
        async with self.query_lock:
            await self._close_unlocked()

    async def _close_unlocked(self):
        self.disabled = True
        connection, self.connection = self.connection, None
        try:
            if connection is not None and not connection.is_closed():
                await connection.close()
        except _OWNERSHIP_ERRORS:
            connection.terminate()
        finally:
            if self.file is not None:
                # Closing releases the native lock. Keep the file for the next owner.
                self.file.close()
                self.file = None

    async def reconnect(self):
        """Recreate the ownership connection after a database disconnect."""
        async with self.query_lock:
            await self._close_unlocked()
            self.disabled = False
            self.attempted = False
            return await self._acquire_unlocked()


class Runtime:
    def __init__(self, *, owner, service, deployment_id, scan_interval,
                 db_probe_interval=5.0, db_probe_attempts=5):
        self.owner = owner
        self.service = service
        self.deployment_id = deployment_id
        self.scan_interval = scan_interval
        self.stopping = asyncio.Event()
        self.loop_task = None
        self.error = ""
        self.db_probe_interval = float(db_probe_interval)
        self.db_probe_attempts = int(db_probe_attempts)
        self.db_probe_count = 0
        self.db_probe_exhausted = False

    async def _probe_database_after_disconnect(self):
        self.db_probe_count = 0
        self.db_probe_exhausted = False
        for attempt in range(1, self.db_probe_attempts + 1):
            try:
                await asyncio.wait_for(self.stopping.wait(), self.db_probe_interval)
                return False
            except asyncio.TimeoutError:
                pass
            self.db_probe_count = attempt
            if await self.service.store.probe_connection():
                if self.owner is not None and self.owner.disabled:
                    if not await self.owner.reconnect():
                        self.error = "OWNERSHIP_UNAVAILABLE"
                        return False
                self.error = ""
                self.db_probe_count = 0
                return True
            logging.getLogger(__name__).warning(
                "database probe failed attempt=%s/%s", attempt, self.db_probe_attempts)
        self.db_probe_exhausted = True
        return False

    async def start(self):
        if self.owner is not None:
            if not await self.owner.acquire():
                raise RuntimeError("deployment execution ownership unavailable")
        await self.service.recover(self.deployment_id)
        if self.owner is not None and not await self.owner.healthy():
            raise RuntimeError("deployment ownership lost during startup")
        self.loop_task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            while not self.stopping.is_set():
                # Ownership uses its own PostgreSQL connection.  A database
                # outage can therefore be observed here before the scheduler
                # reaches a store transaction; route it through the same
                # bounded probe/reconnect path instead of silently ending the
                # runtime loop.
                if self.owner is not None and not await self.owner.healthy():
                    self.error = "DATABASE_UNAVAILABLE"
                    if await self._probe_database_after_disconnect():
                        continue
                    if self.owner is not None:
                        self.owner._disable()
                    return
                try:
                    await self.service.expire_commands(self.deployment_id)
                    self.service.raise_background_error()
                    await self.service.schedule_and_dispatch(self.deployment_id)
                    store = getattr(self.service, "store", None)
                    if store is not None and not getattr(store, "write_available", True):
                        self.error = "DATABASE_UNAVAILABLE"
                        if await self._probe_database_after_disconnect():
                            continue
                        if self.owner is not None:
                            self.owner._disable()
                        return
                except (DependencyUnavailable, PreflightBlocked) as exc:
                    self.error = type(exc).__name__
                    logging.getLogger(__name__).warning("runtime dependency unavailable: %s", exc.reason)
                except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError,
                        asyncpg.InternalClientError) as exc:
                    if not is_storage_connection_error(exc):
                        logging.getLogger(__name__).exception(
                            "runtime operation failed without a database disconnect")
                    else:
                        self.error = "DATABASE_UNAVAILABLE"
                        if await self._probe_database_after_disconnect():
                            continue
                        if self.owner is not None:
                            self.owner._disable()
                        return
                except Exception:
                    self.error = "BACKGROUND_WORK_FAILED"
                    logging.getLogger(__name__).exception("runtime work failed")
                    if self.owner is not None:
                        self.owner._disable()
                    return
                try:
                    await asyncio.wait_for(self.stopping.wait(), self.scan_interval)
                except asyncio.TimeoutError:
                    pass

        finally:
            await self.service.close_work()

    async def close(self):
        if self.owner is not None:
            self.owner._disable()
        self.stopping.set()
        try:
            if self.loop_task is not None:
                if not self.loop_task.done():
                    self.loop_task.cancel()
                try:
                    await self.loop_task
                except asyncio.CancelledError:
                    pass
        finally:
            try:
                if self.service is not None:
                    await self.service.close_work()
            finally:
                if self.owner is not None:
                    await self.owner.close()


class SubmissionOrderQueue:
    """Approved first-release policy: durable submission order, no automatic expiry."""

    def order(self, tasks):
        # The store orders by the immutable queue_seq assigned in the admission transaction.
        return list(tasks)
