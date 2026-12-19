"""A slow producer, an early exit and a missing observation are different failures."""

import asyncio
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.session import engine
from tests.async_signals import wait_for_signal
from tests.db.test_authorization_final_matrix import race
from tests.modules.ai.pg_fault_proxy import CommitFault
from tests.modules.ai.test_real_commit_ack import process_run


async def test_first_owner_failure_is_preserved_before_any_competitor(monkeypatch):
    async def fail():
        raise RuntimeError("first owner rejected")

    async def second():
        pytest.fail("second owner ran before first was ready")

    with pytest.raises(RuntimeError, match="first owner rejected"):
        await race(monkeypatch, async_sessionmaker(engine), fail, second, "INSERT")


async def test_cold_worker_result_without_ready_is_not_a_recovery(
    monkeypatch, tmp_path
):
    launch = asyncio.create_subprocess_exec

    async def broken(*_args, **kwargs):
        return await launch(
            sys.executable,
            "-c",
            """print('{"event":"result","disposition":"succeeded"}')""",
            **kwargs,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken)
    case = SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=0, actor_user_id=1),
        action_id=1,
        confirmation_id="test",
        username="test",
    )
    with pytest.raises(AssertionError, match="ready"):
        await process_run(case, tmp_path, "recover")


async def test_request_finishing_without_commit_is_not_a_transport_timeout():
    fault = CommitFault("succeeded", "hold_after")
    owner = asyncio.create_task(asyncio.sleep(0))
    try:
        with pytest.raises(AssertionError, match="arm"):
            await fault.wait_for_arm(owner)
    finally:
        await owner


async def test_missing_signal_is_bounded_without_cancelling_the_owner():
    release = asyncio.Event()
    owner = asyncio.create_task(release.wait())
    try:
        with pytest.raises(TimeoutError, match="COMMIT sent"):
            await wait_for_signal(asyncio.Event(), owner, "COMMIT sent", seconds=0)
        assert not owner.done()
    finally:
        release.set()
        await owner


async def test_cancelled_observer_does_not_cancel_owner_or_leave_waiters():
    waiting = asyncio.Event()
    release = asyncio.Event()

    class Signal(asyncio.Event):
        async def wait(self):
            waiting.set()
            try:
                return await super().wait()
            finally:
                waiting.clear()

    owner = asyncio.create_task(release.wait())
    observer = asyncio.create_task(wait_for_signal(Signal(), owner, "test", seconds=5))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        assert not waiting.is_set()
        assert not owner.done()
    finally:
        release.set()
        await asyncio.gather(observer, owner, return_exceptions=True)
