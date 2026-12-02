# 字段策略候选管理

Backend/Web 0.2.0 开发版本提供通用策略候选管理。Backend 当前准备目录为23对象，在原十四对象上增加九个AI、审计与日志交付对象；保存候选与封存租户清单可用，生产激活和正常恢复仍需完整资格。关系、配置、设置、任务及传输沿用现有Web页面；旧整对象表单由Backend拒写。这些能力不代表全系统字段权限或生产发布已经完成。契约见[通用字段策略存储](FIELD-POLICY-STORAGE.md)、[配置任务](CONTROL-FIELD-CONTRACTS.md)、[传输与文件](TRANSFER-FILE-CONTRACTS.md)和[AI与审计交付](AI-DELIVERY-FIELDS.md)。

## 用户列表读取与查询

普通角色获准查看用户后，可按其数据范围使用审核过的普通字段。「仅限制所选字段」按读取、查询用途登记例外，手机号、邮箱和关系字段可以单独授权。「仅允许所选字段」从空白选择，或从该角色的活动权限复制。列表中获准的手机号和邮箱继续脱敏。保存候选后，显式激活才会改变下一次列表请求。

新装及新建租户中，具备用户查看功能的角色默认可在自己的数据范围内看到手机号和邮箱的掩码。管理员可以在「仅限制所选字段 → 读取」中选择要隐藏的联系方式。「仅允许所选字段」按已选字段显示，联系方式同样最多显示掩码。按原值筛选、导出及写入分别检查各自用途。已经有账号、角色或策略的租户升级时沿用原有授权规则。

管理 API 的用户对象草稿支持 `listPolicy`，模式值为 `restrict_selected` 或 `allow_selected`，`read`、`query` 为字段标识数组。限制模式下可选的 `sensitive.read`、`sensitive.query` 指定单独开放的敏感字段。对象响应给出可选字段以及其余用途的规则，预览摘要绑定模式和全部选择。修改其余用途须保留当前列表模式。

用户列表在同租户内按具备 `system:user:list` 的角色各自的数据范围取并集。范围内的显式拒绝优先。查询支持部门范围 `deptId`、手机号排序 `sortBy=userPhone` 及 `sortOrder=asc|desc`。筛选和排序需要覆盖整个请求范围的对应用途权限，失败返回 403。总数和分页应用相同行条件，禁止读取的业务键从记录中省略，获准的空值保留。

## 角色管理入口

管理员从「系统管理 → 角色管理」的行操作「权限配置」进入当前角色的权限页面。管理者必须具有启用的 `R_SUPER` 和显式 `system:role:field-policy-view`，通配按钮权限不能代替专用权限。编辑候选和标记待激活另需 `system:role:field-policy-edit`；激活及冻结另需 `system:role:field-policy-activate`。每次请求重新检查当前身份、角色和功能码，按钮隐藏不是服务端鉴权。

页面显示当前租户、角色、数据范围、对象和候选版本。菜单权限决定能否调用功能，数据范围决定可访问记录，字段规则决定对应用途下的字段许可；三者同时成立才允许业务操作。平台固定边界、结构字段和不支持的用途不能由角色规则扩大。自定义按钮不会自动取得字段许可，需要服务端注册的动作与字段用途映射。

规则分为「读取与查询」「新增与修改」「导入与导出」。导入内部区分新增、修改和匹配；查询分别展示服务端支持的筛选、关联、分组等用途。未配置表示未授予；`deny` 是显式拒绝，清空配置不等同于允许。

「默认推荐配置」只补当前对象尚未配置的安全读取/查询，保留显式拒绝及写入设置。「全部允许」「全部拒绝」位于其右侧，作用于当前对象、当前页签的完整目录，与搜索过滤无关；确认框显示修改、跳过和脱敏数量。结构字段、密码等禁止批量授予的字段被跳过；敏感读取默认选择脱敏。支持本地撤销，草稿不写入浏览器持久存储。

预览只展示抽象规则差异，最多20条并标记截断，不返回业务记录原值。填写原因后才能保存候选。候选保存会重新读取服务端版本，当前 active 不变。封存租户候选使用服务端完整的角色/对象绑定集合，不以当前抽屉或搜索结果代替完整清单。当前页面明确显示激活阻断原因。

