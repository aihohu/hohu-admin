"""Planned generic policy persistence. Current management authority belongs to owner."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, Text, select, tuple_

from app.core.authorization_plan import LockPlan, NewResource, ResourceKey
from app.core.authorization_plan import ResourceKind as K
from app.core.config import settings
from app.core.exceptions import BusinessException
from app.core.field_policy import Access, FieldRef, Grant
from app.core.field_policy.contracts import canonical, identity, require
from app.core.field_policy.documents import (
    catalog_parts,
    digest,
)
from app.core.id_generator import next_id
from app.core.tenant_scope import require_tenant_context
from app.db.authorization_plan_session import AuthorizationPlanSession
from app.modules.system.field_policy.defaults_review import defaults_stamp, open_review
from app.modules.system.field_policy.department_defaults import (
    CONTACT_MASKS,
    DEPT,
    cap_contact,
    department_grants,
    function_allows,
)
from app.modules.system.field_policy.management_defaults import management_grants
from app.modules.system.field_policy.management_preview import stale
from app.modules.system.field_policy.registry import MODULE_POLICIES
from app.modules.system.field_policy.user.field_policy import (
    IMPORT_REQUIREMENTS,
    ROLE_ASSIGNMENT_PERMISSION,
)
from app.modules.system.field_policy.user_list_policy import (
    DEFAULT,
    module_default_policy,
    object_uses,
    role_revision_rules,
    selected_grants,
    with_contact_defaults,
)
from app.modules.system.field_policy.user_list_policy import (
    load_policy_rules as load_rules,
)
from app.modules.system.models.field_policy import (
    FieldCatalogObject as CatalogObject,
)
from app.modules.system.models.field_policy import (
    FieldCatalogSnapshot as CatalogRow,
)
from app.modules.system.models.field_policy import (
    FieldPolicyBinding as Binding,
)
from app.modules.system.models.field_policy import (
    FieldPolicyHead as Head,
)
from app.modules.system.models.field_policy import (
    FieldPolicyManifest as Manifest,
)
from app.modules.system.models.field_policy import (
    FieldPolicyObjectState as ObjectState,
)
from app.modules.system.models.field_policy import (
    FieldPolicyRequest as Request,
)
from app.modules.system.models.field_policy import (
    FieldPolicyRevision as Revision,
)
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.models.user_field_policy import (
    UserFieldPolicyGlobalGuard as Guard,
)
from app.modules.system.models.user_field_policy import UserFieldPolicyState as Barrier
from app.modules.system.service.authorization_read_budget import (
    AuthorizationReadBudget,
    bounded_authorization_reads,
)
from app.modules.system.service.generic_field_policy_state import (
    read_manifest,
    transition,
)
from app.modules.system.service.list_snapshot_cache import SnapshotCache
from app.modules.system.service.verified_policy_documents import documents_for

READY_FIELDS = {
    "ready_manifest_digest": None,
    "qualification_digest": None,
    "ready_g_epoch": None,
    "ready_b_epoch": None,
    "ready_until": None,
}


def failure(code="FIELD_POLICY_UNAVAILABLE", status=503):
    return BusinessException(status, "字段策略持久化状态不可用", error_code=code)


def key(kind, tenant_id, value):
    return ResourceKey(kind, tenant_id, value)


def request_identity(value):
    require(type(value) is str and len(value) == 36)
    try:
        require(str(UUID(value)) == value)
    except ValueError:
        raise failure("FIELD_POLICY_INVALID", 400) from None


def command_bytes(command):
    require(type(command) is dict)
    action = command.get("action")
    extra = {
        "publish": {"role_id", "object_id", "binding_version", "rules"},
        "save_role": {"role_id", "object_id", "binding_version", "rules"},
        "archive": {"role_id", "object_id", "binding_version"},
        "migrate": {"stamp", "review", "actor_version", "expected_epoch"},
        "build": set(),
        "ready": {"expected_epoch"},
        "activate": {"expected_epoch"},
        "freeze": {"expected_epoch", "object_id"},
    }
    require(type(action) is str and action in extra)
    if action == "save_role" and "additional" in command:
        extra[action].update({"additional", "permissions_digest", "expected_epoch"})
        require(
            type(command["additional"]) is list
            and type(command.get("permissions_digest")) is str
        )
        seen = {command.get("object_id")}
        for entry in command["additional"]:
            require(
                type(entry) is dict
                and set(entry) == {"object_id", "binding_version", "rules"}
            )
            require(
                type(entry["binding_version"]) is int
                and 0 <= entry["binding_version"] < 2**63 - 1
            )
            require(type(entry["object_id"]) is str and entry["object_id"] not in seen)
            seen.add(entry["object_id"])
    if action == "migrate" and "confirm_effective_save" in command:
        require(command["confirm_effective_save"] is True)
        extra[action].add("confirm_effective_save")
    require(
        set(command)
        == {"action", "request_id", "expected_version", "reason"} | extra[action]
    )
    for name in ("expected_version", "expected_epoch", "binding_version"):
        if name in command:
            require(
                type(command[name]) is int
                and (0 if name == "binding_version" else 1) <= command[name] < 2**63 - 1
            )
    require(
        type(command["reason"]) is str
        and 1 <= len(command["reason"].strip()) <= 500
        and command["reason"].isprintable()
    )
    request_identity(command["request_id"])
    if "role_id" in command:
        require(type(command["role_id"]) is int)
        identity(str(command["role_id"]))
    return canonical(
        command, 4 * 1024 * 1024 if "additional" in command else 512 * 1024
    )


def publication_targets(cmd):
    return (cmd, *(cmd | item for item in cmd.get("additional", ())))


def manifest_document(catalog, tenant_id, base, objects, items):
    action, adapter = catalog_parts(catalog)
    return {
        "schema_version": 2,
        "tenant_id": str(tenant_id),
        "base_active_digest": base,
        "catalog_digest": catalog.digest,
        "action_catalog_digest": action,
        "adapter_digest": adapter,
        "objects": sorted(objects),
        "items": sorted(items, key=lambda row: (int(row["role_id"]), row["object_id"])),
    }


@dataclass(frozen=True, slots=True)
class GenericPolicyPlan:
    transaction: object
    tenant_id: int
    actor_id: int
    catalog_digest: str
    command: bytes
    lock_plan: LockPlan
    revision_id: int
    manifest_id: int
    audit_id: int
    qualification: object = None
    active_items: tuple = ()
    role_edit: bool = False
    additional_revisions: tuple[int, ...] = ()


class GenericFieldPolicyService:
    def __init__(self):
        # Keys are live authorization transactions, never sessions or actor IDs.
        # Values contain no ORM rows, transaction references or mutable admission.
        self._active_facts = WeakKeyDictionary()
        self._stamp_facts = WeakKeyDictionary()
        self.list_snapshots = SnapshotCache()

    async def load_active(
        self,
        db,
        tx,
        *,
        tenant_id,
        catalog,
        object_id,
        role_ids,
        management_actions=(),
        management_roles=None,
        list_defaults=False,
        read_default_roles=(),
        department_roles=None,
        creating_roles=None,
    ):
        grants = await self.load_active_objects(
            db,
            tx,
            tenant_id=tenant_id,
            catalog=catalog,
            object_ids={object_id},
            role_ids=role_ids,
            management_actions=management_actions,
            management_roles=management_roles,
            list_defaults=list_defaults,
            read_default_roles=read_default_roles,
            department_roles=department_roles,
            creating_roles=creating_roles,
        )
        if grants is None:
            raise failure()
        return grants

    async def load_active_objects(
        self,
        db,
        tx,
        *,
        tenant_id,
        catalog,
        object_ids,
        role_ids,
        management_actions=(),
        management_roles=None,
        list_defaults=False,
        read_default_roles=(),
        department_roles=None,
        creating_roles=None,
        reuse_list_snapshot=False,
        stamp_only=False,
    ):
        """Read one active manifest for all dependencies. Only a missing head returns None."""
        tx.assert_session(db)
        tx.assert_barrier(tenant_id)
        require(bool(object_ids))
        require(
            not stamp_only
            or (
                object_ids == {"ai.message"}
                and role_ids == ()
                and not reuse_list_snapshot
            )
        )
        require(type(role_ids) is tuple and len(role_ids) <= 4096)
        for role_id in role_ids:
            identity(role_id)
        selected_roles = frozenset(role_ids)
        with bounded_authorization_reads(
            db, AuthorizationReadBudget(max_bytes=128 * 1024 * 1024)
        ):
            head = await self._head(db, tenant_id, required=False)
            if head is None:
                return None
            objects = await self._objects(db, tenant_id, catalog)
            states = {
                r["object_id"]: r for r in objects if r["object_id"] in object_ids
            }
            if (
                head["catalog_digest"] != catalog.digest
                or head["rollout_state"] == "preparing"
                or head["active_manifest_id"] is None
                or states.keys() != object_ids
                or any(state["mode"] != "enforcing" for state in states.values())
            ):
                raise failure()
            cache_key = (
                tenant_id,
                catalog.digest,
                head["active_manifest_id"],
                head["active_manifest_digest"],
            )

            async def load_verified():
                await self._catalog(db, catalog)
                department_followers = set()
                user_modes = set()
                _, items, grants = await read_manifest(
                    db,
                    tenant_id=tenant_id,
                    manifest_id=head["active_manifest_id"],
                    expected_digest=head["active_manifest_digest"],
                    catalog=catalog,
                    load_grants=not stamp_only,
                    department_defaults=None if stamp_only else department_followers,
                    user_modes=None if stamp_only else user_modes,
                )
                object_digests = tuple(
                    (
                        name,
                        digest(
                            {
                                "catalog": catalog.digest,
                                "object": name,
                                "items": [i for i in items if i["object_id"] == name],
                            },
                            4 * 1024 * 1024,
                        ),
                    )
                    for name in catalog.objects
                )
                bound = frozenset((i["object_id"], i["role_id"]) for i in items)
                return (
                    tuple(grants),
                    object_digests,
                    bound,
                    frozenset(department_followers),
                    frozenset(user_modes),
                )

            bind = db.get_bind() if reuse_list_snapshot else None
            if isinstance(bind, Engine) and tx.holds_shared_read_barriers(tenant_id):
                facts = await self.list_snapshots.get(
                    (bind, bind.pool, *cache_key), load_verified
                )
            else:
                cache = self._stamp_facts if stamp_only else self._active_facts
                cached = cache.get(tx)
                if cached is None or cached[0] != cache_key:
                    cached = (cache_key, await load_verified())
                    cache[tx] = cached
                facts = cached[1]
            grants, object_digests, bound, department_followers, user_modes = facts
            expected = dict(object_digests)
            if any(
                state["active_object_digest"] != expected[name]
                for name, state in states.items()
            ):
                raise failure()
            defaults = ()
            if "system.user" in states and (
                list_defaults or read_default_roles and head["function_field_defaults"]
            ):
                policy = (
                    with_contact_defaults(DEFAULT)
                    if head["function_field_defaults"]
                    else DEFAULT
                )
                eligible = (
                    selected_roles
                    if list_defaults
                    else selected_roles.intersection(read_default_roles)
                )
                defaults = tuple(
                    g
                    for rid in sorted(eligible)
                    if ("system.user", rid) not in bound
                    for g in selected_grants(tenant_id, rid, policy)
                    if list_defaults
                    or g.access.purpose in {"management.read", "management.query"}
                )
            if (
                creating_roles
                and "system.user" in states
                and head["function_field_defaults"]
            ):
                # Creation only. Keep historical raw bindings and any explicit
                # relationship decision, including an explicit deny, authoritative.
                replace_access = Access("replace", "management.relations")
                existing = {
                    (g.role_id, g.ref.field_id)
                    for g in grants
                    if g.ref.object_id == "system.user" and g.access == replace_access
                }
                defaults += tuple(
                    Grant(tenant_id, rid, FieldRef("system.user", name), replace_access)
                    for rid, (_, codes) in creating_roles.items()
                    if rid in selected_roles
                    and (("system.user", rid) not in bound or rid in user_modes)
                    for name, code in (
                        ("roles", ROLE_ASSIGNMENT_PERMISSION),
                        ("departments", "system:dept:list"),
                    )
                    if code in codes and (rid, name) not in existing
                )
            if head["function_field_defaults"] and selected_roles:
                if management_actions:
                    defaults += management_grants(
                        catalog,
                        tenant_id,
                        states,
                        selected_roles,
                        bound,
                        management_actions,
                        management_roles or {},
                    )
                for name in sorted(states.keys() & MODULE_POLICIES.keys()):
                    unbound = [
                        rid for rid in selected_roles if (name, rid) not in bound
                    ]
                    if not unbound:
                        continue
                    uses = object_uses(catalog, name)
                    policy = module_default_policy(uses)
                    defaults += tuple(
                        g
                        for rid in sorted(unbound)
                        for g in selected_grants(
                            tenant_id, rid, policy, object_id=name, uses=uses
                        )
                    )
            if DEPT in states and head["department_contact_defaults"]:
                # Match a department name only, never grant other import sources.
                match = Access("exact", "import", "match")
                dept_name = FieldRef(DEPT, "dept_name")
                if "transfer.user-import" in catalog.actions:
                    existing = {
                        g.role_id
                        for g in grants
                        if g.ref == dept_name and g.access == match
                    }
                    defaults += tuple(
                        Grant(tenant_id, rid, dept_name, match)
                        for rid, (_, codes) in (department_roles or {}).items()
                        if rid in selected_roles
                        and rid not in existing
                        and ((DEPT, rid) not in bound or rid in department_followers)
                        and IMPORT_REQUIREMENTS <= codes
                    )
                defaults += tuple(
                    grant
                    for rid, facts in (department_roles or {}).items()
                    if rid in selected_roles
                    and ((DEPT, rid) not in bound or rid in department_followers)
                    for grant in department_grants(catalog, tenant_id, rid, *facts)
                    if rid not in department_followers
                    or grant.ref.field_id not in CONTACT_MASKS
                )
            return defaults + tuple(
                cap_contact(g)
                if DEPT in states and head["department_contact_defaults"]
                else g
                for g in grants
                if g.role_id in selected_roles and g.ref.object_id in states
                if g.ref.object_id != DEPT
                or g.role_id not in department_followers
                or function_allows(
                    g.access, *(department_roles or {}).get(g.role_id, (False, ()))
                )
            )

    async def _head(self, db, tenant_id, *, required=True):
        row = (
            (
                await db.execute(
                    select(
                        Head.__table__,
                        Tenant.function_field_defaults,
                        Tenant.department_contact_defaults,
                        Tenant.role_field_save_enabled,
                    )
                    .join(Tenant, Tenant.tenant_id == Head.tenant_id)
                    .where(Head.tenant_id == tenant_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        if required and row is None:
            raise failure()
        return row

    async def _catalog(self, db, catalog):
        row = (
            (
                await db.execute(
                    select(
                        CatalogRow.canonical_document.cast(Text).label("document_text"),
                        CatalogRow.action_catalog_digest,
                        CatalogRow.adapter_digest,
                    ).where(CatalogRow.catalog_digest == catalog.digest)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise failure()
        try:
            documents = documents_for(catalog)
            if documents.catalog_parts(row["document_text"]) != (
                row["action_catalog_digest"],
                row["adapter_digest"],
            ):
                raise failure()
        except BusinessException:
            raise failure() from None
        rows = (
            (
                await db.execute(
                    select(CatalogObject.__table__)
                    .where(CatalogObject.catalog_digest == catalog.digest)
                    .limit(65)
                )
            )
            .mappings()
            .all()
        )
        if {r["object_id"] for r in rows} != set(catalog.objects):
            raise failure()
        for item in rows:
            if (
                item["domain_kind"],
                item["schema_digest"],
                item["adapter_version"],
            ) != documents.objects[item["object_id"]]:
                raise failure()

    async def _objects(self, db, tenant_id, catalog):
        rows = (
            (
                await db.execute(
                    select(ObjectState.__table__)
                    .where(ObjectState.tenant_id == tenant_id)
                    .order_by(ObjectState.object_id)
                    .limit(65)
                )
            )
            .mappings()
            .all()
        )
        expected = {
            obj.object_id
            for obj in catalog.objects.values()
            if obj.domain_kind == "tenant"
        }
        if {r["object_id"] for r in rows} != expected or any(
            r["catalog_digest"] != catalog.digest for r in rows
        ):
            raise failure()
        return rows

    async def effective_binding(
        self, db, tenant_id, catalog, head, role_id, object_id, candidate
    ):
        """Resolve the selected role's immutable revision in the active manifest."""
        _, items, _ = await read_manifest(
            db,
            tenant_id=tenant_id,
            manifest_id=head["active_manifest_id"],
            expected_digest=head["active_manifest_digest"],
            catalog=catalog,
            load_grants=False,
        )
        item = next(
            (
                i
                for i in items
                if i["role_id"] == str(role_id) and i["object_id"] == object_id
            ),
            None,
        )
        if item is None:
            return None
        revision_id = int(item["revision_id"])
        if (
            candidate
            and candidate["revision_id"] == revision_id
            and candidate["archived_at"] is None
        ):
            return candidate
        rules = await db.scalar(
            select(Revision.rules).where(
                Revision.tenant_id == tenant_id,
                Revision.role_id == role_id,
                Revision.object_id == object_id,
                Revision.revision_id == revision_id,
                Revision.catalog_digest == catalog.digest,
                Revision.rules_digest == item["rules_digest"],
            )
        )
        if rules is None or digest(rules) != item["rules_digest"]:
            raise failure()
        return {"revision_id": revision_id, "rules": rules, "archived_at": None}

    async def _bindings(self, db, tenant_id, catalog, *, role_ids=None):
        b, r = Binding.__table__, Revision.__table__
        rows, last = [], (0, "")
        while True:
            page = (
                (
                    await db.execute(
                        select(b, r.c.rules, r.c.rules_digest, r.c.catalog_digest)
                        .join(
                            r,
                            (b.c.tenant_id == r.c.tenant_id)
                            & (b.c.role_id == r.c.role_id)
                            & (b.c.object_id == r.c.object_id)
                            & (b.c.revision_id == r.c.revision_id),
                        )
                        .where(
                            b.c.tenant_id == tenant_id,
                            *(
                                (b.c.role_id.in_(role_ids),)
                                if role_ids is not None
                                else ()
                            ),
                            tuple_(b.c.role_id, b.c.object_id) > last,
                        )
                        .order_by(b.c.role_id, b.c.object_id)
                        .limit(16)
                    )
                )
                .mappings()
                .all()
            )
            if not page:
                return rows
            for row in page:
                if (
                    row["catalog_digest"] != catalog.digest
                    or digest(row["rules"]) != row["rules_digest"]
                ):
                    raise failure()
                load_rules(
                    catalog,
                    row["rules"],
                    tenant_id=tenant_id,
                    role_id=row["role_id"],
                    object_id=row["object_id"],
                )
                rows.append(row)
            require(len(rows) <= 16384)
            last = (page[-1]["role_id"], page[-1]["object_id"])

    @staticmethod
    def _item_rows(bindings):
        return [
            {
                "role_id": str(row["role_id"]),
                "object_id": row["object_id"],
                "revision_id": str(row["revision_id"]),
                "rules_digest": row["rules_digest"],
            }
            for row in bindings
            if row["archived_at"] is None
        ]

    async def receipt(
        self, db, *, tenant, request_id, command_digest=None, manifest_target=None
    ):
        require_tenant_context(tenant)
        request_identity(request_id)
        row = (
            (
                await db.execute(
                    select(Request.__table__).where(
                        Request.tenant_id == tenant.tenant_id,
                        Request.actor_user_id == tenant.actor_user_id,
                        Request.request_id == request_id,
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        if command_digest is not None and row["command_digest"] != command_digest:
            raise failure("FIELD_POLICY_REQUEST_CONFLICT", 409)
        if manifest_target is not None:
            manifest_id, manifest_digest, catalog_digest = manifest_target
            if (row["manifest_id"], row["manifest_digest"]) != (
                manifest_id,
                manifest_digest,
            ) or await db.scalar(
                select(Manifest.catalog_digest).where(
                    Manifest.tenant_id == tenant.tenant_id,
                    Manifest.manifest_id == manifest_id,
                    Manifest.digest == manifest_digest,
                    Manifest.status == "sealed",
                )
            ) != catalog_digest:
                raise failure("FIELD_POLICY_REQUEST_CONFLICT", 409)
        if digest(row["receipt"]) != row["receipt_digest"]:
            raise failure()
        return row["receipt"]

    async def plan(
        self, db, tx, *, tenant, catalog, command, qualification=None, role_edit=False
    ):
        require_tenant_context(tenant)
        require(isinstance(db, AuthorizationPlanSession))
        tx.assert_session(db)
        tx.assert_planning(tenant.tenant_id, exclusive=True)
        encoded = command_bytes(command)
        cmd = json.loads(encoded)
        require("additional" not in cmd or role_edit)
        targets = publication_targets(cmd)
        tid = tenant.tenant_id
        with bounded_authorization_reads(
            db, AuthorizationReadBudget(max_bytes=128 * 1024 * 1024)
        ):
            await self._catalog(db, catalog)
            head = await self._head(db, tid)
            require(head["catalog_digest"] == catalog.digest)
            objects = await self._objects(db, tid, catalog)
            switching = cmd["action"] == "migrate"
            target_roles = (cmd["role_id"],) if cmd["action"] == "save_role" else None
            bindings = (
                ()
                if switching
                else await self._bindings(db, tid, catalog, role_ids=target_roles)
            )
            roles = (
                ()
                if switching
                else tuple(
                    (
                        await db.scalars(
                            select(Role.role_id)
                            .where(Role.tenant_id == tid)
                            .order_by(Role.role_id)
                            .limit(4097)
                        )
                    ).all()
                )
            )
            require(len(roles) <= 4096)
            if "role_id" in cmd:
                require(
                    cmd["role_id"] in roles
                    and cmd["object_id"] in {row["object_id"] for row in objects}
                )
            if cmd["action"] in {"publish", "save_role"}:
                for target in targets:
                    load_rules(
                        catalog,
                        target["rules"],
                        tenant_id=tid,
                        role_id=cmd["role_id"],
                        object_id=target["object_id"],
                    )
            prior = await self.receipt(
                db,
                tenant=tenant,
                request_id=cmd["request_id"],
                command_digest=digest(cmd, 4 * 1024 * 1024),
            )
            active_items = ()
            if cmd["action"] == "save_role" and prior is None:
                if (
                    not head["role_field_save_enabled"]
                    or head["rollout_state"] != "enforcing"
                    or not {t["object_id"] for t in targets}
                    <= {
                        obj["object_id"]
                        for obj in objects
                        if obj["mode"] == "enforcing"
                    }
                ):
                    raise failure("FIELD_POLICY_ACTIVATION_BLOCKED", 409)
                _, active_items, _ = await read_manifest(
                    db,
                    tenant_id=tid,
                    manifest_id=head["active_manifest_id"],
                    expected_digest=head["active_manifest_digest"],
                    catalog=catalog,
                    load_grants=False,
                )
                replaced = {(cmd["role_id"], t["object_id"]) for t in targets}
                active_items = tuple(
                    item
                    for item in active_items
                    if (int(item["role_id"]), item["object_id"]) not in replaced
                )
        existing = {
            key(K.FIELD_POLICY_HEAD, tid, tid),
            key(K.USER, tid, tenant.actor_user_id),
        }
        if switching:
            existing.add(key(K.TENANT, None, tid))
        existing.update(key(K.ROLE, tid, rid) for rid in roles)
        existing.update(
            key(K.FIELD_POLICY_OBJECT, tid, row["object_id"]) for row in objects
        )
        existing.update(
            key(K.FIELD_POLICY_BINDING, tid, (row["role_id"], row["object_id"]))
            for row in bindings
        )
        existing.update(
            key(K.FIELD_POLICY_REVISION, tid, row["revision_id"]) for row in bindings
        )
        for name in ("active_manifest_id", "candidate_manifest_id"):
            if head[name] is not None:
                existing.add(key(K.FIELD_POLICY_MANIFEST, tid, head[name]))
        revision_id, manifest_id, audit_id = next_id(), next_id(), next_id()
        additional_revisions = tuple(next_id() for _ in targets[1:])
        new = []
        if prior is not None:
            existing.add(
                key(
                    K.FIELD_POLICY_REQUEST,
                    tid,
                    (tenant.actor_user_id, cmd["request_id"]),
                )
            )
        else:
            new = [
                NewResource(key(K.FIELD_POLICY_AUDIT, tid, audit_id)),
                NewResource(
                    key(
                        K.FIELD_POLICY_REQUEST,
                        tid,
                        (tenant.actor_user_id, cmd["request_id"]),
                    )
                ),
            ]
            if cmd["action"] in {"publish", "save_role"}:
                for target, rid in zip(
                    targets, (revision_id, *additional_revisions), strict=True
                ):
                    new.append(NewResource(key(K.FIELD_POLICY_REVISION, tid, rid)))
                    binding_key = key(
                        K.FIELD_POLICY_BINDING,
                        tid,
                        (cmd["role_id"], target["object_id"]),
                    )
                    if binding_key not in existing:
                        new.append(NewResource(binding_key))
            if cmd["action"] in {"build", "save_role"}:
                if cmd["action"] == "save_role":
                    existing.update(
                        key(K.FIELD_POLICY_REVISION, tid, int(item["revision_id"]))
                        for item in active_items
                    )
                    items = (*active_items, *targets)
                else:
                    items = self._item_rows(bindings)
                new.append(NewResource(key(K.FIELD_POLICY_MANIFEST, tid, manifest_id)))
                new.extend(
                    NewResource(
                        key(
                            K.FIELD_POLICY_ITEM,
                            tid,
                            (manifest_id, int(row["role_id"]), row["object_id"]),
                        )
                    )
                    for row in items
                )
        return GenericPolicyPlan(
            tx,
            tid,
            tenant.actor_user_id,
            catalog.digest,
            encoded,
            LockPlan(tuple(existing), tuple(new)),
            revision_id,
            manifest_id,
            audit_id,
            qualification,
            active_items,
            role_edit,
            additional_revisions,
        )

    async def apply(self, db, tx, plan, *, tenant, catalog):
        require(
            type(plan) is GenericPolicyPlan
            and plan.transaction is tx
            and (plan.tenant_id, plan.actor_id, plan.catalog_digest)
            == (tenant.tenant_id, tenant.actor_user_id, catalog.digest)
        )
        tx.assert_session(db)
        tx.assert_held(*plan.lock_plan.existing)
        cmd = json.loads(plan.command)
        prior = await self.receipt(
            db,
            tenant=tenant,
            request_id=cmd["request_id"],
            command_digest=digest(cmd, 4 * 1024 * 1024),
        )
        if prior is not None:
            return prior
        with bounded_authorization_reads(
            db, AuthorizationReadBudget(max_bytes=128 * 1024 * 1024)
        ):
            head = await self._head(db, tenant.tenant_id)
            if head["head_version"] != cmd["expected_version"]:
                raise failure("FIELD_POLICY_VERSION_CONFLICT", 409)
            await self._catalog(db, catalog)
            objects = await self._objects(db, tenant.tenant_id, catalog)
            switching = cmd["action"] == "migrate"
            bindings = (
                ()
                if switching
                else await self._bindings(
                    db,
                    tenant.tenant_id,
                    catalog,
                    role_ids=(cmd["role_id"],)
                    if cmd["action"] == "save_role"
                    else None,
                )
            )
            for row in bindings:
                tx.assert_held(
                    key(
                        K.FIELD_POLICY_BINDING,
                        tenant.tenant_id,
                        (row["role_id"], row["object_id"]),
                    )
                )
            barrier = (
                (
                    await db.execute(
                        select(Barrier.__table__).where(
                            Barrier.tenant_id == tenant.tenant_id
                        )
                    )
                )
                .mappings()
                .one()
            )
            if "expected_epoch" in cmd and cmd["expected_epoch"] != barrier["epoch"]:
                raise failure("FIELD_POLICY_VERSION_CONFLICT", 409)
            saving_role = cmd["action"] == "save_role"
            audit_action = "publish" if saving_role else cmd["action"]
            async with tx.generic_policy_change(
                tenant.tenant_id,
                action=audit_action,
                actor_user_id=tenant.actor_user_id,
                request_id=cmd["request_id"],
            ):
                changes = dict(READY_FIELDS, head_version=head["head_version"] + 1)
                user_mirror = None
                switched = {}
                if switching:
                    if plan.qualification is None:
                        raise failure("FIELD_POLICY_ACTIVATION_BLOCKED", 409)
                    plan.qualification.verify(catalog, settings.RELEASE_BUILD_SHA)
                    g = await db.scalar(select(Guard.epoch).where(Guard.guard_id == 1))
                    stamp = defaults_stamp(
                        tenant.tenant_id, catalog, head, g, barrier["epoch"]
                    )
                    if (
                        cmd["stamp"] != stamp
                        or head["rollout_state"] != "enforcing"
                        or not head["active_manifest_id"]
                        or any(o["mode"] != "enforcing" for o in objects)
                        or not head["role_field_save_enabled"]
                        and not cmd.get("confirm_effective_save")
                        or head["function_field_defaults"]
                        and head["department_contact_defaults"]
                        and head["role_field_save_enabled"]
                    ):
                        raise stale()
                    count, impact = open_review(
                        cmd["review"], tenant, cmd["actor_version"], stamp, None
                    )
                    await tx.enable_tenant_defaults(tenant.tenant_id, head)
                    switched = {
                        "operation": "defaults-confirm",
                        "previousRoleFieldSaveEnabled": head["role_field_save_enabled"],
                        "roleFieldSaveEnabled": True,
                        "stamp": stamp,
                        "impactDigest": impact,
                        "rolesReviewed": count,
                        "previousFunctionFieldDefaults": head[
                            "function_field_defaults"
                        ],
                        "previousDepartmentContactDefaults": head[
                            "department_contact_defaults"
                        ],
                        "functionFieldDefaults": True,
                        "departmentContactDefaults": True,
                    }
                elif audit_action in {"publish", "archive"}:
                    items = list(plan.active_items)
                    targets = publication_targets(cmd)
                    for target, rid in zip(
                        targets,
                        (plan.revision_id, *plan.additional_revisions),
                        strict=True,
                    ):
                        rules_digest = await self._publish(
                            db,
                            tx,
                            replace(plan, revision_id=rid),
                            tenant,
                            catalog,
                            target,
                            bindings,
                            head,
                        )
                        if saving_role:
                            items.append(
                                {
                                    "role_id": str(cmd["role_id"]),
                                    "object_id": target["object_id"],
                                    "revision_id": str(rid),
                                    "rules_digest": rules_digest,
                                }
                            )
                    changes.update(
                        candidate_manifest_id=None, candidate_manifest_digest=None
                    )
                    if saving_role:
                        items.sort(
                            key=lambda row: (int(row["role_id"]), row["object_id"])
                        )
                        sealed = await self._build(
                            tx, plan, tenant, catalog, head, objects, items
                        )
                        changes.update(
                            active_manifest_id=plan.manifest_id,
                            active_manifest_digest=sealed["candidate_manifest_digest"],
                        )
                        for target in targets:
                            obj = next(
                                o
                                for o in objects
                                if o["object_id"] == target["object_id"]
                            )
                            obj_digest = digest(
                                {
                                    "catalog": catalog.digest,
                                    "object": obj["object_id"],
                                    "items": [
                                        i
                                        for i in items
                                        if i["object_id"] == obj["object_id"]
                                    ],
                                },
                                4 * 1024 * 1024,
                            )
                            await tx.update_held(
                                key(
                                    K.FIELD_POLICY_OBJECT,
                                    tenant.tenant_id,
                                    obj["object_id"],
                                ),
                                {
                                    "object_version": obj["object_version"] + 1,
                                    "active_object_digest": obj_digest,
                                },
                            )
                            if obj["object_id"] == "system.user":
                                user_mirror = {
                                    "mode": "enforcing",
                                    "ever_enforced": True,
                                    "active_manifest_digest": obj_digest,
                                    "candidate_manifest_digest": obj_digest,
                                }
                elif cmd["action"] == "build":
                    changes.update(
                        await self._build(
                            tx,
                            plan,
                            tenant,
                            catalog,
                            head,
                            objects,
                            self._item_rows(bindings),
                        )
                    )
                else:
                    transition, user_mirror = await self._transition(
                        db, tx, plan, tenant, catalog, cmd, head, objects, barrier
                    )
                    changes.update(transition)
                g_epoch, b_epoch = await tx.generic_epoch(
                    expected_epoch=barrier["epoch"], user_mirror=user_mirror
                )
                if cmd["action"] == "ready":
                    changes.update(ready_g_epoch=g_epoch, ready_b_epoch=b_epoch)
                await tx.update_held(
                    key(K.FIELD_POLICY_HEAD, tenant.tenant_id, tenant.tenant_id),
                    changes,
                    expected={"head_version": head["head_version"]},
                )
                result = {
                    **switched,
                    "headVersion": changes["head_version"],
                    "epoch": b_epoch,
                    "candidateManifestDigest": changes.get(
                        "candidate_manifest_digest", head["candidate_manifest_digest"]
                    ),
                    "activeManifestDigest": changes.get(
                        "active_manifest_digest", head["active_manifest_digest"]
                    ),
                }
                revision_ref = {}
                if audit_action in {"publish", "archive"}:
                    revision_id = (
                        plan.revision_id
                        if audit_action == "publish"
                        else next(
                            row["revision_id"]
                            for row in bindings
                            if (row["role_id"], row["object_id"])
                            == (cmd["role_id"], cmd["object_id"])
                        )
                    )
                    revision_ref = {
                        "revision_id": revision_id,
                        "role_id": cmd["role_id"],
                        "object_id": cmd["object_id"],
                    }
                    result["revisionId"] = str(revision_id)
                    if "permissions_digest" in cmd:
                        result["permissionsDigest"] = cmd["permissions_digest"]
                        result["revisions"] = [
                            {"objectId": t["object_id"], "revisionId": str(rid)}
                            for t, rid in zip(
                                targets,
                                (plan.revision_id, *plan.additional_revisions),
                                strict=True,
                            )
                        ]
                        if plan.additional_revisions:
                            # Multi-object receipts reference the complete manifest.
                            revision_ref = {}
                            del result["revisionId"]
                await tx.insert_reserved(
                    key(K.FIELD_POLICY_AUDIT, tenant.tenant_id, plan.audit_id),
                    {
                        "actor_user_id": tenant.actor_user_id,
                        "role_id": cmd.get("role_id"),
                        "object_id": None
                        if plan.additional_revisions
                        else cmd.get("object_id"),
                        "action": audit_action,
                        "reason": cmd["reason"],
                        "request_id": cmd["request_id"],
                        "before_digest": switched.get(
                            "impactDigest",
                            head["active_manifest_digest"]
                            if saving_role
                            else head["candidate_manifest_digest"],
                        ),
                        "after_digest": digest(switched)
                        if switched
                        else (
                            result["activeManifestDigest"]
                            if saving_role
                            else result["candidateManifestDigest"]
                        ),
                        "before_version": head["head_version"],
                        "after_version": result["headVersion"],
                        "g_epoch": g_epoch,
                        "b_epoch": b_epoch,
                    },
                )
                await tx.insert_reserved(
                    key(
                        K.FIELD_POLICY_REQUEST,
                        tenant.tenant_id,
                        (tenant.actor_user_id, cmd["request_id"]),
                    ),
                    {
                        "command_digest": digest(cmd, 4 * 1024 * 1024),
                        "receipt": result,
                        "receipt_digest": digest(result),
                        "manifest_id": plan.manifest_id
                        if saving_role
                        else changes.get(
                            "candidate_manifest_id", head["candidate_manifest_id"]
                        ),
                        "manifest_digest": result["activeManifestDigest"]
                        if saving_role
                        else result["candidateManifestDigest"],
                        **revision_ref,
                    },
                )
                return result

    async def _publish(self, db, tx, plan, tenant, catalog, cmd, bindings, head):
        current = next(
            (
                row
                for row in bindings
                if (row["role_id"], row["object_id"])
                == (cmd["role_id"], cmd["object_id"])
            ),
            None,
        )
        before = current["binding_version"] if current else 0
        if before != cmd["binding_version"] or (
            cmd["action"] == "archive" and current is None
        ):
            raise failure("FIELD_POLICY_VERSION_CONFLICT", 409)
        binding_key = key(
            K.FIELD_POLICY_BINDING, tenant.tenant_id, (cmd["role_id"], cmd["object_id"])
        )
        rules_hash = None
        if cmd["action"] == "archive":
            changes = {"binding_version": before + 1, "archived_at": datetime.now(UTC)}
        else:
            rules = cmd["rules"]
            # Internal provisioning seeds a complete department baseline. All role
            # editors, including the maintenance command, are scoped from their first edit.
            bound_department = (
                cmd["object_id"] == DEPT
                and head["department_contact_defaults"]
                and current is not None
                and current["archived_at"] is None
            )
            if plan.role_edit or cmd["action"] == "save_role" or bound_department:
                # The receipt identifies the submitted command. The revision stores the complete policy.
                base = current
                if cmd["action"] == "save_role":
                    base = await self.effective_binding(
                        db,
                        tenant.tenant_id,
                        catalog,
                        head,
                        cmd["role_id"],
                        cmd["object_id"],
                        current,
                    )
                rules = role_revision_rules(catalog, cmd["object_id"], base, rules)
            load_rules(
                catalog,
                rules,
                tenant_id=tenant.tenant_id,
                role_id=cmd["role_id"],
                object_id=cmd["object_id"],
            )
            rules_hash = digest(rules)
            await tx.insert_reserved(
                key(K.FIELD_POLICY_REVISION, tenant.tenant_id, plan.revision_id),
                {
                    "role_id": cmd["role_id"],
                    "object_id": cmd["object_id"],
                    "revision_no": before + 1,
                    "catalog_digest": catalog.digest,
                    "rules": rules,
                    "rules_digest": rules_hash,
                    "actor_user_id": tenant.actor_user_id,
                },
            )
            changes = {
                "revision_id": plan.revision_id,
                "binding_version": before + 1,
                "archived_at": None,
            }
        if current is None:
            await tx.insert_reserved(binding_key, changes)
        else:
            await tx.update_held(
                binding_key, changes, expected={"binding_version": before}
            )

        return rules_hash

    async def _build(self, tx, plan, tenant, catalog, head, objects, items):
        document = manifest_document(
            catalog,
            tenant.tenant_id,
            head["active_manifest_digest"],
            [row["object_id"] for row in objects],
            items,
        )
        manifest_digest = digest(document, 4 * 1024 * 1024)
        action, adapter = catalog_parts(catalog)
        await tx.insert_reserved(
            key(K.FIELD_POLICY_MANIFEST, tenant.tenant_id, plan.manifest_id),
            {
                "manifest_version": head["head_version"] + 1,
                "base_active_digest": head["active_manifest_digest"],
                "catalog_digest": catalog.digest,
                "action_catalog_digest": action,
                "adapter_digest": adapter,
                "digest": manifest_digest,
                "expected_item_count": len(items),
                "created_by": tenant.actor_user_id,
            },
        )
        for item in items:
            await tx.insert_reserved(
                key(
                    K.FIELD_POLICY_ITEM,
                    tenant.tenant_id,
                    (plan.manifest_id, int(item["role_id"]), item["object_id"]),
                ),
                {
                    "revision_id": int(item["revision_id"]),
                    "catalog_digest": catalog.digest,
                    "rules_digest": item["rules_digest"],
                },
            )
        await tx.update_held(
            key(K.FIELD_POLICY_MANIFEST, tenant.tenant_id, plan.manifest_id),
            {"status": "sealed"},
            expected={"status": "building"},
        )
        return {
            "candidate_manifest_id": plan.manifest_id,
            "candidate_manifest_digest": manifest_digest,
        }

    async def _transition(
        self, db, tx, plan, tenant, catalog, cmd, head, objects, barrier
    ):
        # Qualification and complete active loading are shared with the runtime reader.

        return await transition(
            self, db, tx, plan, tenant, catalog, cmd, head, objects, barrier
        )


generic_field_policy_service = GenericFieldPolicyService()
