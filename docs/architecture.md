# 模块边界与依赖方向

企业任务由 [EnterpriseMasterAgent](../agentgeo/orchestration/master.py) 按任务 ID 加载。每轮冻结一个产品、一份问集版本和一个渠道。一个产品可以关联多份官网、帮助文档和第三方资料。页面被引用后，实体任务仍会检查回答中的主体、事实和限定条件。

## 修改代码时从哪里入手

| 需要调整的行为 | 负责模块 | 边界 |
|---|---|---|
| 档案导入、实体关系、版本归属 | [knowledge](../agentgeo/knowledge/) | 目录保存稳定 ID，消歧由 [resolution](../agentgeo/knowledge/resolution.py) 统一处理 |
| 资料和模型可见范围 | [permissions](../agentgeo/knowledge/permissions.py) | 冻结快照保留历史，模型只接收允许处理的当前版本与事实 |
| 出题、配额、分组、人工审核 | [question_bank](../agentgeo/question_bank/) | 规则与模型各自生成候选，审核使用同一套校验与摘要。[清单导出](../agentgeo/question_bank/artifacts.py)和模型调用共用 [TokenPricing](../agentgeo/llm/base.py) |
| 采集平台响应 | [providers](../agentgeo/providers/) | 适配器把原始响应转换成[通用观测](../agentgeo/measurement/contracts.py)，由采集方保管原始档案 |
| 窗口、去重、计费、证据和判分 | [measurement](../agentgeo/measurement/) | 正式指标使用[注册口径](../agentgeo/measurement/metrics/policy.py)。旧画像启发式规则单独用于初筛和回放 |
| 确定性缺口诊断 | [diagnosis](../agentgeo/measurement/diagnosis/) | 产品、事实和检索各自归因，共用证据与缺口 ID 构造。仅沙箱可以归因到检索遗漏或截断 |
| 规划、隔离生成、独立核验 | [optimization](../agentgeo/optimization/) | 生成器与语义核验器由调用方注入。服务可以脱离业务角色运行 |
| 诊断、策略、优化、核验、决策 | [agents](../agentgeo/agents/) | 五个角色使用 [adapters](../agentgeo/agents/adapters/) 封装模型调用。注册工具仍需获得任务授权 |
| 阶段控制、派发和恢复 | [orchestration](../agentgeo/orchestration/) | Master 保留预算、授权和停止控制。单步派发器只收集产物和用量 |
| 任务状态、审批和发布凭据 | [项目服务](../agentgeo/projects/service.py) | [检查点](../agentgeo/projects/checkpoint.py)核对序号并处理派发中的控制指令。[预算核算](../agentgeo/projects/accounting.py)计算派发余额和结算结果 |
| 任务和发布历史持久化 | [本地文件存储](../agentgeo/projects/store.py) | 使用本机 POSIX 文件锁及原子替换。[沙箱发布历史](../agentgeo/projects/release_store.py)按项目和实体隔离 |
| 单页实验 | [page](../agentgeo/page/) | 独立使用页面评估、提前停止、版本选优及配对统计 |

## 单步派发

[企业派发器](../agentgeo/orchestration/dispatcher.py)按冻结范围装配本次需要的角色并收集阶段产物。[单步执行器](../agentgeo/orchestration/task_executor.py)检查上下文、尝试号、截止时间和用量，统一处理决策输入与输出。其余角色按任务范围进入各自的适配器。

- [实体派发](../agentgeo/orchestration/entity_dispatch.py)使用开发任务、获准事实与行动。实体核验只写入整组结论。
- [旧单页派发](../agentgeo/orchestration/page_dispatch.py)在无实体 ID 的旧任务首次使用时加载。它保留旧任务图约定的输入、工具授权及核验后的两个返回值。独立的 [页面 Master](../agentgeo/page/master.py) 仍负责单页实验和提前停止。

## 企业任务的检查点

Master 从冻结范围取得实体预算，用项目与实体限额的交集控制派发。完成后调用 `ProjectTaskService.commit_checkpoint`，在任务锁内重读最新档案、校验序号、结算用量并写入[审计事件](../agentgeo/projects/audit.py)。阶段实现通过工作流上下文提交结果。

发生并发写入时，仅允许已登记的派发跨过暂停、恢复或取消指令提交一次。暂停期间完成的可恢复阶段会更新恢复位置。取消后只登记用量。超额结果仅保留在 `restricted/audit/` 下，不能进入下一步。

## 两条采样路径

自然观测从渠道留存的开发题原答进入 [sampling](../agentgeo/measurement/sampling/)，经 [evidence](../agentgeo/measurement/evidence/) 绑定引文与断言，再由 [natural](../agentgeo/measurement/metrics/natural.py) 汇总。每条样本保留采集身份。自然流程不会用本地语料模拟平台检索。