关闭、切换对象、刷新和普通路由离开时保护未保存草稿；切换登录身份会清除草稿。版本冲突要求重新加载。网络结果未知时保留 requestId 并锁定编辑，只允许核对回执，不自动重发修改；没有查到回执仍属未知。退出准备会话会主动销毁本地凭据。

## 管理 API

普通 API 与准备服务共用 `/system/field-policy` 管理协议。普通 API 使用原有 JWT；准备服务的这些路径只接受本进程签发的准备会话。租户与 actor 均由可信身份取得，不接受客户端传入的权限、资格或租户声明。

| 方法与相对路径 | 内容 | 专用权限后缀 |
| --- | --- | --- |
| GET `catalog` | 角色可配置对象及其字段、用途、脱敏和推荐元数据 | view |
| GET `roles` | 当前租户角色ID锚点及当前允许读取的角色字段 | view |
| GET `roles/{roleId}/objects/{objectId}` | 角色对象候选规则、绑定版本与能力 | view |
| POST `roles/{roleId}/objects/{objectId}/preview` | 绑定当前事实的签名预览 | view |
| POST `roles/{roleId}/objects/{objectId}/revisions` | 保存不可变候选修订 | edit |
| GET `manifests/current` | 全部候选引用、对象状态、active/candidate摘要 | view |
| POST `manifests/preview` | 完整租户候选预览 | view |
| POST `manifests` | 封存完整租户候选 | edit |
| POST `manifests/{manifestId}/ready`、`activate` | 当前资格下标记待激活、原子激活完整租户候选 | edit、activate |
| POST `freeze` | 冻结对象及其依赖闭包 | activate |
| GET `requests/{requestId}` | 当前 actor 的持久回执或 null | view |

角色编辑器列出用户（`system.user`）、数据范围演示（`system.data_scope_demo`）和部门（`system.dept`）。向其他对象预览或保存角色规则时，管理 API 返回 HTTP 422 和 `FIELD_POLICY_INVALID`。活动清单中的历史绑定继续参与运行时判定。

成功包装为 `{code: 200, msg, data}`。新管理协议的所有 ID、version、epoch 均为十进制字符串，包括 `expectedVersion` 和 `expectedBindingVersion`；不要转换为 JS number。catalog/roles 使用 `cursor`、`limit`（1–100）和 `nextCursor`，属于有界控制面游标协议；catalog另有 `complete`，每个对象包含完整字段目录。目录摘要、租户、head或epoch不一致时客户端拒绝使用拼接结果。目录上限沿用内核64对象、每对象256字段；不会把截断结果标记为完整。

对象预览请求包含 `catalogDigest`、`expectedVersion`、`expectedBindingVersion`、`rules`。每条规则仅允许 `fieldId`、`access: {operation, purpose, use}`、`effect`、`level`、`maskId`。保存额外包含 `previewDigest`、规范小写 UUID `requestId`、1–500字符的可打印 `reason`。manifest预览只需要 catalog/head；封存额外需要签名、请求ID、原因。冻结包含 `expectedVersion`、`expectedEpoch`、`objectId`、请求ID和原因。

请求体上限512KiB，重复JSON键、未知属性、越界版本和任意动作均拒绝。普通API的OpenAPI公布相同闭集请求 schema。预览签名有效5分钟，绑定当前用户/租户安全版本、G/B epoch、head、active、目录/动作摘要及完整目标规则或清单；保存时在同一事务重新校验。签名上下文上限4MiB，签名不包含业务值。原 `/policy-prepare/command` 的版本整数协议保持不变，不与新协议混用。

`FIELD_POLICY_PREVIEW_STALE` 表示预览过期或事实已变化；`FIELD_POLICY_VERSION_CONFLICT`、`FIELD_POLICY_CATALOG_CONFLICT` 要求重载；`FIELD_POLICY_MANAGEMENT_FORBIDDEN` 表示当前授权不足；`FIELD_POLICY_ACTIVATION_BLOCKED` 表示完整接线资格尚未满足。提交/回滚 ACK 未知按原持久回执协议处理。

## 激活与完整准备

