"""Observe a test milestone without cancelling the operation being observed."""

import asyncio


async def wait_for_signal(
    signal: asyncio.Event, owner: asyncio.Task, stage: str, *, seconds: float
) -> None:
    """Surface a failed producer immediately, even if its event never arrives."""
    waiter = asyncio.create_task(signal.wait())
    try:
        await asyncio.wait(
            {owner, waiter}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
        )
        if owner.done():
            owner.result()
            if not signal.is_set():
                raise AssertionError(f"Producer exited before {stage}")
        if not signal.is_set():
            raise TimeoutError(f"Timed out waiting for {stage} ({seconds}s)")
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
