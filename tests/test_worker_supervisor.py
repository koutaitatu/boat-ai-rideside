import asyncio

from app.worker_supervisor import supervise_worker


def test_supervisor_retries_after_worker_error_and_child_cancellation():
    async def scenario():
        attempts = []
        waits = []

        async def worker():
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise RuntimeError("transient failure")
            if len(attempts) == 2:
                raise asyncio.CancelledError()
            return None

        async def stop_after_two_retries(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                raise asyncio.CancelledError()

        try:
            await supervise_worker(worker, retry_seconds=30, sleep_func=stop_after_two_retries)
        except asyncio.CancelledError:
            pass

        assert len(attempts) == 3
        assert waits == [30, 30, 30]

    asyncio.run(scenario())


def test_supervisor_cancellation_stops_active_child():
    async def scenario():
        child_started = asyncio.Event()
        child_stopped = asyncio.Event()

        async def worker():
            child_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                child_stopped.set()

        supervisor = asyncio.create_task(supervise_worker(worker, retry_seconds=30))
        await child_started.wait()
        supervisor.cancel()
        try:
            await supervisor
        except asyncio.CancelledError:
            pass
        assert child_stopped.is_set()

    asyncio.run(scenario())
