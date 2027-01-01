from app.worker_lock import WorkerAdvisoryLock


class FakeConnection:
    held = set()

    def __init__(self):
        self.closed = False
        self.fail = False

    def execute(self, sql, params=()):
        if self.fail:
            raise OSError("connection lost")
        if "pg_try_advisory_lock" in sql:
            key = params[0]
            acquired = key not in self.held
            if acquired:
                self.held.add(key)
            return FakeCursor((acquired,))
        if "pg_advisory_unlock" in sql:
            self.held.discard(params[0])
            return FakeCursor((True,))
        return FakeCursor((1,))

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


def test_postgres_lock_excludes_same_worker_but_not_other_workers():
    FakeConnection.held.clear()
    factory = lambda *args, **kwargs: FakeConnection()
    first = WorkerAdvisoryLock.acquire("postgres://test", 1001, factory)
    assert first is not None
    assert WorkerAdvisoryLock.acquire("postgres://test", 1001, factory) is None
    other = WorkerAdvisoryLock.acquire("postgres://test", 1002, factory)
    assert other is not None
    first.close()
    replacement = WorkerAdvisoryLock.acquire("postgres://test", 1001, factory)
    assert replacement is not None
    other.close()
    replacement.close()


def test_postgres_lock_health_failure_is_detected():
    FakeConnection.held.clear()
    connection = FakeConnection()
    lock = WorkerAdvisoryLock.acquire(
        "postgres://test", 2001, lambda *args, **kwargs: connection
    )
    assert lock.check() is True
    connection.fail = True
    assert lock.check() is False
    lock.close()


def test_sqlite_fallback_is_process_local_and_released():
    first = WorkerAdvisoryLock.acquire("", 3001)
    assert first is not None
    assert WorkerAdvisoryLock.acquire("", 3001) is None
    assert WorkerAdvisoryLock.acquire("", 3002) is not None
    first.close()
    assert WorkerAdvisoryLock.acquire("", 3001) is not None
