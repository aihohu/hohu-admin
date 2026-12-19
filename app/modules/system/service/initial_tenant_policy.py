"""One fixed publication for a newly bootstrapped Hosted tenant, inside activation."""

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select

from app.constants import SUPER_ADMIN_ROLE_CODE
from app.core.authorization_plan import LockPlan, NewResource, ResourceKey
from app.core.authorization_plan import ResourceKind as K
from app.core.config import settings
from app.core.exceptions import BusinessException
from app.core.field_policy.documents import digest
from app.core.field_policy.qualification import Qualification
from app.core.id_generator import next_id
from app.db.base import user_roles
from app.modules.system.field_policy.user_list_policy import (
    initial_admin_policy,
    with_contact_defaults,
)
from app.modules.system.models.field_policy import FieldPolicyHead
from app.modules.system.models.role import Role
from app.modules.system.models.user import User
from app.modules.system.models.user_field_policy import (
    UserFieldPolicyGlobalGuard as Guard,
)
from app.modules.system.models.user_field_policy import (
    UserFieldPolicyState as Barrier,
)
from app.modules.system.service.generic_field_policy_service import (
    READY_FIELDS,
    failure,
)
from app.modules.system.service.generic_field_policy_service import (
    generic_field_policy_service as policies,
)


def blocked():
    return BusinessException(
        409, "租户初始字段策略未就绪", error_code="FIELD_POLICY_ACTIVATION_BLOCKED"
    )


@dataclass(frozen=True, slots=True)
class InitialPublication:
    # These are provenance identifiers, never a login or a delegated tenant identity.
    tenant_id: int
    actor_user_id: int
    role_id: int
    request_id: str
    revision_id: int
    manifest_id: int
    audit_id: int
    qualification: Qualification
    locks: LockPlan
    role_edit: bool = False


async def _initial_admin(db, tid):
    members = (
        await db.execute(
            select(User.user_id, Role.role_id, User.user_name, User.status)
            .select_from(User)
            .join(
                user_roles,
                (user_roles.c.user_id == User.user_id)
                & (user_roles.c.tenant_id == User.tenant_id),
            )
            .join(
                Role,
                (Role.role_id == user_roles.c.role_id)
                & (Role.tenant_id == user_roles.c.tenant_id),
            )
            .where(
                User.tenant_id == tid,
                Role.role_code == SUPER_ADMIN_ROLE_CODE,
                Role.status == "1",
            )
            .limit(2)
        )
    ).all()
    # Match the bootstrap seed, including disabled or unexpected extra members.
    if len(members) != 1 or members[0][2:] != ("admin", "1"):
        raise blocked()
    return members[0][:2]


async def _pristine(db, tid, catalog):
    head = await policies._head(db, tid)
    if (
        head["catalog_digest"] != catalog.digest
        or head["head_version"] != 1
        or head["rollout_state"] != "preparing"
        or head["ever_enforced"]
        or head["candidate_manifest_id"] is not None
        or not head["function_field_defaults"]
        or not head["role_field_save_enabled"]
        or not head["department_contact_defaults"]
    ):
        raise blocked()
    await policies._catalog(db, catalog)
    objects = await policies._objects(db, tid, catalog)
    if any(
        obj["mode"] != "legacy" or obj["ever_enforced"] or obj["object_version"] != 1
        for obj in objects
    ) or await policies._bindings(db, tid, catalog):
        raise blocked()
    return head, objects


async def plan_initial_publication(db, tx, row, audit, catalog, qualification):
    tid = row["tenant_id"]
    tx.assert_session(db)
    tx.assert_planning(tid, exclusive=True)
    head = await policies._head(db, tid, required=False)
    if head is None:
        if await db.scalar(select(FieldPolicyHead.tenant_id).limit(1)) is not None:
            raise failure()
        return None
    if head["ever_enforced"]:
        # Reactivation must use the sealed snapshot. Never promote pending edits.
        await policies.load_active(
            db, tx, tenant_id=tid, catalog=catalog, object_id="system.user", role_ids=()
        )
        return None
    if (
        (row["lifecycle_state"], row["status"]) != ("prepared", "2")
        or row["bootstrap_version"] != 1
        or type(qualification) is not Qualification
    ):
        raise blocked()
    qualification.verify(catalog, settings.RELEASE_BUILD_SHA)
    # Plan only the rows to be locked. Recheck the complete snapshot under lock.
    objects = await policies._objects(db, tid, catalog)
    uid, rid = await _initial_admin(db, tid)
    actor = audit.tenant.actor_user_id
    request = str(uuid4())
    revision, manifest, event = next_id(), next_id(), next_id()
    existing = (
        ResourceKey(K.USER, tid, uid),
        ResourceKey(K.ROLE, tid, rid),
        ResourceKey(K.USER_ROLES, tid, (uid, rid)),
        ResourceKey(K.FIELD_POLICY_HEAD, tid, tid),
        *(ResourceKey(K.FIELD_POLICY_OBJECT, tid, obj["object_id"]) for obj in objects),
    )
    new = tuple(
        NewResource(ResourceKey(kind, tid, value))
        for kind, value in (
            (K.FIELD_POLICY_BINDING, (rid, "system.user")),
            (K.FIELD_POLICY_REVISION, revision),
            (K.FIELD_POLICY_MANIFEST, manifest),
            (K.FIELD_POLICY_ITEM, (manifest, rid, "system.user")),
            (K.FIELD_POLICY_AUDIT, event),
            (K.FIELD_POLICY_REQUEST, (actor, request)),
        )
    )
    return InitialPublication(
        tid,
        actor,
        rid,
        request,
        revision,
        manifest,
        event,
        qualification,
        LockPlan(existing, new),
    )


