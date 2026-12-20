# HoHu 0.2.0 独立安装与恢复

新装从空数据库开始，无需部署 0.1.6。使用同版本 Backend 和 Web。已发布镜像、CLI 组合、支持平台及升级来源以产品 `release.json` 为准。控制器能识别历史迁移节点，不代表已支持从对应版本升级。

## 1. 选择启动方式

| 方式 | 安装前 | 恢复准入后 |
| --- | --- | --- |
| 直接启动 | 准备配套源码、服务环境和原后台地址 | 通过现有方式启动 API、调度器和普通 Web |
| Docker Compose | 生成 CLI 项目，安装本版本的覆盖文件，固定镜像 | 在同一项目执行 `hohu deploy --no-migrate` |

两种方式均在宿主执行下文的 `prepare` 和 `resume`。CLI 0.1.16 默认迁移会先运行 Alembic，再执行不带维护清单的初始化脚本。使用默认命令可能让数据库停留在已迁移但未初始化的状态。不要在 0.2.0 空库上运行 `hohu init`、裸 `hohu deploy` 或单独的 seed。

### 共用前置条件

- 使用匹配 Backend 完整提交的源码和锁定依赖，控制器需要 Python 3.12 或更高版本。按配套 Web 提交准备普通生产构建目录，包含 `policy-preparation.json` 及列出的资源。使用已核验的产物，记录两个提交 SHA 和镜像摘要。可从已固定的 Web 镜像提取 /usr/share/nginx/html，作为准备命令的 /protected/web-dist，确保该目录直接包含清单。
- 准备 PostgreSQL 和 Redis。使用独立的非超级用户应用角色，授予目标空库及 public schema 的迁移权限。宿主、API 和 scheduler 的 `DATABASE_URL` 应指向同一个业务库，使用同一应用角色。控制器只支持一个应用角色。
- 在宿主设置 `RELEASE_BUILD_SHA`、`FIELD_POLICY_QUALIFICATION_FILE`、应用连接、存储、租户模式和密钥。资格须与当前构建、目录和迁移匹配，见[身份交接与资格](FIELD-POLICY-MANAGEMENT.md)。无有效资格时停止安装，不得伪造或借用其他构建的资格。
- 仅在宿主的维护进程提供 `AUTHORIZATION_MAINTENANCE_DATABASE_URL` 和新装所需的 `AUTHORIZATION_MAINTENANCE_PASSWORD`。前者使用独立管理身份连接同一业务库，后者为初始 admin 密码。不要写入 CLI 项目或普通应用共享的 .env。
- 建立受保护的控制目录，供控制器与实际应用使用。备份数据库、文件、密钥、配置和撤权记录。准备期间关闭用户流量，禁止其他写者或旧实例进入。不要将 Docker socket 挂到普通 API 容器。

### Compose 项目准备

仅在选择 Compose 时执行。本例使用外部 PostgreSQL 15、Redis 7 和已验证的 Linux 镜像。CLI 自带的数据库与缓存镜像是另一组版本。准备好 Docker Compose 和独立的 Python 3.10+ 虚拟环境，核对 CLI 包来源及摘要。以下示例使用 POSIX shell，先将 `BACKEND_ROOT` 设为目标 Backend 源码绝对路径。

```bash
python -m pip install "hohu==0.1.16"
hohu --version
mkdir hohu-020
cd hohu-020
hohu deploy init
cp "$BACKEND_ROOT/deploy/controlled/docker-compose.override.yml" .hohu/deploy/
```

使用[版本配套覆盖文件](../deploy/controlled/docker-compose.override.yml)。仅在安装该文件后，误用默认 migrator 才会在 DDL 前被拒绝。它不能替代宿主回执校验。不要覆盖已有项目的自定义配置。

在生成的 `.hohu/deploy/.env` 中逐项设置或替换下列值，保留唯一项目名及模板要求的其他随机密钥。移除模板中的 HOHU_ADMIN_PASSWORD，初始密码由宿主单独提供。不要重复定义同名变量。路径使用容器引擎宿主上的绝对路径。以下为示意，实际值从已核验的发布记录及部署环境取得。

```dotenv
ENABLE_POSTGRES=false
ENABLE_REDIS=false
ENABLE_NGINX=false
ENABLE_SSL=false
WEB_PORT=127.0.0.1:9527
TENANT_MODE=single
TENANT_HOSTED_LOGIN_ENABLED=false
HOHU_PLATFORM=linux/amd64
HOHU_BACKEND_REPO=<后端镜像仓库，不带标签或摘要>
HOHU_BACKEND_SHA256=<后端镜像摘要的64位十六进制部分>
HOHU_WEB_REPO=<Web镜像仓库，不带标签或摘要>
HOHU_WEB_SHA256=<Web镜像摘要的64位十六进制部分>
RELEASE_BUILD_SHA=<Backend完整40位提交>
HOHU_CONTROL_DIR=/protected/control
HOHU_QUALIFICATION_FILE=/protected/qualification.json
HOHU_DATA_NETWORK=<已连接业务数据库和缓存的专用Docker网络>
DATABASE_URL=postgresql+asyncpg://hohu_app:<编码后的密码>@postgres:5432/hohu
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_DB=0
REDIS_PASSWORD=<缓存密码>
```

