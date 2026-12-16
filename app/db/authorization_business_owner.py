"""Fixed non-authority business transactions, with no ordinary-session fallback."""

import asyncio
from contextlib import asynccontextmanager

from app.core.authorization_plan import LockMode, TenantLock, TransactionBudget
from app.core.exceptions import AuthorizationException, BusinessRuleException
from app.db.authorization_owner import (
    authorization_session,
    commit_authorization_session,
    rollback_authorization_session,
)
from app.db.authorization_plan_session import _timeout_error
from app.modules.system.service.authorization_business_candidate import (
    business_candidate,
    prepare,
)
from app.modules.system.service.authorization_read_budget import (
    bounded_authorization_reads,
)
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions,
)
from app.modules.system.service.module_scalar_delivery import (
    encode_module_export,
    module_export_headers,
    read_module_export,
    read_module_page,
)
from app.modules.system.service.ordinary_read_service import read_ordinary
from app.modules.system.service.transfer_delivery_snapshot import (
    DeliveryReadBudget,
    remaining_budget,
)


class BusinessOwner:
    def __init__(self, factory):
        self.factory = factory

    @asynccontextmanager
    async def _read_scope(self, tenant, transaction_budget, read_budget=None):
        async with authorization_session(self.factory) as db:
            try:
                with bounded_authorization_reads(db, read_budget):
                    async with authorization_transactions.scope(
                        db,
                        tenants=(TenantLock(tenant.tenant_id, LockMode.SHARED),),
                        budget=transaction_budget,
                    ) as tx:
                        yield db, tx
            finally:
                await rollback_authorization_session(db)

    async def read(self, *, tenant, actor_user_version, operation, query=None):
        async with self._read_scope(tenant, TransactionBudget(timeout_ms=8000)) as (
            db,
            tx,
        ):
            return await read_ordinary(
                db,
                tx,
                tenant=tenant,
                actor_user_version=actor_user_version,
                operation=operation,
                query=query,
            )

    async def read_module(
        self, *, tenant, actor_user_version, policy, table, current, size
    ):
        async with self._read_scope(tenant, TransactionBudget(timeout_ms=8000)) as (
            db,
            tx,
        ):
            return await read_module_page(
                db,
                tx,
                tenant=tenant,
                actor_user_version=actor_user_version,
                policy=policy,
                table=table,
                current=current,
                size=size,
            )

    async def export_module(
        self, *, tenant, actor_user_version, policy, table, headers, title
    ):
        headers = module_export_headers(policy, headers)
        deadline = asyncio.get_running_loop().time() + 8
        budget = DeliveryReadBudget(max_statements=4096)

        async def snapshot():
            async with self._read_scope(
                tenant, remaining_budget(deadline, 8000), budget
            ) as (db, tx):
                return await read_module_export(
                    db,
                    tx,
                    tenant=tenant,
                    actor_user_version=actor_user_version,
                    policy=policy,
                    table=table,
                )

        try:
            async with asyncio.timeout_at(deadline):
                before = await snapshot()
                payload = await encode_module_export(before, headers, title)
                if len(payload) > 10 * 1024 * 1024:
                    raise BusinessRuleException(
                        "导出超过同步预算",
                        error_code="AUTHORIZATION_FILE_LIMIT_EXCEEDED",
                    )
                if await snapshot() != before:
                    raise AuthorizationException(
                        "导出授权或来源已变化", error_code="FIELD_AUTHORIZATION_CHANGED"
                    )
                return payload
        except TimeoutError:
            raise _timeout_error() from None

    async def execute(
        self, *, tenant, actor_user_version, operation, payload=None, ids=()
    ):
        command = prepare(operation, payload, ids)
        async with authorization_session(self.factory) as db:
            try:
                with bounded_authorization_reads(db):
                    async with authorization_transactions.scope(
                        db,
                        tenants=(TenantLock(tenant.tenant_id, LockMode.EXCLUSIVE),),
                        budget=TransactionBudget(timeout_ms=15000),
                    ) as tx:
                        result = await business_candidate.execute(
                            db,
                            tx,
                            tenant=tenant,
                            actor_user_version=actor_user_version,
                            command=command,
                        )
            except BaseException:
                await rollback_authorization_session(db)
                raise
            await commit_authorization_session(db)
            return result
