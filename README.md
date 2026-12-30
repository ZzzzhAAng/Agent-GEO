# AgentGEO

AgentGEO 是面向**企业实体可见度优化**（Generative Engine Optimization）的核心平台：观测 AI 回答及其来源证据，诊断可见度缺口，规划并生成内容优化方案，经事实核验与人工审批后复测，并基于配对统计作保留/回滚决策。

里程碑和验收标准见[开发总纲](development-plan.md)。开发时可查阅[模块边界](docs/architecture.md)、[操作与恢复](docs/workflow.md)、[数据契约](docs/data-contracts.md)和 [R01～R18 验收记录](docs/refactoring.md)。

## 目录结构

```text
agentgeo/                  核心平台 Python 包
├── orchestration/         企业 Master、任务上下文、单步派发、六个阶段工作流与沙箱
├── agents/                五个业务角色与模型适配器
├── core/                  任务、事实、版本、样本等核心契约（Pydantic）
├── knowledge/             产品档案、归属关系、事实、资产、授权和快照
├── question_bank/         问集生成、校验和人工审核
├── entity_factory/        档案、问集和初筛规则的旧导入兼容入口
├── llm/                   模型路由、用量统计与预算台账
├── measurement/           可见度测量、证据解析、诊断、复测判分与配对统计
├── optimization/          实体规划、行动执行和独立核验（planning、execution、verification）
├── page/                  单页实验、页面协调与版本选择
├── projects/              项目状态机、存储、审批、发布与决策循环
├── providers/             外部观测渠道适配器（火山方舟 Ark）
└── tools/                 本地事实变换、3 个单页模型工具和独立的页面预处理
scripts/                   问集生成与产品任务创建
tests/                     单元、集成、端到端、回归和依赖检查，共享样例在 fixtures/
docs/                      模块边界、任务恢复、数据契约与阶段验收记录
reports/                   本机采集档案和运行产物，默认不纳入 Git
development-plan.md        开发总纲（里程碑与任务）
```

## 快速开始

使用 Python 3.12 和 Pydantic 2.12 或更高版本。完整依赖见 [requirements.txt](requirements.txt)。

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

运行全部离线测试

```bash
python -m unittest discover -s tests -t .
```

可单独检查包依赖、企业派发和历史任务恢复

```bash
python -m unittest discover -s tests/architecture -t .
python -m unittest discover -s tests/unit/orchestration -t .
python -m unittest tests.regression.test_legacy_approval_recovery
python -m unittest tests.integration.test_product_and_question_cli
```

## 真实产品接入

本期用产品 ID 冻结目标。公司、品牌、其他产品、版本和竞品分别登记。唯一指向目标产品的完整版本名计入产品提及，事实仍按版本核对。单独出现已登记的通用版名或共用版本名时保留歧义。仅提到公司或同公司的另一款产品不计入目标提及。产品缺席和未获推荐会触发调查，单凭这两种现象不能生成官网改稿。

[产品接入契约](agentgeo/orchestration/intake.py)把已审核的档案、问集和计划配置转换为知识快照与任务范围。可以用下列命令查看必填字段、校验接入文件和创建本机草稿。命令不联网，不代替人工审批。

```bash
python scripts/create_product_task.py --schema
python scripts/create_product_task.py --input product.json
python scripts/create_product_task.py --input product.json --store ./local-tasks --actor 项目负责人
```

1. 建立 `profile`。每条事实标明来源和审核状态，内部事实显式填写 `visibility="internal"`。为兼容旧档案，省略该字段按公开处理。外部模型出题前请先确认档案内容和出网授权。
2. 用 `generate_question_set(profile, industry=..., category=..., scenarios=...)` 或模型生成候选。调用 `create_review_queue`，填写逐题决定、审核人和时间，再用 `apply_review_decisions` 得到 `questions`。接入时会复核档案和问集摘要。旧问集缺少摘要时须重新审核。事实不足时规则出题会减少题量。
3. 为每条已批准事实提供 `approvals[fact_id]`，包含审核人、带时区的时间、来源 ID、证据原文与位置、公开权限，以及适用的版本、条件和单位。来源资产可通过 `AssetVersion.create` 生成版本与正文指纹。显式登记可编辑资产 ID，未登记的来源不会被授权修改。
4. 证据尽量提供完整原句和资产版本。系统检查摘录与原句中的主体、肯否、数值单位及适用范围。无法确认支持关系或同一适用范围的批准事实直接冲突时，须人工复核并补充证据。没有绑定资产版本的摘录由审核人保证来源真实性。
5. 提供项目、渠道、主指标、两级预算及重复次数。默认使用 `natural` 和只读 `observe`。自然任务须提供 `sampling`。也可直接调用 `master.create_product(intake, actor=...)`。完整示例见 [产品接入测试](tests/integration/test_product_intake_and_observation.py)。