- 生产环境使用实际外部服务地址，示例中的 postgres 与 redis 是专用网络的服务别名。宿主控制器使用宿主可达的同一组服务地址。两个应用进程共享控制目录，资格文件以只读方式挂载。确认应用运行用户对控制目录及持久化文件目录的访问权限。
- 预先按 `仓库@sha256:摘要` 拉取两个镜像，核对平台和源码标记。覆盖文件将迁移器、API 与 scheduler 锁定到同一 Backend，Web 单独固定，禁止拉取替代镜像和自动重启。避免在终端或日志中输出带凭据的完整 Compose 配置。
- 复核宿主环境没有覆盖项目变量。后台默认由 Web 内置 Nginx 提供，示例仅发布回环端口。Hosted 必须选择相应的 Web 构建并同步配置后端，登记模型服务前验证允许域名的解析能力。

## 2. 在宿主准备空库

使用独立的安装清单 `/protected/install.json`。替换实际部署标识、完整提交和应用角色。直接启动将 mode 改为 `direct`。有旧进程或已初始化的数据库不可使用 bootstrap，参见下方维护路径。

```json
{
  "manifest": {
    "deployment_id": "my-deployment",
    "build_sha": "<40-character-backend-sha>",
    "mode": "compose",
    "surfaces": ["api", "scheduler"]
  },
  "application_roles": ["hohu_app"],
  "bootstrap": true
}
```

回到目标 Backend 源码目录及其锁定环境，将 `WEB_SOURCE_SHA` 设为匹配 Web 的完整提交。以下命令会保持运行，等待在普通后台完成准备。

```bash
python -m tools.ops.controlled_install prepare \
  --bootstrap --inventory /protected/install.json --control-dir /protected/control \
  --policy-web-directory /protected/web-dist --policy-web-commit "$WEB_SOURCE_SHA" \
  --policy-port 9527 --console-origin http://127.0.0.1:9527
```

控制器保持两条受控连接，关闭新连接并核验数据库在途事务，使用应用角色迁移至 `e020ac100006` 并执行初始化。迁移失败不执行初始化。若使用 HTTPS 代理，保持原后台地址和 Host，将整个后台暂时指向控制器，并把 `--console-origin` 替换为真实 HTTPS 来源。

## 3. 在同一后台完成准备

1. 在示例地址 `http://127.0.0.1:9527` 登录，使用 admin 和宿主设置的初始密码。进入「角色管理」，点击角色行「权限配置」。正常业务入口此时仍然关闭。
2. 核对字段权限，按需要填写理由，依次执行「预览变更」「保存草稿」「查看发布范围」「确认发布范围」「检查生效条件」「确认生效」。逐一核对需要激活的租户。
3. 点击「返回角色列表」，在列表上方选择「结束准备会话」并确认。等待宿主命令成功退出，确认返回 `prepared-admission-closed`，并核验控制目录的 `install.json` 回执。仅看到界面提示或进程停止不足以恢复准入。

以上为维护步骤。日常业务中，已启用角色保存且策略生效的租户在同一角色行修改菜单和字段权限，点击「保存」后生效，无需再次发布整租户清单。

## 4. 恢复准入并启动

核对回执、实际数据库、构建及停写状态，等待最后一次维护许可超过 30 秒。保持用户流量隔离，使用同一安装清单和控制目录执行以下命令。

```bash
python -m tools.ops.controlled_install resume \
  --bootstrap --inventory /protected/install.json --control-dir /protected/control
```

确认返回 `admission-restored`。命令只恢复数据库准入，不启动服务。回执不匹配、写者仍可运行、后台任务未退出、存在在途连接或预备事务时，停止交接并检查原因。

直接启动按现有配置启动配套进程。Compose 在完成上述核验后，切换回 CLI 项目目录及其虚拟环境执行以下命令。

```bash
hohu deploy --no-migrate
```

此选项仅用于已完成迁移和初始化的交接。CLI 0.1.16 不读取宿主回执，不能用它跳过准备。核对实际镜像 ID、API、独立 scheduler 的 `python -m app.scheduler_worker` 进程及普通 Web。恢复原代理，保持用户流量隔离直至同一地址登录、初始管理员新增用户、权限读写和撤权核验通过。更换初始密码。

