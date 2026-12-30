"""校验已审核的产品接入 JSON，指定任务目录时创建草稿。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pydantic import ValidationError

from agentgeo.orchestration import EnterpriseMasterAgent, ProductIntake
from agentgeo.projects import ProjectTaskService, ProjectTaskStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--schema", action="store_true", help="打印产品接入 JSON Schema")
    inputs.add_argument("--input", type=Path, help="已审核的产品接入文件")
    parser.add_argument("--store", type=Path, help="创建项目草稿的目录，省略时仅校验")
    parser.add_argument("--actor", help="创建草稿的操作人")
    args = parser.parse_args()
    if args.schema:
        print(json.dumps(ProductIntake.model_json_schema(), ensure_ascii=False, indent=2))
        return 0
    if args.store and not (args.actor or "").strip():
        parser.error("创建任务请指定 --actor")
    try:
        intake = ProductIntake.model_validate_json(args.input.read_text(encoding="utf-8"))
        plan, scope = intake.build()
        report = {
            "task_id": intake.task_id,
            "product_entity_id": scope.entity_id,
            "measurement_mode": scope.measurement_mode,
            "development_intents": dict(Counter(q.intent.value for q in plan.queries.development_queries())),
            "development_samples": len(plan.queries.development_queries()) * intake.repeats,
            "public_facts": len(scope.task.facts_for_generation()),
            "assets": len(scope.task.snapshot.assets),
            "editable_assets": len(scope.task.authorized_asset_ids),
            "actions": sorted(a.value for a in scope.task.allowed_actions),
            "state": "validated",
        }
        if scope.sampling:
            report["sampling_purpose"] = scope.sampling.purpose
            report["sampling_batches"] = [w.batch_id for w in (scope.sampling.baseline, scope.sampling.followup) if w]
            report["judge_version"] = scope.judge_version
            report["required_metrics"] = [
                m.metric_id for m in (plan.metrics.primary_metric, *plan.metrics.protection_metrics)
            ]
        if args.store:
            service = ProjectTaskService(ProjectTaskStore(args.store))
            master = EnterpriseMasterAgent(service, approvers=frozenset(), publishers=frozenset())
            doc = master.create(plan=plan, scope=scope, actor=args.actor)
            report["state"] = doc.task.state.value
    except ValidationError as exc:
        # 避免把留出题、事实和资产全文写到终端。
        parser.error(json.dumps(exc.errors(include_input=False, include_context=False, include_url=False),
                                ensure_ascii=False))
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
