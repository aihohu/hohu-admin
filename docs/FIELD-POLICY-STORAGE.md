# 通用字段策略存储与准备入口

本文描述 Backend 0.2.0 开发版本的内部持久化契约。目录与规则语义见[通用字段内核](FIELD-POLICY-CORE.md)。存储、管理API和[真实Web候选页面](FIELD-POLICY-MANAGEMENT.md)已经提供；全系统交付与发布资格仍须验收。受控准备目录共二十三对象，在原用户、字典、数据范围、关系、配置、任务及[传输与文件](TRANSFER-FILE-CONTRACTS.md)十四对象上增加九个AI、审计与后台交付对象，见[交付字段契约](AI-DELIVERY-FIELDS.md)。四、七、十、十四对象的历史快照及摘要不变。生产激活仍需完整交付资格，不能据此宣称全系统字段权限已生效。

## 事实与生效边界

`e020f1200001` 在原有授权屏障上增加 11 张表：全局不可变目录快照、对象声明，以及按租户隔离的 head、对象状态、规则修订、候选绑定、manifest、manifest 子项、审计、请求回执和迁移映射。全部新时间使用 UTC；角色、对象、修订和 manifest 通过复合外键约束租户与身份。租户 0 不代表跨租户授权。

规则修订与审计不能修改或删除。缺少绑定、空规则、新增角色均不产生允许规则。固定域对象不能保存为租户角色授予。发布或归档只修改候选绑定；运行时加载已封存的 active manifest，并重新核验目录、动作、适配器、子项与规则摘要。候选编辑不会改变当前 active。

manifest 必须先创建为 `building`，在父行锁保护下填充子项，再以精确子项数量封存为 `sealed`。封存后不能增删子项、替换摘要或修改 manifest。head 保留候选与活动的独立指针。对某对象冻结时，其受影响的来源依赖对象一同冻结；已启用事实不能退回 legacy。

在线管理复用原来的 G/B 和严格事务 owner。一次修改必须包含完整锁计划、head/绑定 CAS、一次原 B epoch 推进、审计和请求回执；Service 不提交。已有授权写者推进 B 时会清除 ready 水位。ready 使用自身写入后的 G/B，激活再次检查当前水位、资格摘要及有效期，并原子更新所有对象与用户状态镜像。G 改变也使旧 ready 无法激活。

请求以租户、当前 actor 和规范 UUID 标识。同一 ID、相同命令只返回原回执，不重复推进 epoch；不同命令返回 `FIELD_POLICY_REQUEST_CONFLICT`。读取回执仍需当前身份与权限。提交 ACK 未知时停止会话，不自动重试业务。

publish/archive 回执返回 `revisionId`，请求事实以完整 tenant/role/object/revision 外键固定该引用；封存结果同时固定 manifest 身份和摘要。候选后续变化不会改写原回执。

## 管理权限与命令

管理者需要当前启用的 `R_SUPER` 角色及对应专用功能码，二者缺一不可：

| 命令 | 功能码 |
| --- | --- |
| read、receipt | `system:role:field-policy-view` |
| publish、archive、build、ready | `system:role:field-policy-edit` |
| activate、freeze | `system:role:field-policy-activate` |

这些按钮位于现有角色管理菜单。新装种子为初始管理角色明确分配；升级不会默默扩大已有角色的菜单授权。部署方须在停写前完成必要权限配置；原命令入口需要已有管理token，真实Web使用受控密码登录。自定义功能按钮不会自动获得字段许可。

写命令具有 `action`、`requestId`、`expectedVersion`、`reason`。publish/archive 另需 `roleId`、`objectId`、`bindingVersion`，publish 携带闭集 `rules`；ready/activate 另需 `expectedEpoch`；freeze 同时指定 `objectId`。ID 使用十进制字符串，版本/epoch 使用整数。规则文档是版本化协议，不能提交任意数据库列或 SQL。空规则明确表示未授予。

`read` 返回目录、head、对象状态和候选绑定；`receipt` 只接受 `requestId`。目录规范化内容的摘要以内部 snake_case 规范编码计算，HTTP 字段遵循 camelCase；不要对 HTTP 展示 JSON 直接计算持久化摘要。

## 受控准备与迁移

首次安装及升级通过[受控安装](CONTROLLED-INSTALL.md)的 `prepare` 在目标业务库建立通用目录，数据库 admission 关闭期间，管理员继续从原后台角色操作区编辑候选。控制器只监听 `127.0.0.1`，默认端口 9527。原有代理可按管理协议转发同一后台地址。普通 API、scheduler、AI 恢复及过期任务均保持停写。脚本兼容入口 `policy-prepare` 支持无浏览器的维护协议。

