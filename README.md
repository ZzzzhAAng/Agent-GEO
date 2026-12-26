# AgentGEO

AgentGEO 是面向**企业实体可见度优化**（Generative Engine Optimization）的核心平台：观测 AI 回答及其来源证据，诊断可见度缺口，规划并生成内容优化方案，经事实核验与人工审批后复测，并基于配对统计作保留/回滚决策。

本仓库只保留可协作开发的企业版核心平台代码，不包含旧研究引擎与实验数据。开发总纲（里程碑、架构与验收标准）见 [development-plan.md](development-plan.md)。

## 目录结构

```text
agentgeo/                  核心平台 Python 包
├── agents/                主 Agent 与子 Agent（诊断 / 策略规划 / 优化 / 核验 / 决策）及任务图执行器
├── core/                  任务、事实、版本、样本等核心契约（Pydantic）
├── entity_factory/        实体画像、问集生成与评估规则
├── knowledge/             实体、事实历史与信息资产契约
├── llm/                   模型路由、用量统计与预算台账
├── measurement/           可见度测量、证据解析、配对统计与诊断
├── optimization/          版本管理、页面协调、实体规划 / 执行 / 核验
├── projects/              项目状态机、存储、审批、发布与决策循环
├── providers/             外部观测渠道适配器（火山方舟 Ark）
└── tools/                 11 个内容优化工具与注册表
scripts/                   命令行入口（generate_question_set.py）
tests/unit/                核心单元测试
development-plan.md        开发总纲（里程碑与任务）
```

## 快速开始

环境要求：Python 3.12（已在 `.venv` 验证），依赖见 [requirements.txt](requirements.txt)。

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

运行核心单元测试：

```bash
python -m unittest discover -s tests -t .
```

## 问集生成 CLI

`scripts/generate_question_set.py` 生成等待人工复核的 LLM 问集候选。默认是 dry-run，加 `--execute` 才真实调用模型 API：

```bash
python scripts/generate_question_set.py --help
```

## 开发计划

当前里程碑状态、Agent 架构与下一阶段工作见 [development-plan.md](development-plan.md)。

## 参考资料

Refs.
arXiv:2311.09735
arXiv:2603.09296 & https://github.com/Ch1nyzzz/AgentGEO
