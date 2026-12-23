"""Synthetic original and delivery runs for a recovered Web component."""

import json
import unittest
from unittest.mock import patch

from tests.tools import test_product_sources as fixtures
from tests.tools.test_product_manifest_v2 import manifest
from tools.ops import release_build as build
from tools.ops import release_registry as registry

WEB = "aihohu/hohu-admin-web"
ACR = "registry.cn-beijing.aliyuncs.com/hohu/hohu-admin-web"
CONTROLLER = "e" * 40
PLAN_PATH = ".github/release-recovery.json"
ORIGINAL = "actions/runs/21"
DELIVERY = "actions/runs/33/attempts/1"
JOBS = "/jobs?per_page=100"
ORIGINAL_JOBS = ORIGINAL + "/attempts/1" + JOBS
PREPARE_JOB = "Validate web release request"
TAG_JOB = "Create release tag after frontend verification"


def recovered_world(*, mirror=True):
    doc = manifest("0.2.7")
    doc["components"]["web"]["build_run_url"] = (
        f"https://github.com/{WEB}/actions/runs/33"
    )
    world = fixtures.World(doc)
    web = world.doc["components"]["web"]
    dockerfile = b"FROM scratch\n"
    plan = {
        "repository": WEB,
        "tag": web["tag"],
        "source_sha": web["commit"],
        "tag_object": "d" * 40,
        "tag_run_id": "21",
        "failed_job_id": "111",
        "delivery_run_number": 28,
        "dockerfile_sha256": registry.digest(dockerfile),
    }
    world.files[WEB, CONTROLLER, PLAN_PATH] = build.canonical(plan)
    world.files[WEB, CONTROLLER, "Dockerfile"] = dockerfile
    annotation = world.responses[WEB, "git/tags/" + plan["tag_object"]]
    annotation["sha"] = plan["tag_object"]
    annotation["message"] = annotation["message"].replace("/runs/33", "/runs/21")
    run = world.responses[WEB, DELIVERY]
    run.update(
        run_number=28, head_sha=CONTROLLER, status="completed", conclusion="success"
    )
    inventory = world.responses[WEB, DELIVERY + JOBS]
    jobs = inventory["jobs"]
    jobs.extend(dict(jobs[0], name=name) for name in (PREPARE_JOB, TAG_JOB))
    for i, job in enumerate(jobs, start=211):
        job.update(id=i, run_id=33, run_attempt=1, head_sha=CONTROLLER)
    inventory["total_count"] = len(jobs)
    world.responses[WEB, ORIGINAL] = dict(
        run,
        id=21,
        run_number=19,
        head_sha=web["commit"],
        conclusion="cancelled",
        created_at="2026-10-20T01:00:00Z",
    )
    original = [
        dict(
            job,
            id=i,
            run_id=21,
            head_sha=web["commit"],
            completed_at="2026-10-20T01:10:00Z",
        )
        for i, job in enumerate(jobs, start=111)
    ]
    original.extend(
        dict(original[0], name=name, id=i, conclusion="skipped")
        for i, name in enumerate(
            (
                "Sync and anonymously verify ACR image",
                "Publish GitHub Release after image delivery",
            ),
            start=115,
        )
    )
    original[0]["conclusion"] = "cancelled"
    original[0]["steps"] = [
        {"name": name, "conclusion": result, "status": "completed"}
        for name, result in (
            ("Build and push Docker image", "cancelled"),
            ("Freeze the original build digest and platform evidence", "skipped"),
            ("Save the unique original build record", "skipped"),
        )
    ]
    world.responses[WEB, ORIGINAL_JOBS] = {
        "total_count": len(original),
        "jobs": original,
    }
    world.responses[WEB, ORIGINAL + "/artifacts?per_page=100"] = {
        "total_count": 0,
        "artifacts": [],
    }

    if mirror:
        world.allowed_mirrors.add(ACR)
        image = web["images"][0]
        web["images"].append(dict(image, repository=ACR, role="mirror"))
        for ref, body in list(world.manifests.items()):
            if ref.startswith(image["repository"]):
                world.manifests[ref.replace(image["repository"], ACR)] = body

    identity = build.identity(
        WEB, web["commit"], web["tag"], "33", ACR if mirror else None
    )
    identity.update(
        schema_version=3,
        provenance={
            "channel": "first-delivery",
            "controller_sha": CONTROLLER,
            "plan": plan,
        },
    )
    record = json.loads(world.assets_data[WEB, "component-build.json"])
    record.update(identity)
    record["preflight"] = build.preflight(
        identity, exclusive_writer="true", probe=lambda *_: None
    )
    data = build.canonical(record)
    world.assets_data[WEB, "component-build.json"] = data
    delivery = json.loads(world.assets_data[WEB, "component-delivery.json"])
    delivery["build_record_sha256"] = registry.digest(data)
    if mirror:
        delivery["verified_images"].append(ACR)
    world.assets_data[WEB, "component-delivery.json"] = build.canonical(delivery)
    return world


