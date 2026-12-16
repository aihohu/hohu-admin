"""Policy-filtered scalar lists and immediate XLSX for registered modules."""

from dataclasses import dataclass

from sqlalchemy import and_, case, false, func, or_, select
from sqlalchemy.dialects.postgresql import array

from app.core.authorization_io import file_transform_worker as workbook_worker
from app.core.base_response import PageResult
from app.core.field_policy import Access, FieldRef
from app.core.field_policy.contracts import denied, limit, require
from app.modules.system.field_policy.registry import MODULE_POLICIES
from app.modules.system.field_policy.transfer import (
    ExportProjection,
    build_export_workbook,
)
from app.modules.system.service.ordinary_field_context import load_ordinary_context
from app.modules.system.service.transfer_delivery_snapshot import (
    capture_delivery_watermark,
)

READ = Access("read", "management.read")
EXPORT = Access("export", "export")
MAX_ROWS = 1000


@dataclass(frozen=True)
class ModuleExportSnapshot:
    watermark: tuple
    records: tuple


def _select_rows(context, table, policy, operation):
    scopes = context.role_predicates(table)
    list_roles = context.eligible("list")
    action_roles = context.eligible(operation)
    if not list_roles or not action_roles:
        raise denied()

    def grant_scope(field, access, allow_roles):
        allows, denies = [], []
        ref = FieldRef(context.object_id, field.field_id)
        for role_id, scope in scopes.items():
            grant = context.rules.index.get(
                (context.tenant.tenant_id, role_id, ref, access)
            )
            if grant is not None:
                if grant.effect == "deny":
                    denies.append(scope.is_(True))
                elif role_id in allow_roles and grant.level == "plain":
                    allows.append(scope.is_(True))
        return and_(or_(false(), *allows), ~or_(false(), *denies))

    def rows_for(roles):
        return or_(false(), *(scopes[role_id] for role_id in sorted(roles)))

    flags, columns, names = [], [], []
    for field in policy.object_spec.fields:
        if READ not in field.accesses or (
            operation == "export" and EXPORT not in field.accesses
        ):
            continue
        require(
            not field.sources
            and not field.mask_id
            and field.read_cap == "plain"
            and field.value_type != "json"
            and field.field_id in table.c
        )
        allowed = (
            rows_for(list_roles)
            if field.structural
            else grant_scope(field, READ, list_roles)
        )
        if operation == "export":
            allowed = and_(allowed, grant_scope(field, EXPORT, action_roles))
        flags.append(allowed.is_(True))
        columns.append(case((allowed, table.c[field.field_id])))
        names.append(field.field_id)
    keys = tuple(table.primary_key.columns)
    require(bool(columns) and bool(keys))
    query = (
        select(*keys, array(flags), *columns)
        .where(
            table.c.tenant_id == context.tenant.tenant_id,
            rows_for(list_roles),
            rows_for(action_roles),
        )
        .order_by(*keys)
    )
    return query, names, len(keys)


async def _read_context(db, tx, *, tenant, actor_user_version, policy, operation):
    object_id = policy.object_spec.object_id
    require(
        MODULE_POLICIES.get(object_id) == policy
        and operation in dict(policy.permissions)
    )
    return await load_ordinary_context(
        db,
        tx,
        tenant=tenant,
        actor_user_version=actor_user_version,
        surface=policy.surface,
        operation=operation,
        module=policy,
    )


def _visible_cells(row, names, key_count):
    return tuple(
        (name, value)
        for name, value, allowed in zip(
            names, row[key_count + 1 :], row[key_count], strict=True
        )
        if allowed
    )


async def read_module_page(
    db, tx, *, tenant, actor_user_version, policy, table, current, size
):
    require(
        type(current) is int
        and type(size) is int
        and current >= 1
        and 1 <= size <= MAX_ROWS
    )
    offset = (current - 1) * size
    require(offset < 2**63)
    context = await _read_context(
        db,
        tx,
        tenant=tenant,
        actor_user_version=actor_user_version,
        policy=policy,
        operation="list",
    )
    query, names, key_count = _select_rows(context, table, policy, "list")
    total = await db.scalar(
        query.with_only_columns(
            func.pg_catalog.count(1), maintain_column_froms=True
        ).order_by(None)
    )
    rows = (
        (await db.execute(query.offset(offset).limit(size))).all()
        if offset < total
        else ()
    )
    return PageResult[dict](
        records=[dict(_visible_cells(row, names, key_count)) for row in rows],
        total=total,
        current=current,
        size=size,
    )


async def read_module_export(db, tx, *, tenant, actor_user_version, policy, table):
    context = await _read_context(
        db,
        tx,
        tenant=tenant,
        actor_user_version=actor_user_version,
        policy=policy,
        operation="export",
    )
    watermark = await capture_delivery_watermark(
        db, tx, tenant=tenant, actor=context.actor
    )
    query, names, key_count = _select_rows(context, table, policy, "export")
    rows = (await db.execute(query.limit(MAX_ROWS + 1))).all()
    limit(len(rows) <= MAX_ROWS)
    return ModuleExportSnapshot(
        watermark,
        tuple((row[:key_count], _visible_cells(row, names, key_count)) for row in rows),
    )


def module_export_headers(policy, headers):
    export_fields = {
        field.field_id
        for field in policy.object_spec.fields
        if EXPORT in field.accesses
    }
    require(headers.keys() == export_fields and bool(headers))
    return tuple(headers.items())


async def encode_module_export(snapshot, headers, title):
    rows = tuple(dict(cells) for _, cells in snapshot.records)
    visible = {name for row in rows for name in row}
    names = tuple((name, label) for name, label in headers if name in visible)
    columns = tuple(name for name, _ in names)
    projection = ExportProjection(
        headers=tuple(label for _, label in names),
        columns=columns,
        rows=tuple(tuple(row.get(name) for name in columns) for row in rows if row),
        levels=(),
    )
    return await workbook_worker.run(build_export_workbook, projection, title=title)
