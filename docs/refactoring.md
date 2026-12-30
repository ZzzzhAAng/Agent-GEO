# P1 前重构验收记录

基线为 P0-18 完成时的 196 项测试，使用 Python 3.12。每个阶段均在仓库根目录运行 `python -m unittest discover -s tests -t .`。仅使用本地模拟数据，不访问真实平台。

## R01 测试分组

196 项通过。迁移前后的测试方法名及方法体 AST 逐一相同。实体、资产、模型、回答样本和项目环境统一由 `tests/fixtures/` 提供。自然观测与干预的端到端测试分别发现。基线版本另用固定样本生成已审批任务，用于迁移后复查。

## R02 依赖方向

199 项通过。架构测试遍历模块、包入口和函数内部的绝对及相对导入，识别仅供类型检查的分支，检查跨包方向和模块环。新增用例禁止测试文件间引用。

初始双向依赖包括角色调用优化服务时由页面协调器、行动执行器及整组核验器回引角色（R03、R04），以及正文渲染和事实绑定相互引用（R09）。自然样本仍依赖 Ark 解析（R08）。按模块对列出例外，删除导入时必须一并移除例外。

## R03 单页与企业入口

203 项通过。页面契约、Master、评估、协调与版本管理归入 `agentgeo.page`。冷启动企业入口不加载页面包。旧路径与新路径的对象一致，单页仍允许在已引用时停止，企业已引用但否认真实能力的样本继续诊断并进入复测。已删除四条页面依赖例外。

## R04 角色与优化服务

207 项通过。五个角色和四类适配器按职责归档。生成与核验角色注入模型实现，执行与核验服务只使用协议。模型编辑器及自定义处理器均受当前公开版本和依据授权约束。语义结论、敏感声明检查可独立导入，冷启动服务不加载角色包。删除全部角色反向依赖例外，架构测试也解析按需加载的旧导出名。

## R05 规划和分项执行

213 项通过。规划拆出风险排序和预算裁剪，执行器共用依赖、授权、事实与预算检查。独立测试编辑版本链、FAQ 首版、未发送的补证和纠错、四类行动缺事实和零额度。直接补丁原用量不再被本地规则计数覆盖，超限时保留失败用量且不生成候选。独立执行时也记录实际本地轮次和工具数。

## R06 整组核验

219 项通过。资产和模型授权、事实及限定条件、版本和链接、跨来源冲突各有独立入口。首次核验与恢复审批、发布、复测复用同一组确定性检查。补丁正文与版本哈希不符、未完成语义核验、凭据关联错误或送审范围不符时禁止放行。通过与退回均保留原有快照和凭据格式。

## R07 企业编排与恢复

230 项通过，覆盖基线的全部 196 项。企业 Master 负责阶段推进、授权、预算与停止。派发器使用独立上下文，分别记录每次尝试的任务引用、产物和用量。基线、干预、审核、发布、复测、决策拆为六个工作流。复测准入归企业编排，采样、判分和配对比较归测量服务。

- [阶段恢复测试](../tests/unit/orchestration/test_workflow_recovery.py)在样本入库后、抽取派发前模拟中断。自然基线、自然后续批次和沙箱样本均从原记录继续，已登记的采集用量只计算一次。退稿后暂停、恢复只运行第二次修订。已派发且无结果的调用停止等待核账。
- [历史任务测试](../tests/regression/test_legacy_approval_recovery.py)读取重构前用固定测试数据生成的[已审批任务](../tests/fixtures/approved_task_pre_r01.json)，检查实体范围、两个快照指纹、核验凭据和审批版本。重开存储后重复发布、留出复测和回滚，最终用量仍为 1 轮、1 次工具、12 次模拟调用和 120 个 token。篡改待发布补丁会被拒绝。
- [单步派发测试](../tests/unit/orchestration/test_agent_dispatcher.py)验证任务范围、决策输入、产物命名、重复派发与旧导入。产品任务格式导出和问集命令帮助均可离线运行。

R07 结束时，[依赖测试](../tests/architecture/test_dependency_direction.py)还保留两项例外。R08 和 R09 已分别移除观测对 Ark 解析的依赖和事实绑定对检索模块的回引。

## R08 跨渠道观测

以 R07 的 230 项为起点，235 项通过。[通用样本](../agentgeo/measurement/contracts.py)保存原有字段和序列化顺序，[采样模块](../agentgeo/measurement/sampling/)处理批次、时间、去重与费用。回答和解析进入证据包。企业入口与通用判分均可在未加载方舟模块时运行。