## 已有部署与同版本维护

仅在产品清单明确支持相应来源且已验证恢复方案时执行跨版本升级。控制器接受的迁移节点见[数据库迁移说明](DATABASE-MIGRATIONS.md)。保持备份与故障后的撤权记录一致。维护前清点 API、scheduler、API 内 AI 恢复和过期任务、维护脚本及外部写者。依照[授权维护协议](AUTHORIZATION-MAINTENANCE.md)，使用实际进程身份替换清单中的 bootstrap，记录全部写者和容器 ID。普通 Ctrl+C 或 compose down 不能证明停写。

再次准备时将 install.json 替换为维护清单，`prepare` 与 `resume` 均省略 `--bootstrap`，其余流程相同。已有库在 DDL 前核验合格管理员，新装在初始化后核验。

## 故障处理与恢复

管理员预检覆盖已启用或已完成引导的租户，包括已引导后停用的租户。每个租户至少要有一个启用账号，拥有启用的 `R_SUPER` 角色和字段权限的查看、编辑、生效三个专用权限码。同一账号的多个启用角色可以共同提供这些权限，不能跨账号或跨租户合并。没有符合条件的租户、租户数超过 1024 或任一租户缺少合格账号时，预检返回 `FIELD_POLICY_ADMIN_PREFLIGHT_REQUIRED`。

预检的单条 SQL 限时 2 秒，整体限时 5 秒。若 PostgreSQL 报告语句超时，应检查数据库锁等待、可用 CPU 和执行计划。预检失败时保留停写状态，按下文核对维护记录和已提交的数据库变更。

部署方在服务端提供当前 `FIELD_POLICY_QUALIFICATION_FILE`（schema 2，≤1MiB，有效期最长 24h，绑定精确 Backend 构建、目录、迁移及验收证据）。管理员在同一业务库按租户预览、保存、封存清单、标记就绪并显式激活。结束维护将核验完整租户集合和活动状态。控制器退出并核验数据库静止后形成 `qualified-stopped` 记录，安装回执 schema 2 绑定其原始字节。缺失有效资格时，恢复门禁保持关闭。

恢复要求当前资格未过期/未变，准备进程确已退出，build、databaseOID、部署manifest、stop/install/准备记录字节绑定一致，再满足原数据库会话/prepared核验和等待窗口。两个维护入口均执行这些检查；stop中的 `policy_prepare_required: true` 不因删除准备文件而消失。失败保持停写，不能删除标记、替换旧回执或手造资格绕过。恢复只开放admission，进程和流量仍由部署方显式启动；首次全系统激活需要该完整流程的新验收证据。

异常、取消、迁移/seed或回执写入失败均不自动恢复 admission，也不自动重试业务或启动服务。`stop.json` 表示维护尚未解除；失败时保持入口隔离，先核对已提交的迁移/seed事实及备份。已迁移但seed未知不能重新当作空库bootstrap；通过现有维护修复协议处理，不能删记录或`stamp head`伪装成功。成功回执只记录这一阶段，不是正式发布资格或镜像正确性的证明。

激活前恢复要求原版本、数据库、文件与密钥配套。激活后不得回接0.1.6后端或直接开放旧备份，须证明撤权/字段策略连续性和故障后的副作用，再向前恢复；详见[数据库迁移与恢复](DATABASE-MIGRATIONS.md)。正式发布需按实际镜像组合验收独立新装、恢复、旧客户端拒绝与 AI 写一致性。声明升级来源前须另行验收。

### 普通对象目录扩展

受控准备使用当前完整的23对象目录。受支持的历史目录仅在全部租户尚未激活时、完整停写围栏内扩展：保留原修订/manifest历史，当前绑定复制为新目录修订，递增绑定/head/object版本与授权epoch，旧预览和候选清单失效。新增对象不自动授予任何字段。维护回执包含目录摘要、受影响租户与修订对应关系。重复准备同一当前目录会完整核验当前绑定、候选和活动封存清单、各对象摘要与用户兼容镜像，不推进版本、epoch 或改写历史。合法 enforcing 或 frozen 状态可以进入同目录准备修复，且可与新租户空的 preparing 状态并存；过期 ready 不自动刷新，finish 仍拒绝活跃租户的冻结或未完成状态。已经激活的历史目录不接受目录扩展路径，须另行验证升级方案。

`e020f2a00001` 为字典关联外键增加更新级联，并建立每租户每类型唯一默认项索引。若历史数据存在多个默认项，升级会中止；须先按已授权的数据修复流程处理冲突，再重跑。安装不会自动修改业务默认项，也不会因 DDL 或候选准备成功而恢复服务。
