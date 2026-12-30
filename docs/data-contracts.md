# 数据契约与历史兼容

## 产品、问集与任务

| 对象 | 用途与校验 |
|---|---|
| [EntityProfile](../agentgeo/knowledge/profile.py) | 产品档案包含稳定 ID、名称、公司、公开或内部事实、竞品和来源。[档案格式](../agentgeo/knowledge/entity_profile_schema.json)只描述档案本身 |
| [QuestionSetCandidate](../agentgeo/question_bank/contracts.py) | 入库时核对题数、意图、分组和题号。审核后核对 `profile_digest`、`questions_digest`、审核人与时间。改题或变更档案后须重新审核 |
| [ProductIntake](../agentgeo/orchestration/intake.py) | 把已审核问集、证据、资产、关系、渠道和预算装配为完整任务。用 `python scripts/create_product_task.py --schema` 导出接入格式 |
| [KnowledgeSnapshot](../agentgeo/knowledge/snapshot.py) | 保留事实修订、来源版本和资产历史。优化视图仅选择基准日有效且审核通过的公开事实。模型视图按处理器标识再裁剪 |
| [EntityRunScope](../agentgeo/orchestration/scope.py) | 实体任务只携带开发题。独立评估从冻结计划构造留出视图。原始范围 JSON 对应计划上的 `entity_scope_sha256` |
| [TaskDocument](../agentgeo/projects/contracts.py) | `task` 存状态和用量，`events` 按顺序记录操作，`artifacts` 存原始序列化产物。内部 JSON 字符串应保持原样，避免改变历史指纹 |

核对实体范围指纹时直接使用 `document.artifacts["scope"]`。其中的 `allowed_actions` 在内存中是集合，不同进程重新序列化时可能改变排列顺序。[EntityRunScope.load](../agentgeo/orchestration/scope.py) 先核对原始字符串的摘要，再解析实体范围。

### 事实与原文

档案使用 `EntityProfile`，可用 `validate_entity_profile_document` 校验标准结构。旧的企业专用加载入口已移除，调用方需明确提供 `profile_version`。

同一产品、属性、版本和条件下，[证据校验](../agentgeo/measurement/evidence/fact_binding.py)比较有效期重叠的批准值。已登记的[单位](../agentgeo/core/protocols.py)可以合写或单独填写，其他单位使用独立的 `unit` 字段。`30天` 与数值 `30.0` 加单位 `天` 等价。单位不同须复核，系统不自动换算。

摘录应保留完整断言。核验时同时检查可见原句中的适用条件、例外和否认。多个位置出现同一摘录时，每处均需支持该事实。原答中的断言按其实际字符区间复核。

### 问集生成清单

[清单](../agentgeo/question_bank/artifacts.py)汇总所有出题尝试，含未通过问集校验的回答。输入、输出及总量逐列核算，缺少任意一次的相应用量时该列为 `null`。仅有总量时保留 `total_tokens`，不能推算输入和输出费用。

`cost_status` 为 `estimated` 时，`estimated_cost_cny` 是十进制字符串，已确认输入输出均为零时可为 `"0"`。用量不全、缺少价格、实际模型与指定模型不同分别标记 `usage_incomplete`、`unpriced`、`model_mismatch`，费用为 `null`。清单的 `valid` 仅表示候选通过格式和内容校验。

## 编辑工具与行动授权

