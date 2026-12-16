"""数据权限演示业务表 API。

端点真应用 data_scope 过滤，让不同 scope 的用户看到不同数据子集。
权限码遵循 system:data-scope-demo:* 命名（CLAUDE.md 按钮权限约定）。
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_permissions
from app.core.base_response import ResponseModel
from app.core.tenant import TenantContext
from app.db.authorization_http import business_read, business_write
from app.db.session import get_db
from app.modules.auth.service import get_current_tenant_context
from app.modules.system.data_scope_demo.field_policy import POLICY
from app.modules.system.models.user import User
from app.modules.system.schemas.data_scope_demo import (
    DataScopeDemoCreate,
    DataScopeDemoQuery,
    DataScopeDemoUpdate,
)
from app.modules.system.schemas.ordinary_projection import (
    DataScopeDemoProjection,
    OrdinaryPage,
)

router = APIRouter()


@router.get(
    "/list",
    response_model=ResponseModel[OrdinaryPage[DataScopeDemoProjection]],
    response_model_exclude_unset=True,
    summary="获取数据权限演示数据列表",
    description="应用 data_scope 过滤，不同 scope 用户看到不同子集",
    dependencies=[Depends(require_permissions(POLICY.permission("list")))],
)
async def get_data_scope_demo_list(
    query: DataScopeDemoQuery = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_current_tenant_context),
):
    """演示数据列表（核心：数据权限过滤生效）"""
    page_data = await business_read(
        db, current_user, tenant=tenant, operation=POLICY.action_id("list"), query=query
    )
    return ResponseModel.success(data=page_data)


@router.post(
    "/add",
    response_model=ResponseModel[DataScopeDemoProjection],
    response_model_exclude_unset=True,
    summary="创建演示数据",
    description="dept_id/create_by 从 current_user 注入，前端无法伪造",
    dependencies=[Depends(require_permissions(POLICY.permission("create")))],
)
async def add_data_scope_demo(
    data_in: DataScopeDemoCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_current_tenant_context),
):
    """创建演示数据"""
    result = await business_write(
        db,
        current_user,
        tenant=tenant,
        operation=POLICY.action_id("create"),
        payload=data_in,
    )
    demo = DataScopeDemoProjection.model_validate(result)
    return ResponseModel.success(data=demo, msg="创建成功")


@router.put(
    "/{demo_id}",
    response_model=ResponseModel[DataScopeDemoProjection],
    response_model_exclude_unset=True,
    summary="更新演示数据",
    dependencies=[Depends(require_permissions(POLICY.permission("update")))],
)
async def update_data_scope_demo(
    demo_id: int,
    data_in: DataScopeDemoUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_current_tenant_context),
):
    """更新演示数据（不允许改 dept_id/create_by）"""
    result = await business_write(
        db,
        current_user,
        tenant=tenant,
        operation=POLICY.action_id("update"),
        payload=data_in,
        ids=(demo_id,),
    )
    demo = DataScopeDemoProjection.model_validate(result)
    return ResponseModel.success(data=demo, msg="更新成功")


@router.delete(
    "/{demo_id}",
    response_model=ResponseModel,
    response_model_exclude_unset=True,
    summary="删除演示数据",
    dependencies=[Depends(require_permissions(POLICY.permission("delete")))],
)
async def delete_data_scope_demo(
    demo_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant: TenantContext = Depends(get_current_tenant_context),
):
    """删除演示数据"""
    await business_write(
        db,
        current_user,
        tenant=tenant,
        operation=POLICY.action_id("delete"),
        ids=(demo_id,),
    )
    return ResponseModel.success(msg="删除成功")
