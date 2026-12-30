# 单工具离线对照

[对照脚本](../scripts/evaluate_tools.py)从同一个冻结快照分别生成原稿对照、简单补齐和各单工具候选。每组使用相同的开发题、资产、事实、来源顺序和预算上限。脚本不联网，不创建正式任务，不发布候选。

```bash
python scripts/evaluate_tools.py --schema
python scripts/evaluate_tools.py --input docs/examples/tool-study.json
```

## 复现实验

[合成示例](examples/tool-study.json)含一页产品资料和一页公开手册。企业版服务期限已经从 15 天变为 30 天，部署方式保持不变。开发题只关联期限。两道留出题分属服务期限和部署方式两个独立语义簇。模型组使用手写的固定响应，费用字段也是演示数据。

| 组别 | 期限答对 | 部署答对 | 旧错消除 | 整组核验 | 重复执行相同 | 两次费用合计（元） |
|---|---|---|---|---|---|---:|
| 原稿 | 否 | 是 | 否 | 基线 | 不适用 | 0 |
| 简单补齐 | 否 | 是 | 否 | 退回 | 是 | 0 |
| 原位纠错 | 是 | 是 | 是 | 通过 | 是 | 0 |
| 事实表 | 否 | 是 | 否 | 退回 | 是 | 0 |
| 公开依据链接 | 否 | 是 | 否 | 退回 | 是 | 0 |
| 实体融入（回放） | 是 | 是 | 是 | 通过 | 是 | 0.0002 |
| 前置摘要（回放） | 是 | 是 | 否 | 退回 | 是 | 0.0002 |

该例中，前置摘要提升了本地抽取结果，正文仍有旧期限。核验器保留了 `cross_source_conflict`，因此该候选不可采纳。这个样本只说明流程能发现这种不一致。它无法用于比较线上工具收益、模型能力或厂商价格。

## 准备自己的输入

1. 使用已核对的 `TaskPlan` 和 `EntityRunScope`。范围需为 `sandbox` 和 `edit_tool="auto"`。项目与任务都须明确许可简单补齐和各待测工具。任务须允许编辑目标资产。
2. 用 `development_query_id` 和 `asset_id` 指定开发题与资产。开发题须有批准事实。每道留出题在项目问集中标明独立的 `cluster_id` 和 `relevant_fact_ids`，开发题和留出题不得共用问题或语义簇。
3. 按冻结语料的资产 ID 顺序填写 `source_order`。可用 `target_element_ids` 预先圈定允许改字的段落、列表项或单元格。未指定时按整篇正文保护。检索分块、Top-k 和可见字符上限由 `retrieval` 冻结。
4. `tools` 只填写要额外检验的工具。原稿和 `approved_fact_insertion` 自动加入，后者沿用已有的精确否定句兼容规则。每项编辑都在首次结果上再执行一次。每组至少预留两轮、两次工具调用，模型组另外需要两次调用的 Token 和费用额度。
5. `entity_injection` 和普通 `bluf_optimization` 分别提供两份离线响应，注明模型、Token 和费用。脚本通过原工具接口回放。缺失数据会使校验失败。评测期间没有真实调用费用。由截断记录触发的本地 BLUF 提取另见[原文区间测试](../tests/unit/optimization/test_faq_and_excerpt_verification.py)。

## 如何看报告

[实验编排](../agentgeo/orchestration/tool_study.py)只把开发任务交给编辑器。各组初稿完成并核验后，[评分模块](../agentgeo/measurement/metrics/tool_study.py)才使用留出问题。每道题通过固定检索器查找可见原文，按与问题共有的中文双字词和英文数字词数量选择一句作答。并列时取检索顺序靠前的句子。评分读取答案后才比对批准事实。缺失答案、限定不完整或同句冲突均不得分。