- [可见性规则](../agentgeo/core/html_visibility.py)排除 HTML 注释、文档头、脚本、样式、模板、`noscript`、`hidden` 和 `aria-hidden="true"` 子树。编辑与核验使用静态 HTML，不执行脚本或计算浏览器样式。
- 固定工具模式沿用 `edit_tool`。默认仍为 `approved_fact_insertion`。旧任务未声明工具集合时按原单项许可回读。显式空集合表示拒绝编辑。
- 选择 `edit_tool="auto"` 需要项目和任务各自的 `allowed_edit_tools`。通过 `ProductIntake` 录入时对应 `project_edit_tools`、`allowed_edit_tools`。工具许可不替代行动、资产、模型或发布权限。
- [行动计划](../agentgeo/optimization/planning/contracts.py)的 `edit_tool` 只用于编辑已有资产。每个行动单独保存 `budget_cap`。规划事件记录 `action_plan_sha256`，重启后核对执行记录和冻结行动。无工具、额度或有效依据的行动不能改选其他工具后继续执行。
- [证据关联](../agentgeo/measurement/evidence/public_links.py)核对批准事实、证据资产和当前版本、发布时间、可见摘录、同源权限和原始 URL。没有授权的有效来源时不生成替代 URL。引用的是快照登记的发布状态，不包含实时联网可达性检查。
- 沙箱的 `excerpts` 按可见正文字数保存值区间、命中可见边界、问题与事实 ID、资产版本和指纹。只有可还原的独立批准原句能用于本地前置。自然观测不推断平台的检索截断。

## 单页工具协议

[单页任务](../agentgeo/core/models.py)默认采用 `m0.2-v2`，新建任务的 `allowed_tools`、行动的 `selected_tool` 和模型决策的 `tool_name` 只接受 `entity_injection`、`bluf_optimization`、`structure_optimization`。前两项使用诊断指定的公开批准事实，结构调整的 `fact_ids` 为空。

| 旧输入 | 读取和执行规则 |
|---|---|
| 声明 `m0.2-v1` 的任务 | 读取时保留原授权。`task.for_execution()` 返回仅含仍可用权限的执行副本。只授权已退役工具时在评估和模型调用前停止。剩余工具不适用于当前诊断时，单页 Master 保留原稿并记录 `no_authorized_tool` |
| 已有结果含 `data_serialization` 或 `intent_realignment` | `OptimizationResult` 可读取原决策。旧任务图拒绝执行已冻结的退役行动，需重新规划。不会把原授权转给事实表或其他工具 |
| 旧脚本直接导入退役工具或 `experimental_registry` | 七个退役实现及其导出均已移除。旧脚本须移除相关导入。如需生成事实表，须单独授权企业工具 `fact_table` |

五项历史实验包括 `autogeo_rephrase`、`content_relocation`、`historical_redteam`、`persuasive_rewriting` 和 `static_rendering`。需要前置结论时，可根据批准事实为新任务选择 `bluf_optimization`。单页 `intent_realignment` 的意图判断已并入诊断与策略。单页 `data_serialization` 的自由文本制表功能已停止提供。

此变更仅涉及单页编辑。企业任务的工具许可、审批凭据和问集版本沿用原契约。相关回归见[任务读取](../tests/unit/core/test_core_models.py)、[单页派发](../tests/unit/orchestration/test_page_dispatch.py)和[历史结果](../tests/architecture/test_page_boundary.py)。

## 自然观测

[VisibilitySample](../agentgeo/measurement/contracts.py) 的字段适用于不同采集平台。正式采集端保存原始响应后生成样本，每个开发题与 `repeat` 组合对应一个槽位，失败也要保留记录。

| 字段 | 约束 |
|---|---|
| `task_id`、`run_id`、`sample_id`、`query_id`、`query_text`、`intent`、`split` | 核对任务、轮次、题文、意图和开发分组，样本 ID 不可重复 |
| `provider`、`channel_id`、`configuration_version`、`query_version`、`requested_model`、`returned_model` | 绑定冻结渠道与问集。有效回答须携带实际模型，模型不一致时停止 |
| `batch_id`、`received_at` | 正式观测属于指定批次，接收时间带时区，窗口含起点、排除终点 |
| `request_id`、`response_id`、`raw_ref`、`raw_sha256` | 正式采样至少有一种请求或响应身份。存档、身份和指纹不能跨槽位或批次复用。指纹按包含身份的完整原始响应计算 |
| `answer`、`citations` | 引文使用最终正文的字符区间，包含 `start_index`、排除 `end_index`。无位置的引用只归属于回答。唯一落在一条断言内的区间才能绑定到该断言 |
| `search_mode`、`web_search_called`、`web_search_items`、`search_queries` | 分开记录请求策略与实际联网信号。请求次数按服务端用量、搜索条目数及调用标志的最大值入账 |
| `usage`、`estimated_cost_cny`、`zero_usage_confirmed` | 记录输入、输出、总令牌和搜索次数。失败样本确认零用量须有明确依据。用量不明或金额受限且缺价时暂停核账 |