| 路径 | 行为 |
| --- | --- |
| `GET /policy-prepare/catalog` | 当前身份下读取目录和候选 |
| `POST /policy-prepare/command` | 固定策略命令或本人回执查询 |
| `POST /policy-prepare/finish` | 验证当前读取权限，结束准备会话 |

原catalog/command要求已有JWT Bearer；finish也接受新准备会话。新管理API与Web通过 `POST /policy-prepare/login` 获取仅本进程有效的随机短期凭据，另有logout入口，详见[身份交接与构建协议](FIELD-POLICY-MANAGEMENT.md)。控制器串行处理命令，每次核验直接进程或 Compose 实例身份、停写记录、禁止新连接及数据库在途事务；结束后排队请求也不能重新进入。Ctrl+C、进程退出码或前端隐藏都不能代替证据。直接启动与 Compose 共用该协议，不引入新的部署平台。

迁移在当前维护 permit 内锁定原 G 和有序 B，单事务转换旧规则，保留旧 revision/audit、原 actor/时间、来源摘要及映射批次。自动生成的迁移 manifest 标记为 `creation_kind=migration`，不伪造 actor。旧 enforcing/frozen 的对象状态和 ever/active 历史保留，整体 head 仍为 preparing。相同迁移只允许对全部源/目标事实作精确只读核对；编辑后或摘要漂移时拒绝重放。

精确匹配的旧 user-only、四、七、十或十四对象准备目录通过受控停写入口原子扩展到当前二十三对象：保留不可变旧目录、修订、manifest 和请求回执，以当前绑定的最新规则创建新目录修订；新对象不自动授权。head、对象版本、绑定版本和 B epoch 推进，旧候选和 ready 水位清除，旧 CAS/预览失效。必须覆盖完整租户集合，拒绝混合来源、缺失 head 或未知摘要；任一租户失败则全部回滚。相同新目录再次准备只核验、不重复推进。已激活或冻结的通用 head 不允许使用此准备扩展路径。

新装直接建立当前二十三对象 version 1。旧 User 契约只兼容增加没有任何读取/写入用途、非结构锚点、无别名且有显式来源的虚拟派生字段；原字段、记录范围适配器和预算元数据必须完全相同。目录扩展不自动授予新增用途。历史目录保持不可变，恢复必须使用原备份与其匹配版本，不在线降回旧目录。当前 DDL head 为 `e020ac100003`，用户对象不可变 revision 可保存列表模式、读取与查询选择。前序迁移记录会话标题来源和独立结果凭据；旧行保持未知来源，受控安装与资格校验都要求当前head。

出现 generic head 后，旧用户策略 owner、旧业务字段路径以及旧策略表写者均在服务端拒绝，错误为 `FIELD_POLICY_CLIENT_UPGRADE_REQUIRED`（数据库直接写入由约束拒绝）。不能回退到旧 binding 继续运行。

ready/activate 仅接受服务端 `FIELD_POLICY_QUALIFICATION_FILE` 的当前完整资格，绑定 build、schema、catalog、action、adapter、对象覆盖和全部验收证据；测试中的模拟资格不代表部署资格。管理API还绑定路径manifestId、候选摘要、head与epoch。候选保存不生效，激活原子切换本租户全部对象。缺失资格可以编辑修复，不能激活。

准备记录 schema 3 在全租户生命周期与manifest/对象/兼容状态真实核验后，才可进入 `qualified-stopped`；全局核验使用G独占/全部有序B独占，总60s、锁2s、statement5s、累计100000行/128MiB，摘要输入4MiB。准备进程退出、安装回执和stop字节绑定、当前资格/数据库OID/构建/部署一致及数据库静止均成立后，才允许显式恢复。原stop记录的 `policy_prepare_required` 保留该要求，删除准备marker或替换旧回执不能恢复admission。未显式完成、取消或ACK未知继续停写，不自动重新执行。

控制器会话失败或连接丢失后保持停写；当前不提供自动重连恢复准备会话。恢复须使用已验证的数据库、文件、密钥和执行事实一致性备份。存在通用目录或策略事实时，DDL downgrade 会拒绝；不可用删表回退替代恢复。

## 预算与错误

