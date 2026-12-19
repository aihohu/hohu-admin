"""Keep historical grants outside the role editor on their original binding."""

from app.core.exceptions import BusinessException
from app.core.field_policy import Access
from app.core.field_policy.documents import rule_key


def preserve_bound_rules(previous, submitted, supports):
    stored = previous["rules"] if isinstance(previous, dict) else previous or ()
    proposed = submitted["rules"] if isinstance(submitted, dict) else submitted

    def editable(rule):
        return supports(rule["field_id"], Access(**rule["access"]))

    protected = {rule_key(rule): rule for rule in stored if not editable(rule)}
    merged = list(protected.values())
    for rule in proposed:
        if editable(rule):
            merged.append(rule)
        elif protected.get(rule_key(rule)) != rule:
            raise BusinessException(
                422, "该字段用途不可由角色配置", error_code="FIELD_POLICY_INVALID"
            )
    merged.sort(key=rule_key)
    return {**submitted, "rules": merged} if isinstance(submitted, dict) else merged
