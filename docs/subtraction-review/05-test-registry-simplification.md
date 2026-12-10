# 实施方案：简化 QA Test Registry 与 Manifest

## 1. 目标

降低测试资产的人工维护成本，但不减少测试覆盖、不弱化 ReleaseGate、不删除核心 QA 工具。

本工作包只针对测试注册、清单和风险分类维护方式，不重写 FakeBroker、E2E、DSV Parity、场景引擎或 Mutation Testing。

## 2. 当前问题与重要澄清

当前 QA 具有 AST 静态测试发现和 Manifest 完整性检查。Manifest 中包含大量用例 ID 和模块级元数据；新增、删除测试方法后，需要刷新清单。

风险标签中存在大量 UNTRIAGED。

必须澄清：

- UNTRIAGED 表示风险标签尚未人工分类。
- 它不表示测试没有运行。
- FullOffline / ReleaseGate 的测试选择与风险标签不是同一概念。
- 不得把 UNTRIAGED 数量作为删除测试或降低门禁的理由。

真正要解决的问题是：**新增一个普通测试方法，不应要求开发者手工维护一份数千行的重复测试 ID 清单或完成无实际选择作用的风险标签分类。**

## 3. 保留的能力

以下能力必须保留：

1. AST 静态发现 unittest TestCase 和 test 方法。
2. 不导入测试模块即可完成基础注册检查，避免检查阶段连接 SDK 或启动产品代码。
3. 检查重复测试 ID、失效模块、语法错误和必要模块策略缺失。
4. FullOffline 选择全部已发现离线单元测试。
5. ReleaseGate 继续执行全部注册离线测试及既定 E2E 场景。
6. Affected 在依赖映射未得到独立验证前继续 fail-closed 到 FullOffline。
7. 测试结果、候选 commit/tree 身份和测试资产哈希等证据机制继续保留。

不得为了简化 Manifest 而减少 ReleaseGate 当前实际选择的测试或 E2E 场景。

## 4. 建议的 MVP 目标模型

### 4.1 测试方法 ID 自动发现

优先让 AST 每次运行时生成模块内测试方法 ID。Manifest 不再重复保存每个普通测试方法的完整 ID 列表。

Manifest 主要保留模块级执行策略，例如：

- tier
- domains
- profiles
- platform
- broker_mode
- legacy
- requirements
- timeout_seconds

如确实存在少量特殊测试的 platform 或 requirements 差异，可保留必要的 case_overrides；不得为了少数例外重新恢复全量人工用例清单。

### 4.2 新测试方法的默认行为

新增测试方法应自动纳入其模块对应的测试选择策略。

- 新增到已有模块：AST 自动发现，不需要手动刷新测试 ID。
- 新增模块：采用保守默认策略，至少进入 FullOffline；需要专门 profile、平台或外部依赖要求时再补模块级元数据。
- 删除或重命名测试：AST 发现结果变化后，不应留下静默失效的测试 ID。
- 动态 load_tests 等无法静态发现的情况必须显式报错，不允许假装覆盖完整。

### 4.3 风险标签

- risk 不再是每个模块必须人工完成的阻断字段。
- UNTRIAGED 不再要求开发者为解除 ReleaseGate 阻断而批量人工分类。
- risk 可以暂时保留为可选、非阻断说明字段，以兼容历史报告。
- 不得根据 risk 标签减少 FullOffline 或 ReleaseGate 的测试选择。
- 如未来有明确风险分层执行需求，再单独设计，不在本 PR 恢复大规模人工维护体系。

## 5. 必须保留的测试选择合同

| Profile | 目标合同 |
|---|---|
| Unit | 选择现有 T1 单元测试范围 |
| FullOffline | 选择全部静态发现的离线测试 |
| Affected | 当前依赖映射未证明前，继续完整回退 FullOffline |
| ReleaseGate | 全部离线测试 + 既定 E2E 场景 |
| DesktopE2E / TradingE2E / FaultE2E 等 | 保留现有场景集合和执行隔离 |

本 PR 不允许顺手改变 profile 的业务含义、场景集合、超时策略或运行隔离方式。

## 6. 实施步骤

1. 在修改前记录当前 FullOffline 和 ReleaseGate 的完整测试 ID 清单、数量、模块数和 E2E 场景清单。
2. 审计 test_registry.py 对 Manifest 每个字段的实际读取位置。
3. 审计 test_runner.py 的选择、执行、证据输出和 profile 逻辑。
4. 设计只保存必要模块策略的 Manifest 目标结构。
5. 将普通测试方法 ID 改为 AST 动态发现；保留少量必要例外覆盖。
6. 将风险标签改为可选非阻断信息，不再要求全量人工 triage。
7. 调整 registry 验证：验证发现结果、模块策略、重复/失效条目和静态约束。
8. 调整 runner：按发现结果和模块策略构造测试记录。
9. 更新相关测试和文档，删除不再需要的 refresh 操作说明。
10. 对比修改前后的 FullOffline / ReleaseGate 测试 ID，证明没有漏跑或意外缩减。

## 7. 验收标准

- 新增一个 test 方法后，AST 能自动发现并纳入对应 profile，无需手动刷新完整用例清单。
- 新增模块在没有特殊配置时仍进入 FullOffline。
- 重复测试 ID、语法错误、无法静态发现的动态加载仍会被明确报告。
- FullOffline 的测试集合不小于修改前的完整集合，新增测试必须自动进入。
- ReleaseGate 的离线测试和 E2E 场景数量及 ID 不得意外减少。
- Affected 仍然 fail-closed 到 FullOffline，直到依赖映射另行证明。
- risk/UNTRIAGED 不再成为普通新增测试的人工阻断项。
- 证据输出仍能标识候选版本、测试资产和执行结果。
- 不删除 FakeBroker、Parity、DesktopE2E、随机场景、Shrinker 或 Mutation Testing。
- 不因本 PR 将原有长期测试改为跳过或降低 profile。

## 8. 禁止事项

- 不删除测试以降低 Manifest 规模。
- 不将 FullOffline 改成抽样执行。
- 不把 ReleaseGate 改成只运行 T1 或风险标签已分类的测试。
- 不移除 AST 静态发现。
- 不删除 E2E 场景清单。
- 不把 Mutation Testing 和随机压力测试强行塞进每次普通 PR。
- 不重新引入一个更复杂的通用测试元数据框架。

## 9. 回滚条件

如果简化后无法证明 ReleaseGate 与 FullOffline 没有漏测，或者新测试方法不能自动纳入对应 profile，应暂停合并并恢复原注册机制。宁可暂时保留人工 refresh，也不能牺牲测试完整性。
