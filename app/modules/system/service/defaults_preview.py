"""Read-only role impacts of switching the tenant default, under G/B barriers."""

from collections import defaultdict

from sqlalchemy import and_, func, select

from app.core.exceptions import BusinessException
from app.core.field_policy.contracts import primitive
from app.core.field_policy.documents import digest
from app.db.base import role_menus
from app.modules.system.field_policy.defaults_review import (
    defaults_stamp,
    open_review,
    review_page,
)
from app.modules.system.field_policy.delivery_catalog import CHAT_DEFAULT_OBJECTS
from app.modules.system.field_policy.department_defaults import (
    CONTACT_MASKS,
    DEPT,
    cap_contact,
    department_grants,
)
from app.modules.system.field_policy.management_defaults import ACTIONS, management_uses
from app.modules.system.field_policy.user_list_policy import (
    CREATE,
    DEFAULT,
    load_policy_rules,
    selected_grants,
    with_contact_defaults,
)
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.service.generic_field_policy_service import (
    generic_field_policy_service,
)
from app.modules.system.service.generic_field_policy_state import read_manifest


async def page_functions(db, tid, role_ids):
    result = defaultdict(set)
    rows = await db.execute(
        select(role_menus.c.role_id, Menu.permission)
        .join(
            Menu,
            and_(
                Menu.tenant_id == role_menus.c.tenant_id,
                Menu.menu_id == role_menus.c.menu_id,
            ),
        )
        .where(
            role_menus.c.tenant_id == tid,
            role_menus.c.role_id.in_(role_ids),
            Menu.permission.is_not(None),
        )
    )
    for rid, code in rows:
        result[rid].add(code)
    return result


def levels(grants):
    return {
        (g.ref.field_id, g.access): g.level if g.effect == "allow" else "deny"
        for g in grants
    }


def changes(obj, before, after, action=None, *, missing="hidden"):
    return [
        {
            "object_id": obj,
            "field_id": name,
            "access": primitive(access),
            "action": action,
            "before": before.get((name, access), missing),
            "after": after.get((name, access), missing),
        }
        for name, access in sorted(before.keys() | after.keys())
        if before.get((name, access)) != after.get((name, access))
    ]


def role_changes(catalog, tid, role, codes, bound, grants, head):
    rid = str(role.role_id)
    enabled = role.status == "1"
    if not enabled:
        return []
    is_super = role.role_code == "R_SUPER"
    old = grants.get((rid, DEPT), ())
    new = (
        tuple(cap_contact(g) for g in old)
        if DEPT in bound
        else department_grants(catalog, tid, rid, is_super, codes)
    )
    result = (
        []
        if head["department_contact_defaults"]
        else changes(DEPT, levels(old), levels(new))
    )
    if head["function_field_defaults"]:
        return result
    for action in ACTIONS:
        if action not in catalog.actions:
            continue
        by_object = defaultdict(dict)
        for use in management_uses(catalog, action, is_super, codes):
            if use.ref.object_id not in bound:
                by_object[use.ref.object_id][use.ref.field_id, use.access] = "plain"
        for obj, after in by_object.items():
            result += changes(obj, {}, after, action)
    if "system.user" not in bound:
        ordinary = selected_grants(tid, rid, DEFAULT)
        defaults = selected_grants(tid, rid, with_contact_defaults(DEFAULT))
        if is_super or "system:user:list" in codes:
            result += changes(
                "system.user", levels(ordinary), levels(defaults), "user.list-read"
            )
        if {"system:user:list", "ai:chat:use"} <= codes:
            for action in ("ai.tool.user.list", "ai.tool.user.lookup"):
                uses = {
                    (u.ref.field_id, u.access)
                    for u in catalog.actions[action].uses
                    if u.ref.object_id == "system.user"
                }
                result += changes(
                    "system.user",
                    {},
                    {
                        k: v
                        for k, v in levels(defaults).items()
                        if k in uses
                        and k[1].purpose in {"management.read", "management.query"}
                    },
                    action,
                )
    if "ai:chat:use" in codes:
        # Delivery contexts also describe form capabilities for the UI. Attribute
        # each use to the business operation that consumes it.
        purposes = {
            "delivery.agent-list": {"management.read", "management.query"},
            "delivery.conversation-list": {"management.read", "management.query"},
            "delivery.conversation-write": {"management.create", "management.update"},
            "delivery.message-read": {"management.read"},
            "delivery.message-create": {"management.create"},
        }
        for action, obj in CHAT_DEFAULT_OBJECTS.items():
            if obj not in bound:
                after = {
                    (u.ref.field_id, u.access): "plain"
                    for u in catalog.actions[action].uses
                    if u.ref.object_id == obj
                    and not catalog.fields[u.ref].structural
                    and u.access.purpose in purposes[action]
                }
                result += changes(obj, {}, after, action)
    return result