部署方设置 `FIELD_POLICY_QUALIFICATION_FILE`，提供受保护的 schema 2 验收资格（最大1MiB）。记录绑定当前40位 `RELEASE_BUILD_SHA`、迁移 `e020ac100003`、目录/动作/适配器摘要、完整对象集合、十项验收证据和最长24小时有效期。旧用户单对象资格文件不能代替。文件在数据库锁外读取，锁内再次校验绑定与有效期；浏览器不能上传资格、路径或身份声明。缺失、过期或漂移时可以修复候选，不能 ready/activate。

ready/activate 使用闭集请求：`requestId`、`reason`、`expectedVersion`、`expectedEpoch`、`catalogDigest`、`candidateManifestDigest`。路径中的 `manifestId` 必须匹配当前候选，不能指向其他清单。服务端返回 `candidateManifestId`、`readyUntil`、`canReady`、`canActivate` 和稳定阻断码。两步分别确认本租户完整候选，ready最长15分钟，不能自动继续activate。修改候选、epoch或资格使原ready失效；同一事务更新全部对象与用户兼容镜像、审计、回执及epoch。新用途和未配置规则不自动获得许可。

准备服务的显式finish在有效资格下还核验全部租户、全部对象及活动封存清单。活跃租户尚在准备、被冻结或摘要不匹配时不能生成完成记录；无有效资格时finish只结束候选编辑并继续停写。监听真正结束、数据库无在途事务后生成 `qualified-stopped` 记录，安装回执绑定其原始字节。恢复须由独立操作进程检查准备进程已退出、资格与构建仍有效、stop/install/准备记录一致和数据库静止，再显式开放admission；不会自动启动API或scheduler。停写记录保留 `policy_prepare_required`，删除准备文件不能改走普通恢复。完整流程见[受控安装](CONTROLLED-INSTALL.md)。资格文件和本机模拟测试均不等于正式发布或生产已经激活。

## 新租户、隔离与修复

通用部署中的新租户开户在同一完整事务计划中建立空的head与对象状态，业务保持关闭；引导不会隐式授予字段或激活。管理员完成引导并启用租户后，可通过专用管理权限配置候选，再显式激活。部署已经存在通用head时，本租户缺失head也不能回退旧授权。角色业务字段未就绪或被冻结时，清空业务筛选后，角色页可通过现有管理API显示仅含ID的修复行；原行内字段权限按钮可用，其他业务写入口关闭，角色名称、编码和范围不靠猜测补齐。

完成核验覆盖全部租户。禁用或prepared且未激活的租户可保留完整preparing状态，按quarantined计入摘要；不对其自动授予或激活，启用后仍须字段激活。已初始化的禁用租户也必须在升级前显式配置三个管理码。

正常resume将本次policy/install/stop原始字节归档到控制目录的 `completed/<stop文件SHA256>/`，再消费当前记录，stop最后移除。任何失败重新请求关闭DB并恢复原记录；归档冲突不覆盖。后续维护必须建立新停写记录，不能重用已消费资格。

## 受控 Web 与身份交接

准备服务仍由宿主执行，复用直接启动和 Docker Compose 的既有维护 inventory；不启动普通 API、scheduler、AI恢复或过期任务。使用与目标 Backend 配套的完整 Web 源码 SHA，在该 Web checkout 的锁定环境构建：

```bash
pnpm install --frozen-lockfile
pnpm build --outDir /protected/web-dist
```

普通构建提供 `index.html` 与 `policy-preparation.json`。清单包含协议、组件版本、源码提交及构建文件 SHA256。交接时从干净的已验收源码及固定依赖构建，记录完整 Web SHA。

```bash
python -m tools.ops.controlled_install prepare \
  --inventory /protected/upgrade.json --control-dir /protected/control \
  --policy-web-directory /protected/web-dist \
  --policy-web-commit <40-character-web-sha> --policy-port 9527
```

新装另加 `--bootstrap`，其余配置遵循[受控安装](CONTROLLED-INSTALL.md)。目录和commit参数必须同时提供。控制器验证协议、0.2.0版本、源码SHA和每个文件摘要，只服务已验证的内存字节；未登记路径404，无普通业务路由fallback。清单≤256KiB、文件≤8MiB、合计≤64MiB，不提供任意文件读取。