### 资产权限

优化目标始终是产品实体。官网、手册和其他资料按资产分别授权。导入前给内部资料显式标记 `visibility="internal"`。即使企业拥有编辑权，这类资料也不会进入公开检索、事实生成、模型改稿、送审补丁或发布。把内部资产 ID 写入公开任务的 `authorized_asset_ids` 会导致建档失败。

下例是公开资产的配置片段。它允许指定模型改稿、核验，允许在任务中用作事实依据，并保留发布限制。

```json
{
  "visibility": "public",
  "control": "owned_editable",
  "permissions": {
    "read": true,
    "use_as_evidence": true,
    "model_ids": ["writer-v1", "checker-v1"],
    "publish": false
  }
}
```

| 能力 | 生效条件 |
|---|---|
| 读取 | 显式策略须允许 `read` 才能纳入本地知识快照。请在导入前剔除无权读取的文件 |
| 事实依据 | 公开事实的已登记证据资产和同源链接须允许 `use_as_evidence`。仍须核对审核记录、原文和有效期 |
| 模型处理 | `model_ids` 逐个匹配实际配置的模型标识。改稿、语义核验、复测回答和外部判分分别校验。无权排序时使用本地规则。复测缺权时停止整组对照 |
| 编辑 | 公开、自有可编辑资产还须列入 `authorized_asset_ids`，任务须允许 `edit_existing_asset`。本地规则编辑可单独运行 |
| 发布 | 修改的资产和引用的已登记事实来源须允许 `publish`，另需核验、人工审批和发布人授权。当前仅移动沙箱指针 |

填写 `permissions` 后，省略的能力默认关闭。为兼容已有任务，**省略整个字段或填写 `null` 的公开资产沿用原有公开处理规则**，没有逐模型限制。需要限制模型的公开资料应显式配置。旧快照未设置的字段不会写入指纹。授权变化后重新建档。

企业入口按配置的模型名称匹配授权。自定义改稿器、语义核验器和复测判分器使用 `model_id`，复测回答器使用 `model_version` 或 `model`。内置规则判分器可在本地核对回答器已获准使用的语料。运行方须核对标识与实际服务的对应关系。

独立的内部处理流程可用 `controlled_model_content` 取得当前正文，须同时匹配资产的 `read`、`model_ids` 和运行环境维护的受控模型名单。该入口本身不调用模型，公开流程不会调用该入口。项目的本地冻结快照和候选存档仍保留原资料及历史，须限制存储目录的访问。模型侧只接收获准范围的当前版本和事实，不能用其视图恢复审核历史。

### 自然观测与沙箱

正式采样在建档时冻结批次和带时区的时间窗口，含开始时刻，截止时刻不计入该批次。以下为 `sampling` 配置示例。

```json
{
  "purpose": "formal",
  "baseline": {
    "batch_id": "baseline-01",
    "starts_at": "2027-01-05T09:00:00+08:00",
    "ends_at": "2027-01-05T12:00:00+08:00"
  },
  "followup": {
    "batch_id": "followup-01",
    "starts_at": "2027-01-12T09:00:00+08:00",
    "ends_at": "2027-01-12T12:00:00+08:00"
  }
}
```

只做单批基线时可省略 `followup`，只读任务通过诊断和质量检查后直接结案。旧档回放须单独建立只读任务，填写 `"sampling": {"purpose": "historical_replay"}`，不填正式窗口。历史结果保存在 `historical_replay`，不能接入正式后续批次。沙箱省略 `sampling`。

项目服务登记批准与真实渠道预检后，自然任务只导入本轮开发题。以下示例中的 `samples` 是从受信任的采集端导出的开发题记录，模型和渠道配置应与冻结任务一致。

```python
from agentgeo.measurement.contracts import VisibilitySample

samples = [VisibilitySample.model_validate_json(line) for line in development_jsonl if line.strip()]
doc = await master.prepare_visibility(task_id, samples=samples)
```