例如，可在离线环境核对同一份方舟存档。示例中的 `sample_json` 是观测行，`raw_response` 是采集端读取的原始对象。

```python
from agentgeo.measurement import VisibilitySample
from agentgeo.providers.ark import reparse_ark

stored = VisibilitySample.model_validate_json(sample_json)
replayed = reparse_ark(stored, raw_response)
same_usage = replayed.usage == stored.usage
same_citations = replayed.citations == stored.citations
```

回放返回新对象，不修改历史行。若已有原始指纹，内容变化会导致校验失败。只有响应 ID 与返回模型相符的成功记录可通过此方法重算。缺少原始指纹的旧记录只能核对已有信息，不能据此认定它符合正式采样要求。

## 权限、复测与旧入口

- 资产省略整个 `permissions` 字段时沿用历史规则。显式策略缺省的权限关闭。任务原始档案和沙箱状态由受信任的进程保管，业务开发侧使用 `development_view`。
- 核验凭据绑定任务、计划、执行批次、核验记录和两份快照。人工批准版本对应整组差异。重新加载后再次检查事实、权限和版本链。完整留出复测存入 `restricted/retest`，决策仅消费 `decision_input`。
- 企业复测按冻结模型和指定的判分版本筛选同题、同意图、同重复序号的两组回答。版本不符时原始观测仍保留，失效原因写入 `unresolved`。意图摘要与决策使用共同有效配对，企业流程要求完整覆盖。独立实验未指定版本时仍要逐对核对两侧版本。
- 沙箱台账沿用任务根目录下的 `_sandbox/`，文件名由项目 ID 和实体 ID 的 JSON 数组摘要确定。生效探测中断后已发布的指针仍保留，再次核实时复用同一发布单。
- `agentgeo.entity_factory`、`knowledge.contracts`、`knowledge.access` 等旧导入继续转发。旧档案格式路径通过相对链接指向知识包中的唯一文件。旧版 `measurement.visibility.VisibilitySample` 额外保留实例方法 `reparse_ark`，新代码使用通用样本和独立适配器。
- `agentgeo.agents.MasterAgent` 和 `PageMasterAgent` 仍是单页实验入口。企业任务使用 `agentgeo.orchestration.EnterpriseMasterAgent`。
- `agents.task_graph.SimpleTaskExecutor`、`orchestration.dispatcher.SimpleTaskExecutor` 和 [单步执行器](../agentgeo/orchestration/task_executor.py)指向同一个类。旧单页核验返回 `verification` 和 `candidate`。企业核验返回 `verification`，`entity-v1` 任务缺少实体 ID 时拒绝派发。
- `agents.contracts.VerificationDecision` 和 `optimization.verification.contracts.VerificationDecision` 继续指向同一个 [基础类型](../agentgeo/core/models.py)。`optimization.verification.permission_checks` 保留旧导入，实际规则见 [candidate_access](../agentgeo/optimization/candidate_access.py)。

兼容性可通过[问集摘要测试](../tests/unit/question_bank/test_question_set_review.py)、[原始响应回放测试](../tests/unit/measurement/test_channel_sampling_and_replay.py)和[旧任务发布与复测](../tests/regression/test_legacy_approval_recovery.py)复查。
