"""Translate a sealed tenant manifest across a qualified, additive module release."""

from sqlalchemy import func, insert, select, update

from app.core.field_policy import Catalog
from app.core.field_policy.contracts import require
from app.core.field_policy.documents import catalog_parts, digest, load_catalog
from app.core.id_generator import next_id
from app.modules.system.field_policy.registry import MODULE_POLICIES
from app.modules.system.models.field_policy import FieldCatalogSnapshot as Snapshot
from app.modules.system.models.field_policy import FieldPolicyManifest as Manifest
from app.modules.system.models.field_policy import FieldPolicyManifestItem as Item
from app.modules.system.models.field_policy import FieldPolicyObjectState as ObjectState
from app.modules.system.models.field_policy import FieldPolicyRevision as Revision
from app.modules.system.service.generic_field_policy_service import manifest_document
from app.modules.system.service.generic_field_policy_state import read_manifest

# The reviewed pre-module catalog; earlier rollout formats use their own migration.
MODULE_BASE = "cba83b1a0c0890eed054b23e10c8c7c055b1703c274136b273d9931c5b2ec75b"


async def extension_source(db, target):
    document = await db.scalar(
        select(Snapshot.canonical_document).where(
            Snapshot.catalog_digest == MODULE_BASE
        )
    )
    source = load_catalog(document, expected_digest=MODULE_BASE)
    added = target.objects.keys() - source.objects.keys()
    require(bool(added) and added <= MODULE_POLICIES.keys())
    objects = dict(source.objects)
    actions = dict(source.actions)
    for key in added:
        module = MODULE_POLICIES[key]
        require(module.object_spec.domain_kind == "tenant")
        objects[key] = module.object_spec
        for action in module.actions():
            require(action.action_id not in actions and action.object_ids == (key,))
            actions[action.action_id] = action
    expected = Catalog(tuple(objects.values()), tuple(actions.values()))
    require(expected.digest == target.digest)
    return source


async def copy_revision(db, tid, revision_id, catalog):
    rev = (
        (
            await db.execute(
                select(Revision.__table__).where(
                    Revision.tenant_id == tid, Revision.revision_id == revision_id
                )
            )
        )
        .mappings()
        .one()
    )
    version = await db.scalar(
        select(func.max(Revision.revision_no)).where(
            Revision.tenant_id == tid,
            Revision.role_id == rev["role_id"],
            Revision.object_id == rev["object_id"],
        )
    )
    rid = next_id()
    await db.execute(
        insert(Revision).values(
            revision_id=rid,
            tenant_id=tid,
            role_id=rev["role_id"],
            object_id=rev["object_id"],
            revision_no=version + 1,
            catalog_digest=catalog.digest,
            rules=rev["rules"],
            rules_digest=rev["rules_digest"],
            source_digest=rev["rules_digest"],
            template_revision=f"catalog-upgrade/{revision_id}",
            actor_user_id=rev["actor_user_id"],
        )
    )
    return rid


async def translate_active(db, head, source, target, copied):
    tid = head["tenant_id"]
    _, active, _ = await read_manifest(
        db,
        tenant_id=tid,
        manifest_id=head["active_manifest_id"],
        expected_digest=head["active_manifest_digest"],
        catalog=source,
    )
    items = []
    for item in active:
        old_id = int(item["revision_id"])
        if old_id not in copied:
            copied[old_id] = await copy_revision(db, tid, old_id, target)
        items.append(dict(item, revision_id=str(copied[old_id])))
    objects = sorted(
        k for k, obj in target.objects.items() if obj.domain_kind == "tenant"
    )
    previous = head["active_manifest_digest"]
    signature = digest(
        manifest_document(target, tid, previous, objects, items), 4 * 1024 * 1024
    )
    action, adapter = catalog_parts(target)
    mid = next_id()
    await db.execute(
        insert(Manifest).values(
            manifest_id=mid,
            tenant_id=tid,
            manifest_version=head["head_version"] + 1,
            catalog_digest=target.digest,
            action_catalog_digest=action,
            adapter_digest=adapter,
            base_active_digest=previous,
            digest=signature,
            expected_item_count=len(items),
            creation_kind="migration",
        )
    )
    if items:
        await db.execute(
            insert(Item),
            [
                dict(
                    i,
                    tenant_id=tid,
                    manifest_id=mid,
                    role_id=int(i["role_id"]),
                    revision_id=int(i["revision_id"]),
                    catalog_digest=target.digest,
                )
                for i in items
            ],
        )
    await db.execute(
        update(Manifest)
        .where(Manifest.manifest_id == mid, Manifest.tenant_id == tid)
        .values(status="sealed")
    )
    mirror = {}
    for obj in objects:
        obj_digest = digest(
            {
                "catalog": target.digest,
                "object": obj,
                "items": [i for i in items if i["object_id"] == obj],
            },
            4 * 1024 * 1024,
        )
        values = {"active_object_digest": obj_digest}
        if obj not in source.objects:
            values.update(mode=head["rollout_state"], ever_enforced=True)
        await db.execute(
            update(ObjectState)
            .where(ObjectState.tenant_id == tid, ObjectState.object_id == obj)
            .values(**values)
        )
        if obj == "system.user":
            mirror = {
                "active_manifest_digest": obj_digest,
                "candidate_manifest_digest": obj_digest,
            }
    return {"active_manifest_id": mid, "active_manifest_digest": signature}, mirror