async def defaults_preview(
    db,
    tenant,
    catalog,
    head,
    objects,
    g_epoch,
    b_epoch,
    context,
    payload,
    actor_version,
):
    tid = tenant.tenant_id
    if (
        head["rollout_state"] != "enforcing"
        or not head["active_manifest_id"]
        or any(o["mode"] != "enforcing" for o in objects)
        or context is None
    ):
        raise BusinessException(
            409,
            "须先恢复可验证的活动权限清单",
            error_code="FIELD_POLICY_PREVIEW_UNAVAILABLE",
        )
    stamp = defaults_stamp(tid, catalog, head, g_epoch, b_epoch)
    if (payload["cursor"] != "0" or payload.get("stamp")) and payload.get(
        "stamp"
    ) != stamp:
        raise BusinessException(
            409, "权限已变化，请重新预览", error_code="FIELD_POLICY_VERSION_CONFLICT"
        )
    progress = (0, stamp) if payload["cursor"] == "0" else None
    if payload.get("review"):
        progress = open_review(
            payload["review"], tenant, actor_version, stamp, payload["cursor"]
        )
    _, items, grants = await read_manifest(
        db,
        tenant_id=tid,
        manifest_id=head["active_manifest_id"],
        expected_digest=head["active_manifest_digest"],
        catalog=catalog,
    )
    active = {(i["role_id"], i["object_id"]): i for i in items}
    for o in objects:
        expected = digest(
            {
                "catalog": catalog.digest,
                "object": o["object_id"],
                "items": [i for i in items if i["object_id"] == o["object_id"]],
            },
            4 * 1024 * 1024,
        )
        if o["active_object_digest"] != expected:
            raise BusinessException(
                409, "活动对象校验失败", error_code="FIELD_POLICY_PREVIEW_UNAVAILABLE"
            )
    visible = await context.fetch(
        db,
        Role,
        "role_id",
        predicates=(Role.role_id > int(payload["cursor"]),),
        order=(Role.role_id,),
        maximum=payload["limit"] + 1,
        names={"role_name", "data_scope", "status"},
    )
    entries = visible[: payload["limit"]]
    ids = [int(record.record_key) for record, _, _ in entries]
    roles = {
        r.role_id: r
        for r in await db.execute(
            select(Role.role_id, Role.role_code, Role.status).where(
                Role.tenant_id == tid, Role.role_id.in_(ids)
            )
        )
    }
    codes = await page_functions(db, tid, ids)
    bindings = await generic_field_policy_service._bindings(
        db, tid, catalog, role_ids=ids
    )
    page_ids = {str(i) for i in ids}
    by_role = defaultdict(list)
    for g in grants:
        if g.role_id in page_ids:
            by_role[g.role_id, g.ref.object_id].append(g)
    drafts = {
        (str(b["role_id"]), b["object_id"]): b
        for b in bindings
        if str(b["role_id"]) in page_ids and b["archived_at"] is None
    }
    result = []
    for record, labels, _ in entries:
        rid = record.record_key
        bound = {obj for role_id, obj in active if role_id == rid}
        impact = (
            []
            if head["function_field_defaults"] and head["department_contact_defaults"]
            else role_changes(
                catalog, tid, roles[int(rid)], codes[int(rid)], bound, by_role, head
            )
        )
        pending = []
        restrictions = []
        for obj in sorted(bound | {obj for r, obj in drafts if r == rid}):
            key = rid, obj
            original = active.get(key, {})
            draft = drafts.get(key, {})
            old = levels(by_role[key])
            if original:
                omitted = [
                    {"field_id": f.field_id, "access": primitive(a)}
                    for f in catalog.objects[obj].fields
                    if not f.structural
                    for a in f.accesses
                    if (f.field_id, a) not in old
                ]
                restrictions.append(
                    {
                        "object_id": obj,
                        "revision_id": original["revision_id"],
                        "omitted": omitted,
                        "denied": [
                            {"field_id": name, "access": primitive(access)}
                            for (name, access), level in sorted(old.items())
                            if level == "deny"
                        ],
                    }
                )
            if str(draft.get("revision_id")) == str(original.get("revision_id")):
                continue
            proposed = (
                load_policy_rules(
                    catalog,
                    draft["rules"],
                    tenant_id=tid,
                    role_id=int(rid),
                    object_id=obj,
                )
                if draft
                else ()
            )
            pending.append(
                {
                    "object_id": obj,
                    "before_revision_id": original.get("revision_id"),
                    "after_revision_id": draft.get("revision_id"),
                    "changes": changes(obj, old, levels(proposed), missing="unset"),
                }
            )
        result.append(
            {
                **labels,
                "gains_effective_save": not head["role_field_save_enabled"]
                and "system:role:field-policy-edit" in codes[int(rid)],
                "optional_contacts": [
                    name
                    for name in CONTACT_MASKS
                    if not head["department_contact_defaults"]
                    and roles[int(rid)].status == "1"
                    and "system:dept:add" in codes[int(rid)]
                    and levels(by_role[rid, DEPT]).get((name, CREATE))
                    not in {"plain", "masked"}
                ],
                "changes": impact,
                "expanded_count": sum(
                    c["after"] in {"masked", "plain"}
                    and c["before"] in {"hidden", "deny"}
                    for c in impact
                ),
                "narrowed_count": sum(
                    c["before"] == "plain" and c["after"] == "masked" for c in impact
                ),
                "active_allowlists": restrictions,
                "pending": pending,
            }
        )
    next_cursor = str(ids[-1]) if len(visible) > len(entries) else None
    if progress is not None and next_cursor is None:
        total = await db.scalar(
            select(func.pg_catalog.count(1))
            .select_from(Role)
            .where(Role.tenant_id == tid)
        )
        if total != progress[0] + len(result):
            progress = None
    return {
        "stamp": stamp,
        "records": result,
        "next_cursor": next_cursor,
        "review": review_page(
            progress, result, tenant, actor_version, stamp, next_cursor
        )
        if progress is not None
        else None,
    }
