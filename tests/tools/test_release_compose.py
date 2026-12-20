"""Render the CLI override without pulling images or starting a Docker daemon."""

import ast
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

OVERRIDE = (
    Path(__file__).resolve().parents[2]
    / "deploy/controlled/docker-compose.override.yml"
)


@unittest.skipUnless(shutil.which("docker"), "Docker CLI not installed")
class ControlledComposeTests(unittest.TestCase):
    def setUp(self):
        if subprocess.run(
            ["docker", "compose", "version"], capture_output=True, check=False
        ).returncode:
            self.skipTest("Docker Compose unavailable")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.base = self.root / "docker-compose.yml"
        # Exercise the merge rules used by the CLI, including its old migrator.
        self.base.write_text(
            """services:
  db-migrator:
    image: legacy
    entrypoint: ["sh", "-c"]
    command: ["alembic upgrade head && python -m scripts.init_db"]
  hohu-admin-api:
    image: legacy
    restart: unless-stopped
    environment: {APP_ROLE: api, DATABASE_URL: old}
  hohu-admin-scheduler:
    image: legacy
    command: ["python", "-m", "app.scheduler_worker"]
    environment: {APP_ROLE: scheduler, DATABASE_URL: old}
  hohu-admin-web:
    image: legacy-web
""",
            encoding="utf-8",
        )
        self.env = {
            "HOHU_BACKEND_REPO": "example.invalid/api",
            "HOHU_BACKEND_SHA256": "a" * 64,
            "HOHU_WEB_REPO": "example.invalid/web",
            "HOHU_WEB_SHA256": "b" * 64,
            "HOHU_PLATFORM": "linux/amd64",
            "HOHU_DATA_NETWORK": "test-db",
            "HOHU_CONTROL_DIR": (self.root / "control").as_posix(),
            "HOHU_QUALIFICATION_FILE": (self.root / "qualification.json").as_posix(),
            "RELEASE_BUILD_SHA": "c" * 40,
            "DATABASE_URL": "postgresql+asyncpg://app@external-db/isolated",
            "REDIS_HOST": "external-cache",
        }

    def render(self, **changes):
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                "controlled-install-test",
                "-f",
                str(self.base),
                "-f",
                str(OVERRIDE),
                "config",
                "--format",
                "json",
            ],
            cwd=self.root,
            env={**os.environ, **self.env, **changes},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_migrator_fails_before_any_ddl_and_writers_share_configuration(self):
        rendered = self.render()
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        services = json.loads(rendered.stdout)["services"]
        for name, service in services.items():
            web = name == "hohu-admin-web"
            expected = "example.invalid/" + ("web" if web else "api")
            digest = ("b" if web else "a") * 64
            self.assertEqual(service["image"], f"{expected}@sha256:{digest}")
            self.assertEqual(service["pull_policy"], "never")
            self.assertEqual(service["platform"], "linux/amd64")
        guard = services["db-migrator"]
        self.assertEqual(guard["entrypoint"], ["python", "-c"])
        self.assertEqual(len(guard["command"]), 1)
        (statement,) = ast.parse(guard["command"][0]).body
        self.assertIsInstance(statement, ast.Raise)
        self.assertEqual(statement.exc.func.id, "SystemExit")
        self.assertIn("--no-migrate", ast.literal_eval(statement.exc.args[0]))
        for role in ("api", "scheduler"):
            service = services[f"hohu-admin-{role}"]
            self.assertEqual(service["restart"], "no")
            env = service["environment"]
            self.assertEqual(env["APP_ROLE"], role)
            for key in ("DATABASE_URL", "REDIS_HOST", "RELEASE_BUILD_SHA"):
                self.assertEqual(env[key], self.env[key])
            volumes = {v["target"]: v for v in service["volumes"]}
            proof = volumes[env["FIELD_POLICY_QUALIFICATION_FILE"]]
            self.assertTrue(proof["read_only"])
            self.assertIn(env["AUTHORIZATION_CONTROL_DIR"], volumes)
        self.assertEqual(
            services["hohu-admin-scheduler"]["command"],
            ["python", "-m", "app.scheduler_worker"],
        )

    def test_missing_image_or_control_input_rejected_before_launch(self):
        for key in (
            "HOHU_BACKEND_SHA256",
            "HOHU_WEB_SHA256",
            "HOHU_CONTROL_DIR",
            "HOHU_QUALIFICATION_FILE",
            "RELEASE_BUILD_SHA",
            "DATABASE_URL",
        ):
            with self.subTest(key=key):
                rendered = self.render(**{key: ""})
                self.assertNotEqual(rendered.returncode, 0)
                self.assertIn(key, rendered.stderr)