async def publish_initial_policy(db, tx, plan, audit, catalog):
    """Validate the sealed default and consume readiness under the same G/B locks."""
    tid = plan.tenant_id
    tx.assert_session(db)
    tx.assert_held(*plan.locks.existing)
    uid, rid = await _initial_admin(db, tid)
    tx.assert_held(ResourceKey(K.USER_ROLES, tid, (uid, rid)))
    if rid != plan.role_id:
        raise blocked()
    head, objects = await _pristine(db, tid, catalog)
    barrier = (
        (await db.execute(select(Barrier.__table__).where(Barrier.tenant_id == tid)))
        .mappings()
        .one()
    )
    if barrier["ever_enforced"] or barrier["mode"] != "legacy":
        raise blocked()
    command = {
        "action": "publish",
        "role_id": rid,
        "object_id": "system.user",
        "binding_version": 0,
        "request_id": plan.request_id,
        "rules": {
            "list_policy": with_contact_defaults(initial_admin_policy()),
            "rules": [],
        },
        "reason": "Hosted tenant initial user policy",
        "expected_version": 1,
    }
    async with tx.generic_policy_change(
        tid,
        action="publish",
        actor_user_id=plan.actor_user_id,
        request_id=plan.request_id,
        activation=audit,
    ):
        await policies._publish(db, tx, plan, plan, catalog, command, (), head)
        items = policies._item_rows(await policies._bindings(db, tid, catalog))
        sealed = await policies._build(tx, plan, plan, catalog, head, objects, items)
        pending = {**head, **sealed}
        ready, _ = await policies._transition(
            db, tx, plan, plan, catalog, {"action": "ready"}, pending, objects, barrier
        )
        pending.update(
            ready,
            ready_b_epoch=barrier["epoch"],
            ready_g_epoch=await db.scalar(
                select(Guard.epoch).where(Guard.guard_id == 1)
            ),
        )
        active, mirror = await policies._transition(
            db,
            tx,
            plan,
            plan,
            catalog,
            {"action": "activate"},
            pending,
            objects,
            barrier,
        )
        g, b = await tx.generic_epoch(
            expected_epoch=barrier["epoch"], user_mirror=mirror
        )
        await tx.update_held(
            ResourceKey(K.FIELD_POLICY_HEAD, tid, tid),
            {**READY_FIELDS, **active, **sealed, "head_version": 2},
            expected={"head_version": 1},
        )
        manifest = active["active_manifest_digest"]
        result = {
            "headVersion": 2,
            "epoch": b,
            "activeManifestDigest": manifest,
            "revisionId": str(plan.revision_id),
        }
        await tx.insert_reserved(
            ResourceKey(K.FIELD_POLICY_AUDIT, tid, plan.audit_id),
            {
                "actor_user_id": plan.actor_user_id,
                "role_id": rid,
                "object_id": "system.user",
                "action": "publish",
                "reason": command["reason"],
                "request_id": plan.request_id,
                "before_digest": None,
                "after_digest": manifest,
                "before_version": 1,
                "after_version": 2,
                "g_epoch": g,
                "b_epoch": b,
            },
        )
        await tx.insert_reserved(
            ResourceKey(
                K.FIELD_POLICY_REQUEST, tid, (plan.actor_user_id, plan.request_id)
            ),
            {
                "command_digest": digest(command),
                "receipt": result,
                "receipt_digest": digest(result),
                "manifest_id": plan.manifest_id,
                "manifest_digest": manifest,
                "revision_id": plan.revision_id,
                "role_id": rid,
                "object_id": "system.user",
            },
        )
        return manifest
