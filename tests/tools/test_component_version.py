"""Check isolated source/image and installed package identities without a database."""

import tempfile
import tomllib
import unittest
from importlib.metadata import PackagePath
from pathlib import Path
from unittest.mock import patch

from app import component_version


class ComponentVersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.module = self.root / "app/component_version.py"
        self.enterContext(patch.object(component_version, "__file__", str(self.module)))

    def test_checkout_and_runtime_use_their_own_metadata(self):
        source = Path(__file__).resolve().parents[2]
        project = tomllib.loads((source / "pyproject.toml").read_text("utf-8"))[
            "project"
        ]
        self.assertEqual(component_version.VERSION, project["version"])
        metadata = self.root / "pyproject.toml"
        with patch.object(component_version, "distribution") as dist:
            for version in ("0.2.1", "7.8.9"):
                metadata.write_text(
                    f'[project]\nname="hohu-admin"\nversion="{version}"\n'
                )
                self.assertEqual(component_version._read_version(), version)
            for name, value in (
                ("other", '"0.2.1"'),
                ("hohu-admin", '"01.0.0"'),
                ("hohu-admin", '"0.2.1rc1"'),
                ("hohu-admin", "1"),
            ):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(ValueError),
                ):
                    metadata.write_text(f'[project]\nname="{name}"\nversion={value}\n')
                    component_version._read_version()
            dist.assert_not_called()

    def test_only_the_owning_wheel_can_supply_a_version(self):
        with patch.object(component_version, "distribution") as dist:
            file = PackagePath("app/component_version.py")
            package = dist.return_value
            file.dist = package
            package.files = [file]
            package.version = "2.1.3"
            package.locate_file.return_value = (
                self.root / "other/app/component_version.py"
            )
            with self.assertRaises(ValueError):
                component_version._read_version()
            package.locate_file.return_value = self.module
            self.assertEqual(component_version._read_version(), "2.1.3")
