"""Drive the installer like the role drawer; the controller runs in its own PID."""

import asyncio
import json
import os
import socket
import sys
from uuid import uuid4

import httpx

from app.modules.system.field_policy.ordinary_catalog import production_catalog
from tests.core.test_generic_activation_configuration import qualification_document
from tools.ops import controlled_install as install


def current_policy_draft(document):
    draft = {
        "expectedVersion": document["headVersion"],
        "expectedBindingVersion": document["bindingVersion"],
        "catalogDigest": document["catalogDigest"],
        "rules": document["rules"],
    }
    if document.get("listPolicy") is not None:
        draft.update(listPolicy=document["listPolicy"], rules=document["listRemainder"])
    return draft


async def restrict_initial_creation(client, field):
    """Save one exception through the ordinary role API, without adding grants."""
    roles = (await client.get("/system/role/list")).json()["data"]["records"]
    admin = next(r for r in roles if r["roleCode"] == "R_SUPER")
    path = "/system/field-policy/roles/{}/objects/system.user".format(admin["roleId"])
    draft = current_policy_draft((await client.get(path)).json()["data"])
    policy = draft["listPolicy"]
    assert policy["mode"] == "restrict_selected"
    fields = {}
    if field == "nickname":
        assert not policy["create"]
        policy["create"] = ["nickname"]
        fields["nickname"] = "Restricted"
    else:
        assert field == "password"
        assert policy["sensitive"].pop("create") == ["password"]
    preview = await client.post(path + "/preview", json=draft)
    assert preview.status_code == 200
    assert (await client.post("/system/user/write-form", json={})).json()["data"][
        "canSubmit"
    ]
    saved = await client.post(
        path + "/revisions",
        json={
            **draft,
            "previewDigest": preview.json()["data"]["previewDigest"],
            "requestId": str(uuid4()),
            "reason": f"Restrict initial user creation for {field}",
        },
    )
    assert saved.status_code == 200
    denied = await client.post(
        "/system/user/add",
        json={
            "userName": "afterrevoke",
            "password": "New-Account-123!",
            "status": "1",
            **fields,
        },
    )
    assert (denied.status_code, denied.json()["errorCode"]) == (
        403,
        "FIELD_POLICY_DENIED",
    )
    form = (await client.post("/system/user/write-form", json={})).json()["data"]
    assert form["canSubmit"] == (field != "password")
    current = (await client.get(path)).json()["data"]["listPolicy"]
    if field == "password":
        assert not current["sensitive"].get("create")
    else:
        assert current["create"] == [field]


async def check_initial_business(writer, directory):
    """Bind all AI and HTTP session factories to this installation before import."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("AUTHORIZATION_MAINTENANCE_")
    }
    env.update(
        DATABASE_URL=writer.url.render_as_string(hide_password=False),
        RELEASE_BUILD_SHA=install.ops.settings.RELEASE_BUILD_SHA,
        FIELD_POLICY_QUALIFICATION_FILE=install.ops.settings.FIELD_POLICY_QUALIFICATION_FILE,
        LOCAL_FILE_STORAGE_ROOT=str(directory / "business-files"),
        FILE_STORAGE_BACKEND="local",
        AI_HITL_MODE="memory",
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-m",
        "tests.release.initial_business",
        cwd=install.ROOT,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        assert await asyncio.wait_for(process.wait(), timeout=300) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def complete_install(args, monkeypatch):
    qualification = args.control_dir / "test-qualification.json"
    qualification.write_text(
        json.dumps(qualification_document(production_catalog(), "a" * 40)),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        install.ops.settings, "FIELD_POLICY_QUALIFICATION_FILE", str(qualification)
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    command = [
        sys.executable,
        "-m",
        "tools.ops.controlled_install",
        "prepare",
        "--inventory",
        str(args.inventory),
        "--control-dir",
        str(args.control_dir),
        "--policy-port",
        str(port),
        "--console-origin",
        f"http://127.0.0.1:{port}",
        "--policy-web-directory",
        str(args.policy_web_directory),
        "--policy-web-commit",
        args.policy_web_commit,
    ]
    if args.bootstrap:
        command.append("--bootstrap")
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=install.ROOT,
        stdout=asyncio.subprocess.PIPE,
        env={
            **os.environ,
            "RELEASE_BUILD_SHA": "a" * 40,
            "FIELD_POLICY_QUALIFICATION_FILE": str(qualification),
        },
    )
    try:
        async with (
            asyncio.timeout(120),
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=20
            ) as client,
        ):
            while True:
                assert process.returncode is None, "Installer exited before login"
                try:
                    response = await client.post(
                        "/policy-prepare/login",
                        json={
                            "tenantCode": "default",
                            "userName": "admin",
                            "password": "Install-Test-123!",
                        },
                    )
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)
            assert response.status_code == 200, response.text
            console = await client.get("/system/role")
            assert console.status_code == 200
            assert (
                console.content
                == install.PreparationAssets(
                    args.policy_web_directory, args.policy_web_commit
                ).read("index.html")[0]
            )
            client.headers["Authorization"] = (
                "Bearer " + response.json()["data"]["token"]
            )
            root = "/system/field-policy"

            async def call(method, path, **kwargs):
                result = await client.request(method, root + path, **kwargs)
                assert result.status_code == 200, result.text
                return result.json()["data"]

            catalog = await call("GET", "/catalog")
            assert catalog["objects"]
            roles = await call("GET", "/roles")
            target = "/roles/" + roles["records"][0]["roleId"] + "/objects/system.user"
            document = await call("GET", target)
            draft = current_policy_draft(document)
            preview = await call("POST", target + "/preview", json=draft)
            await call(
                "POST",
                target + "/revisions",
                json={
                    **draft,
                    "requestId": str(uuid4()),
                    "reason": "test explicit role save",
                    "previewDigest": preview["previewDigest"],
                },
            )
            manifest = await call("GET", "/manifests/current")
            draft = {
                "expectedVersion": manifest["headVersion"],
                "catalogDigest": manifest["catalogDigest"],
            }
            preview = await call("POST", "/manifests/preview", json=draft)
            await call(
                "POST",
                "/manifests",
                json={
                    **draft,
                    "requestId": str(uuid4()),
                    "reason": "test explicit manifest",
                    "previewDigest": preview["previewDigest"],
                },
            )
            for action in ("ready", "activate"):
                manifest = await call("GET", "/manifests/current")
                await call(
                    "POST",
                    "/manifests/" + manifest["candidateManifestId"] + "/" + action,
                    json={
                        "requestId": str(uuid4()),
                        "reason": action,
                        "expectedVersion": manifest["headVersion"],
                        "expectedEpoch": manifest["epoch"],
                        "catalogDigest": manifest["catalogDigest"],
                        "candidateManifestDigest": manifest["candidateManifestDigest"],
                    },
                )
            result = await client.post("/policy-prepare/finish")
            assert result.status_code == 200, result.text
            assert result.json()["data"]["state"] == "qualified-admission-closed"
            output, _ = await process.communicate()
            assert process.returncode == 0
            return json.loads(output)
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()
