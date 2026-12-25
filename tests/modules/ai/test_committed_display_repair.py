"""A missing assistant projection can never become another tool execution."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core import redis as redis_module
from app.db.authorization_http import get_authorization_runtime
from app.modules.ai import lifecycle
from app.modules.ai.models.conversation import AiConversation
from app.modules.ai.models.message import AiMessage
from app.modules.ai.models.operation_log import AiOperationLog
from app.modules.ai.models.prepared_action import AiPreparedAction
from app.modules.ai.service import delivery_source_revalidation
from app.modules.ai.service.authorization_chat_candidate import chat_candidate
from app.modules.ai.service.result_projection_service import result_projection_service
from tests.fixture_session import FixtureSessionLocal
from tests.modules.ai.test_atomic_completion_guards import PLATFORM
from tests.modules.ai.test_atomic_prepared_completion import (
    approve,
    assert_success,
    count_real_handler,
    observe,
)
from tests.modules.ai.test_atomic_prepared_completion import (
    completion_case as completion_case,
)


async def lose_display(case, monkeypatch, *, stall=False, failure=False):
    count_real_handler(case, monkeypatch, return_failure=failure)
    real = chat_candidate.recover
    entered = []

    async def interrupt(*args, **kwargs):
        entered.append(True)
        if stall:
            await real(*args, **kwargs)
            # Let the real one-second confirmation deadline cancel this transaction.
            await asyncio.Event().wait()
        raise RuntimeError("injected display failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(chat_candidate, "recover", interrupt)
        async with asyncio.timeout(30):
            response = await approve(case)
    assert entered == [True]
    assert response.data.status == ("failed" if failure else "succeeded")
    assert "显示同步暂未完成" in response.msg
    assert len(case.calls) == 1
    assert (await observe(case))["history"] == []


async def sweep(*, periodic):
    return await lifecycle.cleanup_prepared_actions_on_startup(
        redis_module.redis_client, platform=PLATFORM, expired_only=periodic
    )


async def check_card(case):
    state = await observe(case)
    assert_success(case, state)
    (cards,) = state["history"]
    (card,) = cards
    assert card["tool_call_id"] == case.tool_call_id and card["ok"] is True


async def test_repair_reloads_each_source_action_once_per_transaction(
    completion_case, monkeypatch
):
    case = completion_case
    await lose_display(case, monkeypatch)
    load = delivery_source_revalidation.load_delivery_context
    actions = []

    async def track(*args, **kwargs):
        actions.append(kwargs["action"])
        return await load(*args, **kwargs)

    monkeypatch.setattr(delivery_source_revalidation, "load_delivery_context", track)
    for _ in range(2):
        actions.clear()
        await get_authorization_runtime().chat.recover(
            tenant=case.tenant, confirmation_id=case.confirmation_id
        )
        await check_card(case)
        assert sorted(actions) == ["ai.tool.user.create", "delivery.message-read"]


@pytest.mark.parametrize("periodic", [True, False])
async def test_missing_display_repaired_without_another_confirmation(
    completion_case, monkeypatch, periodic
):
    case = completion_case
    await lose_display(case, monkeypatch, stall=periodic)
    assert await sweep(periodic=periodic) == 0
    await check_card(case)

    async def redundant(*_args, **_kwargs):
        pytest.fail("a complete card must be skipped at discovery")

    monkeypatch.setattr(chat_candidate, "recover", redundant)
    await sweep(periodic=True)
    await check_card(case)


async def test_display_failure_identifies_exception_without_logging_body(
    completion_case, monkeypatch, caplog
):
    await lose_display(completion_case, monkeypatch)
    assert "Prepared completion display unavailable (RuntimeError)" in caplog.text
    assert "injected display failure" not in caplog.text


async def prior_reply(case, *, active=True):
    async with FixtureSessionLocal() as db, db.begin():
        action = await db.get(AiPreparedAction, case.action_id)
        message = AiMessage(
            tenant_id=case.tenant.tenant_id,
            conversation_id=case.conversation_id,
            parent_message_id=action.source_user_message_id,
            trace_id=action.trace_id,
            role="assistant",
            agent_code=action.agent_code,
            content="Prior assistant reply",
            tool_calls=[],
            is_active=active,
        )
        db.add(message)
        await db.flush()
        return message.message_id


@pytest.mark.parametrize("existing", [False, True])
async def test_two_repair_workers_produce_one_card(
    completion_case, monkeypatch, existing
):
    case = completion_case
    await lose_display(case, monkeypatch)
    original_id = await prior_reply(case) if existing else None
    barrier = asyncio.Barrier(2)
    real = chat_candidate.recover

    async def together(*args, **kwargs):
        async with asyncio.timeout(10):
            await barrier.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(chat_candidate, "recover", together)
    await asyncio.gather(
        *(get_authorization_runtime().recovery.repair_display_page() for _ in range(2))
    )
    await check_card(case)
    if existing:
        async with FixtureSessionLocal() as db:
            assert (await db.get(AiMessage, original_id)).tool_calls[0]["ok"] is True


async def test_inactive_assistant_is_not_repaired(completion_case, monkeypatch):
    case = completion_case
    await lose_display(case, monkeypatch)
    original_id = await prior_reply(case, active=False)
    await sweep(periodic=True)
    async with FixtureSessionLocal() as db:
        prior = await db.get(AiMessage, original_id)
        assert not prior.is_active and prior.tool_calls == []
    state = await observe(case)
    assert state["history"] == []
    assert_success(case, state)


@pytest.mark.parametrize(
    "block", ["deleted", "source", "corrupt", "revoked", "final_projection"]
)
async def test_repair_rechecks_current_authority_and_completion(
    completion_case, monkeypatch, block
):
    case = completion_case
    await lose_display(case, monkeypatch)
    if block in {"revoked", "final_projection"}:
        calls = []
        real = result_projection_service.authorize_result_projection

        async def revoked(*args, **kwargs):
            if "user.create" in kwargs["lineage"].tool_codes:
                calls.append(True)
                if block == "revoked" or len(calls) > 1:
                    return False
            return await real(*args, **kwargs)

        monkeypatch.setattr(
            result_projection_service, "authorize_result_projection", revoked
        )
    else:
        async with FixtureSessionLocal() as db, db.begin():
            if block == "deleted":
                convo = await db.get(AiConversation, case.conversation_id)
                convo.deleted_at = datetime.now(UTC)
            elif block == "source":
                action = await db.get(AiPreparedAction, case.action_id)
                source = await db.get(AiMessage, action.source_user_message_id)
                source.is_active = False
            else:
                log = await db.get(AiOperationLog, case.log_id)
                log.args_hash = "f" * 64
    await sweep(periodic=False)
    if block == "revoked":
        assert calls
    elif block == "final_projection":
        assert len(calls) >= 2
    async with FixtureSessionLocal() as db:
        assert not await db.scalar(
            select(AiMessage.message_id).where(
                AiMessage.tenant_id == case.tenant.tenant_id,
                AiMessage.conversation_id == case.conversation_id,
                AiMessage.role == "assistant",
            )
        )
    assert_success(case, await observe(case))


async def test_failed_terminal_repair_only_projects_verified_failure(
    completion_case, monkeypatch
):
    case = completion_case
    await lose_display(case, monkeypatch, failure=True)
    await sweep(periodic=True)
    state = await observe(case)
    assert state["action_status"] == state["operation_status"] == "failed"
    assert len(case.calls) == 1 and state["user_ids"] == []
    ((card,),) = state["history"]
    assert card["tool_call_id"] == case.tool_call_id and card["ok"] is False
