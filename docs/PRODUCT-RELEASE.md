# 配套发布清单

`release.json` 描述一组同号 Backend/Web 的源码、镜像、支持平台、安装方式和验收证据。最终产物通过安装、恢复、AI 写一致性及所声明的升级路径验收后，才能发布产品清单。

字段定义见 [v1 Schema](../tools/ops/schemas/product-release-v1.schema.json) 和 [v2 Schema](../tools/ops/schemas/product-release-v2.schema.json)。[校验器](../tools/ops/check_product_release.py) 补充跨字段规则，[来源核验器](../tools/ops/product_release_sources.py) 读取官方来源。Web 使用 Backend Release 上的同一文件。

## 文件与支持范围

- 最终清单使用 UTF-8，无 BOM。`schema_version` 必须为整数 `1` 或 `2`，`status` 为 `released`。拒绝重复键、未知字段、空白占位、非有限数字和类型转换。文件最多 1 MiB。
- 尚未完成的资料保存为 `release.draft.json`；它不因改名而取得发布资格。最终 `published_at` 是产品完成时间（UTC、以 `Z` 结束），重试时必须保留原字节。
- Backend/Web 与 `product_version` 完全同号；每端恰好一个官方 GHCR primary。完整版本 tag、index digest、各平台 manifest digest 必须一致；mirror 使用同一构建的完整映射和 qualification。
- 两端 `verified` 平台集合必须相同且非空。构建出来但未完整实测的平台标为 `unverified`；构建支持 arm64 不代表产品已承诺 arm64。
- 每个支持平台都必须有 `pair_install`、`recovery`、`ai_write_consistency` 三类配对证据，两端各有 `component_ci`。升级证据按下表核对。全部证据绑定两个源码 SHA，配对证据同时绑定两个 primary index digest 和平台。源码 CI 的 digest/platform 为 null，产物 CI 仅填写被测组件的 index digest 和已构建平台。
- 0.1.6 的升级来源只允许实际验证的 0.1.5。CLI 最低候选为 0.1.16，minimum 必须在 tested_versions 中；不承诺未列出的未来 CLI。方法为 `manual_digest_override`，不代表 CLI 自动解析清单。App/Desktop 均为 `not_released`，verified 数组为空。
- Docs series 匹配产品 major.minor，snapshot_url 固定已审阅的 Docs commit。限制说明不能豁免必需门禁，也不能包含凭据或业务数据。

## 独立安装和升级

从产品 0.2.0 起，在线核验和上传要求产品清单 v2。离线读取 v1 时仍按原格式解释。产品清单版本与组件构建记录的版本分别核验。

| 格式 | `upgrade.from_versions` | 每个 verified 平台的升级证据 |
| --- | --- | --- |
| v1 | 至少一个来源 | 必须有 `upgrade`，保留原有规则 |
| v2，`upgrade.policy` 为 `fresh_install_only` | 必须是空数组 | 禁止 `upgrade` |
| v2，`upgrade.policy` 为 `supported` | 至少一个已发布且早于目标的来源，不得重复 | 每个来源各一条 `upgrade`，以 `from_version` 绑定 |

v2 只有升级证据能带 `from_version`。例如两个来源和两个支持平台需要四份独立升级报告，各自的 URL 和内容摘要不得重复。在线核验会从每个来源的 Backend 公开正式 Release 读取唯一的 `release.json`，校验原清单、产品版本、早于本次交付的发布时间和所覆盖的平台。历史附件只校验一次，不递归下载整条升级链的报告。

**产品 0.2.0 和 0.2.1 均采用独立安装。** 两个版本的 v2 清单只允许 `fresh_install_only`、空升级来源、数据库迁移目标 `e020ac100006` 和维护模式 `maintenance`。按[受控安装手册](CONTROLLED-INSTALL.md)从空库建立环境。CLI 最低版本和唯一实测版本均为 `0.1.16`，使用 `manual_digest_override` 固定镜像。App 和 Desktop 均为 `not_released`，验证记录为空。即使附有升级报告，也不能将 0.1.6 或 0.2.0 列为 0.2.1 的升级来源。

校验器按完整产品版本核对这些限制。离线校验、在线核验和上传共用同一组规则，越界声明在访问远端前被拒绝。后续版本按各自的交付范围和实测证据核验。

`tests/fixtures/product_release/` 中的数据仅为合成规则测试样本。

## 离线与在线校验

在 Backend checkout 中安装锁定的开发依赖（`uv sync --locked --dev`），执行：

```bash
uv run --locked python -m tools.ops.check_product_release .local/artifacts/release.draft.json
```

离线校验成功输出 `offline: passed`、`online: not_run`。离线、在线和上传结果均返回实际的 `schema_version`。离线通过不能证明镜像真实存在、报告确实通过或业务可以部署。