[渠道协议](../agentgeo/providers/base.py)约定能力、模型可见性预检及标准化。方舟只在显式请求预检时查询模型，未配置客户端或查询失败会返回未知。预检不替代任务的渠道核验。[回放测试](../tests/unit/measurement/test_channel_sampling_and_replay.py)覆盖多段引用位置、搜索次数、原始指纹、令牌、历史格式和另一模拟渠道的判分。旧版样本实例方法由兼容入口转发给方舟适配器。未发起真实平台请求。

## R09 知识、问集和指标

243 项通过。[知识包](../agentgeo/knowledge/)统一管理档案、实体、关系、资产、权限、事实、快照与任务。[问集包](../agentgeo/question_bank/)提供规则和模型出题、校验与审核。旧 `entity_factory` 只做转发，旧格式文件通过相对链接指向同一份 JSON Schema。

- 用与 R07 相同的模拟输入分别生成档案、候选、审核队列、审核结果、快照、语料、检索排名、采样记录和任务。文件逐字节一致，产品接入 Schema 不变。[问集回归](../tests/unit/question_bank/test_question_set_review.py)验证审核摘要和旧格式路径。
- [自然指标](../agentgeo/measurement/metrics/natural.py)和独立复测按冻结目录判定产品与版本。公司、兄弟产品及仅有通用版本名的反例保留独立验证。画像初筛与正式验收分离。
- 正文提取由 [evidence/text.py](../agentgeo/measurement/evidence/text.py) 统一提供，检索和绑定互不回引。依赖检查已移除最后一项待迁移例外。[边界测试](../tests/architecture/test_service_boundaries.py)检查旧名称和企业入口的实际加载范围。

## R10 运行数据、文档与兼容入口

246 项通过。补齐[架构说明](architecture.md)、[任务工作流](workflow.md)和[数据契约](data-contracts.md)。运行了 README 中的本地出题、人工审核、自然观测导入和复测判分示例，另行验证采样配置、权限片段与方舟离线回放。

[命令行回归](../tests/integration/test_product_and_question_cli.py)覆盖接入格式导出、仅校验、创建草稿、无密钥预演，以及新旧审核命令。审核队列的默认提示改用实际可执行的模块名。新旧命令读取同一份候选和审核决定时，批准文件逐字节一致。

项目根目录的 `reports/` 和 `local-tasks/` 已加入 Git 忽略规则，预算台账的 SQLite 文件也默认忽略。原有运行数据保留在本地。企业流程仍使用 [projects/store.py](../agentgeo/projects/store.py)。百炼、智谱、多存储后端和真实渠道收益验证属于后续工作。

## R11 复测与决策的有效配对

248 项通过。企业任务从冻结计划传入回答模型和指定的判分版本，复测摘要及决策重算共用[配对规则](../agentgeo/measurement/metrics/eligibility.py)。模型或实际判分版本整体替换时，两处均由 6 对降为 0 对，原始观测和失效原因仍留在受限产物中。企业摘要要求完整覆盖，独立实验保留可配置的覆盖门槛。

[回放测试](../tests/integration/test_entity_verification_and_retest.py)还覆盖旧记录未标记失效的情况。题文、意图、版本或人工复核状态变化只排除受影响的配对。意图摘要按题展示，正式决策仍按语义簇汇总并检查区间与保护指标。

## R12 问集用量与费用

253 项通过。命令行负责指定凭证和产物路径，模型配置归入 [llm](../agentgeo/llm/deepseek.py)，出题与[清单导出](../agentgeo/question_bank/artifacts.py)分开。清单和模型调用共用 `TokenPricing`，旧问集模块仍可导入原有函数。

[离线测试](../tests/unit/question_bank/test_question_generation_costs.py)覆盖无用量、仅报告总数、缺少输出、明确零用量、失败后重试、未知模型及返回模型不匹配。缺失费用显示为 `null` 并记录原因。模型单价沿用仓库配置，未访问供应商或读取实际凭证。

## R13 独立复测执行

259 项通过。[语料模块](../agentgeo/measurement/retest/corpus.py)重建两组语料，复查回答器与外部判分器授权，和整组核验共用索引摘要。[采样模块](../agentgeo/measurement/retest/sampling.py)管理交错顺序、请求标识、台账和重试。[判分模块](../agentgeo/measurement/retest/judge.py)绑定引用、核实提及并保留判分失败。执行器控制停止与汇总。

对照 R12 在相同输入下的正常复测、无效引用后重试、连续失败三组结果，完整 JSON 指纹逐一相同。[复测测试](../tests/unit/measurement/test_paired_retest.py)还覆盖预算在重试中耗尽、无可见变化和判分异常，原有的模型权限、历史审批与恢复回归均通过。

