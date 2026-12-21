# AgentGEO 企业版开发方案

本分支只保留可协作开发的核心平台。旧研究引擎和实验材料仍在 `main` 分支，
本分支不导入它们，也不依赖实验目录里的数据。

## 1. 目标与边界

把企业实体在 AI 回答中的可见度做成一条可验证、可复核的闭环：

```
实体 / 事实 / 资产
  → 问集与测量
  → 证据解析
  → 诊断
  → 策略规划
  → 内容生成
  → 核验
  → 人工审批与发布登记
  → 复测
  → 配对分析
  → 保留 / 回滚决策
```

边界：

- 优化对象是**企业实体信息**（品牌、公司、产品、FAQ、第三方资料），不只是单页 HTML。
- 关键判断要可追溯到原答、引用、采样条件与版本哈希；不能把模型的一句话当成事实。
- 事实、资产版本、审批和发布是确定性状态，不交给模型自由决定。
- 模拟、固定响应或 `flow_only` 的流程验证不能当作真实可见度提升证据。
- 未经企业授权不对外发布；旧页面优化流程只作为参考和只读对照。

## 2. 当前核心模块

```text
geo_platform/
  core/           不可变任务、事实、版本、样本与预算契约
  llm/            ChatModel 协议、OpenAI-compatible 适配器、用量与预算台账
  agents/         诊断、策略规划、内容生成、核验、决策五类核心 Agent；
                  另有任务图、主 Agent、观测与回答器
  knowledge/      实体目录、事实、资产和权限契约
  measurement/    观测、检索、可见度、证据解析、配对分析与复测契约
  optimization/   页面 / 实体优化计划、执行、核验、复测与版本管理
  projects/       项目任务、审批、发布、状态机、存储与决策循环
  providers/      外部测量渠道适配器（当前有火山方舟 Responses API）
  entity_factory/ 实体画像、事实冲突检查、问集生成、审核 gate、评估规则
  tools/          11 个内容优化工具、工具注册表、ToolExecutor 与任务内模型覆盖
scripts/
  generate_question_set.py  显式参数的问题集生成 CLI
tests/unit/                 不依赖实验目录的核心单元测试
docs/development-plan.md    本文件
```

依赖约定：

- `geo_platform/core` 是底层契约层，不依赖其它业务子包，也不依赖旧引擎。
- `geo_platform` 不导入 `geo_agent`、`autogeo`、`attr_evaluator`、`optimizers`、
  `query_generator`、`scripts`、`experiments`、`tests`。
- 内容工具执行通过 `geo_platform.agents.tool_execution.ToolExecutorPort` 注入；
  默认实现是 `geo_platform.tools.executor.ToolExecutor`，不依赖旧引擎。旧研究
  代码中的其它工具适配器留在 `main` 分支，需要时可由调用方注入。
- 不用包级 `__init__.py` 的反向引用制造隐藏依赖；新增跨包调用应通过核心契约。

## 3. 核心 Agent 与确定性服务

### 五个核心 Agent

| Agent | 输入 → 输出 |
|---|---|
| 诊断 Agent | 指标、竞品证据、原答片段 → 按优先级排列的可验证假设 |
| 策略规划 Agent | 诊断假设、可用事实、资产与预算 → 行动计划 |
| 内容生成 Agent | 行动计划、批准事实、当前资产 → 候选补丁与变更依据 |
| 核验 Agent | 候选补丁、事实库、规则 → 通过 / 退回 / 人工复核 |
| 决策 Agent | 复测结果、基线、成本 → 保留 / 回滚 / 下一轮计划 |

### 确定性服务

项目配置、观测调度、证据解析、指标计算、配对分析、审批、版本绑定、发布登记、
回滚和报告由普通 Python 服务完成。它们必须可单元测试、可重放，不依赖模型波动。

模型调用统一经过 `geo_platform.llm`：

- `ChatModel` 协议提供 `invoke` / `ainvoke`；
- `BudgetTracker`、`BudgetLedger` 记录用量与预算；
- provider 适配器只负责渠道协议，不把渠道差异泄漏到 Agent 提示中；
- 结构化输出要经过 Pydantic 校验，不合法时返回明确错误。

## 4. 必须守住的业务约束

1. **只用批准事实**：每个候选补丁引用的事实必须来自已批准事实，且要有来源。
2. **版本绑定**：内容版本、事实版本和审批绑定到 `version_hash`；审批后改动要重审。
3. **禁止无依据的因果**：证据不足只能给调查任务或暂不行动，不能宣称平台排序原因。
4. **测量与效果分开**：真实联网原答、引用、搜索信号、用量要落档；无真实复测不宣称提升。
5. **开发 / 留出隔离**：留出题和逐题答案不进入开发侧视图、提示或内容生成输入。
6. **失败可见**：失败、缺失、未命中分别记录，不用“默认没命中”污染分母。
7. **密钥不入库**：不提交 `API keys`、`.env` 或含凭据的日志。

## 5. 开发与验证

运行环境：Python 3.12（仓库内的 `.venv`），依赖见 `requirements.txt`（仅保留
`pydantic`、`beautifulsoup4`、`openai`、`langchain-core` 核心运行依赖）。

当前核心测试：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest \
  tests.unit.test_core_models \
  tests.unit.test_llm \
  tests.unit.test_entity_contracts \
  tests.unit.test_dependency_direction \
  tests.unit.test_strategy_planning_agent \
  tests.unit.test_decision_agent -q
```

新增测试的模块名与用例名应描述功能或契约，不使用里程碑号、工单号。
新增代码要通过依赖方向测试；不要为了复用旧实现把旧研究栈重新导入核心包。
需要外部模型、联网渠道或真实企业数据时，先写清输入、授权边界和预算，再由调用方注入，
不要硬编码本地用户目录、实验路径或 API key 文件位置。

## 6. 当前状态与下一步

已完成的核心能力：不可变契约、五类核心 Agent 的接口与实现、任务图与预算台账、
内容优化工具与执行器、证据解析与可见度测量、页面 / 实体版本管理、审批与模拟发布、
实体画像与问集工厂、火山方舟真实联网测量适配器。

仍需补齐或验证：

- 其余旧研究栈能力若仍需使用，包成 `ToolExecutorPort` 适配器放在集成层，
  不要直接把 `geo_agent` 导入 `geo_platform`；
- 接入更多观测渠道，做不同渠道之间的可比性校验；
- 把固定响应 / `flow_only` 的流程验证替换为真实模型复测，并保留真实效果证据；
- 补齐对外 API、持久化存储与工人流程（当前为本地核心库，不是完整部署形态）。

任何“优化有效”的结论都要能回溯到原始回答、引用、解析版本、共同有效样本和统计区间；
仅有工程闭环通过、测试通过或引用命中，不足以宣称业务效果。