在线核验额外需要已登录官方 GitHub 的 `gh`、可用的 Skopeo、网络和本地临时目录。只读核验不需要业务数据库或业务凭据：

```bash
uv run --locked python -m tools.ops.check_product_release .local/artifacts/release.json \
  --online --work-dir .local/tmp/product-verification
```

若原构建启用了 ACR，必须为该清单的每个 ACR 镜像显式增加 `--allow-mirror 完整仓库名`。只接受已有同步工具允许的 Alibaba Cloud 域名及匹配组件名；清单不能自行扩充来源白名单。

[Web 首次交付补发](RELEASE.md#web-首次交付补发)使用组件构建记录 v3 和产品清单 v2。Web 的 `commit` 保留原应用 SHA，`build_run_url` 填写真实成功构建的新运行。原标注标签仍指向原应用，注释中的运行负责创建标签。核验器分别验证原中断运行和新运行、控制器提交中的计划和 Dockerfile、首次构建与 CI。必须显式允许 `registry.cn-beijing.aliyuncs.com/hohu/hohu-admin-web`，不得用其他镜像目标替代。已交付的 Backend 沿用原记录。

核验包括以下项目。

1. 官方仓库附注 tag 的提交和创建标签的运行，以及 main 上实际负责构建的 Release 运行首次尝试及适用的资格任务。组件公告的 `component-build.json`、`component-delivery.json` 必须匹配实际构建运行、应用提交、镜像和摘要。
2. 固定源码的版本、CHANGELOG 和锁文件。Backend 检查 uv.lock 根包版本；pnpm lockfile 没有应用自身版本字段，Web 检查根 importer 存在，并依赖同 SHA 的完整前端 CI 校验依赖/构建。
3. Backend 实际 Alembic 源码链有唯一目标 head，无缺失父节点、环或断开的分支。使用 AST 读取元数据，不运行迁移文件。
4. 每个主镜像及 mirror 的完整 tag、index、运行平台 manifest 和匿名完整镜像下载；下载后再次核对 tag。失败、冲突、漂移、权限或来源未知都停止。
5. Docs 快照和操作说明可读取；证据报告的原始字节 SHA256 匹配清单。官方永久来源限定为 `aihohu/hohu-admin`、`hohu-admin-web`、`hohu-admin-docs`、`hohu-cli` 的固定 SHA blob 或稳定 Release 附件。不接受任意外站、临时 Actions 日志/过期下载链接或带凭据/查询参数的 URL。

在线成功输出 `online: passed`；失败返回非零。工具只核对来源和字节，不执行报告中的命令，也不自动判断报告正文的测试质量。发布负责人须保留工具版本、实际命令、来源版本/产物、观察结果和范围，另一位复核者在正式发布前检查报告内容、支持承诺及脱敏。散列与同处一份 Release 的附件不是独立密码学签名。

独立 0.1 热修复的组件 build 记录使用 schema 2，产品清单仍为 v1。来源核验先验证严格记录身份，再分别将 run/job 绑定控制 SHA，将附注 Tag、版本元数据和镜像绑定应用 SHA；额外检查正式 0.1.6 基线祖先关系、完整源码 CI 和两端互相绑定的配套 SHA。只要一端使用 schema 2，两端都必须使用该格式且配对一致。原 schema 1 的已发布附件按原规则核验，不补字段或重写。只读 `stable-verify.yml` 的候选记录不能用作正式组件证据。

## 不可覆盖上传与恢复

[上传工具](../tools/ops/upload_product_release.py) 只接受命名为 `release.json` 的完整清单，每次都先进行上述在线核验，再上传至 Backend 对应的已公开正式组件 Release：

```bash
uv run --locked python -m tools.ops.upload_product_release .local/artifacts/release.json \
  --work-dir .local/tmp/product-upload
```

同样用 `--allow-mirror` 显式批准实际 ACR 仓库。此命令属于正式发布操作，需按[发布规范](RELEASE.md)授权；校验命令本身不会上传。Web Release 和用户文档由维护者链接 Backend 同号 `release.json`。

- 同名附件不存在才写入一次；完整列表不可读取或达到分页上限时停止。
- 已存在且下载后字节完全相同，视为成功；内容不同或同名重复则停止。无 clobber、删除、覆盖或自动改写 Release 正文。
- 上传成功和回执丢失都必须重新读回。读回同字节才确认；不存在、不同或未知时本次失败，不自动再发一次。
- 使用固定临时快照上传，并检查输入文件在核验期间未被更改。故障后保留原始文件及 `published_at`，重新调用时先核验/查询，不能重新生成一份时间不同的清单。
- 上传器不创建 Tag/Release、不触发构建、不推进系列/latest、不补造缺失证据。

已公开清单出现错误，保留原始记录，通过公开纠错/撤回记录和新产品版本处理；不能以覆盖历史文件替代纠错。
