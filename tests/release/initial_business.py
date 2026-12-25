"""Fresh-install business regression, run only by the controlled installer test."""

import asyncio
import re
from contextlib import asynccontextmanager
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.constants import IS_PRIMARY_YES, USER_ROLE_CODE
from app.core.config import settings
from app.core.redis import close_redis
from app.core.tenant import get_bound_tenant_context
from app.db.base import user_depts, user_roles
from app.db.session import engine
from app.main import app
from app.modules.ai.agents.gateway import executor
from app.modules.ai.agents.hitl.events import ConfirmationRequiredEvent
from app.modules.ai.agents.tools import load_builtin_tools
from app.modules.ai.agents.tools.registry import ToolRegistry
from app.modules.ai.models.conversation import AiConversation
from app.modules.ai.models.message import AiMessage
from app.modules.ai.models.model import AiModel
from app.modules.ai.models.model_policy import TenantAiModelPolicy
from app.modules.ai.models.operation_log import AiOperationLog
from app.modules.ai.models.prepared_action import AiPreparedAction
from app.modules.ai.models.provider import AiProvider
from app.modules.ai.service.chat_service import chat_service
from app.modules.auth.service import get_current_user
from app.modules.system.models.dept import Dept
from app.modules.system.models.role import Role
from app.modules.system.models.user import User
from tests.ai_source_fixtures import authored_source
from tests.fixture_session import FixtureSessionLocal as session
from tests.release.initial_browser import console_browser
from tests.release.initial_exports import check_role_exports
from tests.scripts.console_install_client import restrict_initial_creation


async def setup_inputs():
    """Only supply business targets and an offline model. Keep the seeded grants."""
    load_builtin_tools()
    async with session.begin() as db:
        await ToolRegistry.get().validate_on_startup(db)
        role_id = (
            await db.scalars(
                select(Role.role_id).where(
                    Role.tenant_id == 0, Role.role_code == USER_ROLE_CODE
                )
            )
        ).one()
        dept = Dept(tenant_id=0, dept_name="Pilot", ancestors="0", status="1")
        provider = AiProvider(
            provider_code="install_fixture",
            name="Installation test",
            api_key="unused",
            base_url="https://invalid.example.invalid",
            is_enabled=True,
        )
        db.add_all([dept, provider])
        await db.flush()
        model = AiModel(
            provider_id=provider.provider_id,
            name="offline-install-test",
            capabilities={"text": True, "tool_calling": True},
            is_enabled=True,
        )
        db.add(model)
        await db.flush()
        db.add(TenantAiModelPolicy(tenant_id=0, model_id=model.model_id, enabled=True))
        return role_id, dept.dept_id, model


async def users():
    """Observe only committed rows, outside the request identity map."""
    async with session() as db:
        return (
            dict(
                (
                    await db.execute(
                        select(User.user_name, User.user_id).where(User.tenant_id == 0)
                    )
                ).all()
            ),
            set(
                (
                    await db.execute(
                        select(user_roles.c.user_id, user_roles.c.role_id).where(
                            user_roles.c.tenant_id == 0
                        )
                    )
                ).all()
            ),
            set(
                (
                    await db.execute(
                        select(
                            user_depts.c.user_id,
                            user_depts.c.dept_id,
                            user_depts.c.is_primary,
                        ).where(user_depts.c.tenant_id == 0)
                    )
                ).all()
            ),
        )


def with_user(before, name, identifier, role, department):
    records, roles, depts = before
    assert name not in records
    return (
        records | {name: identifier},
        roles | {(identifier, role)},
        depts | {(identifier, department, IS_PRIMARY_YES)},
    )


@asynccontextmanager
async def tool_call(client, model, department, username, **extra):
    """Enter through the gateway with deterministic tool input, never seed a pending action."""
    trace = "tr_" + uuid4().hex
    async with session() as db:
        actor = await get_current_user(client.headers["Authorization"].split()[1], db)
        tenant = get_bound_tenant_context(actor)
        conversation = AiConversation(
            tenant_id=tenant.tenant_id,
            user_id=actor.user_id,
            agent_code="user_mgmt",
            title="Initial setup",
            trace_id=trace,
        )
        db.add(conversation)
        await db.flush()
        cid = conversation.conversation_id
        message = AiMessage(
            tenant_id=tenant.tenant_id,
            conversation_id=cid,
            trace_id=trace,
            role="user",
            content=f"Create {username} in Pilot with the default role",
            is_active=True,
        )
        db.add(message)
        await db.flush()
        message.field_authority = await authored_source(
            db, tenant=tenant, message_id=message.message_id
        )
        await db.commit()
        deps = await chat_service.build_chat_deps(
            db, actor, agent_code="user_mgmt", trace_id=trace, conversation_id=cid
        )
        deps.conversation_id = cid
        deps.source_user_message_id = message.message_id
        deps.resolved_model_id = model.model_id
        deps.resolved_provider_id = model.provider_id
        await db.commit()
        confirmation = asyncio.get_running_loop().create_future()

        async def signal(event):
            if isinstance(event, ConfirmationRequiredEvent):
                confirmation.set_result(event)

        deps.signal_event = signal
        args = {
            "user_name": username,
            "primary_dept_id": department,
            "role_assignment": "DEFAULT",
            **extra,
        }
        task = asyncio.create_task(executor.execute_tool("user.create", args, deps))
        try:
            done, _ = await asyncio.wait(
                (confirmation, task), return_when=asyncio.FIRST_COMPLETED, timeout=30
            )
            assert done, "Gateway did not reach confirmation or rejection"
            yield (
                cid,
                message.message_id,
                confirmation.result() if confirmation.done() else None,
                task,
            )
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def outcome(cid):
    async with session() as db:
        action = (
            await db.scalars(
                select(AiPreparedAction).where(
                    AiPreparedAction.tenant_id == 0,
                    AiPreparedAction.conversation_id == cid,
                )
            )
        ).one_or_none()
        log = (
            await db.scalars(
                select(AiOperationLog).where(
                    AiOperationLog.tenant_id == 0, AiOperationLog.conversation_id == cid
                )
            )
        ).one()
        cards = list(
            await db.scalars(
                select(AiMessage.tool_calls).where(
                    AiMessage.tenant_id == 0,
                    AiMessage.conversation_id == cid,
                    AiMessage.role == "assistant",
                    AiMessage.is_active.is_(True),
                )
            )
        )
        return action, log, cards


