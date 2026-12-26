"""Role editor → ordinary user list → streaming AI lookup → persisted history."""

import json
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from redis.asyncio import Redis
from sqlalchemy import delete, event, insert, select, update

from app.core.config import settings
from app.core.id_generator import next_id
from app.core.security import create_access_token
from app.db.base import role_menus, user_roles
from app.modules.ai.agents.gateway import executor
from app.modules.ai.agents.tools import load_builtin_tools
from app.modules.ai.api import agent as agent_api
from app.modules.ai.api import chat, conversation
from app.modules.ai.core.provider_egress import provider_egress
from app.modules.ai.models.agent import AiAgent
from app.modules.ai.models.message import AiMessage
from app.modules.ai.models.model import AiModel
from app.modules.ai.models.model_policy import TenantAiModelPolicy
from app.modules.ai.models.provider import AiProvider
from app.modules.ai.models.role_ai_agent import RoleAiAgent
from app.modules.ai.service.model_authorization_service import (
    model_authorization_service,
)
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.models.field_policy import (
    FieldPolicyBinding,
    FieldPolicyRevision,
)
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.models.user import User
from app.modules.system.schemas.field_management import RuleInput
from tests.modules.system.test_relation_field_writes import activate_relations
from tests.modules.system.test_role_user_list_slice import (
    http_system as http_system,
)
from tests.modules.system.test_role_user_list_slice import (
    parameter_http as parameter_http,
)
from tests.modules.system.test_role_user_list_slice import (
    parameters as parameters,
)
from tests.modules.system.test_role_user_list_slice import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_role_user_list_slice import (
    role_editor,
    seed_manager_and_users,
)
from tests.modules.system.test_role_user_list_slice import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_role_user_list_slice import (
    tenant_id as tenant_id,
)

PHONE = "13986429751"
EMAIL = "contactprobe@example.test"
MASKS = {"userPhone": "139****9751", "userEmail": "c**e@example.test"}
NICK = "ContactWitness"
ACCOUNT = "member000"
FOLLOWUP = "Continue the conversation."


class RecordingProvider:
    """Only the external model is simulated; its tool calls use the real gateway."""

    def __init__(self):
        self.inputs = []

    async def stream(self, messages, info):
        self.inputs.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        current = messages[-1].parts
        tool_results = [
            part.content for part in current if isinstance(part, ToolReturnPart)
        ]
        if tool_results:
            # Echo only information that actually reached the provider. This makes
            # the previous answer observable when the nickname is later revoked.
            yield f"Found {NICK}." if NICK in str(tool_results) else "Lookup completed."
        elif FOLLOWUP in str(current):
            yield "Continuing."
        else:
            assert "user_lookup" in {tool.name for tool in info.function_tools}
            yield {
                0: DeltaToolCall(
                    name="user_lookup",
                    json_args='{"user_id":12000}',
                    tool_call_id=uuid4().hex,
                )
            }


async def seed_chat(plain, tid, *, new_role=False):
    actor, agent, model, provider, menu = (next_id() for _ in range(5))
    role = next_id() if new_role else 201 + tid
    async with plain() as db:
        list_menu = await db.scalar(
            select(Menu.menu_id).where(
                Menu.tenant_id == tid, Menu.permission == "system:user:list"
            )
        )
        assert list_menu is not None
        if new_role:
            await db.execute(
                insert(Role).values(
                    tenant_id=tid,
                    role_id=role,
                    role_name="Contact reader",
                    role_code="CONTACT_READER",
                    status="1",
                    data_scope="1",
                )
            )
            await db.execute(
                insert(role_menus).values(
                    tenant_id=tid, role_id=role, menu_id=list_menu
                )
            )
        else:
            await db.execute(
                delete(role_menus).where(
                    role_menus.c.tenant_id == tid,
                    role_menus.c.role_id == role,
                    role_menus.c.menu_id != list_menu,
                )
            )
        await db.execute(
            insert(User).values(
                user_id=actor,
                tenant_id=tid,
                user_name="contactreader",
                hashed_password="fixture",
                status="1",
            )
        )
        await db.execute(
            insert(user_roles).values(tenant_id=tid, role_id=role, user_id=actor)
        )
        await db.execute(
            update(User)
            .where(User.tenant_id == tid, User.user_id == 12000)
            .values(
                nickname=NICK,
                user_phone=PHONE,
                user_email=EMAIL,
            )
        )
        await db.execute(
            insert(Menu).values(
                tenant_id=tid,
                menu_id=menu,
                menu_name="chat",
                menu_type="F",
                permission="ai:chat:use",
                status="1",
            )
        )
        await db.execute(
            insert(role_menus).values(tenant_id=tid, role_id=role, menu_id=menu)
        )
        await db.execute(
            insert(AiAgent).values(
                agent_id=agent,
                code="user_mgmt",
                name="Users",
                description="User directory test assistant",
                enabled=True,
            )
        )
        await db.execute(
            insert(RoleAiAgent).values(
                tenant_id=tid, role_id=role, agent_id=agent, enabled=True
            )
        )
        await db.execute(
            insert(AiProvider).values(
                provider_id=provider,
                provider_code="openai",
                name="Local recording model",
                api_key="unused",
                is_enabled=True,
            )
        )
        await db.execute(
            insert(AiModel).values(
                provider_id=provider,
                model_id=model,
                name="recording-model",
                capabilities=["text"],
                is_enabled=True,
            )
        )
        await db.execute(
            insert(TenantAiModelPolicy).values(
                tenant_id=tid, model_id=model, enabled=True, is_default=True
            )
        )
        await db.commit()
    return actor, model


