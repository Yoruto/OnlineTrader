# 打包、发布与受管更新

## 1. 交付物类型与随包配置规范

OnlineTrader 以包含 `EXE`、`_internal`、必需脚本与配置的**完整交付单元**出包（停用缺少配置的通用空包）：

1. **首次/全量私有交付（`RuntimeConfigured`）**
   - 构建入口：`scripts/build-portable.ps1 -DeliveryMode RuntimeConfigured -DeliveryConfigDirectory <confirmed-config>`（内部先执行 [release_preflight.py](../scripts/release_preflight.py) 校验版本/工具链锁/配置完整性，并经 `scripts/portable_delivery.py:scan_bundle_security()` 执行产物安全扫描），产出 `*-Runtime-Configured.zip`。
   - 必须随包带齐已确认的 `runtime.json`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、已启用的 `private/diagnostics-upload.json`（可通过 [configure_diagnostics_upload.py](../scripts/configure_diagnostics_upload.py) 生成），以及受控更新配置（`-UpdateHost` / `-UpdateProjectId` / `-UpdateChannel` / `-UpdateReadTokenFile`）。
   - 含账户口令的制品只通过获准的私有渠道交付。
   - **测试用临时实包**：本次明确获准生成测试包时，使用 `scripts/build-test-portable.ps1`（`CachedTest` 模式，支持 `-CleanCache`）生成显式标记 `TEST-ONLY` 的目录（不生成发布 ZIP）。
2. **不可独立启动的程序更新载荷（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）**
   - 构建入口：`scripts/build-update-payload.ps1`（或 `scripts/portable_delivery.py --update-payload`），产出 `OnlineTrader-<版本>-windows-x64.zip`。
   - 根内仅含程序本体与 `update-payload.json`（`standalone: false, requires_managed_root: true`），**严禁包含** `runtime/`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、`OnlineTrader-overrides.json`、`algo-execution.json`、`market-data.json`、`update-source.json`、`active.json`、`OnlineTrader.ini`。
   - 除安装期 `_offline_check`（`--verify-runtime` / `--update-smoke`）外，单独解压直接启动一律 fail-closed 拒绝运行。
3. **产物安全扫描（`scripts/portable_delivery.py:scan_bundle_security()`）**
   - 强制拒绝归档内出现 `.local`、`.git`、`.venv`、`.agents`、`*.token`、`.env*` 等敏感目录或凭据文件；
   - 校验 `update-source.json` 中的 `read_token` 不得与本机 `.local/jihulab-release.token` 或 `.local/jihulab-owner.token` 相同，防止写令牌误注入客户包。
4. **可选算法执行出包开关与可选只读 CTP 依赖**
   - `build-portable.ps1`、`build-test-portable.ps1`、`build-update-payload.ps1` 与 `freeze-portable.ps1` 默认**排除** `optional/algo_execution/`（`release/OnlineTrader.spec` 显式排除 `online_trader_algo_execution`）；仅显式传入 `-IncludeAlgoExecution`（或 `ONLINE_TRADER_INCLUDE_ALGO_EXECUTION=1`）时打入，并在 `base-build-manifest.json` 与 `build-performance.json` 中记录 `include_algo_execution`。
   - 可选依赖 `ctp-md`（`openctp-ctp==6.7.11.0`）同时服务 `release/entry.py` 内置的两个冻结态只读子进程入口：`--ctp-md-worker`（`gateway/ctp_worker.py`，CTP 旁路行情对照）与 `--ctp-settlement-worker`（`gateway/ctp_settlement.py`，SimNow 历史结算单只读查询）；若打包环境未安装 `openctp-ctp`，运行期将 fail-closed 自动保持 `TQ_ONLY` 且结算单历史回溯优雅降级。

### 白银合约配置规则
正式交付的安装器、便携包和更新 ZIP 允许随包配置白银（包括白银主连及上期所 `ag` 具体合约月），适用与其它品种相同的配置来源确认、参数有效性、设备适配及最终制品核对要求；不得仅因存在白银配置而停止交付，也不得未经确认擅自增删或替换白银合约。

---

## 2. 发布与受管更新流程