class RecoveryProductSourcesTests(unittest.TestCase):
    def verify(self, world):
        fixtures.SourcesTests().verify(world)

    def test_original_backend_and_recovered_web_verify_together(self):
        w = recovered_world()
        self.verify(w)
        self.assertEqual(w.doc["schema_version"], 2)
        self.assertEqual(len(w.pulls), 3)
        for key in (ORIGINAL, ORIGINAL_JOBS, DELIVERY, DELIVERY + JOBS):
            self.assertIn((WEB, key), w.calls)
        for path in (PLAN_PATH, "Dockerfile"):
            self.assertIn((WEB, CONTROLLER, path), w.calls)
        self.assertIn(
            (WEB, w.doc["components"]["web"]["commit"], "package.json"), w.calls
        )

    def test_approved_mirror_is_mandatory_for_recovery(self):
        with self.assertRaises(ValueError):
            self.verify(recovered_world(mirror=False))

    def test_generic_mirror_allowlist_cannot_expand_first_delivery(self):
        for other in (
            ACR.replace("beijing", "shanghai"),
            ACR.replace("/hohu/", "/other/"),
        ):
            with self.subTest(target=other), patch(__name__ + ".ACR", other):
                world = recovered_world()
                self.assertIn(other, world.allowed_mirrors)
                with self.assertRaisesRegex(ValueError, "First delivery"):
                    self.verify(world)

    def test_original_tag_and_cancelled_run_cannot_be_substituted(self):
        for mutation in ("message", "source", "object", "success", "old_url"):
            w = recovered_world()
            web = w.doc["components"]["web"]
            tag = w.responses[WEB, "git/tags/" + "d" * 40]
            if mutation == "message":
                tag["message"] = tag["message"].replace("/runs/21", "/runs/33")
            elif mutation == "source":
                tag["object"]["sha"] = CONTROLLER
            elif mutation == "object":
                w.responses[WEB, "git/ref/tags/" + web["tag"]]["object"]["sha"] = (
                    "f" * 40
                )
                w.responses[WEB, "git/tags/" + "f" * 40] = tag
            elif mutation == "success":
                w.responses[WEB, ORIGINAL_JOBS]["jobs"][0]["conclusion"] = "success"
            else:
                web["build_run_url"] = web["build_run_url"].replace(
                    "/runs/33", "/runs/21"
                )
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.verify(w)

    def test_controller_and_real_delivery_are_bound_to_the_plan(self):
        for field, value in (
            ("head_sha", "b" * 40),
            ("head_branch", "fix/delivery"),
            ("path", ".github/workflows/other.yml"),
            ("id", 21),
            ("run_attempt", 2),
            ("run_number", 29),
            ("run_number", "28"),
            ("run_number", 28.0),
        ):
            w = recovered_world()
            w.responses[WEB, DELIVERY][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.verify(w)
        for path in (PLAN_PATH, "Dockerfile"):
            w = recovered_world()
            w.files[WEB, CONTROLLER, path] = b"{}"
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.verify(w)

    def test_all_delivery_gates_must_pass_in_the_first_attempt(self):
        for index in range(4):
            w = recovered_world()
            job = w.responses[WEB, DELIVERY + JOBS]["jobs"][index]
            job["conclusion"] = "skipped"
            with self.subTest(name=job["name"]), self.assertRaises(ValueError):
                self.verify(w)

        for field, value in (
            ("run_id", 21),
            ("run_attempt", 2),
            ("head_sha", "b" * 40),
        ):
            w = recovered_world()
            w.responses[WEB, DELIVERY + JOBS]["jobs"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify(w)

    def test_both_registries_and_the_delivery_record_are_still_checked(self):
        for mutation in ("mirror", "primary", "delivery"):
            w = recovered_world()
            if mutation == "delivery":
                w.assets_data[WEB, "component-delivery.json"] = b"{}"
            else:
                web = w.doc["components"]["web"]
                image = next(
                    image for image in web["images"] if image["role"] == mutation
                )
                w.manifests[image["repository"] + ":" + web["version"]] = b"{}"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.verify(w)

    def test_tag_is_checked_again_after_pulling_both_images(self):
        w = recovered_world()
        web = w.doc["components"]["web"]
        ref = w.responses[WEB, "git/ref/tags/" + web["tag"]]

        def drift(image, *_):
            if image == ACR:
                ref["object"]["sha"] = "f" * 40

        with (
            patch.object(w, "pull", side_effect=drift),
            self.assertRaisesRegex(ValueError, "Release tag changed"),
        ):
            self.verify(w)
