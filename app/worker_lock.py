"""Cross-process advisory locks for long-running background workers.

PostgreSQL locks use a dedicated psycopg connection, never the provider pool.
SQLite fallback is process-local because SQLite has no advisory-lock facility.
"""
import threading

_sqlite_locks_guard = threading.Lock()
_sqlite_locks = {}


class WorkerAdvisoryLock:
    def __init__(self, key, connection=None, local_lock=None):
        self.key = int(key)
        self.connection = connection
        self.local_lock = local_lock
        self.closed = False

    @classmethod
    def acquire(cls, database_url, key, connect_factory=None):
        key = int(key)
        if not database_url:
            with _sqlite_locks_guard:
                lock = _sqlite_locks.setdefault(key, threading.Lock())
            if not lock.acquire(blocking=False):
                return None
            return cls(key, local_lock=lock)

        if connect_factory is None:
            import psycopg
            connect_factory = psycopg.connect
        connection = connect_factory(database_url, connect_timeout=5, autocommit=True)
        try:
            row = connection.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()
            acquired = bool(row and row[0])
            if not acquired:
                connection.close()
                return None
            return cls(key, connection=connection)
        except Exception:
            connection.close()
            raise

    def check(self):
        if self.closed:
            return False
        if self.connection is None:
            return bool(self.local_lock and self.local_lock.locked())
        try:
            self.connection.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.connection is not None:
            try:
                self.connection.execute("SELECT pg_advisory_unlock(%s)", (self.key,)).fetchone()
            except Exception:
                pass
            try:
                self.connection.close()
            except Exception:
                pass
        elif self.local_lock is not None:
            self.local_lock.release()