async def confirm_creation(client, inputs, *, revoke):
    role, dept, model = inputs
    name = "pilotstale" if revoke else "pilotagent"
    before = await users()
    async with tool_call(client, model, dept, name) as (cid, source, event, task):
        assert event is not None, (
            "Gateway failed before confirmation",
            task.result().error_code,
        )
        assert event.tool == "user.create" and event.dry_run.affected_count == 1
        action, log, _ = await outcome(cid)
        assert (
            action.source_user_message_id == source
            and action.action_id == event.action_id
        )
        assert action.execute_tool_call_id == log.tool_call_id == event.tool_call_id
        assert action.status == log.status == "pending_confirmation"
        assert await users() == before
        if revoke:
            await restrict_initial_creation(client, "password")
        for replay in (False, True):
            response = await client.post(
                "/ai/confirm",
                json={"confirmationId": event.confirmation_id, "action": "approve"},
            )
            if revoke and not replay:
                assert (response.status_code, response.json().get("errorCode")) == (
                    403,
                    "FIELD_AUTHORIZATION_CHANGED",
                )
            else:
                assert response.status_code == 200, response.json().get("errorCode")
                result = response.json()["data"]
                assert result["status"] == ("expired" if revoke else "succeeded")
                assert result["toolCallId"] == event.tool_call_id
                assert result["actionId"] == str(event.action_id)
            current, audit, cards = await outcome(cid)
            assert current.action_id == action.action_id and audit.log_id == log.log_id
            assert len(cards) == len(cards[0]) == 1
            assert cards[0][0]["tool_call_id"] == event.tool_call_id
            if revoke:
                assert audit.status == current.status == "expired"
                assert audit.started_at is None and current.execution_owner is None
                assert cards[0][0]["ok"] is False
                assert await users() == before
            else:
                assert current.status == "succeeded" and audit.status == "success"
                assert current.result_data["created"] == 1 and cards[0][0]["ok"] is True
                after = await users()
                if not replay:
                    expected = with_user(before, name, after[0][name], role, dept)
                assert after == expected
        completed = await asyncio.wait_for(task, timeout=20)
        assert completed.ok == (not revoke)
        if not revoke:
            detail = await client.get(f"/ai/conversation/{cid}")
            assert detail.status_code == 200
            messages = detail.json()["data"]["messages"]
            assert sum(len(m.get("toolCalls") or []) for m in messages) == 1


async def expect_denial(client, inputs, **extra):
    _, dept, model = inputs
    before = await users()
    async with tool_call(client, model, dept, "pilotdenied", **extra) as (
        cid,
        _,
        event,
        task,
    ):
        assert event is None
        result = task.result()
        assert not result.ok and result.error_code == "FIELD_WRITE_DENIED"
        action, log, _ = await outcome(cid)
        assert (
            action is None
            and log.status == "failed"
            and log.error_code == result.error_code
        )
        assert await users() == before


async def run():
    database = engine.url.database
    if (
        not __debug__
        or settings.ENV != "test"
        or not re.fullmatch("stop_test_[0-9a-f]{32}", database or "")
        or engine.url.username != database + "_app"
    ):
        raise RuntimeError(
            "The installer test's isolated application database is required"
        )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            login = await client.post(
                "/auth/login",
                json={"userName": "admin", "password": "Install-Test-123!"},
            )
            assert login.status_code == 200
            client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
            inputs = await setup_inputs()
            role, dept, _ = inputs
            before = await users()
            manual = await client.post(
                "/system/user/add",
                json={
                    "userName": "pilotmanual",
                    "password": "New-Account-123!",
                    "status": "1",
                    "userGender": "0",
                    "roleIds": [str(role)],
                    "deptIds": [{"deptId": str(dept), "isPrimary": True}],
                },
            )
            assert manual.status_code == 200, manual.json().get("errorCode")
            after = await users()
            assert after == with_user(
                before, "pilotmanual", after[0]["pilotmanual"], role, dept
            )
            await confirm_creation(client, inputs, revoke=False)
            await expect_denial(client, inputs, user_phone="13800000000")
            async with console_browser() as browser:
                if browser is not None:
                    await browser(
                        username="admin",
                        password="Install-Test-123!",
                        visible=["pilotmanual", "pilotagent"],
                    )
                await check_role_exports(client, browser)
            before = await users()
            await restrict_initial_creation(client, "nickname")
            assert await users() == before
            await expect_denial(client, inputs, nickname="Restricted")
            # The same request without the restricted optional field can still
            # reach confirmation. Revoke the required password before approval.
            await confirm_creation(client, inputs, revoke=True)
            await expect_denial(client, inputs)
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