async def save_policy(admin, mutation, obj, *, read, sensitive=()):
    doc = await admin(obj)
    policy = {"mode": "restrict_selected", "read": sorted(read), "query": []}
    if sensitive:
        policy["sensitive"] = {"read": sorted(sensitive), "query": []}
    draft = {
        "catalogDigest": doc["catalogDigest"],
        "expectedVersion": doc["headVersion"],
        "expectedBindingVersion": doc["bindingVersion"],
        "rules": doc["listRemainder"],
        "listPolicy": policy,
    }
    preview = await admin(obj + "/preview", draft)
    await admin(
        obj + "/revisions",
        draft | mutation() | {"previewDigest": preview["previewDigest"]},
    )


async def backend_row(client):
    response = await client.get("/user/list", params={"userName": ACCOUNT})
    assert response.status_code == 200, response.text
    (row,) = response.json()["data"]["records"]
    assert row["nickname"] == NICK
    return row


async def turn(client, cid, text):
    response = await client.post(
        "/ai/chat",
        json={
            "conversationId": cid,
            "traceId": "tr_" + uuid4().hex,
            "agentCode": "user_mgmt",
            "trigger": "submit-message",
            "id": uuid4().hex,
            "messages": [
                {
                    "id": uuid4().hex,
                    "role": "user",
                    "parts": [{"type": "text", "text": text}],
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    frames = [
        json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: {")
    ]
    assert any(f.get("persistence") == "committed" for f in frames), frames
    return frames


def contact_fields(frames):
    results = [f for f in frames if f.get("type") == "tool_call_result"]
    assert len(results) == 1, [
        (f.get("type"), f.get("errorCode"), f.get("persistence")) for f in frames
    ]
    result = results[0]
    assert result["ok"] and result["ui"]["viewType"] == "detail_card", result
    fields = {
        f["label"].split(".")[-1]: f["value"]
        for f in result["ui"]["viewData"]["fields"]
    }
    assert fields["nickname"] == NICK
    return fields


def assert_no_contacts(payload, *, hidden):
    text = json.dumps(payload, ensure_ascii=False)
    forbidden = (PHONE, EMAIL, *(MASKS.values() if hidden else ()))
    assert not (present := [value for value in forbidden if value in text]), present


@pytest.fixture
async def chat_redis(monkeypatch):
    async with Redis.from_url(settings.REDIS_URL, decode_responses=True) as redis:
        monkeypatch.setattr(chat, "redis_client", redis)
        monkeypatch.setattr(executor, "redis_client", redis)
        yield


def use_reader(client, actor, tenant_id, model, monkeypatch):
    jwt = create_access_token(
        subject=str(actor), tenant_id=tenant_id, tenant_version=1, user_version=1
    )
    client.headers.update({"Authorization": f"Bearer {jwt}"})
    app = client._transport.app
    app.include_router(agent_api.router, prefix="/ai/agents")
    app.include_router(conversation.router, prefix="/ai/conversation")
    app.include_router(chat.router, prefix="/ai/chat")
    load_builtin_tools()
    provider = RecordingProvider()

    async def local_model(*_args, model_id, **_kwargs):
        return model_id == model

    monkeypatch.setattr(provider_egress, "is_model_allowed", local_model)
    monkeypatch.setattr(
        model_authorization_service,
        "create_model_instance",
        lambda _: FunctionModel(stream_function=provider.stream),
    )
    return provider


@pytest.mark.usefixtures("chat_redis")
async def test_upgraded_tenant_keeps_previous_role_defaults(
    tenant_id, parameter_http, parameters, monkeypatch
):
    client, plain = parameter_http
    async with plain() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .values(function_field_defaults=False)
        )
        await db.commit()
    await activate_relations(
        parameters, monkeypatch, tenant_id=tenant_id, catalog=production_catalog()
    )
    await seed_manager_and_users(plain, tenant_id)
    actor, model = await seed_chat(plain, tenant_id, new_role=True)
    use_reader(client, actor, tenant_id, model, monkeypatch)
    assert MASKS.keys().isdisjoint(await backend_row(client))
    agents = await client.get("/ai/agents")
    assert (
        agents.status_code == 403
        and agents.json()["errorCode"] == "FIELD_POLICY_DENIED"
    )


async def test_retired_objects_reject_new_role_rules(
    tenant_id, parameter_http, parameters, monkeypatch, subtests
):
    client, plain = parameter_http
    catalog = production_catalog()
    await activate_relations(
        parameters, monkeypatch, tenant_id=tenant_id, catalog=catalog
    )
    role = next_id()
    async with plain.begin() as db:
        db.add(
            Role(
                tenant_id=tenant_id,
                role_id=role,
                role_name="Chat",
                role_code="CHAT",
                status="1",
            )
        )
    admin, _, mutation, base, _, headers = await role_editor(
        client, plain, tenant_id, role, catalog, monkeypatch
    )
    editable = await admin("/catalog?limit=100")
    assert editable["complete"] and editable["nextCursor"] is None
    assert {obj["objectId"] for obj in editable["objects"]} == {
        "system.user",
        "system.data_scope_demo",
        "system.dept",
    }
    retired = (
        "ai.message",
        "ai.conversation",
        "ai.agent",
        "ai.operation_log",
        "ai.routing_log",
        "ai.routing_feedback",
        "system.role",
        "system.menu",
        "system.dict_type",
        "system.dict_data",
        "system.config",
        "system.setting",
        "system.file",
        "system.operation_log",
        "system.login_log",
        "job.definition",
        "job.log",
        "transfer.import",
        "transfer.export",
        "transfer.audit",
    )
    # Reuse one valid historical rule per object. Invalid syntax would exercise
    # input validation instead of the role editor's object boundary.
    async with plain() as db:
        historical = dict(
            (
                await db.execute(
                    select(
                        FieldPolicyRevision.object_id, FieldPolicyRevision.rules
                    ).where(
                        FieldPolicyRevision.tenant_id == tenant_id,
                        FieldPolicyRevision.role_id == 201 + tenant_id,
                        FieldPolicyRevision.object_id.in_(retired),
                    )
                )
            ).all()
        )
    assert set(historical) == set(retired)
    for object_id in retired:
        with subtests.test(object_id=object_id):
            await assert_new_role_rule_refused(
                client,
                plain,
                admin,
                mutation,
                base,
                headers,
                tenant_id,
                role,
                object_id,
                historical[object_id][0],
            )


async def assert_new_role_rule_refused(
    client, plain, admin, mutation, base, headers, tenant_id, role, object_id, rule
):
    state = await admin("/manifests/current")
    path = f"{base}/roles/{role}/objects/{object_id}"
    draft = {
        "expectedVersion": state["headVersion"],
        "expectedBindingVersion": "0",
        "catalogDigest": state["catalogDigest"],
        "rules": [
            RuleInput.model_validate(rule, by_name=True).model_dump(by_alias=True)
        ],
    }
    preview = await client.post(path + "/preview", headers=headers, json=draft)
    # Also exercise the write endpoint directly, even when preview is refused.
    token = (preview.json().get("data") or {}).get("previewDigest", "obsolete-preview")
    request = mutation()
    saved = await client.post(
        path + "/revisions",
        headers=headers,
        json=draft | request | {"previewDigest": token},
    )
    actual = [(r.status_code, r.json().get("errorCode")) for r in (preview, saved)]
    assert actual == [(422, "FIELD_POLICY_INVALID")] * 2
    assert await admin("/manifests/current") == state
    assert await admin("/requests/" + request["requestId"]) is None
    async with plain() as db:
        assert await db.get(FieldPolicyBinding, (tenant_id, role, object_id)) is None
        assert (
            await db.scalar(
                select(FieldPolicyRevision.revision_id).where(
                    FieldPolicyRevision.tenant_id == tenant_id,
                    FieldPolicyRevision.role_id == role,
                    FieldPolicyRevision.object_id == object_id,
                )
            )
            is None
        )


async def test_existing_conversation_binding_survives_default_switch(
    tenant_id, parameter_http, parameters, monkeypatch
):
    client, plain = parameter_http
    async with plain.begin() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .values(
                function_field_defaults=False,
                department_contact_defaults=False,
                role_field_save_enabled=False,
            )
        )
    catalog = production_catalog()
    await activate_relations(
        parameters,
        monkeypatch,
        tenant_id=tenant_id,
        catalog=catalog,
        missing={("ai.conversation", "title", "update")},
    )
    admin, _, mutation, _, _, _ = await role_editor(
        client, plain, tenant_id, 201 + tenant_id, catalog, monkeypatch
    )
    actor, model = await seed_chat(plain, tenant_id)
    use_reader(client, actor, tenant_id, model, monkeypatch)

    async def check_existing_rule():
        created = await client.post(
            "/ai/conversation", json={"title": "Original", "modelName": str(model)}
        )
        assert created.status_code == 200, created.text
        path = "/ai/conversation/" + created.json()["data"]["conversationId"]
        denied = await client.put(path, json={"title": "Changed"})
        assert (denied.status_code, denied.json().get("errorCode")) == (
            403,
            "FIELD_POLICY_DENIED",
        )
        detail = await client.get(path)
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["conversation"]["title"] == "Original"

    await check_existing_rule()
    review = await admin("/defaults/preview")
    assert review["nextCursor"] is None
    await admin(
        "/defaults/confirm",
        mutation()
        | {
            "confirmed": True,
            "confirmEffectiveSave": True,
            "expectedVersion": review["headVersion"],
            "expectedEpoch": review["epoch"],
            "stamp": review["stamp"],
            "review": review["review"],
        },
    )
    async with plain() as db:
        assert (await db.get(Tenant, tenant_id)).function_field_defaults
    await check_existing_rule()


@pytest.mark.usefixtures("chat_redis")
async def test_new_role_uses_contacts_and_ordinary_chat_without_field_setup(
    tenant_id, parameter_http, parameters, monkeypatch, subtests, request
):
    client, plain = parameter_http
    await activate_relations(
        parameters, monkeypatch, tenant_id=tenant_id, catalog=production_catalog()
    )
    await seed_manager_and_users(plain, tenant_id)
    actor, model = await seed_chat(plain, tenant_id, new_role=True)
    provider = use_reader(client, actor, tenant_id, model, monkeypatch)
    row = await backend_row(client)
    assert_no_contacts(row, hidden=False)
    with subtests.test(surface="new role user list"):
        assert {k: row.get(k) for k in MASKS} == MASKS
    revision_reads = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        if "sys_field_policy_revision" in statement:
            revision_reads.append(statement.partition("FROM")[0][:100])

    engine = plain.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    request.addfinalizer(lambda: event.remove(engine, "before_cursor_execute", capture))
    models = await client.get("/ai/chat/models")
    assert models.status_code == 200 and any(
        str(m["modelId"]) == str(model) for m in models.json()["data"]
    )
    with subtests.test(surface="new role agent selection"):
        agents = await client.get("/ai/agents")
        assert agents.status_code == 200 and any(
            a["code"] == "user_mgmt" for a in agents.json()["data"]
        ), agents.text
    created = await client.post(
        "/ai/conversation", json={"title": "Ordinary chat", "modelName": str(model)}
    )
    assert created.status_code == 200, created.text
    cid = created.json()["data"]["conversationId"]
    await turn(client, cid, FOLLOWUP)
    assert len(provider.inputs) == 1 and FOLLOWUP in provider.inputs[0]
    history = await client.get("/ai/conversation/" + cid)
    assert (
        history.status_code == 200
        and "Continuing." in history.text
        and FOLLOWUP in history.text
    )
    assert_no_contacts([history.json(), provider.inputs], hidden=True)
    assert not revision_reads, (
        f"Ordinary chat loaded field rule documents {len(revision_reads)} times"
    )
    lookup = await turn(client, cid, "Look up the fixture user.")
    fields = contact_fields(lookup)
    assert {name: fields.get(name) for name in MASKS} == MASKS
    assert_no_contacts([lookup, provider.inputs], hidden=False)


@pytest.mark.usefixtures("chat_redis")
@pytest.mark.parametrize(
    "explicit", [False, True], ids=["role-default", "explicit-mask-control"]
)
async def test_contact_reader_surfaces(
    tenant_id, parameter_http, parameters, monkeypatch, subtests, explicit
):
    client, plain = parameter_http
    catalog = production_catalog()
    role = 201 + tenant_id
    await activate_relations(
        parameters, monkeypatch, tenant_id=tenant_id, catalog=catalog
    )
    admin, _, mutation, _, obj, _ = await role_editor(
        client, plain, tenant_id, role, catalog, monkeypatch
    )
    actor, model = await seed_chat(plain, tenant_id)
    provider = use_reader(client, actor, tenant_id, model, monkeypatch)

    contacts = ("user_phone", "user_email")
    await save_policy(
        admin, mutation, obj, read=[], sensitive=contacts if explicit else ()
    )
    before = await backend_row(client)
    with subtests.test(surface="user list before hiding"):
        assert {k: before.get(k) for k in MASKS} == MASKS
    filtered = await client.get("/user/list", params={"userPhone": PHONE})
    assert (
        filtered.status_code == 403
        and filtered.json()["errorCode"] == "FIELD_QUERY_DENIED"
    )
    created = await client.post(
        "/ai/conversation", json={"title": "Contact review", "modelName": str(model)}
    )
    assert created.status_code == 200, created.text
    cid = created.json()["data"]["conversationId"]
    frames = await turn(client, cid, "Look up the fixture user.")
    fields = contact_fields(frames)
    with subtests.test(surface="live card before hiding"):
        assert {k: fields.get(k) for k in MASKS} == MASKS
    assert len(provider.inputs) == 2 and NICK in provider.inputs[-1]
    assert_no_contacts([before, frames, provider.inputs], hidden=False)
    stored = await client.get("/ai/conversation/" + cid)
    assert stored.status_code == 200 and f"Found {NICK}." in stored.text
    if explicit:
        assert all(mask in stored.text for mask in MASKS.values())
        await save_policy(
            admin, mutation, obj, read=("user_phone",), sensitive=("user_email",)
        )
        partial = await client.get("/ai/conversation/" + cid)
        assert partial.status_code == 200
        assert MASKS["userPhone"] not in partial.text
        assert MASKS["userEmail"] in partial.text and NICK in partial.text

    await save_policy(admin, mutation, obj, read=contacts)
    after = await backend_row(client)
    assert MASKS.keys().isdisjoint(after)
    history = await client.get("/ai/conversation/" + cid)
    assert history.status_code == 200 and "Look up the fixture user." in history.text
    with subtests.test(surface="reopened history after hiding"):
        assert_no_contacts(history.json()["data"], hidden=True)
    provider.inputs.clear()
    await turn(client, cid, FOLLOWUP)
    assert len(provider.inputs) == 1 and FOLLOWUP in provider.inputs[0]
    assert_no_contacts(provider.inputs, hidden=True)
    provider.inputs.clear()
    fresh = await turn(client, cid, "Look up the fixture user again.")
    assert MASKS.keys().isdisjoint(contact_fields(fresh))
    assert len(provider.inputs) == 2 and NICK in provider.inputs[-1]
    assert_no_contacts([after, fresh, provider.inputs], hidden=True)

    if explicit:
        # Simulate pre-migration input. Only its original routing record can
        # attest that this exact text was supplied by the conversation owner.
        async with plain() as db:
            changed = await db.execute(
                update(AiMessage)
                .where(
                    AiMessage.tenant_id == tenant_id,
                    AiMessage.conversation_id == int(cid),
                    AiMessage.role == "user",
                    AiMessage.content == FOLLOWUP,
                )
                .values(authored_text=False)
            )
            assert changed.rowcount == 1
            await db.commit()
    await save_policy(admin, mutation, obj, read=(*contacts, "nickname"))
    history = await client.get("/ai/conversation/" + cid)
    assert history.status_code == 200, history.text
    with subtests.test(surface="own ordinary message after nickname revocation"):
        assert FOLLOWUP in history.text
    with subtests.test(surface="previously visible nickname in reopened history"):
        assert NICK not in history.text
    provider.inputs.clear()
    await turn(client, cid, FOLLOWUP)
    assert len(provider.inputs) == 1 and FOLLOWUP in provider.inputs[0]
    with subtests.test(surface="previously visible nickname in next model input"):
        assert NICK not in provider.inputs[0]
