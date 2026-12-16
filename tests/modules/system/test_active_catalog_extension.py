"""Maintenance may extend a reviewed catalog without granting an unpublished edit."""

from dataclasses import replace

import pytest

from app.core.exceptions import BusinessException
from app.core.field_policy import Catalog
from app.core.field_policy.documents import catalog_parts
from app.modules.system.data_scope_demo.field_policy import POLICY
from app.modules.system.models.field_policy import (
    FieldPolicyHead,
    FieldPolicyObjectState,
)
from app.modules.system.service import (
    active_catalog_extension,
    ordinary_catalog_upgrade,
)
from app.modules.system.service.generic_field_policy_state import read_manifest
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_catalog_reprepare_active import active, snapshot
from tests.modules.system.test_generic_policy_migration import BUILD, fence
from tests.modules.system.test_generic_policy_persistence import run
from tests.modules.system.test_generic_policy_transitions import command


@pytest.mark.parametrize("frozen", [False, True])
async def test_only_effective_items_follow_the_reviewed_extension(
    system_sessions, monkeypatch, frozen
):
    policies, activated, proof = await active(system_sessions, monkeypatch)
    _, plain, old = policies
    tid = 0
    sample = replace(
        POLICY,
        surface="sample",
        route_name="system_sample",
        object_spec=replace(POLICY.object_spec, object_id="system.sample"),
        permissions=tuple((op, f"system:sample:{op}") for op, _ in POLICY.permissions),
    )
    target = Catalog(
        (*old.objects.values(), sample.object_spec),
        (*old.actions.values(), *sample.actions()),
    )
    monkeypatch.setattr(
        active_catalog_extension, "MODULE_POLICIES", {"system.sample": sample}
    )
    monkeypatch.setattr(ordinary_catalog_upgrade, "production_catalog", lambda: target)
    result = await run(
        policies,
        command(
            "publish",
            int(activated["headVersion"]),
            role_id=201,
            object_id=POLICY.object_spec.object_id,
            binding_version=0,
            rules=[],
        ),
    )
    if frozen:
        await run(
            policies,
            command(
                "freeze",
                int(result["headVersion"]),
                expected_epoch=result["epoch"],
                object_id="system.user",
            ),
        )

    async def prepare():
        async with plain() as db:
            result = await ordinary_catalog_upgrade.prepare_catalog(
                db, fence=await fence(db), source_build=BUILD
            )
            await db.commit()
            return result

    before = await snapshot(plain)
    # Even authentic qualification for the *old* catalog cannot authorize the new one.
    monkeypatch.setattr(
        ordinary_catalog_upgrade, "read_server_qualification", lambda **_kwargs: proof
    )
    with pytest.raises(BusinessException):
        await prepare()
    assert await snapshot(plain) == before
    action, adapter = catalog_parts(target)
    new_proof = replace(
        proof,
        catalog_digest=target.digest,
        action_digest=action,
        adapter_digest=adapter,
    )
    monkeypatch.setattr(
        ordinary_catalog_upgrade,
        "read_server_qualification",
        lambda **_kwargs: new_proof,
    )
    migrated = await prepare()
    assert migrated["changedTenants"] == ["0", "1"]
    async with plain() as db:
        head = await db.get(FieldPolicyHead, tid)
        assert head.rollout_state == ("frozen" if frozen else "enforcing")
        _, items, _ = await read_manifest(
            db,
            tenant_id=tid,
            manifest_id=head.active_manifest_id,
            expected_digest=head.active_manifest_digest,
            catalog=target,
        )
        assert items == ()
        assert head.candidate_manifest_id is None
        obj = await db.get(FieldPolicyObjectState, (tid, "system.sample"))
        assert obj.mode == head.rollout_state and obj.ever_enforced
        assert (await db.get(FieldPolicyHead, 1)).active_manifest_id is None
    after = await snapshot(plain)
    assert (await prepare())["changedTenants"] == []
    assert await snapshot(plain) == after
