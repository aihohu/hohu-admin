"""Preparation has a closed local surface and never restores normal admission."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.component_version import VERSION
from app.core.exceptions import BusinessException
from app.core.field_policy import Catalog
from app.core.field_policy.console_origin import console_authority
from app.core.field_policy.documents import load_rules
from app.modules.system.field_policy.generic_compat import user_compat_object
from tools.ops.policy_preparation_identity import PreparationSessions
from tools.ops.policy_prepare import (
    PolicyPreparation,
    PreparationCommand,
    _evidence,
    create_app,
    require_normal_resume,
)


async def test_bootstrap_proof_uses_the_running_backend_version():
    guard = Mock()
    guard._record.return_value = {}
    guard.require_quiescent = AsyncMock()
    guard.manifest = SimpleNamespace(
        deployment_id="test", build_sha="a" * 40, digest="b" * 64
    )
    proof = await _evidence(guard, None, True)
    assert proof.component_version == VERSION
    assert proof.build_sha == guard.manifest.build_sha
    guard.require_quiescent.assert_awaited_once()


def test_duplicate_rule_alias_is_rejected():
    with pytest.raises(ValueError):
        PreparationCommand.normalize_keys(
            {"fieldId": "nickname", "field_id": "nickname"}, ("field_id", "mask_id")
        )


def test_displayed_rule_document_round_trips_through_command():
    payload = {
        "action": "publish",
        "requestId": "11111111-1111-1111-1111-111111111111",
        "expectedVersion": 1,
        "reason": "reviewed",
        "roleId": "201",
        "objectId": "system.user",
        "bindingVersion": 0,
        "rules": [
            {
                "fieldId": "nickname",
                "access": {
                    "operation": "read",
                    "purpose": "management.read",
                    "use": "",
                },
                "effect": "allow",
                "level": "plain",
                "maskId": None,
            }
        ],
    }
    command = PreparationCommand.model_validate(payload).root
    grants = load_rules(
        Catalog((user_compat_object(),), ()),
        command["rules"],
        tenant_id=0,
        role_id=201,
        object_id="system.user",
    )
    assert grants[0].ref.field_id == "nickname"


async def test_queued_request_cannot_reenter_finished_preparation():
    controller = object.__new__(PolicyPreparation)
    controller.lock = asyncio.Lock()
    controller.finished = asyncio.Event()
    await controller.lock.acquire()
    pending = asyncio.create_task(controller.execute("token", {"action": "read"}))
    await asyncio.sleep(0)
    controller.finished.set()
    controller.lock.release()
    with pytest.raises(BusinessException) as exc:
        await pending
    assert exc.value.error_code == "FIELD_POLICY_UNAVAILABLE"


async def test_failed_login_fence_invalidates_all_preparation_sessions(
    monkeypatch, tmp_path
):
    controller = object.__new__(PolicyPreparation)
    controller.lock = asyncio.Lock()
    controller.finished = asyncio.Event()
    controller.identities = PreparationSessions()
    controller.identities.issue(object())
    controller.guard = SimpleNamespace(directory=tmp_path)
    controller.processes, controller.bootstrap = None, True
    monkeypatch.setattr(
        "tools.ops.policy_prepare._evidence",
        AsyncMock(side_effect=RuntimeError("fence lost")),
    )
    with pytest.raises(RuntimeError):
        await controller.login({})
    assert controller.finished.is_set()
    assert controller.identities.tokens == {}


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "",
        "http://admin.example",
        "https://a/path",
        "https://user@a",
        "https://a/#b",
        "https://a:0",
        "https://a:65536",
    ],
)
def test_console_configuration_requires_one_canonical_origin(origin):
    with pytest.raises(ValueError):
        console_authority(origin)


async def test_explicit_console_host_and_origin_survive_tls_proxy():
    class Controller:
        async def login(self, _):
            return {"accepted": True}

    origin = "https://admin.example:9443"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(Controller(), console_origin=origin)
        ),
        base_url="http://127.0.0.1:9527",
    ) as client:
        path = "/policy-prepare/login"
        headers = {"Host": "admin.example:9443", "Origin": origin}
        assert (await client.post(path, headers=headers, json={})).status_code == 200
        for duplicate in (("Host", "localhost"), ("Origin", "https://other.example")):
            response = await client.post(
                path, headers=[*headers.items(), duplicate], json={}
            )
            assert response.status_code == 403
        for changes in (
            {"Origin": "https://other.example"},
            {"Host": "localhost", "X-Forwarded-Host": "admin.example:9443"},
        ):
            assert (
                await client.post(path, headers=headers | changes, json={})
            ).status_code == 403


async def test_cross_origin_and_rebinding_are_rejected_before_login():
    class Controller:
        async def login(self, _):
            pytest.fail("untrusted browser reached login")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(Controller())),
        base_url="http://127.0.0.1:8765",
    ) as client:
        for headers in ({"Origin": "http://evil.example"}, {"Host": "evil.example"}):
            assert (
                await client.post("/policy-prepare/login", json={}, headers=headers)
            ).status_code == 403


async def test_preparation_rejects_duplicate_keys_and_deep_json():
    class Controller:
        async def execute(self, *_):
            pytest.fail("invalid JSON reached the owner")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(Controller())),
        base_url="http://localhost",
        headers={"Authorization": "Bearer test-token"},
    ) as client:
        for body in (
            b'{"action":"receipt","action":"receipt","request_id":"x"}',
            b"[" * 2000 + b"]" * 2000,
        ):
            assert (
                await client.post("/policy-prepare/command", content=body)
            ).status_code == 400


async def test_only_preparation_routes_exist():
    calls = []

    class Controller:
        async def execute(self, token, command):
            calls.append((token, command))
            return {"headVersion": 1}

        async def finish(self, token):
            calls.append((token, "finish"))
            return {"state": "preparing-admission-closed"}

    app = create_app(Controller())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        for path in ("/system/user", "/auth/register", "/ai/chat", "/docs"):
            assert (await client.get(path)).status_code == 404
        assert (await client.get("/policy-prepare/catalog")).status_code == 401
        response = await client.get(
            "/policy-prepare/catalog", headers={"Authorization": "Bearer test-token"}
        )
        assert response.json() == {
            "code": 200,
            "msg": "操作成功",
            "data": {"headVersion": 1},
        }
        assert calls == [("test-token", {"action": "read"})]


async def test_preparation_rejects_oversized_and_unknown_commands():
    class Controller:
        async def execute(self, *_):
            pytest.fail("invalid input reached the owner")

    app = create_app(Controller())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer test-token"},
    ) as client:
        assert (
            await client.post("/policy-prepare/command", content=b"x" * (524288 + 1))
        ).status_code == 413
        assert (
            await client.post("/policy-prepare/command", json={"action": "raw-sql"})
        ).status_code == 400


def test_generic_preparation_marker_blocks_every_normal_resume(tmp_path):
    guard = SimpleNamespace(directory=tmp_path)
    require_normal_resume(guard)
    (tmp_path / "policy-prepare.json").write_text(
        '{"state":"preparing"}', encoding="utf-8"
    )
    with pytest.raises(BusinessException) as exc:
        require_normal_resume(guard)
    assert exc.value.error_code == "FIELD_POLICY_ACTIVATION_BLOCKED"