| 字段 | 口径 |
|---|---|
| `input_sha256` | 规范化输入的指纹，包含问集、权限、来源版本、检索配置、预算、模型回放及编辑范围 |
| `fact_retention` | 该簇相关的原有正确事实中，改后仍由同一份资料支持的比例，按资产和事实 ID 去重 |
| `error_elimination` | 原来存在明确冲突的资产和事实对中，已消除冲突且具备正确依据的比例。只删除原值不得分 |
| `scope_accuracy` | 该簇有版本或条件的事实中，目标页正确保留限定且无冲突的比例 |
| `holdout_accuracy` | 该簇回答完整支持全部相关事实的题数占比。前三项和本项均给分子、分母，零分母返回 `null` |
| `macro_holdout_accuracy`、`delta_pp` | 语义簇等权平均正确率，以及相对原稿、简单补齐的百分点变化。每簇另报对应变化 |
| `non_target_changed` | 核对指定文字范围与工具管理的内容区之外的 HTML、链接及其他资产。工具管理区有独立核验 |
| `repeat_identical` | 在第一份候选上再次执行是否返回无变化。首轮失败或原稿对照返回 `null` |
| `tool_calls`、`model_calls`、`tokens`、`cost_cny` | 每组两次执行的总量。所有语义簇共用这份候选，不按簇重复计费 |
| `verification`、`issues`、`eligible` | 区分原稿、无变化、通过、退回和执行受阻。受阻组沿用原稿评分，退回组保留原始得分用于诊断。出现无关变化或重复不一致会失去对照资格。该字段不授予发布权限 |

## 单页结构消融

只改变目标区域内的 HTML 排版，对照原稿与 `structure_optimization`。该实验使用独立的单页输入，企业任务的工具许可保持不变。

```bash
python scripts/evaluate_tools.py --structure --schema
python scripts/evaluate_tools.py --structure --input docs/examples/structure-study.json
```

使用[合成样本](examples/structure-study.json)可复现一次退化。两份固定回复把“标准版”和“企业版”分别改成三级标题，部署说明留在后面的段落。HTML 核验通过，文字、链接和区域外内容未变，重复执行一致。可见正文把标题与段落分行，抽取器无法再从同一句取得版本和对应结论。

| 留出语义簇 | 原稿完整抽取 | 调整后完整抽取 |
|---|---:|---:|
| 部署方式 | 2/2 | 0/2 |
| 试用期限 | 1/1 | 1/1 |
| 数据导出（区域外） | 1/1 | 1/1 |
| 各簇等权平均 | 100% | 66.67% |

同一份样本改用[版本和结论同项的列表](../tests/integration/test_page_structure_study.py)，四道题均完整抽取，与原稿持平。两次回放合计 320 个模拟 Token、0.0002 元示例费用，无实际 API 调用。该反例说明结构变化可能拆散限定条件。它不能估计真实渠道的平均效果，结构优化继续限于单页。

### 替换输入与判读

1. 用 `ContentVersion.create` 生成含正文指纹的 `original`，用 `target_element_id` 唯一指定允许调整内部排版的可见元素。目标或上级元素隐藏时拒绝运行。锁定检索参数、预算、开发题和留出题。开发题与留出题不能重复或共用语义簇。
2. 每道留出题的 `expected_excerpt` 标注原稿可见正文中唯一出现的连续原句，含主体、版本和条件，去掉句末标点。编辑器只接收原稿、开发要求和目标范围。评分器在两轮编辑后使用留出题，报告只列题号与统计。
3. `replay.replies` 依次提供原稿上的编辑结果、在首轮候选上重复执行的结果和各自用量。内容、链接、区域外结构变化或重复不一致会使 `assessment` 为 `invalid_candidate`。首轮未通过校验时不计算候选分数。仅第二轮失败时保留首轮分数供排查，`repeat_identical` 为 `false`，`issue` 以 `repeat_` 开头。
4. `retained`、`retrieved`、`extracted` 分别统计完整摘录在可见正文、检索提供的单个片段和抽取结果中连续出现的题数。`delta_pp` 为各簇等权完整抽取率相对原稿的百分点变化。分母是各簇题数，属于本地抽取指标。
5. `verification` 只表示编辑检查结果。任一完整摘录被拆散、原本可检索的摘录丢失或原本可抽取的题目退化，`assessment` 即为 `regression`。无增益记为 `no_gain`，有改善且未退化记为 `needs_replication`。任何结果都不会自动开放企业编辑权限。