保留管理员原有的后台地址。直接启动时将原 Web 端口交给控制器；部署已有 HTTPS 代理时使用 `--console-origin https://admin.example.org` 固定原地址，代理将整个后台临时指向控制器并保留准确的 Host。管理员在原登录页输入租户代码及已有账号，进入“系统管理 → 角色管理 → 字段权限”。恢复后将相同地址交回普通 Web/API。升级前必须在每个已初始化或启用租户通过现有菜单/角色管理显式配置上述三个专用码，绑定给一个启用的 `R_SUPER` 管理身份；旧用户字段权限码不能代替。可先创建对应权限按钮再授权，升级种子按权限码复用，禁止直接改SQL授权。非新装在停写成立后、DDL前预检；新装在种子后预检。失败返回 `FIELD_POLICY_ADMIN_PREFLIGHT_REQUIRED`，不创建通用策略head或准备标记，且保持admission关闭，按维护恢复协议处理。

`POST /policy-prepare/login` 接受 `tenantCode`、`userName`、`password`，返回15分钟随机会话及tenant/actor字符串ID。密码校验在SQL事务和G/B锁之外；校验后重新检查当前身份和专用读取权限。不签发普通access/refresh token，服务端只存token摘要，客户端仅内存持有，不放URL/localStorage/sessionStorage。登录体≤8KiB，10次/分钟、最多16会话；精确同源与已配置的 Host 校验阻断跨站请求和域名重绑定。登录沿用部署已有的租户登录模式及运行资格限制。

`POST /policy-prepare/logout` 撤销会话；`POST /policy-prepare/finish` 在当前授权与停写核验后结束服务。证据失效、未决事务或致命错误销毁会话并禁止排队请求重新进入。旧 catalog/command 入口仍只使用已有管理JWT；该JWT不能调用新准备管理API。维护和正常运行均使用角色列表的同一个字段权限抽屉，其他菜单/角色业务操作保持禁用。

准备控制器把最小登录/拒绝/结束事件写入受保护控制目录的 `policy-events.jsonl`，仅含时间、固定操作、稳定代码与已验证身份；单条≤1KiB、总≤8MiB，落盘失败会关闭会话。密码、令牌、草稿、原因和原异常文本不写入事件。候选成功的审计与回执仍在数据库事务内原子提交；普通API操作日志也不读取或记录管理请求体。

准备完成仍不开放正常admission。旧Web及旧用户策略路径的服务端拒绝继续生效，不提供绕回旧表的适配器；完整对象接线、实际镜像组合和恢复验收完成前不得解除阻断。

## 普通对象契约

三个普通对象的列表、字典类型 all、字典项 type/options 和写入回执都在当前授权事务中投影。无读取资格的字段省略 JSON 键；锚点 ID 保留并序列化为字符串。列表附带 `fieldPolicy: {read, query, create, canCreate}`，记录附带 `fieldPolicy: {update}`，字段名称保持目录 snake_case。它们只用于展示，不能作为后续请求的授权证明。旧普通表的 naive 时间输出为 ISO 8601，不把未迁移的时区来源伪装为 UTC。

Web 列、搜索和表单使用这些能力；修改仅发送用户显式改动的允许字段，只写字段允许重新输入而不回显旧值。新增包含服务端默认业务字段的完整足迹；省略参数不能绕过字段权限。`deptId`、`createBy`、租户和记录 ID 不能通过普通业务请求修改，未知字段拒绝。字典类型 ID 在 Web 中使用字符串。

查询资格检查覆盖筛选前的完整记录范围；未获资格的筛选和字典排序会拒绝整次请求，包括 total。字典下拉必须同时允许标签和选值，并检查 `system:dict-type:list` 或 `system:dict-data:list`；仅登录不能读取下拉内容。非分页选项上限 1000，超限拒绝而不静默截断。页大小上限 100，批量 ID 上限 256。

演示数据的记录范围按每个启用角色独立求值：一个角色的字段允许不能借用另一角色的记录范围。字典编码变更必须同时具备父字段修改资格及所有受影响字典项的 `dict_type` 修改资格和功能码；全部行先规划锁定，再原子更新。相同租户、类型最多一个默认项；冲突返回 `DICT_DEFAULT_CONFLICT`，不自动取消其他项的默认状态。

