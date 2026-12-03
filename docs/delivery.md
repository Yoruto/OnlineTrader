# 打包、发布与受管更新

## 1. 交付物类型与随包配置规范

OnlineTrader 以包含 `EXE`、`_internal`、必需脚本与配置的**完整交付单元**出包（停用缺少配置的通用空包）：

1. **首次/全量私有交付（`RuntimeConfigured`）**
   - 构建入口：`scripts/build-portable.ps1 -DeliveryMode RuntimeConfigured -DeliveryConfigDirectory <confirmed-config>`（内部先执行 [release_preflight.py](../scripts/release_preflight.py) 校验版本/工具链锁/配置完整性），产出 `*-Runtime-Configured.zip`。
   - 必须随包带齐已确认的 `runtime.json`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、已启用的 `private/diagnostics-upload.json`（可通过 [configure_diagnostics_upload.py](../scripts/configure_diagnostics_upload.py) 生成），以及受控更新配置（可通过 `-UpdateHost` / `-UpdateProjectId` / `-UpdateChannel` / `-UpdateReadTokenFile` 注入）。
   - 含账户口令的制品只通过获准的私有渠道交付。
   - **测试用临时实包**：尚未获准正式出包但需验证真实 EXE 时，使用 `scripts/build-test-portable.ps1`（使用 `CachedTest` 模式，支持 `-CleanCache`）生成显式标记 `TEST-ONLY` 的目录（不生成发布 ZIP）。
2. **不可独立启动的程序更新载荷（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）**
   - 构建入口：`scripts/build-update-payload.ps1`（或 `scripts/portable_delivery.py --update-payload`），产出 `OnlineTrader-<版本>-windows-x64.zip`。
   - 根内仅含程序本体与 `update-payload.json`（`standalone: false, requires_managed_root: true`），**严禁包含** `runtime/`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、`OnlineTrader-overrides.json`、`algo-execution.json`、`update-source.json`、`active.json`、`OnlineTrader.ini`。
   - 除安装期 `_offline_check`（`--verify-runtime` / `--update-smoke`）外，单独解压直接启动一律 fail-closed 拒绝运行。
3. **可选算法执行出包开关（默认排除）与可选 CTP 辅源依赖**
   - `build-portable.ps1`、`build-test-portable.ps1`、`build-update-payload.ps1` 与 `freeze-portable.ps1` 默认**不包含** `optional/algo_execution/`（`release/OnlineTrader.spec` 显式排除 `online_trader_algo_execution`）。
   - 仅当显式传入 `-IncludeAlgoExecution`（或环境变量 `ONLINE_TRADER_INCLUDE_ALGO_EXECUTION=1`）时才将算法增强包打入制品，并在缓存指纹、`base-build-manifest.json` 与 `build-performance.json` 中记录 `include_algo_execution`。
   - 只读 CTP 辅源驱动通过 `pyproject.toml` 可选依赖 `ctp-md`（`openctp-ctp==6.7.11.0`）提供，`release/entry.py` 已内置冻结态只读子进程入口；若打包环境未安装 `openctp-ctp`，运行期将 fail-closed 自动保持 `TQ_ONLY`。

### 白银合约配置规则
正式交付的安装器、便携包和更新 ZIP 允许随包配置白银（包括白银主连及上期所 `ag` 具体合约月），适用与其它品种相同的配置来源确认、参数有效性、设备适配及最终制品核对要求；不得仅因存在白银配置而停止交付，也不得未经确认擅自增删或替换白银合约。

---

## 2. 发布与受管更新流程

- **本机私有凭据与账户约定（`.local/`）**：开发/发布机上的极狐发布令牌、自动更新只读令牌及模拟期货账号等本地私有凭据，统一存放在仓库根目录已加入 `.gitignore` 的 `.local/` 目录（如 `.local/jihulab-release.json`、`.local/jihulab-release.token`、`.local/jihulab-read.token`、`.local/jihulab-owner.token`、`.local/sim-futures-accounts.txt`）。执行打包配置注入或 Release 发布时优先从 `.local/` 查找，严禁提交到 Git、严禁整体打入交付物，亦不得在日志或输出中打印明文凭据。
- **发布源**：支持 `gitlab.com` 与中国大陆受控极狐 `jihulab.com`。使用 [publish_gitlab_update.py](../scripts/publish_gitlab_update.py) 校验载荷、上传资产、按客户端同款逻辑回读大小与 SHA-256 后创建 Release。`update-source.json` 中仅允许可选只读 `read_token`，严禁携带写权限令牌或跨域名跳转透传。
- **安装根目录布局**：安装根维护 `active.json`、`update-source.json`、`OnlineTrader.ini` 与稳定的 `runtime/`；程序本体解压在 `versions/<版本>/`。
- **更新状态与安全切换**：
  - Workbench 后台线程可检查并下载更新包到 `updates/`，但**绝不**为了更新自动停止策略、杀 Owner、撤单或平仓。
  - 用户确认「安全更新并重启」后，由稳定启动器在安装独占锁、Runtime 单实例锁与账号锁内确认相关进程退出，执行离线检查并原子切换 `active.json`；若新版在就绪期限内失败，自动回退 `previous` 版本。
  - 更新器**绝不**扫描、解释或迁移旧执行账本，亦不改动根目录既有 `runtime/` 配置。

---

## 3. 版本分级与构建身份追溯

1. **三类版本标识**（与 [updates.py](../src/online_trader/updates.py) 版本解析规则一致）：
   - **开发版（`X.Y.Z.devN`）**：日常快速迭代与内部/预览渠道验证版本（`channel = preview`），不作为长期稳定基线承诺。
   - **稳定候选版（`X.Y.Z.rcN`）**：完成阶段稳定化收尾、经授权全量离线测试与实包验收后的发布候选版本，用于准生产/客户灰度验证。
   - **正式稳定版（`X.Y.Z`）**：通过 `ReleaseGate`、完整制品验收与渠道确认后的正式交付版本（`channel = stable`）。
2. **构建清单与追溯字段**：
   - `scripts/freeze-portable.ps1` 在 `base-build-manifest.json` 中自动写入 `version`、`git_sha`、`git_dirty`、`built_at_utc`、`architecture`、`include_algo_execution`、`ctp_md_supported`；
   - `scripts/portable_delivery.py --update-payload` 在移除 `base-build-manifest.json` 前将上述构建身份字段承接到 `update-payload.json`；
   - 运行期统一通过 [build_identity.py](../src/online_trader/build_identity.py) 读取并在 Workbench「关于 OnlineTrader」弹窗与诊断导出包（`manifest.json` / `environment.json`）中展示，确保任意客户反馈均可精确反查到版本与源码 Git SHA。

---

## 4. 交付前强制核对清单

1. **测试确认**：每次获准打包前先询问用户是否运行该包全量测试；用户批准则跑全量测试并独立验收最终制品，用户拒绝则明确标注“未测试”并列出省略项。
2. **制品实检**：对 ZIP 检查实际归档列表与成员摘要，对安装器在隔离目录安装验证；核对配置文件路径、有效内容及与已确认输入的一致性；使用用户实际启动入口（双击 `OnlineTrader.exe`）验证配置可读，并另核 `runtime run` 与 `--runtime-pipe` 运维入口。
3. **交付记录**：写明版本号、制品 `SHA-256` 与配置验证结果（省略口令等秘密）。任一检查失败则停止交付。
