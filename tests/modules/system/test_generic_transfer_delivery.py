"""Real generic manifests must govern every user transfer purpose."""

from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, event, insert, select, update

from app.core.authorization_plan import TenantLock
from app.core.exceptions import BusinessException
from app.core.field_policy import Grant
from app.core.file_storage import LocalFileStorage
from app.db.authorization_transfer_owner import TransferOwner
from app.db.authorization_transfer_read_owner import TransferReadOwner
from app.db.base import role_menus, user_depts, user_roles
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.user import User
from app.modules.system.models.user_transfer import UserExportTask
from app.modules.system.schemas.user_transfer import UserExportTaskQuery
from app.modules.system.service import user_export_service as exports
from app.modules.system.service import user_transfer_read_service as service
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions,
)
from app.modules.system.service.user_transfer_fields import user_transfer_fields
from tests.modules.system import test_relation_field_writes as helper
from tests.modules.system.test_authorization_import_candidate import (
    import_sessions as import_sessions,
)
from tests.modules.system.test_relation_field_writes import activate_relations


async def _configure_export_roles(plain):
    async with plain.begin() as db:
        await db.execute(
            update(Role)
            .where(Role.role_id == 201)
            .values(role_code="NARROW", data_scope="5")
        )
        await db.execute(update(Role).where(Role.role_id == 202).values(data_scope="1"))
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=202)
        )
        for mid, code in ((411, "system:user:export"), (412, "system:user:list")):
            await db.execute(
                insert(Menu).values(
                    tenant_id=0,
                    menu_id=mid,
                    menu_name=code,
                    permission=code,
                    menu_type="F",
                    status="1",
                )
            )
            for rid in (201, 202):
                await db.execute(
                    insert(role_menus).values(tenant_id=0, role_id=rid, menu_id=mid)
                )


async def _revoke_broad_role(plain, mid=411):
    async with plain.begin() as db:
        await db.execute(
            delete(role_menus).where(
                role_menus.c.role_id == 202, role_menus.c.menu_id == mid
            )
        )


def _workbook(data):
    book = load_workbook(BytesIO(data), read_only=True)
    try:
        return list(book.active.values)
    finally:
        book.close()


@pytest.mark.parametrize("generic", [True, False])
async def test_export_rechecks_each_roles_own_action_after_revocation(
    import_sessions, monkeypatch, tmp_path, generic
):
    factory, plain, tenant = import_sessions
    if generic:
        await _activate_export_grants(factory, plain, monkeypatch, "system.user")
    await _configure_export_roles(plain)
    async with plain.begin() as db:
        await db.execute(
            insert(User).values(
                tenant_id=0,
                user_id=102,
                user_name="outside",
                hashed_password="fixture",
                status="1",
            )
        )
    owner = TransferOwner(factory, LocalFileStorage(tmp_path))

    async def exported_names():
        result = await owner.export(
            tenant=tenant, actor_user_version=1, args={"reason": "scope check"}
        )
        header, *rows = _workbook(result.data)
        return {row[header.index("账号")] for row in rows}

    assert await exported_names() == {"importer", "outside"}
    for mid in (411, 412):
        await _revoke_broad_role(plain, mid)
        assert await exported_names() == {"importer"}
    with pytest.raises(BusinessException) as caught:
        await owner.export(
            tenant=tenant,
            actor_user_version=1,
            args={"reason": "exact targets", "user_names": ["outside"]},
        )
    assert caught.value.error_code == "AI_EXPORT_TARGETS_UNAVAILABLE"


async def _activate_export_grants(factory, plain, monkeypatch, source, missing=()):
    catalog = production_catalog()
    await activate_relations(
        (factory, plain),
        monkeypatch,
        catalog=catalog,
        missing=missing,
        extra_grants=tuple(
            Grant(0, "202", ref, access)
            for ref, field in catalog.fields.items()
            if ref.object_id == source
            for access in field.accesses
        ),
    )