当前三个对象没有导入/导出业务入口，相关用途显示不可配置；新增入口必须重新登记动作与来源，不能借用手工新增/修改授权。数据库存在通用 preparing/frozen 或目录不匹配时，普通业务拒绝，不能通过这些适配器启动未获全系统资格的安装。

字典项新增或更换类型还需当前 `system:dict-type:list` 功能权限与类型编码的精确查询资格，校验覆盖原始租户范围，再检查目标是否存在。类型改名涉及的每个字典项均需修改类型编码的字段许可与 `system:dict-data:edit`；普通名称、备注修改不要求这项关联修改权限。写字段授权先于唯一性冲突检查。页面表头按本页实际投影字段生成，空页不提供业务列；能力提示不替代提交时的完整关联校验。

## 关系对象与现有 Web 入口

在系统管理 → 角色管理的角色行选择「权限配置」。用户列表的读取与查询在菜单树旁配置，窄屏显示在树下方。只有菜单管理权限的管理员可从角色行打开菜单编辑器。其他对象仍按目录登记的用途编辑候选草稿，「默认推荐配置」「全部允许」「全部拒绝」作用于相应规则。预览展示授权差异。自定义功能按钮使用服务端为该动作声明的字段用途。

角色、部门和菜单的业务表单从当前受保护快照加载，支持稀疏修改、只写字段和脱敏替换；菜单、Agent、部门成员编辑器先证明完整集合再开放保存。角色状态/数据范围、菜单注册等专用动作仍沿用原授权协议。接口、来源与限制见[关系对象读取](RELATION-FIELD-PROJECTION.md)。候选管理或受控准备成功不代表当前部署具备全系统生产激活资格。

### 部门联系方式与已有租户的默认权限切换

新装租户的用户、部门电话和邮箱默认展示服务端掩码。在角色管理中选择部门对象，可以分别设置电话、邮箱的读取、新增和修改。选择「隐藏」且激活后，该角色适用的记录从下一次请求起省略对应字段。部门选择器只交付选项所需信息。单独保存部门联系方式例外后，普通部门字段继续跟随该角色的功能与数据范围；已有完整允许清单的其他限制继续有效。

启用部门联系方式默认规则后，编辑已有部门允许清单时，只需提交本次要保留的电话、邮箱规则。省略某条联系方式规则会从该允许清单中移除它。其他字段的规则可省略，也可原样回传，服务端会完整保留。显式新增或修改其他字段的规则时，预览和保存均返回 `422 FIELD_POLICY_INVALID`，候选版本保持不变。

已有租户可以在角色权限配置的「本租户待生效的权限配置」打开「预览租户默认权限变更」。页面按角色列出扩大、收紧、活动允许清单中的隐含限制和显式拒绝，以及尚待激活的修订差异。已经启用用户和普通聊天默认规则的租户只预览新增的部门影响。用户与 AI 工具的展示继续受适用行范围、来源字段及 Agent、模型授权约束。

租户超级管理员凭字段策略查看权限逐页核对。完整预览后，填写变更理由，选择「确认切换默认权限」。弹窗显示租户、角色数及授权扩大和收紧的条数。选择「取消」可继续核对。选择「启用本次已核对的默认权限」要求激活权限和当前服务端激活资格。生效后的第一次请求按新默认处理。其他角色草稿继续保留在候选中。

管理 API 使用同一业务库和当前租户身份。

- `GET /system/field-policy/defaults/preview` 从 `cursor=0` 开始。继续核对时，把上一页返回的 `nextCursor`、`stamp`、`review` 分别作为 `cursor`、`stamp`、`review` 传入。全租户角色均已列出后，最后一页的 `review` 可在五分钟内用于确认。只有局部角色可见时，仍可阅读这些角色的影响。
- `POST /system/field-policy/defaults/confirm` 提交最后一页的 `stamp`、`review`、`expectedVersion`（对应 `headVersion`）、`expectedEpoch`（对应 `epoch`），以及 `confirmed: true`、`reason` 和 UUID `requestId`。预览过期或期间授权发生变化返回 409，需要重新预览。
- 成功回执包含本次核对的角色数、变更摘要、开关前后状态及新版本。开关、授权版本、审计和回执在同一事务中写入。相同请求重试返回同一回执；响应丢失后，原操作者可用 `GET /system/field-policy/requests/{requestId}` 核实结果。