- 正式样本需携带任务、轮次、问题、模型、联网信号、请求或响应 ID、用量，以及 `batch_id`、`channel_id`、`configuration_version`、`query_version` 和 `search_mode`。重复序号 `repeat` 从 1 开始。每条原始记录提供独立的 `raw_ref` 和 `raw_sha256`。采集端用 [raw_response_sha256](agentgeo/measurement/contracts.py) 对含请求或响应身份的完整原始对象计算指纹。[方舟适配器](agentgeo/providers/ark.py)提供 `reparse_ark(sample, raw_response)`，核对身份和指纹后重算最终回答、引用与用量。导入端核对采集端声明的标识和指纹，不主动读取 `raw_ref`。
- 缺少句级位置的引用只保留在回答层。位置关联仅提供复核线索。没有配置抽取模型时，只允许主指标为 `target_mention` 且无保护指标的只读任务，事实与比较保持未评估。
- 自然观测主指标和保护指标支持 `target_mention` 和 `fact_error_rate`。事实错误率或授权干预任务须设置 `sampling.extractor_model`，并向 Master 提供同标识的断言抽取模型。模型需声明 `model`。发现、选型、事实、对比四类原答中的目标产品断言都核对有效公开事实，只有题目绑定的事实参与遗漏判断。事实错误率按可核验断言累计，规则无法确认时交人工复核。有依据推荐率和比较准确率暂时仅能列为未支持的辅助指标。
- 查看 `quality.metrics` 和 `followup_quality.metrics` 中各指标的状态、分子、分母及复核记录。默认按意图要求有效率与可判定率各至少 95%，每道开发题至少有一条有效且可判定的回答。主指标或保护指标分母为零、判定覆盖不足时暂停，不生成正式结果。完成的正式观察结果保存在 `natural_metrics`。
- 已用完额度的任务仍可完成免费统计。超额批次原始记录仅保存在任务的 `restricted/audit/` 命名空间。联网次数或 Token 用量不明、设置金额上限却缺少费用时，任务暂停核账。`task.usage.incomplete_fields` 列出的字段仅反映已知下限。按样本核对 `visibility_samples_accounting` 或 `visibility_followup_accounting` 中的 `unresolved` 与 `unpriced`。经核实无计费用量的失败请求可标记 `zero_usage_confirmed=true`。
- 在 `observing` 状态用 `await master.observe_visibility(task_id, samples=later_samples)` 导入后续独立批次。自然任务不允许通过本地发布指针模拟公网生效。授权干预任务的留出题须满足主指标最小配对数，且主指标和保护指标各至少覆盖两个独立语义簇。
- `sandbox` 使用本地检索做受控对照。以下企业流程示例中的 `prepare`、`prepare_samples`、`observe`、`publish` 和 `retest` 适用于这条路径。

## 企业实体优化

入口是 [EnterpriseMasterAgent](agentgeo/orchestration/master.py) 和 [EntityRunScope](agentgeo/orchestration/scope.py)。同等条件优先改善自有官网。引用官网后仍要核对主体、事实和限定条件。错误来自手册时先修手册，第三方纠错只生成待人工处理的草稿。单页实验入口为 [page.MasterAgent](agentgeo/page/master.py)，旧名 `agents.MasterAgent` 和 `agents.PageMasterAgent` 继续可用。

通过 `ProductIntake.edit_tool` 或 `EntityRunScope.edit_tool` 固定一个编辑器，或用 `"auto"` 按缺口为每个行动选择工具。任务须另有 `edit_existing_asset` 行动和目标资产权限。每项本地编辑计一轮、一次工具调用，核验和复测等其他阶段独立计费。

| 编辑器 | 适用场景 |
|---|---|
| `approved_fact_insertion`（默认） | 追加缺失的批准说明，兼容原有精确否定句纠正 |
| [`fact_correction`](agentgeo/tools/facts/correction.py) | 原位修改单主体的独立事实句。原文定位不唯一、跨多个文本节点或基版不一致时停下复核 |
| [`fact_table`](agentgeo/tools/facts/table.py) | 按资产合并已选事实，更新产品、版本、属性、批准值和条件。每行用 `data-fact-id` 标明依据，空值不代表所有版本适用 |
| [`evidence_linking`](agentgeo/measurement/evidence/public_links.py) | 使用已核实且有当前发布版本的公开依据。缺少链接依据时，授权范围内转补证 |
| `entity_injection` | 由授权模型把批准事实融入正文 |
| `bluf_optimization` | 普通摘要由授权模型更新。沙箱诊断有完整的截断区间时，本地提取并前置批准原句 |

自动模式示例。以下字段可合并到已有的产品接入 JSON。项目允许模型融入，本轮任务只允许本地编辑。

