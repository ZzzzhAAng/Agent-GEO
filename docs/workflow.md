# 任务工作流与恢复

## 创建和核验

先按照 [README 的问集流程](../README.md#问集生成与人工审核) 完成人工审核，把结果连同档案、证据、采样与预算配置写入产品接入文件。执行下列命令可以先校验，再创建本地草稿。

```bash
python scripts/create_product_task.py --input product.json
python scripts/create_product_task.py --input product.json --store ./local-tasks --actor 项目负责人
```

第一次调用只校验输入。第二次调用创建 `draft`，不会自动批准或提交模型请求。用同一目录重新建立项目服务即可恢复任务。

```python
from pathlib import Path
from agentgeo.orchestration import EnterpriseMasterAgent
from agentgeo.projects import ProjectTaskService, ProjectTaskStore

service = ProjectTaskService(ProjectTaskStore(Path("local-tasks")))
master = EnterpriseMasterAgent(
    service, approvers=frozenset({"审核人"}), publishers=frozenset({"发布人"}),
)
```

示例名单只用于演示。调用方负责确认操作者身份并提供实际名单。审批后调用 `service.approve`，渠道试调结果确认后用 `service.mark_channel_verified` 登记真实凭据引用。可执行示例见[企业集成测试](../tests/integration/test_enterprise_master.py)。

## 选择处理路径

| 当前状态或用途 | 入口和预期行为 |
|---|---|
| 自然观测基线 | 在 `approved` 调用 `await master.prepare_visibility(task_id, samples=rows)`。逐个核对开发题槽位和日期窗口，独立记录采集和抽取费用 |
| 自然观察后续批次 | 在 `observing` 调用 `await master.observe_visibility(task_id, samples=followup)`。后续批次必须有独立的请求身份和存档，沿用原抽取和判分配置 |
| 只读历史回放 | 建立用途为 `historical_replay` 的独立任务，无正式窗口。结果存入同名产物，不能继续导入正式后续批次 |
| 沙箱开发题基线 | 已抽取的回答调用 `await master.prepare(task_id, answers=answers)`。原始样本调用 `prepare_samples`，同时提供抽取模型和已发生的基线用量 |
| 诊断与干预 | 从 `diagnosing` 到 `planning`。无变更转入观察。获准改稿进入 `generating` 和 `verifying`，符合条件的退稿最多修订一次 |
| 人工审核 | 在 `reviewing` 核对 `review_patch` 和 `review`，用对应 `review_id` 调用 `master.review`。拒绝时给出原因，批准后进入 `awaiting_publish` |
| 沙箱发布 | 获授权的发布人调用 `master.publish`。复核基版和当前生效指针后进入 `waiting_retest`。同一发布单可重复探测 |
| 留出复测与决策 | 调用 `await master.retest(task_id, answerer=answerer, judge=judge)`。在 `remeasuring` 计算配对结果，`deciding` 核对摘要，`reported` 保存建议 |
| 人工回滚 | 发布人调用 `master.rollback(task_id, actor=actor, reason=reason)`。复核恢复指针并追加回滚记录，保留原始决策 |

沙箱只改变本地指针。补证请求和第三方纠错草稿留在本机等待人工处理。正式采集和真实发布需要另外的授权及接入流程。

## 中断后如何继续

1. 用 `service.load(task_id)` 查看最后一条审计事件、状态、用量和产物引用。暂停任务先调用 `service.resume(task_id, actor=actor)`。
2. 入库后尚未派发抽取、诊断或修订时，恢复原配置并调用 `await master.prepare(task_id)`，不要再次提交原答和用量。复测或决策中断后使用 `retest`。完成的复测直接返回已有报告。
3. 若存在对应的 `started/` 记录却没有完成事件，先核对调用方账单与返回记录。系统会拒绝自动重发该调用。用量不明时检查 `incomplete_fields` 及采样核账记录。
4. 对 `blocked` 和 `budget_exhausted` 检查事件原因。变更授权、事实或预算时另建冻结任务。超额产物保存在 `restricted/audit/`，不会继续送审。

可用[恢复测试](../tests/unit/orchestration/test_workflow_recovery.py)、[历史任务](../tests/regression/test_legacy_approval_recovery.py)和[端到端测试](../tests/e2e/)复现以上边界。
