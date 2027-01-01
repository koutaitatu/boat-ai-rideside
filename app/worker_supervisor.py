"""Restart a background worker after an isolated run exits."""
import asyncio


async def supervise_worker(worker_factory, retry_seconds=30, logger=None, sleep_func=asyncio.sleep):
    """Keep retrying a worker; a cancelled child must not cancel this supervisor."""
    while True:
        child = asyncio.create_task(worker_factory())
        try:
            await asyncio.shield(child)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                child.cancel()
                try:
                    await child
                except BaseException:
                    pass
                raise
            if logger:
                logger.warning("BACKGROUND_WORKER_CHILD_CANCELLED retry_seconds=%s", retry_seconds)
        except Exception as exc:
            if logger:
                logger.exception("BACKGROUND_WORKER_CHILD_FAILED error=%s retry_seconds=%s",
                                 type(exc).__name__, retry_seconds)
        else:
            if logger:
                logger.warning("BACKGROUND_WORKER_CHILD_RETURNED retry_seconds=%s", retry_seconds)
        await sleep_func(retry_seconds)
