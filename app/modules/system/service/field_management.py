"""Management projections and preview preparation under the caller's G/B proof."""

from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import BusinessException
from app.core.field_policy.contracts import canonical, primitive
from app.core.field_policy.documents import (
    catalog_parts,
    digest,
    load_rules,
    rule_key,
    rules_document,
)
from app.db.base import role_menus
from app.modules.auth.permission_collect import collect_user_permission_codes
from app.modules.system.field_policy.department_defaults import (
    CONTACT_MASKS,
    DEPT,
    cap_contact,
    department_grants,
    department_revision_rules,
)
from app.modules.system.field_policy.management_preview import (
    issue_preview,
    verify_preview,
)
from app.modules.system.field_policy.user_list_policy import (
    CONTACTS,
    DEFAULT,
    editor_defaults,
    load_policy_rules,
    with_contact_defaults,
)
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.models.user_field_policy import (
    UserFieldPolicyGlobalGuard,
    UserFieldPolicyState,
)
from app.modules.system.schemas.field_management import parse_management
from app.modules.system.service.defaults_preview import defaults_preview
from app.modules.system.service.generic_field_policy_service import (
    generic_field_policy_service as policies,
)

ROLE_CONFIGURABLE_OBJECTS = frozenset({"system.user", "system.data_scope_demo", DEPT})


def forbidden():
    return BusinessException(
        403, "字段策略管理权限不足", error_code="FIELD_POLICY_MANAGEMENT_FORBIDDEN"
    )