@pytest.mark.parametrize(
    "source,header,missing",
    [
        ("system.dept", "部门", ()),
        ("system.role", "角色编码", (("system.role", "role_code", "read"),)),
    ],
)
async def test_export_source_requires_its_own_export_role_even_for_visible_user(
    import_sessions, monkeypatch, tmp_path, source, header, missing
):
    factory, plain, tenant = import_sessions
    await _activate_export_grants(factory, plain, monkeypatch, source, missing)
    await _configure_export_roles(plain)
    async with plain.begin() as db:
        await db.execute(
            insert(user_depts).values(
                tenant_id=0, user_id=101, dept_id=301, is_primary="1"
            )
        )
    owner = TransferOwner(factory, LocalFileStorage(tmp_path))
    kwargs = {"tenant": tenant, "actor_user_version": 1}
    old = await owner.export(**kwargs, args={"reason": "before"})
    headers, row = _workbook(old.data)
    assert row[headers.index(header)]
    download = dict(
        **kwargs, kind="export", identifier=old.resource_id, administrative=True
    )
    assert (await owner.download(**download))[0] == old.data
    await _revoke_broad_role(plain)
    with pytest.raises(BusinessException) as caught:
        await owner.download(**download)
    assert caught.value.error_code == "FIELD_TRANSFER_REGENERATE_REQUIRED"
    current = await owner.export(**kwargs, args={"reason": "after"})
    headers, row = _workbook(current.data)
    assert row[headers.index("账号")] == "importer"
    assert header not in headers
    async with plain() as db:
        task = await db.scalar(
            select(UserExportTask).where(
                UserExportTask.export_id == current.resource_id
            )
        )
        assert task.filter_snapshot["accessible_dept_ids"] == []
    async with plain.begin() as db:
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=202, menu_id=411)
        )
    assert (await owner.download(**download))[0] == old.data


async def test_legacy_export_without_row_proof_is_not_released_after_narrowing(
    import_sessions, tmp_path
):
    factory, plain, tenant = import_sessions
    await _configure_export_roles(plain)
    owner = TransferOwner(factory, LocalFileStorage(tmp_path))
    result = await owner.export(
        tenant=tenant, actor_user_version=1, args={"reason": "legacy"}
    )
    async with plain.begin() as db:
        await db.execute(
            update(UserExportTask)
            .where(UserExportTask.export_id == result.resource_id)
            .values(field_lineage=None)
        )
    await _revoke_broad_role(plain)
    with pytest.raises(BusinessException) as caught:
        await owner.download(
            tenant=tenant,
            actor_user_version=1,
            administrative=True,
            kind="export",
            identifier=result.resource_id,
        )
    assert caught.value.error_code == "FIELD_TRANSFER_REGENERATE_REQUIRED"


