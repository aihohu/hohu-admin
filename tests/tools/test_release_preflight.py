"""Exercise the protected read-only client path without a real registry."""

import io
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tools.ops import release_preflight as probe
from tools.ops import release_registry as registry

ROOT = Path(__file__).resolve().parents[2]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"][
    "version"
]
REPO = (
    "aihohu/hohu-admin"
    if (ROOT / "pyproject.toml").exists()
    else "aihohu/hohu-admin-web"
)
SHA = "c" * 40
INDEX = json.dumps(
    {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "platform": {"os": "linux", "architecture": arch},
                "size": 20,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": registry.digest(arch.encode()),
            }
            for arch in ("amd64", "arm64")
        ],
    }
).encode()


class PreflightContractTests(unittest.TestCase):
    def test_workflow_is_manual_protected_and_read_only(self):
        text = (ROOT / ".github/workflows/release-preflight.yml").read_text("utf-8")
        for required in (
            "workflow_dispatch:",
            "environment: docker",
            "refs/heads/main",
            "github.event.repository.default_branch == 'main'",
            f"github.repository == '{REPO}'",
            "ref: ${{ github.sha }}",
            "group: image-publish-${{ github.repository }}",
            "cancel-in-progress: false",
            "persist-credentials: false",
            "contents: read",
            "packages: read",
            "python3 -B -m tools.ops.release_preflight",
            "secrets.ACR_PASSWORD",
            "secrets.ACR_USERNAME",
            "github.token",
        ):
            self.assertIn(required, text)
        for forbidden in (
            "RELEASE_TAG:",
            "write",
            "inputs:",
            "pull_request",
            "push:",
            "upload-artifact",
            "workflow_call:",
            "release.yml",
            "self-hosted",
            "secrets: inherit",
        ):
            self.assertNotIn(forbidden, text)

    def test_read_probe_requests_pull_scope_only(self):
        for options, expected in [({"pull_only": True}, "pull"), ({}, "pull,push")]:
            get = Mock(
                side_effect=[
                    (
                        401,
                        {
                            "www-authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'
                        },
                        b"",
                    ),
                    (200, {}, b'{"token":"test"}'),
                    (200, {}, json.dumps({"name": REPO, "tags": []}).encode()),
                ]
            )
            registry.Registry(
                "ghcr.io/" + REPO, "account", "test", get=get
            ).authenticate(**options)
            scope = parse_qs(urlsplit(get.call_args_list[1].args[0]).query)["scope"]
            self.assertEqual(scope, [f"repository:{REPO}:{expected}"])


class ProtectedPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": REPO,
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REF": "refs/heads/main",
                    "GITHUB_RUN_ID": "112",
                    "GITHUB_SHA": SHA,
                    "DEFAULT_BRANCH": "main",
                    "RELEASE_TAG": f"v{VERSION}",
                    "RUNNER_TEMP": str(self.temp),
                    "RELEASE_EXCLUSIVE_WRITER_CONFIRMED": "true",
                    "ACR_MIRROR_ENABLED": "true",
                    "ACR_REGISTRY": "registry.cn-beijing.aliyuncs.com",
                    "ACR_REPOSITORY": "hohu/" + REPO.split("/")[1],
                    "ACR_USERNAME": "test-acr",
                    "ACR_PASSWORD": "fake-acr-secret",
                    "GHCR_USERNAME": "test-gh",
                    "GHCR_PASSWORD": "fake-gh-secret",
                    "PATH": os.environ["PATH"],
                },
                clear=True,
            )
        )
        self.enterContext(patch.dict(probe.BASELINE, {REPO: registry.digest(INDEX)}))
        self.client = self.enterContext(patch.object(registry, "Registry")).return_value
        self.client.manifest.side_effect = lambda ref: INDEX if ref == "0.1.6" else None
        self.run = self.enterContext(
            patch.object(subprocess, "run", side_effect=self.command)
        )
        self.head = SHA
        self.refs = []
        self.releases = []
        self.fail = None
        self.copied = registry.digest(INDEX)

    def command(self, args, **_kwargs):
        if args[:2] == self.fail:
            raise subprocess.TimeoutExpired(
                "fake-acr-secret", 5, stderr=b"fake-gh-secret"
            )
        data = b""
        if args[0] == "git":
            data = SHA.encode()
        elif args[0] == "gh":
            url = args[-1]
            if url.endswith("/commits/main"):
                data = json.dumps({"sha": self.head}).encode()
            elif "/matching-refs/" in url:
                data = json.dumps(self.refs).encode()
            elif "/releases?" in url:
                data = json.dumps(self.releases).encode()
            else:
                raise AssertionError(args)
        elif args[1] in ("--version", "version"):
            data = b"version 1.10.1"
        elif args[:2] == ["skopeo", "copy"]:
            Path(args[args.index("--digestfile") + 1]).write_text(
                self.copied, encoding="ascii"
            )
        return subprocess.CompletedProcess(args, 0, stdout=data)

    def check_run(self, code):
        log = io.StringIO()
        with redirect_stderr(log), redirect_stdout(log):
            result = probe.main()
        self.assertEqual(result, code, log.getvalue())
        self.assertNotIn("fake-", log.getvalue())
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_both_registries_real_client_commands_only_pull_to_local_storage(self):
        self.check_run(0)
        calls = [c.args[0] for c in self.run.call_args_list]
        copies = [cmd for cmd in calls if cmd[:2] == ["skopeo", "copy"]]
        self.assertEqual(len(copies), 4)
        for cmd in copies:
            self.assertIn("--all", cmd)
            self.assertIn("--preserve-digests", cmd)
            self.assertIn("--src-tls-verify=true", cmd)
            self.assertTrue(cmd[-1].startswith("oci:"))
            self.assertTrue(cmd[-2].endswith("@" + registry.digest(INDEX)))
            self.assertNotEqual("--src-authfile" in cmd, "--src-no-creds" in cmd)
        self.assertEqual(sum("--src-no-creds" in cmd for cmd in copies), 2)
        self.assertEqual(sum(cmd[:2] == ["docker", "pull"] for cmd in calls), 2)
        self.assertEqual(sum(cmd[1] == "login" for cmd in calls), 4)
        for call in self.run.call_args_list:
            cmd = call.args[0]
            self.assertIn(
                tuple(cmd[:2]),
                {
                    ("git", "rev-parse"),
                    ("gh", "api"),
                    ("docker", "version"),
                    ("docker", "login"),
                    ("docker", "pull"),
                    ("skopeo", "--version"),
                    ("skopeo", "login"),
                    ("skopeo", "copy"),
                },
            )
            if cmd[0] == "gh":
                self.assertEqual(cmd[2:4], ["--method", "GET"])
            else:
                self.assertNotIn("fake-", str(call.kwargs["env"]))
            self.assertNotIn("fake-", str(cmd))
            self.assertTrue(call.kwargs["check"])
            self.assertGreater(call.kwargs["timeout"], 0)
            self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)
            if cmd[1] == "login":
                self.assertIn("--password-stdin", cmd)
                self.assertIn(b"fake-", call.kwargs["input"])
        self.assertEqual(self.client.authenticate.call_count, 4)
        for call in self.client.authenticate.call_args_list:
            self.assertEqual(call.kwargs, {"pull_only": True})
        self.assertEqual(
            sum(c.args == (VERSION,) for c in self.client.manifest.call_args_list), 4
        )

    def test_controller_version_needs_no_manual_input(self):
        os.environ.pop("RELEASE_TAG")
        self.check_run(0)
        self.assertEqual(
            sum(c.args == (VERSION,) for c in self.client.manifest.call_args_list), 4
        )
        self.assertNotIn("RELEASE_TAG", os.environ)

    def test_wrong_context_destination_and_incomplete_credentials_stop_early(self):
        for key, value in [
            ("GITHUB_REF", "refs/heads/test"),
            ("GITHUB_REPOSITORY", "elsewhere/project"),
            ("RELEASE_EXCLUSIVE_WRITER_CONFIRMED", "false"),
            ("ACR_MIRROR_ENABLED", "false"),
            ("ACR_REGISTRY", "registry.cn-shanghai.aliyuncs.com"),
            ("ACR_PASSWORD", ""),
            ("RELEASE_TAG", "v0.1.6"),
            ("ACR_REPOSITORY", "other/" + REPO.split("/")[1]),
        ]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.check_run(1)
                self.client.authenticate.assert_not_called()
                self.assertFalse(
                    any(c.args[0][1] == "login" for c in self.run.call_args_list)
                )

    def test_stale_source_tag_or_draft_blocks_login(self):
        for attr, value in [
            ("head", "f" * 40),
            ("refs", [{"ref": f"refs/tags/v{VERSION}"}]),
            ("releases", [{"tag_name": f"v{VERSION}", "draft": True}]),
        ]:
            with self.subTest(attr=attr), patch.object(self, attr, value):
                self.check_run(1)
                self.client.authenticate.assert_not_called()

    def test_version_collision_or_unknown_result_or_wrong_baseline_blocks_pulls(self):
        for effect in [
            lambda _ref: INDEX,
            registry.RegistryError("fake-acr-secret"),
            lambda ref: b"wrong" if ref == "0.1.6" else None,
        ]:
            self.client.manifest.side_effect = effect
            self.check_run(1)
            self.assertFalse(
                any(c.args[0][1] in ("pull", "copy") for c in self.run.call_args_list)
            )

    def test_client_failure_and_changed_copy_fail_without_leaking(self):
        for command in [
            ["docker", "login"],
            ["skopeo", "login"],
            ["docker", "pull"],
            ["skopeo", "copy"],
        ]:
            self.fail = command
            self.check_run(1)
        self.fail = None
        self.copied = registry.digest(b"incomplete")
        self.check_run(1)

    def test_late_collision_is_not_a_success(self):
        self.client.manifest.side_effect = [None, INDEX, None, INDEX, INDEX]
        self.check_run(1)
        self.assertEqual(
            sum(c.args[0][1] == "copy" for c in self.run.call_args_list), 4
        )
