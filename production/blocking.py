"""Keep synchronous work off the loop without releasing ownership on cancel."""
import asyncio
from contextvars import copy_context
from functools import partial


async def run_blocking(function, /, *args, **kwargs):
    # Use a Future, not a private Task: asyncio.run shutdown cancels every Task,
    # which would otherwise detach to_thread's still-running worker on shutdown.
    context = copy_context()
    work = asyncio.get_running_loop().run_in_executor(None, context.run, partial(function, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Cancelling an await cannot terminate a Python thread or refund a
        # provider call. Retain the workflow lock until its actual outcome ends.
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not work.cancelled():
            try:
                work.result()
            except Exception:
                pass
        raise
