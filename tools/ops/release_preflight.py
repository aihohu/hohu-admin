"""Read-only delivery-client checks on an approved main commit."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from app.component_version import VERSION
from tools.ops import release_build as build
from tools.ops import release_registry as registry

# Index digests from the published v0.1.6 release.json, identical on both hosts.
BASELINE = {
    "aihohu/hohu-admin": "sha256:8753898feef7f8ec9cbdb59c91bda6fd0856eba5081e4ba65936cad039ea162d",
    "aihohu/hohu-admin-web": "sha256:c6c28eb60529b5d2b998752dc8327f9408dbdf00973681d895c784b9d655be8d",
}


@contextmanager
def stage(label):
    start = time.monotonic()
    print(f"Checking {label}", flush=True)
    yield
    print(f"OK {label} ({time.monotonic() - start:.1f}s)", flush=True)


def run(work, *command, password=None, timeout=60):
    # Keep runner credentials out of child environments and diagnostic output.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(work),
        "DOCKER_CONFIG": str(work / "docker"),
        "TMPDIR": str(work),
    }
    if command[0] == "gh":
        env["GH_TOKEN"] = os.environ["GHCR_PASSWORD"]
    return subprocess.run(
        list(command),
        env=env,
        input=password.encode() if password else b"",
        check=True,
        timeout=timeout,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ).stdout


def check_source(work, expected):
    def get(path):
        url = f"repos/{expected['repository']}/{path}"
        return registry.decode(run(work, "gh", "api", "--method", "GET", url))

    sha = expected["source_sha"]
    if (
        run(work, "git", "rev-parse", "HEAD").decode().strip() != sha
        or get("commits/main")["sha"] != sha
    ):
        raise ValueError("Stale source")
    tag = expected["tag"]
    refs = get(f"git/matching-refs/tags/{tag}")
    releases = get("releases?per_page=100")
    if (
        refs != []
        or not isinstance(releases, list)
        or len(releases) >= 100
        or any(release["tag_name"] == tag for release in releases)
    ):
        raise ValueError("Target occupied or not proven absent")


def check_registry(image, version, digest):
    prefix = "GHCR" if image.startswith("ghcr.io/") else "ACR"
    with stage(f"{prefix} authenticated repository and version"):
        client = registry.Registry(image, *registry.credentials(image.split("/")[0]))
        client.authenticate(pull_only=True)
        if client.manifest(version) is not None:
            raise ValueError("Target occupied")
        build.index_platforms(client.manifest("0.1.6"), digest)


def download(work, image, digest):
    host = image.split("/")[0]
    user, password = registry.credentials(host)
    auth = str(work / "auth.json")
    source = f"{image}@{digest}"
    with stage(f"{host} Docker login"):
        run(
            work,
            "docker",
            "login",
            "--username",
            user,
            "--password-stdin",
            host,
            password=password,
        )
    with stage(f"{host} Skopeo login"):
        run(
            work,
            "skopeo",
            "login",
            "--tls-verify=true",
            "--authfile",
            auth,
            "--username",
            user,
            "--password-stdin",
            host,
            password=password,
        )
    with stage(f"{host} Docker pull linux/amd64"):
        run(work, "docker", "pull", "--platform", "linux/amd64", source, timeout=600)
    for mode, flags in (
        ("authenticated", ["--src-authfile", auth]),
        ("anonymous", ["--src-no-creds"]),
    ):
        with (
            stage(f"{host} Skopeo {mode} amd64 + arm64"),
            tempfile.TemporaryDirectory(dir=work) as tmp,
        ):
            result = Path(tmp) / "digest"
            run(
                work,
                "skopeo",
                "copy",
                "--all",
                "--preserve-digests",
                *flags,
                "--src-tls-verify=true",
                "--digestfile",
                str(result),
                "docker://" + source,
                f"oci:{tmp}/image:verified",
                timeout=600,
            )
            if result.read_text("ascii").strip() != digest:
                raise ValueError("Unexpected copy digest")


def check(work):
    with stage("dispatch, configuration and source"):
        tag = f"v{VERSION}"
        expected = build.environment_identity({"RELEASE_TAG": tag, **os.environ})
        repo = expected["repository"]
        target = "registry.cn-beijing.aliyuncs.com/hohu/" + repo.split("/")[1]
        if (
            os.environ["DEFAULT_BRANCH"] != "main"
            or expected["schema_version"] != 1
            or expected["mirror_image"] != target
            or expected["tag"] != tag
        ):
            raise ValueError("Invalid preflight context")
        for prefix in ("GHCR", "ACR"):
            if not all(
                os.environ.get(prefix + key) for key in ("_USERNAME", "_PASSWORD")
            ):
                raise ValueError("Missing credentials")
        check_source(work, expected)
        print(f"Source {repo}@{expected['source_sha']}")
    with stage("release clients"):
        for args in (
            ("docker", "version", "--format", "{{.Client.Version}}"),
            ("skopeo", "--version"),
        ):
            raw = run(work, *args).decode()
            version = re.search(r"\b\d+\.\d+\.\d+\b", raw)
            if not version:
                raise ValueError("Unknown client version")
            print(f"{args[0]} {version.group()}")
    images = [expected["source_image"], target]
    digest = BASELINE[repo]
    for image in images:
        check_registry(image, expected["tag"][1:], digest)
    for image in images:
        download(work, image, digest)
    with stage("final source and version recheck"):
        for image in images:
            check_registry(image, expected["tag"][1:], digest)
        check_source(work, expected)


def main():
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as temp:
            check(Path(temp))
    except Exception:
        # Even CLI exception messages may contain credentials or signed URLs.
        print("Preflight failed at the last reported check.", file=sys.stderr)
        return 1
    print("Read-only preflight passed. Publication rights were not tested.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