## R14 确定性缺口诊断

265 项通过。[统一入口](../agentgeo/measurement/diagnosis/gaps.py)核对冻结输入并汇总结果。缺口契约、证据与 ID 构造、产品提及和竞品、事实断言与来源冲突、检索与截断归因各自独立。一个事实的证据定位结果供冲突与遗漏判断共同使用。

与 R13 对照，15 组固定诊断输入的完整结果指纹一致。[回归用例](../tests/unit/measurement/test_entity_gap_diagnosis.py)核对缺口 ID、证据顺序、可行动标记和新旧导出。自然观察不推断检索缺口，测量失败、低置信断言和推荐线索不能直接授权改稿。

## R15 候选准入与发布历史

271 项通过。送审、恢复及独立复测共用[候选校验](../agentgeo/optimization/verification/admission.py)，复查授权、任务、计划、执行批次、双快照指纹及补丁版本链。送审不再调用复测执行器。原有 `EntityRetestRunner.validate_admission` 入口和复测错误类型保留。

[发布历史](../agentgeo/projects/release_store.py)和任务文件复用本地文件锁、同步写入及原子替换。[存储测试](../tests/unit/projects/test_release_store.py)验证旧路径和 JSON 格式、按项目和实体隔离、探测中断后重启与回滚、损坏历史拒绝覆盖。旧审批任务仍可恢复、发布和复测。

## R16 项目检查点与预算管理

279 项通过。项目服务在任务锁内读取、校验和保存档案。Master 通过 `commit_checkpoint` 提交阶段结果，派发与结算共用[剩余额度计算](../agentgeo/projects/accounting.py)。检查点及预算修订复用[审计事件构造](../agentgeo/projects/audit.py)，保留原有任务文件、状态值和事件 ID 规则。

[检查点测试](../tests/unit/projects/test_task_checkpoints.py)用两个存储实例同时提交同一派发，只有一笔用量和一份产物写入。另验证暂停与恢复、取消后只记账、超额隔离、过期序号与禁止覆盖。[预算测试](../tests/unit/projects/test_project_budget_accounting.py)覆盖旧计划哈希、批准后冻结、未核实字段、各项额度恰好用完及超限。

## R17 企业与旧单页派发

285 项通过。[单步执行器](../agentgeo/orchestration/task_executor.py)共用上下文、时限、预算和产物检查。[企业装配](../agentgeo/orchestration/dispatcher.py)和[实体输入](../agentgeo/orchestration/entity_dispatch.py)独立于[旧单页适配器](../agentgeo/orchestration/page_dispatch.py)。三个导入入口共用同一个执行器。声明为 `entity-v1` 却没有目标实体的任务不能进入单页路径。

[独立进程](../tests/architecture/test_page_boundary.py)执行实体核验后仍未加载单页适配器和页面包。另验证实体诊断与生成拒绝越界事实，旧任务图保留诊断依据、编辑工具授权、核验和候选两个输出、父版本与留出题限制。

## R18 优化子包依赖与按需加载

297 项通过。执行和核验共用[候选授权](../agentgeo/optimization/candidate_access.py)，原 `verification/permission_checks` 只转发。单页和整组核验共用 `core.VerificationDecision`。企业 Master 按阶段导入工作流，派发器只装配当前角色。按需导出和旧别名均纳入[依赖检查](../tests/architecture/test_dependency_direction.py)。

以下为同一 Python 3.12 环境中，逐入口启动新进程后 `sys.modules` 内以 `agentgeo.` 开头的模块数。[回归测试](../tests/architecture/test_lazy_exports.py)直接检查不应加载的模块，允许正常调整文件数量。

| 单独导入的模块 | R17 | R18 |
|---|---:|---:|
| `question_bank.contracts` | 18 | 5 |
| `measurement.contracts` | 62 | 13 |
| `providers.base` | 65 | 15 |
| `optimization.execution.contracts` | 83 | 17 |
| `agents.contracts` | 114 | 5 |
| `orchestration.scope` | 140 | 35 |
| `agents.task_graph` | 141 | 13 |
| `orchestration.master` | 140 | 70 |

对照 R15 的验收结果，原有 452 个包导出名均可解析。任务、实体范围、产品接入、执行结果、整组核验、核验结论、观测样本与单页结果的 JSON Schema 一致。旧审批档案中的原答重跑诊断后与存档结果一致。

分别用 0～5 六个 Python 哈希种子读取历史审批任务。同一种子下新旧版本的任务和实体范围结果一致。跨种子重新序列化实体范围时，两版均可能改变 `allowed_actions` 集合的顺序。原始档案未变，恢复时继续按存档原文核对指纹。
