"""Actor-bound, sequential review of the effective tenant defaults."""

from app.core.config import settings
from app.core.field_policy.documents import digest
from app.modules.system.field_policy.management_preview import (
    issue_preview,
    stale,
    verify_preview,
)


def defaults_stamp(tid, catalog, head, g_epoch, b_epoch):
    return digest(
        [
            "tenant-defaults/1",
            settings.RELEASE_BUILD_SHA,
            tid,
            catalog.digest,
            head["active_manifest_id"],
            head["active_manifest_digest"],
            head["candidate_manifest_id"],
            head["candidate_manifest_digest"],
            head["head_version"],
            g_epoch,
            b_epoch,
            head["function_field_defaults"],
            head["department_contact_defaults"],
            head["role_field_save_enabled"],
        ]
    )


def _context(tenant, actor_version, stamp, cursor, count, impact):
    return [
        "defaults-review/1",
        tenant.tenant_id,
        tenant.tenant_version,
        tenant.actor_user_id,
        actor_version,
        stamp,
        cursor,
        count,
        impact,
    ]


def open_review(token, tenant, actor_version, stamp, cursor):
    try:
        count_text, impact, signed = token.split(".", 2)
        count = int(count_text)
        if str(count) != count_text or not 0 <= count <= 2**63 - 1 or len(impact) != 64:
            raise ValueError
        verify_preview(
            signed, _context(tenant, actor_version, stamp, cursor, count, impact)
        )
    except (AttributeError, ValueError, TypeError):
        raise stale() from None
    return count, impact


def review_page(previous, records, tenant, actor_version, stamp, cursor):
    count, impact = previous
    for record in records:
        impact = digest([impact, digest(record, 4 * 1024 * 1024)])
    count += len(records)
    token, _ = issue_preview(
        _context(tenant, actor_version, stamp, cursor, count, impact)
    )
    return f"{count}.{impact}.{token}"
