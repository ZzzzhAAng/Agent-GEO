# AgentGEO

AgentGEO 是面向企业产品的生成式引擎优化（Generative Engine Optimization，GEO）工具包。它用 Python 分析 AI 回答，衡量目标产品被提及的频率，核对产品描述与已批准事实是否一致，并用独立问题检验改稿效果。

例如，AI 引用了官网，回答说企业版的服务期限是 15 天，已审核的手册却写着 30 天。AgentGEO 会对照产品版本和适用条件，在登记的资料中定位旧值，检查改稿后是否仍有矛盾。**官网引用率只作诊断参考，验收看回答中目标产品的表现。**

[快速开始](#快速开始) · [自然观测与沙箱](#自然观测与沙箱) · [接入产品](#接入产品) · [企业实体优化](#企业实体优化) · [开发与测试](#开发与测试)

## 快速开始

在仓库根目录运行。项目使用 Python 3.12，本地任务存储依赖 POSIX 文件锁，建议使用 macOS 或 Linux。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 复现一次事实纠错

以下命令使用仓库内的[合成资料和固定模型回复](docs/examples/tool-study.json)，无需 API 密钥。脚本把 JSON 报告输出到终端，不创建任务或发布内容。

```bash
python scripts/evaluate_tools.py --input docs/examples/tool-study.json
```

报告的 `arms` 包含原稿、简单补齐和五种单工具改稿。下表选取其中四组，对比留出题正确率（`macro_holdout_accuracy`）和整组资料的核验结果（`verification`）。正确率按问题的语义分组等权平均。

| 组别 | 留出题正确率 | 核验结果 | 原因 |
|---|---:|---|---|
| 原稿 `original` | 50% | `original` | 服务期限答错，部署方式答对 |
| 简单补齐 `approved_fact_insertion` | 50% | `reject` | 新增了 30 天的说明，旧值仍在 |
| 原位纠错 `fact_correction` | 100% | `pass` | 修正了原句，保留了部署方式 |
| 摘要前置 `bluf_optimization` | 100% | `reject` | 抽取器读到了正确摘要，正文仍写着 15 天 |

原位纠错和摘要前置都让抽取器答对了全部留出题。摘要前置保留了有误的原句，因此 `arms.bluf_optimization.issues` 仍会列出 `cross_source_conflict`。这组离线结果只验证流程，真实渠道收益仍需独立评估。

## 自然观测与沙箱

每轮企业任务固定**一个产品、一个渠道及模型、一版问集**。开发题用于诊断和生成候选，留出题用于独立复测，两组不能共用语义簇。能唯一归属目标产品的完整版本名可计入提及，仅提及母公司或兄弟产品则不计入。

| 用途 | 配置与输入 | 可以得到什么 |
|---|---|---|
| 自然观测 | `measurement_mode="natural"`，`sampling.purpose="formal"`。导入采集端留存的开发题原答、引文和用量 | 产品提及率、可核验断言的事实错误率，以及可选的独立后续批次对照 |
| 历史回放 | `natural` 下设置 `sampling.purpose="historical_replay"`，只允许 `observe`，不填写正式采样窗口 | 用旧存档复核解析与判分，结果单独保存到 `historical_replay` |
| 本地沙箱 | `measurement_mode="sandbox"`，省略 `sampling`。用冻结的本地语料对照基线与候选 | 可审核的补丁、模拟发布记录、留出题配对结果及采纳或回滚建议 |

当前提供 [火山方舟适配器](agentgeo/providers/ark.py)和[通用渠道接口](agentgeo/providers/base.py)。自然观测由调用方负责实际采集和原始响应存档。**沙箱发布只更新本地版本指针**，不修改线上站点。仓库尚未提供多渠道定时采集或线上发布服务。

## 接入产品

[产品档案](agentgeo/knowledge/entity_profile_schema.json)描述产品、事实、来源和竞品。[产品任务](agentgeo/orchestration/intake.py)还包含已审核问集、逐条事实凭据、渠道、指标、采样计划和预算。下面的离线示例从一条产品事实开始，生成 12 道候选题，经人工审核后创建只读草稿。

### 问集生成与人工审核

将档案保存为 `reports/demo/profile.json`。填写产品 ID、`profile_version`、所属公司、来源和竞品。规则出题至少需要一条已批准的公开事实。请为每个项目使用独立目录，避免覆盖已有的审核记录。

<details>
<summary>没有现成档案时，运行此例生成一份虚构产品档案</summary>

```bash
mkdir -p reports/demo
cat > reports/demo/profile.json <<'JSON'
{
  "profile_version": "v1",
  "entity_id": "product-a",
  "entity_name": "甲产品",
  "company": "甲公司",
  "competitors": [{"name": "乙产品"}],
  "sources": [{"source_id": "manual", "url": "https://example.org/manual"}],
  "facts": [{
    "fact_id": "duration", "attribute": "服务期限", "value": "30天",
    "source_ids": ["manual"], "review_status": "approved", "visibility": "public"
  }]
}
JSON
```

</details>

**生成候选和审核队列。** 使用自己的档案时，按实际情况替换行业和品类。发现题与选型题应避免直接点名目标产品、公司或别名。

```bash
python - <<'PY'
from pathlib import Path
from agentgeo.knowledge.profile import EntityProfile
from agentgeo.question_bank import (
    create_review_queue, generate_question_set, save_question_set_candidate, write_review_queue,
)

root = Path("reports/demo")
profile = EntityProfile.model_validate_json((root / "profile.json").read_bytes())
draft = generate_question_set(
    profile, industry="制造企业", category="仓储管理系统", target_customers=("制造企业",),
)
candidate = save_question_set_candidate(draft, root / "candidate.json")
queue = create_review_queue(draft, candidate_file=str(candidate))
write_review_queue(queue, root / "queue.json")
PY
```

**逐题审核。** 编辑 `reports/demo/queue.json`，填写 `reviewer`、`reviewed_at` 和每题的 `review_decision`。可选择 `approve`、`edit` 或 `reject`。修改题文时填写 `reviewed_text`。示例以发现题的产品提及率为主指标，开发组和留出组都要保留发现题。审核完成后导出问集。

```bash
python -m agentgeo.question_bank.review \
  --profile reports/demo/profile.json --candidate reports/demo/candidate.json \
  --queue reports/demo/queue.json --out reports/demo/approved.json
```

档案或问集内容变更后需重新审核。也可用 [模型出题脚本](scripts/generate_question_set.py)生成候选。运行 `python scripts/generate_question_set.py --help` 查看配额和文件参数。默认预演不读取密钥，添加 `--execute` 才会调用外部模型，执行前请确认资料授权。

### 校验与建档

运行 `python scripts/create_product_task.py --schema` 查看完整接入格式。将档案和审核结果分别填入 `profile`、`questions`。每条已批准事实都要有对应的 `approvals[fact_id]`，包含审核人、带时区的时间、来源、公开范围和证据原句。按实际情况登记版本、单位、条件和有效期。未绑定来源资产版本时，由审核人确认原文和来源的真实性。

<details>
<summary>沿用上面的虚构档案和人工审核结果，生成可校验的 product.json</summary>

示例使用模拟渠道、单个基线窗口和产品提及率。真实项目请替换渠道配置及审核凭据，`credential_ref` 只保存凭据引用。

```bash
python - <<'PY'
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from agentgeo.orchestration import ProductIntake

root = Path("reports/demo")
now = datetime.now(timezone.utc)
intake = ProductIntake(
    project_id="demo", company_id="company-a", task_id="demo-01", run_id="round-01",
    captured_at=now, business_objectives=["衡量产品自然提及率"], repeats=1,
    profile=json.loads((root / "profile.json").read_bytes()),
    questions=json.loads((root / "approved.json").read_bytes()),
    approvals={"duration": {
        "source_id": "manual", "visibility": "public",
        "reviewed_by": "示例审核人", "reviewed_at": now,
        "evidence": {"quote": "甲产品的服务期限为30天。", "locator": "手册第 1 节"},
    }},
    channel=dict(channel_id="demo-channel", provider="mock", model_id="demo-model",
                 credential_ref="demo", configuration_version="v1", created_at=now),
    metrics=dict(plan_id="metrics", version="v1", primary_metric=dict(
        metric_id="target_mention", display_name="产品提及率", description="发现题中提及目标产品的比例",
        intent_scope=["discovery"], higher_is_better=True,
    )),
    sampling=dict(baseline=dict(batch_id="baseline", starts_at=now, ends_at=now + timedelta(hours=1))),
    budget=dict(max_model_calls=20, max_tokens=50000, max_web_searches=20),
    entity_budget=dict(max_rounds=1, max_tool_calls=1, max_model_calls=20, max_tokens=50000),
)
(root / "product.json").write_text(intake.model_dump_json(indent=2), encoding="utf-8")
PY
```

</details>

将完整任务保存为 `reports/demo/product.json`。先校验文件，再指定任务目录和操作者创建草稿。

```bash
python scripts/create_product_task.py --input reports/demo/product.json
python scripts/create_product_task.py --input reports/demo/product.json \
  --store ./local-tasks --actor 项目负责人
```

第一条命令应返回 `"state": "validated"`。第二条返回 `"state": "draft"`，示例任务写入 `local-tasks/demo-01.json`。建档不会自动批准任务或调用模型，同一存储目录下的 `task_id` 必须唯一。

### 导入自然回答

`ProductIntake` 默认使用 `natural` 和只读行动 `observe`。创建草稿后，通过[项目服务](agentgeo/projects/service.py)的 `approve` 批准计划，完成渠道预检后用 `mark_channel_verified` 登记凭据引用。后续步骤使用 [EnterpriseMasterAgent](agentgeo/orchestration/master.py) 的 Python 接口，初始化和恢复示例见[任务工作流](docs/workflow.md)。

1. **导入基线。** 将开发题原答整理为 [`VisibilitySample`](docs/data-contracts.md#自然观测) 序列，用 `doc = await master.prepare_visibility(task_id, samples=rows)` 导入。每题按冻结次数提交，失败也留档。正式采样窗口含起点、不含终点。
2. **检查质量。** 完成判分后，用 `json.loads(doc.artifacts["quality"])["metrics"]` 查看各指标的分子、分母和复核记录。默认按意图要求有效率和可判定率均达到 95%，每题至少一条有效且可判定的回答。用量未知时先核账。
3. **读取结果。** 单批只读任务通过检查后，结果写入 `doc.artifacts["natural_metrics"]`。若设置了 `sampling.followup`，在 `observing` 状态用 `await master.observe_visibility(task_id, samples=later_rows)` 导入独立批次。请求标识和原始存档不得跨批次复用。

自然观测的主指标和保护指标支持[产品提及率与事实错误率](agentgeo/measurement/metrics/policy.py)。仅做 `target_mention` 只读观测且没有保护指标时，可以省略断言抽取模型。衡量 `fact_error_rate` 或允许干预时，需在 `sampling.extractor_model` 固定模型，并为诊断角色配置同一模型。事实错误率按错误断言数除以可核验的目标产品断言数计算。

## 企业实体优化

[企业 Master](agentgeo/orchestration/master.py) 调度诊断、策略规划、内容生成、独立核验和决策五个角色。产品缺席或没有获得推荐时，先调查原因。证据不足可请求补证，外部来源有误可生成待人工处理的纠错草稿。两类请求都不会自动发送。

### 资产权限

- **公开范围。** 档案事实默认公开，内部资料须显式标为 `visibility="internal"`。内部资料不能用于公开改稿。绑定证据资产时同时提供 `asset_id` 和 `asset_version_id`，确保摘录保留原句的肯否、版本和条件。
- **权限策略。** 显式填写 `permissions` 后，未授予的能力默认关闭。分别设置 `read`、`use_as_evidence`、`model_ids` 和 `publish`。省略整个策略或写为 `null` 时，公开资产沿用旧规则，没有逐模型限制。
- **编辑授权。** 现有资产须公开可读、归属目标产品、标为 `owned_editable` 并列入 `authorized_asset_ids`。任务还须允许 `edit_existing_asset`。发布另需核验、人工审批和发布人授权。详见[权限实现](agentgeo/knowledge/permissions.py)和[权限回归](tests/integration/test_asset_permissions.py)。

### 编辑工具

按名称去重后，项目共有八种工具，其中六种可用于企业编辑。`edit_tool` 默认为 `approved_fact_insertion`。设置为 `"auto"` 时，须同时填写 `project_edit_tools` 和 `allowed_edit_tools`。[规划器](agentgeo/optimization/planning/tool_selection.py)从两者交集中为每项编辑选定一种工具并锁定预算。

| 编辑器 | 适用情况 |
|---|---|
| `approved_fact_insertion` | 用本地规则补充缺失的批准事实 |
| `fact_correction` | 在原文中纠正能唯一定位的事实句，无法确定位置时交人工复核 |
| `fact_table` | 用批准事实生成或更新版本、参数、单位和适用条件表 |
| `evidence_linking` | 关联已核实的公开来源及其当前发布版本 |
| `entity_injection` | 由获授权的模型把批准事实融入正文 |
| `bluf_optimization` | 由模型更新前置摘要，或按沙箱截断记录在本地前置完整原句 |

[单页实验](agentgeo/page/)复用最后两项，另有 `structure_optimization` 调整排版。`noise_isolation` 单独用于页面预处理。结构调整和噪声隔离均不在企业编辑器列表中。

### 审核、发布与复测

沙箱用 `await master.prepare(task_id, answers=answers)` 导入已抽取断言的开发题回答。候选通过整组核验并进入 `reviewing` 后，审核人检查 `review_patch` 和 `review`，按 `review_id` 调用 `master.review`。批准后由发布人调用 `master.publish` 更新沙箱版本。

`doc = await master.retest(task_id, answerer=answerer, judge=judge)` 使用留出题对基线和候选做配对复测。默认规则可以判定产品提及。事实错误率、有依据推荐率和比较准确率需要相应的判分器。任务进入 `reported` 后，用 `master.artifact(doc, "decision_result")` 读取建议。回滚由发布人显式调用 `master.rollback`。完整调用顺序见[沙箱集成示例](tests/integration/test_enterprise_master.py)。

## 开发与测试

```bash
# 复现自然观测和沙箱干预两条端到端流程
python -m unittest tests.e2e.test_product_visibility tests.e2e.test_entity_optimization -v

# 检查排版调整是否拆散版本和结论
python scripts/evaluate_tools.py --structure --input docs/examples/structure-study.json

# 运行全部离线测试
python -m unittest discover -s tests -t .
```

单页示例中，HTML 核验通过，但两道部署题失去版本限定，按语义簇平均的完整抽取率从 100% 降至 66.67%，报告返回 `assessment="regression"`。详见[工具对照与报告字段](docs/tool-evaluation.md)。

| 开发任务 | 主要模块 | 说明与示例 |
|---|---|---|
| 产品建档、问集与证据 | [knowledge](agentgeo/knowledge/) · [question_bank](agentgeo/question_bank/) | [数据契约](docs/data-contracts.md) |
| 接入渠道、测量与判分 | [providers](agentgeo/providers/) · [measurement](agentgeo/measurement/) | [自然观测示例](tests/e2e/test_product_visibility.py) |
| 角色派发、审批与恢复 | [agents](agentgeo/agents/) · [orchestration](agentgeo/orchestration/) · [projects](agentgeo/projects/) | [任务工作流](docs/workflow.md) |
| 规划、执行与独立核验 | [optimization](agentgeo/optimization/) · [tools](agentgeo/tools/) | [干预与复测示例](tests/e2e/test_entity_optimization.py) |
| 基础契约、模型与预算 | [core](agentgeo/core/) · [llm](agentgeo/llm/) | [架构说明](docs/architecture.md) |

项目范围与后续试点见[开发总纲](development-plan.md)，各阶段的离线验收见[重构记录](docs/refactoring.md)。

Git 默认忽略仓库根目录的 `reports/`、`local-tasks/` 和 SQLite 台账。任务档案可能包含原始回答、完整问集、内部资料和审批记录。请限制目录访问，开发侧通过 `service.development_view(task_id)` 获取开发题。

## 参考资料

[arXiv:2311.09735](https://arxiv.org/abs/2311.09735) · [arXiv:2603.09296](https://arxiv.org/abs/2603.09296) · [Ch1nyzzz/AgentGEO](https://github.com/Ch1nyzzz/AgentGEO)
