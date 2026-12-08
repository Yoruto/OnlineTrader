---
name: occam-review
description: >-
  OnlineTrader Occam's Razor anti-overengineering and complexity-subtraction review skill.
  Use when designing new features or modules, reviewing code changes or commits/PRs,
  or auditing existing OnlineTrader modules for unnecessary abstractions, duplicate states,
  redundant data sources, speculative recovery flows, or scope creep — while preserving
  essential trading safety, order idempotency, concurrency, and broker-authority invariants.
  Supports explicit invocation ($occam-review, $occam-review 开发方案, $occam-review 提交,
  $occam-review 模块) and is recommended for architecture design, complex refactoring, or
  broad changes (small routine bug fixes do not require full execution).
---

# OnlineTrader Occam Skill（奥卡姆剃刀开发与代码审查）

**定位**：阻止 AI 在没有充分业务依据的情况下为 OnlineTrader 增加不必要的复杂度，并帮助识别现有系统中可以安全删除或简化的复杂度。它不是代码格式检查工具，也不是强制重构工具。

**核心原则**：在满足真实业务需求、正确性、可靠性和可维护性的前提下，优先选择复杂度最低的实现方案。不以代码行数、文件数量或类数量衡量简洁度。

> **权威边界**：本 Skill 仅定义任务工作流而非独立业务合同；[AGENTS.md](../../../AGENTS.md) 与 `docs/*.md` 权威文档优先于冲突条目。若发现文档与源码冲突，立即按 `CONFLICT / NEEDS_REVIEW` 报告。本 Skill 不引入运行时依赖，不擅自修改无关业务代码，未经明确授权不运行测试、不连接柜台、不执行打包发布。

---

## 参考资料（按需加载）

- [设计原则与禁止事项](./references/principles.md)：Occam's Razor、YAGNI、KISS、Practical DRY、Chesterton's Fence、Surgical Changes 及 10 项禁止事项与 7 项不可削减底线。
- [OnlineTrader 专属约束](./references/onlinetrader-rules.md)：权威数据源对照表、低概率异常边界、DSV 成熟方案优先、最少用户操作、跨日与人工持仓边界。
- [审查清单与报告模板](./references/review-checklist.md)：复杂度 6 问、A/B/C/D 分级、提交 Review 10 项检查表、统一报告模板与验收/评估指标。
- [OnlineTrader 历史案例库](./references/examples.md)：7 类项目真实减法与反过度设计对照样本。

---

## 触发方式与适用范围

- **显式调用**：
  - `$occam-review`：完整执行减法审查。
  - `$occam-review 开发方案`：进入**模式 A（开发前审查）**。
  - `$occam-review 提交`：进入**模式 C（提交 Review）**。
  - `$occam-review 模块`：进入**模式 D（存量架构减法审查）**。
- **自动推荐**：当任务涉及架构设计、复杂重构或跨模块大范围修改时，主动建议使用本 Skill；普通小型 Bug 修复不强制完整执行。

---

## 四种工作模式

### 模式 A：开发前审查
**触发场景**：新增功能、新增模块、架构调整、重构设计、Bug 修复方案设计。

**执行步骤**：
1. 明确实际业务需求。
2. 查找项目已有实现（先读相关源码与 `docs/*.md`）。
3. 确认权威数据源（见 [onlinetrader-rules.md](./references/onlinetrader-rules.md)）。
4. 确认现有模块是否能够直接完成需求。
5. 比较至少一个更简单的实现方向（**简单需求不强行提供多套方案**）。
6. 判断新增抽象与状态是否必要。
7. 输出推荐方案及其复杂度依据。

**必须输出**：真实问题、最简单可行方案、是否需要修改现有架构、是否存在过度设计、必须保留的复杂度、不建议增加的设计。

### 模式 B：代码修改审查
**触发场景**：修改已有代码、修复 Bug、新增功能、调整业务流程。

**执行步骤**：
1. 确认本次修改目标。
2. 对照修改前后的代码（如 `git diff`）。
3. 检查是否增加不必要的类、文件和接口。
4. 检查是否引入重复状态。
5. 检查是否增加重复数据源。
6. 检查是否扩大修改范围（Surgical Changes）。
7. 检查是否可以通过更少机制实现相同结果。
8. 确认简化没有破坏业务正确性与交易安全。