async def test_export_filter_cannot_borrow_query_right_from_list_only_role(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await _activate_export_grants(
        factory,
        plain,
        monkeypatch,
        "system.user",
        (("system.user", "user_name", "contains"),),
    )
    await _configure_export_roles(plain)
    owner = TransferOwner(factory, LocalFileStorage(tmp_path))
    kwargs = {
        "tenant": tenant,
        "actor_user_version": 1,
        "args": {"reason": "filter", "user_name": "import"},
    }
    result = await owner.export(**kwargs)
    assert len(_workbook(result.data)) == 2
    await _revoke_broad_role(plain)
    with pytest.raises(BusinessException) as caught:
        await owner.download(
            tenant=tenant,
            actor_user_version=1,
            administrative=True,
            kind="export",
            identifier=result.resource_id,
        )
    assert caught.value.error_code == "FIELD_QUERY_DENIED"
    with pytest.raises(BusinessException) as caught:
        await owner.export(**kwargs)
    assert caught.value.error_code == "FIELD_QUERY_DENIED"


async def test_generic_transfer_context_and_export_use_current_manifest(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations((factory, plain), monkeypatch)
    async with factory() as db:
        async with authorization_transactions.scope(db, tenants=(TenantLock(0),)) as tx:
            context = await user_transfer_fields.context(
                db, tx, tenant=tenant, version=1
            )
            assert context.grants
            stamp = await user_transfer_fields.stamp(db, tx, tenant_id=0)
            assert stamp["policy_kind"] == "generic"
            assert stamp["active_digest"]
        await db.rollback()
    result = await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant, actor_user_version=1, args={"reason": "generic transfer"}
    )
    book = load_workbook(BytesIO(result.data), read_only=True)
    assert "账号" in tuple(next(book.active.values))
    book.close()


async def test_generic_import_does_not_inherit_manual_create(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    # Removing every import create variant must not be replaced by the manual
    # create grant that remains for the same original user field.
    original = helper.rules_document

    def without_import_nickname(catalog, grants, **kwargs):
        return original(
            catalog,
            tuple(
                g
                for g in grants
                if not (
                    g.ref.field_id == "nickname"
                    and g.access.operation == "create"
                    and g.access.purpose == "import"
                )
            ),
            **kwargs,
        )

    monkeypatch.setattr(helper, "rules_document", without_import_nickname)
    await activate_relations((factory, plain), monkeypatch)
    with pytest.raises(BusinessException) as caught:
        await TransferOwner(factory, LocalFileStorage(tmp_path)).preview(
            tenant=tenant,
            actor_user_version=1,
            file_bytes=b"user_name,dept_input,nickname\nnewperson,Team,New Person\n",
            filename="input.csv",
            reason="generic import",
        )
    assert caught.value.error_code == "FIELD_WRITE_DENIED"
    assert not list(tmp_path.rglob("payload"))


async def test_generic_export_records_value_free_relation_provenance(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations((factory, plain), monkeypatch)
    owner = TransferOwner(factory, LocalFileStorage(tmp_path))
    result = await owner.export(
        tenant=tenant, actor_user_version=1, args={"reason": "provenance"}
    )
    async with plain() as db:
        task = await db.scalar(
            select(UserExportTask).where(UserExportTask.export_id == result.resource_id)
        )
        document = task.field_lineage["export"]
        assert document["schema"] == "user-transfer-fields/2"
        assert document["related_sources"]
        assert "R_SUPER" not in str(document["related_sources"])
    content, _ = await owner.download(
        tenant=tenant,
        actor_user_version=1,
        kind="export",
        identifier=result.resource_id,
        administrative=True,
    )
    assert content == result.data


@pytest.mark.parametrize(
    "source,field,header",
    [
        ("system.dept", "dept_name", "部门"),
        ("system.role", "role_code", "角色编码"),
        ("system.role", "status", "角色编码"),
        ("system.dept", "parent_id", "部门"),
    ],
)
async def test_export_relation_columns_need_the_real_source_fields(
    import_sessions, monkeypatch, tmp_path, source, field, header
):
    factory, plain, tenant = import_sessions
    async with plain() as db:
        await db.execute(
            insert(user_depts).values(
                tenant_id=0, user_id=101, dept_id=301, is_primary="1"
            )
        )
        await db.commit()
    await activate_relations(
        (factory, plain), monkeypatch, missing=((source, field, "read"),)
    )
    result = await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant, actor_user_version=1, args={"reason": "source protection"}
    )
    book = load_workbook(BytesIO(result.data), read_only=True)
    assert header not in tuple(next(book.active.values))
    book.close()


async def test_template_dictionary_cannot_restore_hidden_dept_and_role_names(
    import_sessions, monkeypatch
):
    factory, plain, tenant = import_sessions
    await activate_relations(
        (factory, plain),
        monkeypatch,
        missing=(
            ("system.dept", "dept_name", "read"),
            ("system.role", "role_code", "read"),
        ),
    )
    payload = await TransferReadOwner(factory).execute(
        tenant=tenant, actor_user_version=1, operation="template"
    )
    book = load_workbook(BytesIO(payload), read_only=True)
    dept_values = tuple(book["部门字典"].values)
    role_values = tuple(book["角色字典"].values)
    assert not any(value == "Team" for row in dept_values for value in row)
    assert not any(
        value in {"R_SUPER", "R_USER"} for row in role_values for value in row
    )
    book.close()


async def test_template_encoding_starts_after_every_database_transaction_ends(
    import_sessions, monkeypatch
):
    factory, plain, tenant = import_sessions
    active, calls = set(), []
    engine = plain.kw["bind"].sync_engine
    original = service._build_template

    def begin(connection):
        active.add(connection)

    def finish(connection):
        active.discard(connection)

    def encode(*args):
        assert not active
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(service, "_build_template", encode)
    for name, fn in (("begin", begin), ("commit", finish), ("rollback", finish)):
        event.listen(engine, name, fn)
    try:
        payload = await TransferReadOwner(factory).execute(
            tenant=tenant, actor_user_version=1, operation="template"
        )
        assert payload.startswith(b"PK") and calls == [True]
    finally:
        for name, fn in (("begin", begin), ("commit", finish), ("rollback", finish)):
            event.remove(engine, name, fn)


async def test_generic_export_history_is_sparse_without_internal_metadata(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations(
        (factory, plain),
        monkeypatch,
        missing=(
            ("transfer.export", "status", "read"),
            ("transfer.export", "row_count", "read"),
        ),
    )
    await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant, actor_user_version=1, args={"reason": "private reason"}
    )
    page = await TransferReadOwner(factory).execute(
        tenant=tenant,
        actor_user_version=1,
        operation="exports",
        query=UserExportTaskQuery(),
    )
    assert "fieldPolicy" in page
    row = page["records"][0]
    assert "exportId" in row
    assert (
        not {"status", "rowCount", "filterSnapshot", "reason", "operatorId"}
        & row.keys()
    )


async def test_generic_history_query_is_proven_before_status_filter(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations(
        (factory, plain), monkeypatch, missing=(("transfer.export", "status", "eq"),)
    )
    await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant, actor_user_version=1, args={"reason": "query proof"}
    )
    with pytest.raises(BusinessException) as caught:
        await TransferReadOwner(factory).execute(
            tenant=tenant,
            actor_user_version=1,
            operation="exports",
            query=UserExportTaskQuery(status="FAILED"),
        )
    assert caught.value.code == 403


async def test_import_relation_matching_is_not_granted_by_source_read(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations(
        (factory, plain), monkeypatch, missing=(("system.dept", "dept_name", "exact"),)
    )
    with pytest.raises(BusinessException) as caught:
        await TransferOwner(factory, LocalFileStorage(tmp_path)).preview(
            tenant=tenant,
            actor_user_version=1,
            file_bytes=b"user_name,dept_input\nnewperson,Team\n",
            filename="input.csv",
            reason="match proof",
        )
    assert caught.value.code == 403


async def test_export_never_hydrates_target_users_as_orm_entities(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    await activate_relations((factory, plain), monkeypatch)

    async def forbidden(*_args, **_kwargs):
        pytest.fail("generic export hydrated complete target User entities")

    monkeypatch.setattr(exports, "_query_users_with_data_scope", forbidden)
    result = await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant, actor_user_version=1, args={"reason": "scalar projection"}
    )
    assert result.data.startswith(b"PK")


async def test_export_join_use_does_not_require_unrelated_filter_use(
    import_sessions, monkeypatch, tmp_path
):
    factory, plain, tenant = import_sessions
    original = helper.rules_document

    def join_only(catalog, grants, **kwargs):
        return original(
            catalog,
            tuple(
                g
                for g in grants
                if not (
                    g.ref.object_id == "system.user"
                    and g.ref.field_id == "departments"
                    and g.access.operation == "eq"
                    and g.access.use == "filter"
                )
            ),
            **kwargs,
        )

    monkeypatch.setattr(helper, "rules_document", join_only)
    await activate_relations((factory, plain), monkeypatch)
    result = await TransferOwner(factory, LocalFileStorage(tmp_path)).export(
        tenant=tenant,
        actor_user_version=1,
        args={"reason": "join use", "dept_id": "301"},
    )
    assert result.data.startswith(b"PK")
