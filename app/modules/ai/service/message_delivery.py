"""Current message fields cap every original-input and generated-text reader."""

import re

from sqlalchemy import select

from app.core.exceptions import BusinessException
from app.core.field_policy.contracts import limit
from app.db.authorization_plan_session import _Journal
from app.modules.ai.models.routing_log import AiRoutingLog
from app.modules.ai.schemas.message import MessageOut
from app.modules.ai.service.delivery_source_domains import (
    source_domain,
    validate_receipt,
    with_sources,
)
from app.modules.ai.service.field_authority_runtime import ai_field_authority
from app.modules.ai.service.routing_log_service import _hash_message
from app.modules.system.field_policy.evaluator import mask_user_value
from app.modules.system.field_policy.user_fields import USER_FIELDS
from app.modules.system.models.user import User
from app.modules.system.service.delivery_read_context import load_delivery_context
from app.modules.system.service.user_ai_fields import lookup_display_field


class MessageDelivery:
    def __init__(self, context, authority, db, tx):
        self.context = context
        self.authority = authority
        self.db, self.tx = db, tx

    def decisions(self, message):
        return self.context.decisions(
            self.context.record(
                "ai.message", str(message.message_id), self.context.scopes
            )
        )

    async def previous_authored_inputs(self, messages):
        """Recover pre-marker text only when the owner's routing HMAC attests every byte."""
        candidates = [
            m
            for m in messages
            if m.role == "user"
            and not m.authored_text
            and m.trace_id
            and isinstance(m.content, str)
            and not m.tool_calls
            and (not m.parts or m.parts == [{"type": "text", "text": m.content}])
        ]
        verified = set()
        for offset in range(0, len(candidates), 256):
            batch = candidates[offset : offset + 256]
            evidence = set(
                (
                    await self.db.execute(
                        select(
                            AiRoutingLog.conversation_id,
                            AiRoutingLog.trace_id,
                            AiRoutingLog.input_message_hash,
                        ).where(
                            AiRoutingLog.tenant_id == self.context.tenant.tenant_id,
                            AiRoutingLog.user_id == self.context.actor.user_id,
                            AiRoutingLog.conversation_id.in_(
                                {m.conversation_id for m in batch}
                            ),
                            AiRoutingLog.trace_id.in_({m.trace_id for m in batch}),
                        )
                    )
                ).tuples()
            )
            verified.update(
                m.message_id
                for m in batch
                if (
                    m.conversation_id,
                    m.trace_id,
                    _hash_message(m.content, self.context.actor.user_id),
                )
                in evidence
            )
        return verified

    async def body_visible(self, message, *, own_text=False):
        proof = message.field_authority
        if (
            not self.decisions(message)["content"].allowed
            or validate_receipt(proof) is None
        ):
            return False
        # The run receipt includes earlier model context. A trusted plain input
        # has a smaller disclosure boundary when returning just its own text.
        if (
            message.role == "user"
            and own_text
            and not message.tool_calls
            and all(
                isinstance(part, dict) and part.get("type") == "text"
                for part in message.parts or ()
            )
        ):
            names = {"content", "parts"} if message.parts else {"content"}
            if any(
                group.get("action_id") == "delivery.message-read"
                and group.get("object_id") == "ai.message"
                and str(message.message_id) in group["records"]
                and names <= {name for name, level in group["read"] if level == "plain"}
                for group in proof["source_domains"]
            ):
                root = source_domain(
                    action_id="delivery.message-read",
                    object_id="ai.message",
                    records=(message.message_id,),
                    read=tuple((n, "plain") for n in names),
                )
                proof = with_sources(proof["authority"], (root,))
        try:
            await ai_field_authority.renew(
                self.db,
                self.tx,
                tenant=self.context.tenant,
                actor_user_version=self.context.actor.auth_version,
                frozen=proof,
            )
        except BusinessException:
            return False
        return True

    async def project(self, message):
        values = MessageOut.model_validate(message).model_dump()
        # Usage counters are execution internals, not business message content.
        for name in ("tokens_input", "tokens_output"):
            values.pop(name, None)
        decisions = self.decisions(message)
        for name in ("content", "parts", "tool_calls", "create_time"):
            if not decisions[name].allowed:
                values.pop(name, None)
        if values.get("parts"):
            from app.modules.ai.service.delivery_file_parts import (  # noqa: PLC0415
                normalize_parts,  # noqa: PLC0415
            )

            values["parts"], _ = await normalize_parts(
                self.db,
                self.tx,
                tenant=self.context.tenant,
                version=self.context.actor.auth_version,
                parts=values["parts"],
            )
        return MessageOut.model_validate(values)

    async def clip_lookup_cards(self, cards):
        """The model receipt covers result data. Detail cards also contain UI-only fields."""
        if not cards:
            return
        targets = {}
        for card, refs in cards:
            ui = card.get("ui")
            result = card.get("result")
            target = result.get("id") if isinstance(result, dict) else None
            if (
                not isinstance(ui, dict)
                or ui.get("viewType") != "detail_card"
                or not isinstance(target, str)
                or not target.isascii()
                or not target.isdigit()
                or len(target) > 19
                or not 0 < int(target) < 2**63
                or {"type": "user", "id": target} not in (refs or ())
                or not isinstance(ui.get("audit"), dict)
                or str(ui["audit"].get("user_id")) != target
                or not isinstance(ui.get("viewData"), dict)
                or not isinstance(ui["viewData"].get("fields"), list)
            ):
                card.pop("ui", None)
                continue
            targets.setdefault(int(target), []).append(card)
        if not targets:
            return
        limit(len(targets) <= 5000)
        context = await load_delivery_context(
            self.db,
            self.tx,
            tenant=self.context.tenant,
            version=self.context.actor.auth_version,
            action="ai.tool.user.lookup",
        )
        ids = sorted(targets)
        for offset in range(0, len(ids), 256):
            batch = ids[offset : offset + 256]
            # Only IDs and applicable roles are read. Historical values must
            # neither be refreshed from the business row nor gain new fields.
            rows = await context.rows(
                self.db,
                "system.user",
                User,
                "user_id",
                names=set(),
                predicates=(User.user_id.in_(batch),),
                maximum=len(batch),
            )
            allowed = {
                int(record.record_key): context.decisions(record)
                for record, _, _ in rows
            }
            for identifier in batch:
                for card in targets[identifier]:
                    if identifier not in allowed:
                        card.pop("ui", None)
                        continue
                    view = card["ui"]["viewData"]
                    visible = []
                    for item in view["fields"]:
                        name = (
                            lookup_display_field(item.get("label"))
                            if isinstance(item, dict)
                            else None
                        )
                        if (
                            not name
                            or not allowed[identifier][name].allowed
                            or "value" not in item
                        ):
                            continue
                        mask = USER_FIELDS[name].mask_id
                        if mask and item["value"] is not None:
                            value = item["value"]
                            if not isinstance(value, str):
                                continue
                            if mask != "phone/v1" or not re.fullmatch(
                                r"[0-9]{3}\*{4}[0-9]{4}", value
                            ):
                                value = mask_user_value(value, mask)
                            item = dict(item, value=value)
                        visible.append(item)
                    view["fields"] = visible


async def message_delivery(db, *, actor, tenant):
    journal = getattr(db, "_authorization_journal", None)
    tx = journal.handle if isinstance(journal, _Journal) else None
    if tx is None:
        return None
    try:
        context = await load_delivery_context(
            db,
            tx,
            tenant=tenant,
            version=actor.auth_version,
            action="delivery.message-read",
        )
        authority = await ai_field_authority.current(db, tx, tenant=tenant)
    except BusinessException:
        return None
    return MessageDelivery(context, authority, db, tx)