```json
{
  "edit_tool": "auto",
  "project_edit_tools": ["approved_fact_insertion", "fact_correction", "fact_table", "evidence_linking", "entity_injection"],
  "allowed_edit_tools": ["approved_fact_insertion", "fact_correction", "fact_table", "evidence_linking"]
}
```

直接建档时分别设置 `TaskPlan.project.allowed_edit_tools` 和 `EntityRunScope.task.allowed_edit_tools`。规划器从两者交集中选择，每个行动冻结一种工具和预算，未获授权的缺口会延期。要生成补证请求，还需单独允许 `collect_evidence`。原有单工具任务无需补填新字段。详见[授权与恢复](docs/data-contracts.md#编辑工具与行动授权)。

用 `python scripts/evaluate_tools.py --input docs/examples/tool-study.json` 运行[单工具离线对照](docs/tool-evaluation.md)。该示例使用合成数据和固定回复，不消耗 API 额度。

**工具集共 8 项。** 上表 6 项用于企业任务。单页实验复用 `entity_injection` 和 `bluf_optimization`，另有 `structure_optimization` 专门调整排版。`noise_isolation` 仅用于[显式选择的页面预处理](docs/architecture.md#编辑工具的装配)。后两项不能填入企业 `edit_tool`。

单页诊断先核对用户意图与批准事实。表格生成统一走企业 `fact_table`。旧单页授权与已退役工具的处理见[协议迁移](docs/data-contracts.md#单页工具协议)。运行 `python scripts/evaluate_tools.py --structure --input docs/examples/structure-study.json` 可单独检查[排版变化对完整原句抽取的影响](docs/tool-evaluation.md#单页结构消融)。

用本地样本运行从原答到决策的完整回放，无须 API 凭据。

```bash
python -m unittest tests.integration.test_enterprise_master -v
python -m unittest tests.integration.test_entity_verification_and_retest -v
python -m unittest tests.integration.test_product_intake_and_observation -v
python -m unittest tests.integration.test_asset_permissions tests.e2e.test_product_visibility tests.e2e.test_entity_optimization -v
python -m unittest discover -s tests/regression -t . -v
```

[可执行示例](tests/integration/test_enterprise_master.py) 使用临时目录和固定回答器。接入已有项目时分阶段调用，各阶段均按任务 ID 重新读取本机检查点。

[单步派发器](agentgeo/orchestration/dispatcher.py)为每次调用创建独立的[任务上下文](agentgeo/orchestration/context.py)，收集产物和用量。企业 Master 负责阶段推进、权限、预算与停止条件。[工作流](agentgeo/orchestration/workflows/)分别处理基线、干预、审核、发布、复测和决策。

| 阶段 | 调用与约束 |
|---|---|
| 立项 | 用 `ProjectTaskService(ProjectTaskStore(root))` 初始化项目服务。给 Master 配置 `approvers`、`publishers` 两个角色名单。`create(plan=..., scope=..., actor=...)` 绑定实体、知识快照、允许行动、编辑工具和阈值。项目计划包含完整问集，实体任务仅放开发题。每轮使用唯一任务 ID |
| 批准与测量 | 项目服务分别调用 `approve` 和 `mark_channel_verified` 登记批准和渠道预检。每轮绑定一个渠道和模型。按冻结次数提供全部开发题样本，失败也保留 |
| 诊断到送审 | `await master.prepare(task_id, answers=...)` 导入已抽取的 `ObservedAnswer`。已有原始 `MeasurementSample` 时调用 `await master.prepare_samples(task_id, samples=..., baseline_usage=...)`，需注入断言抽取模型。已发生的基线用量随导入登记 |
| 无变更 | `observing` 用 `master.observe` 记录新一批自然回答。补证、第三方纠错、规则改稿核验退回、模型修订失败及人工复核进入 `blocked`，检查审计事件和草稿。更新事实或权限后另建冻结任务 |
| 人工审核 | 在 `reviewing` 核对 `doc.artifacts["review_patch"]` 与 `doc.artifacts["review"]`，再使用对应 `review_id` 调用 `master.review(..., actor=..., approve=...)`。拒绝需填 `note` |
| 本地发布 | 发布人调用 `master.publish(task_id, actor=...)`。沙箱按项目和实体隔离，生效检查未通过可重试同一发布单。授权回滚单独调用 `master.rollback(..., actor=..., reason=...)` |
| 留出复测 | `await master.retest(task_id, answerer=..., judge=...)` 独立比较基线与候选。默认规则只判定实体提及和目标资产引用，事实、选型、比较等需提供相应判定器。用 `master.artifact(doc, "decision_result")` 查看建议，`decision_input` 保存实体统计摘要 |

暂停在阶段边界生效。样本已入库而抽取尚未派发时，使用相同的抽取配置调用 `await master.prepare(task_id)`，无需再次传入样本或用量。退稿后恢复也使用这个入口，修订只读取上一次候选和核验意见。已完成的复测再次调用 `retest` 时直接返回原报告。派发后中断且结果未登记时，须先人工核账。

当前实现用于本机串行处理和沙箱验证。角色名单由调用端提供，调用端应确认操作者身份。包含完整问集、原答和候选的任务文件仅供受信任的编排及评估进程访问，开发侧使用 `development_view`。项目根目录使用本机 POSIX 文件锁，尚未提供多机调度或线上发布连接器。

### 实体复测与跨轮接入

企业 Master 按[指标定义](agentgeo/measurement/metrics/policy.py)校验主指标、保护指标和改善方向。发现题可用 `target_mention`，纠错用 `fact_error_rate`，选型用 `supported_recommendation`，对比用 `comparison_accuracy`。官网引用率只放在 `secondary_metrics`。策略规划仅接收冻结的实体指标 ID，决策模型只能在程序允许的动作中选择。默认规则判分器按实体目录消歧，无法归属的别名单列为待复核。

自定义判分器可声明 `supported_metrics` 和 `judge_version` 供采样前核对。默认判分器无法覆盖主指标或保护指标时，系统在请求回答前提示缺少的指标，可更换匹配的判分器后重试。判定事实错误率时，每份回答都须提供错误断言数与可核验的目标实体断言数。例如，9 条断言中有 4 条错误时，判分器可返回以下对象。

```python
from agentgeo.measurement import MetricCounts, RetestJudgment

judgment = RetestJudgment(
    judge_version="claims-v1",
    metric_counts={"fact_error_rate": MetricCounts(numerator=4, denominator=9)},
)
```

单独提供比例或分母为零时，该次回答不进入有效配对。各题在有效配对内合并断言数，再按语义簇汇总。完整判分记录和题级计数留在受限复测产物中。

创建下一轮任务时，用当前已核实生效的资产版本构造知识快照。沙箱按项目和实体回放发布、回滚记录，逐项核对资产 ID、版本号和正文指纹。旧发布记录若缺少资产指纹，需要先核实并补齐历史基版。未发生新增改稿时，查看 `observations` 中的 `no_content_change`，按自然观察流程处理。

## 问集生成与人工审核

准备符合[产品档案格式](agentgeo/knowledge/entity_profile_schema.json)的 `profile.json`。以下示例在仓库根目录运行，用本地规则出题，生成待审文件。请按产品的实际行业和品类调整参数。

```python
from pathlib import Path
from agentgeo.knowledge.profile import EntityProfile
from agentgeo.question_bank import (
    create_review_queue, generate_question_set, save_question_set_candidate, write_review_queue,
)

profile = EntityProfile.model_validate_json(Path("profile.json").read_bytes())
draft = generate_question_set(profile, industry="制造", category="ERP")
candidate = save_question_set_candidate(draft, "reports/candidate.json")
queue = create_review_queue(draft, candidate_file=str(candidate))
write_review_queue(queue, "reports/queue.json")
```

在 `reports/queue.json` 填写审核人 `reviewer`、时间 `reviewed_at` 和每题的 `review_decision`。可选择 `approve`、`edit`、`reject`。修改题目时填写 `reviewed_text`。审核完成后运行

```bash
python -m agentgeo.question_bank.review --profile profile.json \
  --candidate reports/candidate.json --queue reports/queue.json \
  --out reports/approved.json
```

将 `reports/approved.json` 的对象放入产品接入文件的 `questions` 字段。旧命令 `python -m agentgeo.entity_factory.question_review` 仍接受相同参数。

如需模型辅助出题，可使用 `scripts/generate_question_set.py`。用 `--intent-counts` 与 `--split-counts` 两个 JSON 参数配置总数相同的意图和分组配额。默认预演不读取密钥、不写候选文件。只有加上 `--execute` 才会实际调用模型。请先确认公开事实范围和出网授权。

```bash
python scripts/generate_question_set.py --help
```

## 本地运行数据

仓库默认忽略根目录的 `reports/`、`local-tasks/` 和 SQLite 预算台账。原始响应、完整问集、任务快照及审批记录由运行方控制访问与备份。Git 忽略规则只影响未跟踪文件，无法限制本机读取权限。

## 参考资料

Refs.
arXiv:2311.09735
arXiv:2603.09296 & https://github.com/Ch1nyzzz/AgentGEO
