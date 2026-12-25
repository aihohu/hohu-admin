"""Action-local field defaults for explicitly reviewed built-in functions."""

from app.core.field_policy import Grant
from app.modules.system.field_policy.department_defaults import role_functions
from app.modules.system.field_policy.relation_catalog import READ
from app.modules.system.field_policy.user.field_policy import (
    PERMISSION_CODES,
    ROLE_ASSIGNMENT_PERMISSION,
)

# Each read projection has its own business gate. Never infer related fields for
# user relationships, exports or the policy repair directory.
ACTIONS = {
    "ai.tool.user.create": "system.role",
    "role.list": "system.role",
    "role.create": "system.role",
    "role.update": "system.role",
    "role.assignable-read": "system.role",
    "role.menus-read": "system.role",
    "role.agents-read": "system.role",
    **dict.fromkeys(
        (
            "config.list",
            "config.create",
            "config.update",
            "config.import",
            "config.export",
            "config.publish",
        ),
        "system.config",
    ),
    **dict.fromkeys(
        (
            "settings.group",
            "settings.save",
            "settings.account",
            "settings.files",
            "settings.password",
        ),
        "system.setting",
    ),
    # The source is limited to the name of an eligible, delegable role.
    "settings.registration-options": "system.role",
    **dict.fromkeys(
        (
            "file.list",
            "file.detail",
            "file.download",
            "file.upload",
            "file.chat-read",
            "file.parse",
        ),
        "system.file",
    ),
    "transfer.import-list": "transfer.import",
    "transfer.export-list": "transfer.export",
    "transfer.audit-list": "transfer.audit",
    "delivery.operation-list": "system.operation_log",
    "delivery.login-list": "system.login_log",
    "delivery.job-list": "job.log",
    "delivery.trace-list": "ai.operation_log",
    "delivery.feedback-list": "ai.routing_feedback",
    **dict.fromkeys(
        (
            "job.list",
            "job.create",
            "job.update",
            "job.schedule",
            "job.status",
            "job.run",
        ),
        "job.definition",
    ),
    "menu.list": "system.menu",
    "menu.create": "system.menu",
    "menu.update": "system.menu",
    **dict.fromkeys(
        ("dict-type.list", "dict-type.options", "dict-type.create", "dict-type.update"),
        "system.dict_type",
    ),
    **dict.fromkeys(
        ("dict-data.list", "dict-data.options", "dict-data.create", "dict-data.update"),
        "system.dict_data",
    ),
}


def management_functions(roles, tenant_id, action):
    if action not in ACTIONS:
        return {}
    return role_functions(r for r in roles if r.tenant_id == tenant_id)


def _label_use(action, use, super_role, codes):
    """Only registered jobs and currently visible agents are resolved by the owners."""
    if action == "delivery.job-list" and use.ref.object_id == "job.definition":
        return (super_role or "system:job:list" in codes) and (
            use.ref.field_id in {"job_key", "job_name"}
            and use.access == READ
            or use.ref.field_id == "job_key"
            and use.access.operation == "contains"
        )
    return (
        action == "delivery.feedback-list"
        and use.ref.object_id == "ai.agent"
        and "ai:chat:use" in codes
        and use.ref.field_id == "name"
        and use.access == READ
    )


def management_uses(catalog, action, super_role, codes):
    obj = ACTIONS[action]
    contract = catalog.actions[action]
    if action == "ai.tool.user.create":
        # Preview also calls this without role admission. Only the enabled
        # default role supplies labels for the create confirmation.
        if ROLE_ASSIGNMENT_PERMISSION in codes and (
            super_role or PERMISSION_CODES["create"] in codes
        ):
            for use in contract.uses:
                if (
                    use.ref.object_id == obj
                    and use.access == READ
                    and use.ref.field_id in {"role_name", "role_code", "status"}
                ):
                    yield use
        return
    # Role writes need explicit buttons even for R_SUPER. The existing owners
    # independently check menu writes, delegation, scope and protected targets.
    explicit = action in {
        "role.create",
        "role.update",
        "role.assignable-read",
        "file.chat-read",
        "file.parse",
    }
    if (explicit or not super_role) and not set(contract.permission_codes) <= codes:
        return
    if action == "config.publish" and "system:config:publish" not in codes:
        return
    for use in contract.uses:
        if catalog.fields[use.ref].structural:
            continue
        if use.ref.object_id != obj and not _label_use(action, use, super_role, codes):
            continue
        if action.endswith((".create", ".update")) and use.access == READ:
            continue
        if action == "file.upload" and use.access == READ:
            continue
        if action in {"file.download", "file.chat-read", "file.parse"} and (
            use.ref.field_id != "content" or use.access != READ
        ):
            continue
        if use.ref.field_id in {"menu_ids", "agent_ids"} and action not in {
            "role.menus-read",
            "role.agents-read",
        }:
            continue
        if (
            action == "settings.account"
            and use.ref.field_id == "registration_role_id"
            and not super_role
            and "system:user:role-auth" not in codes
        ):
            continue
        yield use


def management_grants(catalog, tenant_id, states, selected, bound, actions, functions):
    """Derive only action-local grants, after manifest and object verification."""
    result = []
    for action in actions:
        obj = ACTIONS[action]
        if obj not in states:
            continue
        for rid, facts in functions.items():
            if rid not in selected:
                continue
            for use in management_uses(catalog, action, *facts):
                if use.ref.object_id not in states or (use.ref.object_id, rid) in bound:
                    continue
                # Transfer hints must never provide list visibility or filters.
                if (
                    action != actions[0]
                    and action in {"config.import", "config.export"}
                    and use.access.purpose not in {"import", "export"}
                ):
                    continue
                result.append(Grant(tenant_id, rid, use.ref, use.access))
    return tuple(dict.fromkeys(result))


def form_actions(action):
    # A list also returns independent create/edit capabilities. Edit forms
    # require list permission separately to read the current values.
    if action in {"role.list", "menu.list", "dict-type.list", "dict-data.list"}:
        surface = action.split(".")[0]
        return (action, surface + ".create", surface + ".update")
    if action in {"role.update", "menu.update", "dict-type.update", "dict-data.update"}:
        return (action, action.split(".")[0] + ".list")
    if action == "config.list":
        return (
            action,
            "config.create",
            "config.update",
            "config.import",
            "config.export",
        )
    if action in {"settings.group", "settings.save"}:
        writes = (
            "settings.save",
            "settings.account",
            "settings.files",
            "settings.password",
        )
        return (action, *writes) if action == "settings.group" else writes
    if action in {"file.list", "file.detail"}:
        return (action, "file.upload")
    if action == "job.list":
        return (action, "job.create", "job.update", "job.schedule", "job.status")
    if action in {"job.create", "job.status"}:
        # Immediate dispatch additionally requires run permission.
        return (action, "job.run")
    return (action,) if action in ACTIONS else ()