def wire(value, name=""):
    """Do not transform field identifiers/enum values, only DTO member names."""
    from pydantic.alias_generators import to_camel  # noqa: PLC0415

    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {to_camel(k): wire(v, k) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [wire(v) for v in value]
    if type(value) is int and (
        name.endswith(("_id", "Id", "_version", "Version", "_epoch", "Epoch"))
        or name == "epoch"
    ):
        return str(value)
    return value


def field_metadata(field, *, masked_only=False):
    result = primitive(field)
    result["bulk_eligible"] = not field.structural and field.field_id not in {
        "password",
        "hashed_password",
        "auth_version",
        "tenant_id",
    }
    result["choices"] = []
    for access in field.accesses:
        # These recommendations are deliberately conservative; sensitive query is opt-in.
        safe = not field.structural and (
            access.operation == "read"
            or (
                access.operation in {"exact", "eq"}
                and access.purpose == "management.query"
                and access.use == "filter"
                and field.mask_id is None
                and not field.sources
            )
        )
        levels = ["unset", "deny"]
        if not field.structural:
            if access.operation in {"read", "export"}:
                if field.mask_id and field.read_cap in {"masked", "plain"}:
                    levels.append("masked")
                if field.read_cap == "plain" and not masked_only:
                    levels.append("plain")
            else:
                levels.append("allow")
        result["choices"].append(
            {"access": primitive(access), "values": levels, "safe_recommendation": safe}
        )
    return result


async def snapshot(db, tx, tenant, catalog, *, include_bindings=True):
    tx.assert_barrier(tenant.tenant_id)
    await policies._catalog(db, catalog)
    head = dict(await policies._head(db, tenant.tenant_id))
    objects = [
        dict(row) for row in await policies._objects(db, tenant.tenant_id, catalog)
    ]
    bindings = (
        await policies._bindings(db, tenant.tenant_id, catalog)
        if include_bindings
        else ()
    )
    g_epoch = await db.scalar(
        select(UserFieldPolicyGlobalGuard.epoch).where(
            UserFieldPolicyGlobalGuard.guard_id == 1
        )
    )
    b_epoch = await db.scalar(
        select(UserFieldPolicyState.epoch).where(
            UserFieldPolicyState.tenant_id == tenant.tenant_id
        )
    )
    return head, objects, bindings, g_epoch, b_epoch


async def managed_role(db, tenant, role_id, context=None):
    if type(role_id) is not int or not 0 < role_id < 2**63:
        raise forbidden()
    if context is not None:
        rows = await context.fetch(
            db,
            Role,
            "role_id",
            predicates=(Role.role_id == role_id,),
            maximum=1,
            names={"role_name", "role_code", "data_scope", "status"},
        )
        if not rows:
            raise forbidden()
        return rows[0][1]
    row = (
        (
            await db.execute(
                select(
                    Role.role_id,
                ).where(Role.tenant_id == tenant.tenant_id, Role.role_id == role_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise forbidden()
    return dict(row)


def canonical_draft(
    catalog, tenant, role_id, object_id, payload, *, contact_defaults=False
):
    # Editing order is not persistence order. Duplicate keys still fail load_rules.
    ordered = sorted(payload["rules"], key=rule_key)
    grants = load_rules(
        catalog,
        ordered,
        tenant_id=tenant.tenant_id,
        role_id=role_id,
        object_id=object_id,
    )
    rules = rules_document(
        catalog,
        grants,
        tenant_id=tenant.tenant_id,
        role_id=role_id,
        object_id=object_id,
    )

    policy = payload.get("list_policy")
    if payload.get("department_defaults"):
        if not contact_defaults or object_id != DEPT or policy is not None:
            raise BusinessException(
                422, "当前对象不支持部门默认规则", error_code="FIELD_POLICY_INVALID"
            )
        document = {"department_defaults": True, "rules": rules}
        load_policy_rules(
            catalog,
            document,
            tenant_id=tenant.tenant_id,
            role_id=role_id,
            object_id=object_id,
        )
        return document
    if policy is None:
        return rules
    policy = {k: v for k, v in policy.items() if v is not None}
    policy.update(
        {
            p: sorted(policy[p])
            for p in ("read", "query", "create", "update")
            if p in policy
        }
    )
    if "sensitive" in policy:
        policy["sensitive"] = {
            p: sorted(names)
            for p, names in policy["sensitive"].items()
            if names is not None
        }
    if contact_defaults:
        policy = with_contact_defaults(policy)
    document = {"list_policy": policy, "rules": rules}
    load_policy_rules(
        catalog,
        document,
        tenant_id=tenant.tenant_id,
        role_id=role_id,
        object_id=object_id,
    )
    return document


def mutation_command(operation, payload, role_id, object_id):
    command = {
        "action": operation,
        "request_id": payload["request_id"],
        "reason": payload["reason"],
        "expected_version": int(payload["expected_version"]),
    }
    if operation == "publish":
        command.update(
            role_id=role_id,
            object_id=object_id,
            binding_version=int(payload["expected_binding_version"]),
            rules=payload["rules"],
        )
    if operation in {"freeze", "ready", "activate"}:
        command.update(
            expected_epoch=int(payload["expected_epoch"]),
        )
    if operation == "freeze":
        command["object_id"] = payload["object_id"]
    return command


def differences(before, after):
    def keyed(rules):
        return {
            (
                r["field_id"],
                *(r["access"][k] for k in ("operation", "purpose", "use")),
            ): r
            for r in rules
        }

    old, new = keyed(before), keyed(after)
    result = [
        {
            "field_id": k[0],
            "access": (new.get(k) or old[k])["access"],
            "before": old.get(k),
            "after": new.get(k),
        }
        for k in sorted(old.keys() | new.keys())
        if old.get(k) != new.get(k)
    ]
    return result[:20], len(result) > 20, len(result)


async def user_list_editor(
    db, tx, tenant, catalog, role_id, rules, list_policy, head, objects
):
    object_id = "system.user"
    codes = {
        "read": "system:user:list",
        "query": "system:user:list",
        "create": "system:user:add",
        "update": "system:user:edit",
    }
    menus = (
        await db.execute(
            select(Menu.menu_id, Menu.permission)
            .where(
                Menu.tenant_id == tenant.tenant_id,
                Menu.permission.in_(set(codes.values())),
            )
            .order_by(Menu.menu_id)
        )
    ).all()
    action_menus = {
        key: [str(mid) for mid, code in menus if code == permission]
        for key, permission in codes.items()
    }
    role = (
        await db.execute(
            select(Role.role_code, Role.status).where(
                Role.tenant_id == tenant.tenant_id, Role.role_id == role_id
            )
        )
    ).one()
    assigned = set(
        await db.scalars(
            select(role_menus.c.menu_id).where(
                role_menus.c.tenant_id == tenant.tenant_id,
                role_menus.c.role_id == role_id,
                role_menus.c.menu_id.in_([mid for mid, _ in menus]),
            )
        )
    )
    allowed = {
        purpose: role.status == "1"
        and (role.role_code == "R_SUPER" or any(int(mid) in assigned for mid in ids))
        for purpose, ids in action_menus.items()
    }
    active = None
    if (
        head["active_manifest_id"] is not None
        and next(o for o in objects if o["object_id"] == object_id)["mode"]
        == "enforcing"
    ):
        try:
            active = (
                await policies.load_active(
                    db,
                    tx,
                    tenant_id=tenant.tenant_id,
                    catalog=catalog,
                    object_id=object_id,
                    role_ids=(str(role_id),),
                    list_defaults=True,
                )
                if any(allowed.values())
                else ()
            )
        except BusinessException as exc:
            if exc.error_code != "FIELD_POLICY_UNAVAILABLE":
                raise
            # A missing active proof disables copy; repair can still edit the candidate.
    details = editor_defaults(rules, active, tenant.tenant_id, role_id)
    if details["copy_fields"] is not None:
        for purpose, granted in allowed.items():
            if not granted:
                details["copy_fields"][purpose] = []
    return {
        "list_policy": list_policy,
        "default_masked_read": sorted(CONTACTS)
        if head["function_field_defaults"]
        else [],
        "list_menu_ids": action_menus["read"],
        "action_menu_ids": action_menus,
        "list_action_granted": allowed["read"],
        **details,
    }


async def prepare_management(
    db,
    tx,
    *,
    tenant,
    actor,
    catalog,
    operation,
    payload,
    role_id=None,
    object_id=None,
    manifest_id=None,
    qualification=None,
):
    """Return a detached DTO or a command for the existing complete lock planner."""
    payload = parse_management(operation, payload)
    canonical(payload, 524288)
    context = None
    if operation in {"roles", "object", "preview", "publish", "defaults-preview"}:
        from app.modules.system.service.relation_read_context import (  # noqa: PLC0415
            load_relation_read_context,
        )

        try:
            context = await load_relation_read_context(
                db,
                tx,
                tenant=tenant,
                actor_user_version=actor.auth_version,
                action="role.management-read",
                objects={"system.role"},
            )
        except BusinessException as exc:
            if exc.error_code != "FIELD_POLICY_UNAVAILABLE":
                raise
            # Control-plane repair/controlled preparation may identify records
            # with fixed anchors while their business titles are unavailable.
    if operation == "receipt":
        return wire(
            await policies.receipt(db, tenant=tenant, request_id=payload["request_id"])
        ), None
    role = None
    if operation in {"object", "preview", "publish"}:
        role = await managed_role(db, tenant, role_id, context)
        if (
            object_id not in catalog.objects
            or catalog.objects[object_id].domain_kind != "tenant"
            or (
                operation in {"preview", "publish"}
                and object_id not in ROLE_CONFIGURABLE_OBJECTS
            )
        ):
            raise BusinessException(
                422, "业务对象不可配置", error_code="FIELD_POLICY_INVALID"
            )
        if "rules" in payload:
            payload["rules"] = canonical_draft(
                catalog,
                tenant,
                role_id,
                object_id,
                payload,
                contact_defaults=object_id in {"system.user", DEPT}
                and await db.scalar(
                    select(
                        Tenant.department_contact_defaults
                        if object_id == DEPT
                        else Tenant.function_field_defaults
                    ).where(Tenant.tenant_id == tenant.tenant_id)
                ),
            )
    if operation == "defaults-confirm":
        command = {
            "action": "migrate",
            "request_id": payload["request_id"],
            "reason": payload["reason"],
            "stamp": payload["stamp"],
            "review": payload["review"],
            "actor_version": actor.auth_version,
            "expected_version": int(payload["expected_version"]),
            "expected_epoch": int(payload["expected_epoch"]),
        }
        return None, command
    command = None
    if operation in {"publish", "build", "freeze"}:
        command = mutation_command(operation, payload, role_id, object_id)
        # A receipt is a fact, never permission to replay a write. Current authority was checked by owner.
        prior = await policies.receipt(
            db,
            tenant=tenant,
            request_id=payload["request_id"],
            command_digest=digest(command),
        )
        if prior is not None:
            return wire(prior), None
    head, objects, bindings, g_epoch, b_epoch = await snapshot(
        db, tx, tenant, catalog, include_bindings=operation != "defaults-preview"
    )
    if operation in {"ready", "activate"}:
        if (
            type(manifest_id) is not int
            or not 0 < manifest_id < 2**63
            or manifest_id != head["candidate_manifest_id"]
            or payload["candidate_manifest_digest"] != head["candidate_manifest_digest"]
        ):
            raise BusinessException(
                409, "候选manifest已变化", error_code="FIELD_POLICY_VERSION_CONFLICT"
            )
        if payload["catalog_digest"] != catalog.digest:
            raise BusinessException(
                409, "目录已变化，请重载", error_code="FIELD_POLICY_CATALOG_CONFLICT"
            )
        command = mutation_command(operation, payload, None, None)
        prior = await policies.receipt(
            db,
            tenant=tenant,
            request_id=payload["request_id"],
            command_digest=digest(command),
            manifest_target=(
                manifest_id,
                payload["candidate_manifest_digest"],
                payload["catalog_digest"],
            ),
        )
        return (wire(prior), None) if prior is not None else (None, command)
    codes = collect_user_permission_codes(actor)
    qualified = qualification is not None
    if qualified:
        try:
            qualification.verify(catalog, settings.RELEASE_BUILD_SHA)
        except BusinessException:
            qualified = False
    capabilities = {
        "view": "system:role:field-policy-view" in codes,
        "edit": "system:role:field-policy-edit" in codes,
        "activate": qualified and "system:role:field-policy-activate" in codes,
        "freeze": "system:role:field-policy-activate" in codes,
    }
    common = {
        "catalog_digest": catalog.digest,
        "head_version": head["head_version"],
        "epoch": b_epoch,
        "active_manifest_digest": head["active_manifest_digest"],
        "candidate_manifest_digest": head["candidate_manifest_digest"],
        "candidate_manifest_id": head["candidate_manifest_id"],
        "ready_until": head["ready_until"],
        "tenant_id": tenant.tenant_id,
        "capabilities": capabilities,
        "function_field_defaults": head["function_field_defaults"],
        "department_contact_defaults": head["department_contact_defaults"],
    }
    if operation == "defaults-preview":
        result = await defaults_preview(
            db,
            tenant,
            catalog,
            head,
            objects,
            g_epoch,
            b_epoch,
            context,
            payload,
            actor.auth_version,
        )
        return wire(common | result), None
    if operation == "catalog":
        start, size = int(payload["cursor"]), payload["limit"]
        values = [
            primitive(obj)
            | {
                "fields": [
                    field_metadata(
                        f,
                        masked_only=head["department_contact_defaults"]
                        and obj.object_id == DEPT
                        and f.field_id in CONTACT_MASKS,
                    )
                    for f in obj.fields
                ]
            }
            for obj in catalog.objects.values()
            if obj.domain_kind == "tenant"
            and obj.object_id in ROLE_CONFIGURABLE_OBJECTS
        ]
        page = values[start : start + size]
        return wire(
            common
            | {
                "objects": page,
                "next_cursor": str(start + size)
                if start + size < len(values)
                else None,
                "action_catalog_digest": catalog_parts(catalog)[0],
                "complete": start + size >= len(values),
            }
        ), None
    if operation == "roles":
        if context is not None:
            entries = await context.fetch(
                db,
                Role,
                "role_id",
                predicates=(Role.role_id > int(payload["cursor"]),),
                order=(Role.role_id,),
                maximum=payload["limit"] + 1,
                names={"role_name", "role_code", "data_scope", "status"},
            )
            more = len(entries) > payload["limit"]
            return wire(
                common
                | {
                    "records": [values for _, values, _ in entries[: payload["limit"]]],
                    "next_cursor": entries[payload["limit"] - 1][0].record_key
                    if more
                    else None,
                }
            ), None
        rows = (
            (
                await db.execute(
                    select(
                        Role.role_id,
                    )
                    .where(
                        Role.tenant_id == tenant.tenant_id,
                        Role.role_id > int(payload["cursor"]),
                    )
                    .order_by(Role.role_id)
                    .limit(payload["limit"] + 1)
                )
            )
            .mappings()
            .all()
        )
        more = len(rows) > payload["limit"]
        return wire(
            common
            | {
                "records": [dict(r) for r in rows[: payload["limit"]]],
                "next_cursor": str(rows[-2]["role_id"]) if more else None,
            }
        ), None
    binding = next(
        (b for b in bindings if (b["role_id"], b["object_id"]) == (role_id, object_id)),
        None,
    )
    rules = binding["rules"] if binding and binding["archived_at"] is None else []
    dept_follow = False
    if object_id == DEPT and head["department_contact_defaults"]:
        if binding and binding["archived_at"] is None:
            dept_follow = isinstance(rules, dict)
            grants = tuple(
                cap_contact(g)
                for g in load_policy_rules(
                    catalog,
                    rules,
                    tenant_id=tenant.tenant_id,
                    role_id=role_id,
                    object_id=DEPT,
                )
            )
        else:
            dept_follow = True
            grants = tuple(
                g
                for g in department_grants(
                    catalog, tenant.tenant_id, str(role_id), True, ()
                )
                if g.ref.field_id in CONTACT_MASKS
            )
        rules = rules_document(
            catalog, grants, tenant_id=tenant.tenant_id, role_id=role_id, object_id=DEPT
        )
        proposed = payload.get("rules", ())
        if operation in {"preview", "publish"} and dept_follow != payload.get(
            "department_defaults", False
        ):
            raise BusinessException(
                409, "请重载部门字段配置", error_code="FIELD_POLICY_PROTOCOL_REQUIRED"
            )
        if any(
            r["field_id"] in CONTACT_MASKS
            and r["access"]["operation"] == "read"
            and r["effect"] == "allow"
            and r["level"] != "masked"
            for r in (proposed["rules"] if isinstance(proposed, dict) else proposed)
        ):
            raise BusinessException(
                422, "部门联系方式仅支持掩码读取", error_code="FIELD_POLICY_INVALID"
            )
    list_policy = rules.get("list_policy") if isinstance(rules, dict) else None
    if object_id == "system.user" and (
        not binding or binding["archived_at"] is not None
    ):
        list_policy = DEFAULT
    if (
        operation in {"preview", "publish"}
        and list_policy
        and (
            not isinstance(payload["rules"], dict)
            or not (list_policy.keys() & {"create", "update"})
            <= payload["rules"]["list_policy"].keys()
        )
    ):
        raise BusinessException(
            409, "请重新加载角色字段配置", error_code="FIELD_POLICY_PROTOCOL_REQUIRED"
        )
    if operation == "object":
        list_details = {}
        if object_id == "system.user":
            list_details = await user_list_editor(
                db, tx, tenant, catalog, role_id, rules, list_policy, head, objects
            )
        return wire(
            common
            | {
                "role": role,
                "object_id": object_id,
                **({"department_defaults": True} if dept_follow else {}),
                "binding_version": binding["binding_version"] if binding else 0,
                "revision_id": binding["revision_id"] if binding else None,
                "rules": rules["rules"] if isinstance(rules, dict) else rules,
                **list_details,
            }
        ), None
    items = policies._item_rows(bindings)
    if operation == "manifest":
        can_ready = (
            qualified
            and capabilities["edit"]
            and head["candidate_manifest_id"] is not None
        )
        can_activate = bool(
            capabilities["activate"]
            and head["candidate_manifest_id"] is not None
            and head["ready_manifest_digest"] == head["candidate_manifest_digest"]
            and head["qualification_digest"] == qualification.evidence_digest
            and head["ready_g_epoch"] == g_epoch
            and head["ready_b_epoch"] == b_epoch
            and head["ready_until"] is not None
            and head["ready_until"] > datetime.now(UTC)
        )
        blockers = []
        if not qualified:
            blockers.append("QUALIFICATION_REQUIRED")
        if head["candidate_manifest_id"] is None:
            blockers.append("CANDIDATE_REQUIRED")
        if not capabilities["activate"]:
            blockers.append("ACTIVATION_AUTHORITY_REQUIRED")
        if not can_activate:
            blockers.append("MANIFEST_NOT_READY")
        return wire(
            common
            | {
                "objects": objects,
                "items": items,
                "can_ready": bool(can_ready),
                "can_activate": can_activate,
                "activation_blockers": blockers,
                "rollout_state": head["rollout_state"],
            }
        ), None
    if operation == "freeze":
        return None, command
    if payload["catalog_digest"] != catalog.digest:
        raise BusinessException(
            409, "目录已变化，请重载", error_code="FIELD_POLICY_CATALOG_CONFLICT"
        )
    if int(payload["expected_version"]) != head["head_version"] or (
        "expected_binding_version" in payload
        and int(payload["expected_binding_version"])
        != (binding["binding_version"] if binding else 0)
    ):
        raise BusinessException(
            409, "候选版本已变化，请重载", error_code="FIELD_POLICY_VERSION_CONFLICT"
        )
    if (
        operation in {"preview", "publish"}
        and object_id == DEPT
        and head["department_contact_defaults"]
    ):
        payload["rules"] = department_revision_rules(binding, payload["rules"])
    context = {
        "tenant": tenant.tenant_id,
        "actor": tenant.actor_user_id,
        "user_version": actor.auth_version,
        "tenant_version": tenant.tenant_version,
        "g": g_epoch,
        "b": b_epoch,
        "head": head["head_version"],
        "active": head["active_manifest_digest"],
        "catalog": catalog.digest,
        "actions": catalog_parts(catalog)[0],
        "role": role_id if role else None,
        "object": object_id if role else None,
        "binding": binding["binding_version"] if binding else 0,
        "target": payload.get("rules", items),
    }
    if operation in {"publish", "build"}:
        verify_preview(payload["preview_digest"], context)
        return None, command
    token, expiry = issue_preview(context)

    def expanded(document):
        if type(document) is list:
            return document
        grants = load_policy_rules(
            catalog,
            document,
            tenant_id=tenant.tenant_id,
            role_id=role_id,
            object_id=object_id,
        )
        return rules_document(
            catalog,
            grants,
            tenant_id=tenant.tenant_id,
            role_id=role_id,
            object_id=object_id,
        )

    diff, truncated, count = (
        differences(expanded(rules), expanded(payload["rules"]))
        if operation == "preview"
        else ([], False, len(items))
    )
    return wire(
        common
        | {
            "preview_digest": token,
            "expires_at": datetime.fromtimestamp(expiry, UTC),
            "diff": diff,
            "change_count": count,
            **(
                {"list_mode": payload["rules"]["list_policy"]["mode"]}
                if operation == "preview"
                and isinstance(payload["rules"], dict)
                and "list_policy" in payload["rules"]
                else {}
            ),
            "sample_truncated": truncated,
            "safe_samples": [],
            "items": items if operation == "manifest-preview" else [],
            "dependency_changes": [],
        }
    ), None