- **本机私有凭据与账户约定（`.local/`）**：极狐发布令牌、自动更新只读令牌及模拟期货账号等本地私有凭据统一存放于仓库根目录 `.local/`（文件名及用途见 [开发规范 §5.2](../AGENTS.md)），严禁提交 Git、打印明文或打入交付物。
- **发布源**：支持 `gitlab.com` 与极狐 `jihulab.com`。使用 [publish_gitlab_update.py](../scripts/publish_gitlab_update.py) 默认在本地校验载荷与 SHA-256。取得发布授权后加 `--publish` 上传资产、按客户端同款逻辑回读大小与 SHA-256 后创建 Release。`update-source.json` 中仅允许可选只读 `read_token`，严禁携带写权限令牌或跨域名跳转透传。
- **安装根目录布局**：安装根维护 `active.json`、`update-source.json`、`OnlineTrader.ini` 与稳定的 `runtime/`；程序本体解压在 `versions/<版本>/`。
- **更新状态、锁分离与安全切换（`release/entry.py` / `update_install.py`）**：
  - Workbench 后台线程可检查并下载更新包到 `updates/`，**绝不**为了更新自动停止策略、杀 Owner、撤单或平仓；
  - 正常启动时先执行 `try_activate_existing_workbench()`（避免已被锁阻塞），仅在校验/切换期持有 `launcher_lock`，在拉起子进程前释放 `launcher_lock`（保留 `runtime_lease`），遇到 `E_INSTANCE_EXISTS` 时自动唤醒已有窗口；
  - 用户确认「安全更新并重启」后，在独占锁与 Runtime 单实例锁内确认相关进程退出，执行离线检查并原子切换 `active.json`；若新版在工作台就绪前失败且存在 `previous`，启动器将 `active.json` 切回上一程序版本，标记候选版本失败，再启动上一版。根目录配置由原位置继续提供；
  - 更新器**绝不**扫描、解释或迁移旧执行账本，亦不改动根目录既有 `runtime/` 配置。
  - **历史缓存 Schema v1 → v2 升级前置**：受管更新保留根目录 `runtime/`，但当前程序只接受 `account-history.db` Schema v2，不会自动迁移 Schema v1。若从生成 v1 缓存的旧版本升级，必须在首次启动新版本前完全退出 OnlineTrader，将当前账号的 `account-history.db` 连同存在的 `-wal` / `-shm` sidecar 一并备份并移出原活动路径；不要在程序运行时移动 SQLite 文件。随后启动新版本，由其创建空的 v2 缓存，再在工作台执行「全量同步」，重新获取当前账号通道和权威交易日历允许查询的官方结算单（SimNow 最多回溯最近 365 个自然日内已结束交易日；TQKQ 不支持该官方结算查询）。旧文件只作为独立备份保留，不与 v2 合并；超出柜台可查询范围或通道不可用的历史不能保证重建。此步骤只影响历史展示与报表缓存，不影响柜台持仓、活动委托、当前交易权限或本次 Runtime 的交易账本。

---

## 3. 版本分级与构建身份追溯

1. **三类版本标识**（与 [updates.py](../src/online_trader/updates.py) 一致）：
   - **开发版（`X.Y.Z.devN`）**：日常迭代与预览渠道（`channel = preview`）；
   - **稳定候选版（`X.Y.Z.rcN`）**：阶段稳定化与准生产灰度候选；
   - **正式稳定版（`X.Y.Z`）**：通过 `ReleaseGate`、完整制品验收与渠道确认的正式交付版本（`channel = stable`）。
2. **构建清单与追溯字段**：
   - `scripts/freeze-portable.ps1` 在 `base-build-manifest.json` 写入 `version`、`git_sha`、`git_dirty`、`built_at_utc`、`architecture`、`include_algo_execution`、`ctp_md_supported`；
   - `scripts/portable_delivery.py --update-payload` 将上述字段承接到 `update-payload.json`；
   - 运行期通过 [build_identity.py](../src/online_trader/build_identity.py) 在 Workbench「关于 OnlineTrader」与诊断导出包（`manifest.json` / `environment.json`）中展示，确保任意反馈可精确反查版本与源码 Git SHA。

---

## 4. 交付前强制核对清单

1. **测试确认**：每次获准打包前先询问用户是否运行该包全量测试；用户批准时，由未参与该版本实现的测试 Agent 使用 `independent-testing`，构建前执行全量测试，构建后从最终制品独立验收，用户拒绝则明确标注「未测试」并列出省略项。
2. **制品实检**：检查 ZIP 实际归档列表、`scan_bundle_security()` 结果与配置一致性（或隔离目录安装验证）；使用用户实际启动入口（双击 `OnlineTrader.exe`）验证配置可读，并另核 `runtime run` 与 `--runtime-pipe` 运维入口。
3. **交付记录**：写明版本号、候选 Git SHA、制品 `SHA-256` 与脱敏配置验证结果。任一检查失败则停止交付。
