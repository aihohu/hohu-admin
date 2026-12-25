"""Fresh-install acceptance for list and export grants on different roles."""

from io import BytesIO
from secrets import token_hex
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook

from app.main import app

_EAST = ("qaeast", "qamulti", "qapeer")
_ALL = (*_EAST, "qawest", "qachild", "qaeditor", "qaextra", "qaempty")
_EXPORT = "/system/user/export"


async def _api(client, method, path, **kwargs):
    response = await client.request(method, path, **kwargs)
    response.raise_for_status()
    body = response.json()
    if body["code"] != 200:
        raise AssertionError(f"{method} {path} failed: {body.get('errorCode')}")
    return body["data"]


async def _username_only(admin, role_id):
    path = f"/system/field-policy/roles/{role_id}/objects/system.user"
    current = await _api(admin, "GET", path)
    draft = {
        "expectedVersion": current["headVersion"],
        "expectedBindingVersion": current["bindingVersion"],
        "catalogDigest": current["catalogDigest"],
        "rules": current["listRemainder"],
        "listPolicy": {
            "mode": "allow_selected",
            "read": ["user_name"],
            "query": ["user_name"],
            "export": ["user_name"],
            "create": [],
            "update": [],
            "importCreate": [],
            "importUpdate": [],
            "importMatch": [],
            "importRelations": [],
        },
    }
    preview = await _api(admin, "POST", path + "/preview", json=draft)
    await _api(
        admin,
        "POST",
        path + "/revisions",
        json={
            **draft,
            "previewDigest": preview["previewDigest"],
            "requestId": str(uuid4()),
            "reason": "Verify username-only exports on a fresh install",
        },
    )


async def _prepare_roles(admin):
    tree = await _api(admin, "GET", "/system/menu/tree")
    group = next(m for m in tree if m.get("routeName") == "auth")
    page = next(m for m in group["children"] if m.get("routeName") == "system_user")
    buttons = {m["menuName"]: m["menuId"] for m in page["children"]}
    menus = [group["menuId"], page["menuId"], buttons["查询"], buttons["导出"]]
    for code, scope in (("QA_EAST", "3"), ("QA_ALL", "1")):
        await _api(
            admin,
            "POST",
            "/system/role/add",
            json={
                "roleName": code,
                "roleCode": code,
                "status": "1",
                "dataScope": scope,
            },
        )
    result = await _api(admin, "GET", "/system/role/list", params={"roleCode": "QA_"})
    roles = {r["roleCode"]: r["roleId"] for r in result["records"]}
    for role_id in (roles["QA_EAST"], roles["QA_ALL"]):
        await _api(admin, "PUT", f"/system/role/menu/{role_id}", json=menus)
        await _username_only(admin, role_id)
    return roles, menus


async def _prepare_users(admin, roles):
    for name in ("QA East", "QA West"):
        await _api(
            admin, "POST", "/system/dept/add", json={"deptName": name, "status": "1"}
        )
    tree = await _api(admin, "GET", "/system/dept/tree")
    depts = {d["deptName"]: d["deptId"] for d in tree}
    password = "Qa8!" + token_hex(7)
    for user in _ALL:
        dept = depts["QA East" if user in _EAST else "QA West"]
        await _api(
            admin,
            "POST",
            "/system/user/add",
            json={
                "userName": user,
                "password": password if user == "qamulti" else "Qa8!" + token_hex(7),
                "status": "1",
                "deptIds": [{"deptId": dept, "isPrimary": True}],
                "roleIds": [roles["QA_EAST"], roles["QA_ALL"]]
                if user == "qamulti"
                else [roles["QA_EAST"]],
            },
        )
    return password


async def _check_rows(reader, expected):
    filters = {"userName": "qa"}
    result = await _api(reader, "GET", "/system/user/list", params=filters)
    assert result["total"] == len(_ALL)
    assert sorted(row["userName"] for row in result["records"]) == sorted(_ALL)
    response = await reader.post(
        _EXPORT, json={**filters, "reason": "Verify role-specific export scope"}
    )
    response.raise_for_status()
    check_workbook(response.content, expected)
    return response.content


def check_workbook(content, expected):
    book = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        header, *rows = book.active.values
        assert header == ("账号",)
        assert sorted(row[0] for row in rows) == sorted(expected)
    finally:
        book.close()


async def check_role_exports(admin, browser):
    """Only the broad role loses export. Reuse the login and original file URL."""
    roles, menus = await _prepare_roles(admin)
    password = await _prepare_users(admin, roles)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=admin.base_url
    ) as reader:
        login = await _api(
            reader,
            "POST",
            "/auth/login",
            json={"tenantCode": "default", "userName": "qamulti", "password": password},
        )
        reader.headers["Authorization"] = "Bearer " + login["token"]
        denied = await reader.post(
            "/system/user/add",
            json={"userName": "qaforbidden", "password": password, "status": "1"},
        )
        assert denied.status_code == 403
        assert denied.json()["errorCode"] == "MISSING_PERMISSION"

        for phase, expected in enumerate((_ALL, _EAST, _ALL)):
            if phase:
                await _api(
                    admin,
                    "PUT",
                    f"/system/role/menu/{roles['QA_ALL']}",
                    json=menus[:-1] if phase == 1 else menus,
                )
            content = await _check_rows(reader, expected)
            if phase == 0:
                original = content
                history = await _api(reader, "GET", _EXPORT)
                (task,) = history["records"]
                assert task["rowCount"] == len(_ALL)
                link = f"{_EXPORT}/{task['exportId']}/download"
            download = await reader.get(link)
            if phase == 1:
                assert download.status_code == 403
                assert (
                    download.json()["errorCode"] == "FIELD_TRANSFER_REGENERATE_REQUIRED"
                )
            else:
                download.raise_for_status()
                assert download.content == original
            if browser is not None:
                await browser(
                    username="qamulti",
                    password=password,
                    visible=sorted(_ALL),
                    exported=sorted(expected),
                )