### 模式 C：提交 Review
**触发场景**：审查最新提交、分支合并、PR、重构结果。

按 [review-checklist.md](./references/review-checklist.md) 中的 **10 项检查表**（新增复杂度、新增状态、新增抽象、新增数据源、新增兼容层、新增恢复机制、新增配置、修改范围、删除逻辑、测试用例）逐项核对，并结合 `git log` 确认未破坏历史必要保护（Chesterton's Fence）。

### 模式 D：存量架构减法审查
**触发场景**：用户明确要求进行架构减法、检查过度设计、分析模块是否可删除或合并。

**执行步骤**：
1. 梳理模块真实职责。
2. 查找调用关系。
3. 查找实际运行路径。
4. 识别重复职责。
5. 识别没有实际使用的抽象。
6. 识别重复数据模型。
7. 识别不必要的状态和恢复流程。
8. 评估删除后的行为变化与风险。
9. 制定分阶段删除方案。

> **红线**：严禁仅凭代码外观判断某个模块没有价值；删除前必须完成 Chesterton's Fence 调查。

---

## 复杂度审查规则与分级

每发现一处可疑设计，必须先回答 **6 问**（完整说明见 [review-checklist.md](./references/review-checklist.md)）：
1. 这个设计解决什么具体问题？
2. 这个问题是否真实存在？
3. 有没有权威数据源或现有模块可以解决？
4. 如果删除它，会发生什么？
5. 是否存在更简单的实现？
6. 引入它带来的维护成本是否值得？

按证据归入四类：
- **A. 必要复杂度**：有明确业务需求或可靠性要求支撑 → **保留**。
- **B. 可简化复杂度**：设计有必要，但实现过重 → **建议简化**。
- **C. 无效复杂度**：无明确业务价值或与已有能力重复 → **建议删除**。
- **D. 证据不足**：暂时无法判断必要性 → **继续调查**（不直接删除，也不因不确定而新增更多保护逻辑）。

---

## 统一输出格式

所有审查必须使用 [review-checklist.md](./references/review-checklist.md) 中的统一报告结构：
1. **审查结论**：是否存在过度设计、是否存在可直接删除的复杂度、是否需要修改架构、是否存在真实业务风险。
2. **问题清单**：每项必须包含——文件及代码位置、当前实现、真实业务需求、当前设计的问题、更简单的实现、删除或简化后的影响、验证方式。
3. **优先级**：`P0`（已造成业务错误/交易安全问题/用户无法处理的故障） / `P1`（明显且有实际收益的简化机会） / `P2`（局部可读性与维护成本改善） / `P3`（纯粹风格偏好，不建议主动修改）。**严禁为了凑问题而强行给出 P1。**
4. **最终建议**：明确给出五选一——`保留，不需要修改` / `简化现有实现` / `删除不必要的设计` / `暂时不处理，等待真实需求` / `需要进一步调查`。

---

## 与现有 Review Skill 的协同关系

本 Skill **不取代** [trading-change-review](../trading-change-review/SKILL.md)，两者职责互补：

| Skill | 主要职责 |
| --- | --- |
| `trading-change-review` | 判断代码是否正确、是否存在交易安全风险与工程缺陷 |
| `occam-review` | 判断设计是否必要、是否存在更简单的实现 |

**推荐执行顺序**：
1. `trading-change-review`：先确认业务正确性与真实风险。
2. `occam-review`：再检查是否存在不必要的复杂度。
3. `trading-change-review`：最后确认简化后的实现没有引入新问题。

> 注意：不能因为 `occam-review` 判断某个设计复杂，就直接认定它是缺陷。

---

## 底线红线（摘要）

- **禁止为了简洁牺牲**：订单幂等、成交完整性、资金和持仓正确性、数据库事务、并发安全、真实异常恢复需求、柜台数据一致性。
- **禁止过度设计**：不因假设性扩展提前建插件/框架，不为理论异常无限加状态/恢复流程/配置/人工按钮，不引入第二套权威账本，不借修 Bug 顺手重构无关模块。详细清单见 [principles.md](./references/principles.md)。