内部 `load_active` 在同一真实授权事务内共享已完整验证的不可变目录/manifest 事实，按租户、目录和 active manifest 身份隔离；每个事务只保留最近一份，切换租户后再次访问旧租户会重新验证。返回规则仍按每次请求的对象与角色筛选。每次加载重新读取 head 和对象状态，冻结、目录漂移或对象摘要不一致即拒绝。候选发布不改变 active 规则；事务结束后旧证明不能复用。缓存不包含身份、角色范围、功能权限或求值结果。

System 和角色 Agent 绑定的 plan/apply 共用累计读取预算，直接 owner 还覆盖整段锁定与应用；菜单配置 owner 使用整段预算。当前上限为 8192 次 SELECT、100000 行和 64 MiB 保守解码估算，独立的 manifest 校验仍受外层累计限制。超限后不得捕获异常继续提交。来源用户与原有部门、角色、用户及关系事实必须在第一次完整锁计划中声明，不能更新时再补锁。

读取预算可显式设置 `max_statements` 限制 SQLAlchemy SELECT 次数，超限在下一条查询发送前拒绝；嵌套预算仍累计外层计数。默认不新增语句数限制。该计数不等于全部数据库往返，不含连接、事务控制及非 SELECT 语句；行数、解码字节和事务期限仍独立生效。

目录规范编码限 1 MiB，单规则组限 256 KiB，旧用户原文先按 256 条/64 KiB 验证再转换；JSONB 物理大小另有保守上限。在线管理保护期 15 秒（读 8 秒）、锁 2 秒、statement 5 秒，累计读取最多 100000 行/128 MiB。迁移保护期 25 秒，permit 30 秒，最多 1024 租户；源记录分 16 条读取，累计 100000 行/128 MiB。超限整笔失败，不分批提交或开放部分结果。

输入不合法为 `FIELD_POLICY_INVALID`；身份/管理权限不足为 `FIELD_POLICY_MANAGEMENT_FORBIDDEN`；CAS 冲突为 `FIELD_POLICY_VERSION_CONFLICT`；未获资格为 `FIELD_POLICY_ACTIVATION_BLOCKED`；状态缺失或摘要漂移为 `FIELD_POLICY_UNAVAILABLE`；预算超限为 `AUTHORIZATION_PLAN_LIMIT_EXCEEDED`。所有成功响应保持 `{code: 200, msg, data}`，不返回业务字段值或秘密。

## 新开户与后续维护

已进入通用部署时，新tenant.prepare的首次完整plan预留HEAD和全部tenant域对象资源；G独占、目标B独占及新Tenant所有权下只插入安全默认状态，不插规则或活动清单。失败同事务回滚，replay不重复创建。普通/关系/参数和旧用户兼容路径均验证部署级head事实，缺少本租户head不会转为全允许。

完成摘要包含全部Tenant生命周期/row_version、B/head/object版本及活动摘要。活跃租户须全部enforcing；禁用/prepared租户可保持完整、未授予的preparing隔离状态，记录quarantined_count，不能因后续启用回退legacy。恢复成功会保留本轮原始记录于completed/<stopSHA>后消费当前记录，禁止后续维护误用旧资格；归档/删除失败重新关DB并恢复原始文件。
### 用户列表的活动快照

用户列表在全局及租户共享锁内逐请求核对身份、功能权限、活动策略头与依赖对象状态。每个 API worker 可复用同一数据库连接池、租户、目录和活动清单版本的已验证规则。角色筛选、对象摘要、字段用途、数据范围及分页仍由当前请求核验。清单切换后首次请求重新装载。冻结或摘要不符时返回 503。

同一 worker 内相同快照的并发首次读取共用一次成功装载。缓存按最近使用顺序保留至多 8 份，权重总额为 8192，每份按一项基础开销加授权规则数、对象摘要数和已绑定角色数计算。超过总额的单份清单在请求内验证。恢复按受控维护流程停止旧进程并启动新 worker，新生命周期首次访问重新校验活动清单。

用户与普通聊天沿用租户的 `function_field_defaults`，部门使用独立的 `department_contact_defaults`。迁移到当前 head 保留已有租户的部门规则。新装租户和后续新建的租户默认采用部门掩码。部门跟随模式把电话和邮箱的读、新增、修改例外写入有界的签名修订；普通用途按角色当次的功能和数据范围判定。已签名的原数组修订继续按允许清单判定。已有租户确认完整预览后，同一事务启用尚未采用的默认规则，推进授权版本，清除旧的待激活凭据并写入审计与回执。活动清单和候选清单继续引用各自原有的修订。预览、确认和回执契约见[字段权限管理](FIELD-POLICY-MANAGEMENT.md)。
