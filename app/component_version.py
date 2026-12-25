"""Component identity from this checkout, runtime image or installed wheel."""

import re
import tomllib
from importlib.metadata import distribution
from pathlib import Path


def _read_version() -> str:
    module = Path(__file__).resolve()
    metadata = module.parents[1] / "pyproject.toml"
    if metadata.is_file():
        project = tomllib.loads(metadata.read_text(encoding="utf-8"))["project"]
        if project["name"] != "hohu-admin":
            raise ValueError("Unexpected backend project")
        version = project["version"]
    else:
        # An editable installation from another checkout must not supply our version.
        package = distribution("hohu-admin")
        if not any(
            str(file) == "app/component_version.py"
            and file.locate().resolve() == module
            for file in package.files or ()
        ):
            raise ValueError("Missing local backend metadata")
        version = package.version
    if not isinstance(version, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version
    ):
        raise ValueError("Invalid backend component version")
    return version


VERSION = _read_version()
