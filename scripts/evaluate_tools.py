"""运行离线工具消融，打印按语义簇汇总的 JSON，不访问网络或发布。"""
import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pydantic import ValidationError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--schema", action="store_true", help="打印对照输入契约")
    inputs.add_argument("--input", type=Path, help="已冻结的沙箱对照文件")
    parser.add_argument("--structure", action="store_true", help="只运行独立的单页结构消融")
    args = parser.parse_args()
    if args.structure:
        from agentgeo.page.structure_study import StructureStudy as Study, run_structure_study as run
    else:
        from agentgeo.orchestration.tool_study import ToolStudy as Study, run_study as run
    try:
        if args.schema:
            report = Study.model_json_schema()
        else:
            study = Study.model_validate_json(args.input.read_text(encoding="utf-8"))
            report = asyncio.run(run(study))
    except ValidationError as exc:
        parser.error(str(exc.errors(include_input=False, include_context=False, include_url=False)))
    except (OSError, ValueError, PermissionError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
