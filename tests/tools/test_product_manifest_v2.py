"""Product v2 is independent of component build schemas. All releases are simulated."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.tools.test_product_manifest import encode, sample
from tests.tools.test_product_sources import World
from tests.tools.test_product_upload import MemorySource
from tools.ops import check_product_release as check
from tools.ops import release_registry as registry
from tools.ops import upload_product_release as upload


def manifest(target="0.2.0", origins=(), *, arm=False):
    doc = sample()
    doc.update(
        schema_version=2, product_version=target, published_at="2026-12-01T00:00:00Z"
    )
    doc["docs"]["series"] = "0.2"
    doc["upgrade"].update(
        policy="supported" if origins else "fresh_install_only",
        from_versions=list(origins),
        database_revision="e020ac100006",
        limitations=[
            "Empty database required." if not origins else "Use listed sources only."
        ],
    )
    for component in doc["components"].values():
        component.update(version=target, tag="v" + target)
        if arm:
            component["images"][0]["platforms"][1]["qualification"] = "verified"
    proofs = []
    for proof in doc["evidence"]:
        proof["url"] = proof["url"].replace("v0.1.6", "v" + target)
        if proof["kind"] == "component_ci":
            proofs.append(proof)
            continue
        for platform in ["linux/amd64", "linux/arm64"] if arm else ["linux/amd64"]:
            if proof["kind"] != "upgrade":
                proofs.append(dict(proof, platform=platform))
                continue
            for origin in origins:
                name = f"upgrade-{origin}-{platform.split('/')[-1]}.json"
                proofs.append(
                    dict(
                        proof,
                        platform=platform,
                        from_version=origin,
                        url=proof["url"].rsplit("/", 1)[0] + "/" + name,
                        sha256=registry.digest(name.encode()),
                    )
                )
    doc["evidence"] = proofs
    return doc


def supported():
    return manifest("0.2.1", ("0.1.6", "0.2.0"), arm=True)


def upgrades(doc):
    return [item for item in doc["evidence"] if item["kind"] == "upgrade"]


class ProductPolicyTests(unittest.TestCase):
    def reject(self, doc):
        with self.assertRaises(ValueError):
            check.validate(encode(doc))

    def test_independent_install_keeps_all_other_proofs(self):
        doc = manifest()
        with patch("subprocess.run", side_effect=AssertionError("network")):
            self.assertEqual(check.validate(encode(doc)), doc)
        for i in range(len(doc["evidence"])):
            broken = copy.deepcopy(doc)
            broken["evidence"].pop(i)
            with self.subTest(missing=i):
                self.reject(broken)

    def test_version_routing_and_v1_are_strict(self):
        self.assertEqual(check.validate(encode(sample())), sample())
        for value in (None, False, True, 1.0, 2.0, "2", 0, 3, [], {}):
            with self.subTest(version=value):
                self.reject(dict(manifest(), schema_version=value))
        data = encode(manifest())
        for raw in (
            b'{"schema_version":1,' + data[1:],
            b"\xef\xbb\xbf" + data,
            b"1",
            b"{}",
            b"[]",
        ):
            with self.assertRaises(ValueError):
                check.validate(raw)
        old = sample()
        old["upgrade"]["from_versions"] = []
        self.reject(old)
        old = sample()
        old["evidence"].remove(upgrades(old)[0])
        self.reject(old)

    def test_policy_cannot_be_inferred_or_contradicted(self):
        for policy, origins in (
            (None, []),
            ("other", []),
            ("supported", []),
            ("fresh_install_only", ["0.1.6"]),
        ):
            doc = manifest()
            doc["upgrade"].update(policy=policy, from_versions=origins)
            self.reject(doc)
        doc = manifest()
        del doc["upgrade"]["policy"]
        self.reject(doc)
        doc = manifest()
        doc["evidence"].append(upgrades(supported())[0])
        self.reject(doc)
        for proof in doc["evidence"][:-1]:
            wrong = manifest()
            wrong["evidence"][doc["evidence"].index(proof)]["from_version"] = "0.1.6"
            self.reject(wrong)

    def test_020_install_contract(self):
        self.reject(manifest("0.2.0", ("0.1.6",)))
        for node, field, value in (
            ("upgrade", "database_revision", "rev2"),
            ("upgrade", "deployment_mode", "online"),
            ("cli", "tested_versions", ["0.1.16", "0.1.17"]),
            ("cli", "minimum_version", "0.1.15"),
        ):
            doc = manifest()
            doc[node][field] = value
            self.reject(doc)
        doc = manifest()
        doc["clients"]["app"]["status"] = "unsupported"
        self.reject(doc)

    def test_source_and_platform_matrix(self):
        doc = supported()
        self.assertEqual(check.validate(encode(doc)), doc)
        self.assertEqual(len(upgrades(doc)), 4)
        for proof in doc["evidence"]:
            broken = copy.deepcopy(doc)
            broken["evidence"].remove(proof)
            with self.subTest(missing=proof["kind"], platform=proof["platform"]):
                self.reject(broken)
        for key in ("from_version", "url", "sha256"):
            broken = supported()
            left, right = upgrades(broken)[:2]
            right[key] = left[key]
            self.reject(broken)
        duplicate = dict(
            upgrades(doc)[0], url=doc["evidence"][0]["url"], sha256="sha256:" + "0" * 64
        )
        doc["evidence"].append(duplicate)
        self.reject(doc)
        for origin in (None, "0.1.4", "0.2.2"):
            broken = supported()
            if origin:
                upgrades(broken)[0]["from_version"] = origin
            else:
                del upgrades(broken)[0]["from_version"]
            self.reject(broken)

    def test_source_versions_are_unique_and_strictly_older(self):
        good = manifest("0.2.10", ("0.2.9",))
        self.assertEqual(check.validate(encode(good)), good)
        for origins in [("0.2.1",), ("0.2.10",), ("0.2.0", "0.2.0")]:
            self.reject(manifest("0.2.1", origins))

    def test_v2_proofs_still_bind_both_components_and_verified_platform(self):
        for field, value in (
            ("backend_commit", "d" * 40),
            ("web_digest", "sha256:" + "d" * 64),
            ("platform", "linux/arm64"),
            ("result", "failed"),
        ):
            doc = manifest()
            doc["evidence"][-1][field] = value
            self.reject(doc)
        doc = manifest()
        image = doc["components"]["backend"]["images"][0]
        doc["components"]["backend"]["images"].append(
            dict(
                image,
                role="mirror",
                repository="registry.cn-beijing.aliyuncs.com/hohu/hohu-admin",
                index_digest="sha256:" + "d" * 64,
            )
        )
        self.reject(doc)


class ProductDeliveryTests(unittest.TestCase):
    def test_fresh_online_verification_never_fetches_an_upgrade_source(self):
        world = World(manifest())
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            path = work / "release.json"
            path.write_bytes(encode(world.doc))
            with patch("subprocess.run", side_effect=AssertionError("live network")):
                self.assertEqual(check.check_file(path)["schema_version"], 2)
                result = check.check_file(path, sources=world, work_dir=work)
            self.assertEqual(result["schema_version"], 2)
            self.assertEqual(result["online"], "passed")
            self.assertEqual(len(world.pulls), 2)
            self.assertFalse(
                any(name == "release.json" for _, _, name in world.downloads)
            )
            world.assets_data[check.REPOS["backend"], "recovery-pair.json"] = b"changed"
            with self.assertRaises(ValueError):
                world.verify(world.doc, work)

    def test_upgrade_needs_public_product_not_just_a_component_tag(self):
        world = World(manifest("0.2.1", ("0.1.6",)))
        repo = check.REPOS["backend"]
        route = (repo, "releases/tags/v0.1.6")
        world.responses[route] = {
            "id": 71,
            "tag_name": "v0.1.6",
            "draft": False,
            "prerelease": False,
        }
        old = sample()
        world.assets_data[repo, "release.json"] = encode(old)
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            world.verify(world.doc, work)
            self.assertEqual(world.downloads.count((repo, 71, "release.json")), 1)
            for key, value in (
                ("draft", True),
                ("prerelease", True),
                ("tag_name", "v0.1.7"),
            ):
                with (
                    patch.dict(world.responses[route], {key: value}),
                    self.assertRaises(ValueError),
                ):
                    world.verify(world.doc, work)
            other_platform = sample()
            for c in other_platform["components"].values():
                rows = c["images"][0]["platforms"]
                rows[0]["qualification"] = "unverified"
                rows[1]["qualification"] = "verified"
            for source in (
                b"",
                encode(manifest()),
                encode(other_platform),
                encode(dict(old, published_at="2026-12-02T00:00:00Z")),
            ):
                world.assets_data[repo, "release.json"] = source
                with self.assertRaises(ValueError):
                    world.verify(world.doc, work)
            del world.assets_data[repo, "release.json"]
            with self.assertRaises(ValueError):
                world.verify(world.doc, work)

    def test_upgrade_checks_each_original_product_once_without_recursion(self):
        world = World(manifest("0.2.1", ("0.1.6", "0.2.0")))
        repo = check.REPOS["backend"]
        previous = manifest()
        previous["published_at"] = "2026-11-30T00:00:00Z"
        products = {"v0.1.6": sample(), "v0.2.0": previous}
        for number, tag in enumerate(products, 1):
            world.responses[repo, f"releases/tags/{tag}"] = {
                "id": number,
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
            }
        fetch = world.asset
        calls = []

        def read_asset(repository, release, name):
            if name == "release.json":
                calls.append((repository, release["tag_name"]))
                return encode(products[release["tag_name"]])
            return fetch(repository, release, name)

        with (
            patch.object(world, "asset", read_asset),
            tempfile.TemporaryDirectory() as folder,
        ):
            world.verify(world.doc, Path(folder))
        self.assertCountEqual(calls, [(repo, tag) for tag in products])

    def test_v2_upload_is_idempotent_and_cannot_overwrite(self):
        api = MemorySource()
        api.mode = "lost_ack"
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            path = work / "release.json"
            data = encode(manifest())
            path.write_bytes(data)
            for _ in range(2):
                result = upload.upload_manifest(path, api, work)
                self.assertEqual(result["schema_version"], 2)
                self.assertEqual(result["sha256"], registry.digest(data))
            self.assertEqual(api.posts, 1)
            self.assertEqual(api.raw, data)
            path.write_bytes(data + b"\n")
            with self.assertRaises(ValueError):
                upload.upload_manifest(path, api, work)
            self.assertEqual(api.posts, 1)

    def test_no_downgrade_for_new_releases(self):
        doc = manifest("0.2.0", ("0.1.6",))
        doc["schema_version"] = 1
        del doc["upgrade"]["policy"]
        del upgrades(doc)[0]["from_version"]
        self.assertEqual(check.validate(encode(doc)), doc)
        world = World(doc)
        api = MemorySource()
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            with self.assertRaises(ValueError):
                world.verify(world.doc, work)
            self.assertFalse(world.calls)
            path = work / "release.json"
            path.write_bytes(encode(doc))
            with self.assertRaises(ValueError):
                upload.upload_manifest(path, api, work)
            self.assertEqual(api.posts, 0)