送审和[复测工作流](../agentgeo/orchestration/workflows/retest.py)都使用[候选准入](../agentgeo/optimization/verification/admission.py)核对任务、执行记录、整组核验凭据和两份快照。人工审批及发布生效检查仍由各自的工作流负责。

沙箱复测按相同配置[冻结两组语料](../agentgeo/measurement/retest/corpus.py)，核对回答器和判分器的授权，再[交错采样](../agentgeo/measurement/retest/sampling.py)。[检索](../agentgeo/measurement/retrieval/)与事实绑定共用[正文提取](../agentgeo/measurement/evidence/text.py)，避免字符位置偏移。留出复测和决策重算使用相同的[配对规则](../agentgeo/measurement/metrics/eligibility.py)。决策角色只接收[汇总输入](../agentgeo/orchestration/workflows/decision.py)。

## 优化服务的依赖方向

规划定义行动及其约束。执行读取规划契约，核验读取规划和执行契约。执行和核验共用[候选授权与模型视图](../agentgeo/optimization/candidate_access.py)，按原任务重新核对编辑、事实、模型和发布权限。该模块只在类型检查时引用执行结果。单页和整组语义核验共用[核验结论](../agentgeo/core/models.py)。

## 按需导入

业务包通过 [`_package_exports`](../agentgeo/__init__.py) 声明公开名及兼容别名。`dir()` 可以查看名称，首次访问具体名称时才加载并缓存实现。使用明确的导入名可以保留这种隔离，通配导入会解析全部公开名。

### 编辑工具的装配

企业任务把 `edit_tool` 随运行范围冻结。[工具选择规则](../agentgeo/optimization/planning/tool_selection.py)依据已确认缺口、项目与任务授权选取每项行动的编辑器。行动合并和预算裁剪在执行前完成，模型只可调整合格行动的优先顺序。每项补丁独立核对其直接基版，整组候选还要通过跨来源检查。

[执行层](../agentgeo/optimization/execution/edit_asset.py)负责读取获准依据，按需调用 [facts](../agentgeo/tools/facts/) 下的纯变换和[摘要定位](../agentgeo/tools/html/summary.py)。这些纯变换不取得任务对象、模型或预算。注册表只管理模型工具。单页语义改写由[结构检查](../agentgeo/tools/structure/validation.py)限制为排版变化。

[离线对照](tool-evaluation.md)单独运行。编排模块只用开发任务生成候选，评分模块在所有候选冻结后读取留出题。它不发放发布凭据。

[`ToolExecutor()`](../agentgeo/tools/executor.py) 与批量执行器默认装配三个[单页模型工具](../agentgeo/core/protocols.py)。实体融入、摘要前置可供企业行动复用，结构优化仅供单页使用。要隔离页面噪声，从 [tools.registry](../agentgeo/tools/registry.py) 导入并传入 `registry=preprocessing_registry`。自定义工具使用独立的 `ToolRegistry()`。调用方注入正文、上下文和前次修改。

[单页诊断](../agentgeo/agents/diagnosis.py)在 `key_deficiency` 中说明用户关心的属性、版本和条件。策略和直接编辑都按[诊断与授权的交集](../agentgeo/agents/contracts.py)选择工具。表达缺口需绑定批准事实，纯排版不得接收待写入事实。旧任务的读取与执行边界见[单页工具协议](data-contracts.md#单页工具协议)。

[结构消融](../agentgeo/page/structure_study.py)复用企业工具对照的[离线响应](../agentgeo/llm/replay.py)、可见正文、分块、检索和抽取逻辑。[独立评分](../agentgeo/measurement/metrics/structure_study.py)在编辑完成后逐题检查限定条件是否仍能完整抽取。实验不修改企业授权或资产。

[依赖检查](../tests/architecture/test_dependency_direction.py)将实际使用的按需导出追踪到实现模块，检查子包方向、局部导入和循环依赖。[独立进程测试](../tests/architecture/test_lazy_exports.py)覆盖渠道协议、业务契约、旧任务图、企业入口和单步角色的加载范围。

## 扩展与验证

接入新渠道时实现 [ChannelAdapter](../agentgeo/providers/base.py)。`capabilities` 声明联网策略、引文位置和回放能力，`probe` 报告模型可见性，`normalize` 接收采集元数据和已留存的原始对象。实际模型、账号、地域、会话及联网行为还需在目标渠道单独确认。内部出题、改稿和抽取使用 [llm](../agentgeo/llm/) 的配置与预算。

生产代码使用新路径。旧导入由转发文件或按需导出保留。

```bash
python -m unittest discover -s tests/architecture -t .
python -m unittest tests.unit.measurement.test_channel_sampling_and_replay
```

操作顺序见[任务工作流](workflow.md)，旧路径与字段兼容见[数据契约](data-contracts.md)。
