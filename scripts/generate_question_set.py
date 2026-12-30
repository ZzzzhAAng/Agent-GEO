"""Generate an LLM question-set candidate that still needs human review.

The library API lives in ``agentgeo.question_bank.model_generator``.
All paths, credentials and industry context are explicit CLI arguments; this
entry point does not read the local experiment workspace or a default API-key
file.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentgeo.knowledge.profile import EntityProfile
from agentgeo.llm.deepseek import DEFAULT_MODEL, build_deepseek_model
from agentgeo.llm.factory import read_api_key
from agentgeo.question_bank.artifacts import write_generation_artifacts
from agentgeo.question_bank.model_generator import generate_question_set_with_llm


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--api-key-line", type=int, default=1)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--industry", required=True)
    parser.add_argument("--category", required=True)
    parser.add_argument("--target-platform", action="append", dest="target_platforms")
    parser.add_argument("--intent-counts", type=json.loads, help="JSON object of intent quotas")
    parser.add_argument("--split-counts", type=json.loads, help="JSON object of development and hidden_validation quotas")
    parser.add_argument("--execute", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    profile = EntityProfile.model_validate(
        json.loads(args.profile.read_text(encoding="utf-8"))
    )
    if not args.execute:
        print("dry-run：将调用", args.model, "；加 --execute 才真实调用 API")
        print("profile:", profile.entity_name, "facts:", len(profile.facts))
        return 0

    api_key = read_api_key(args.api_key_file, args.api_key_line)
    model = build_deepseek_model(api_key, model=args.model)
    result = generate_question_set_with_llm(
        profile,
        model,
        industry=args.industry,
        category=args.category, intent_counts=args.intent_counts, split_counts=args.split_counts,
        target_platforms=tuple(args.target_platforms or ("火山方舟",)),
    )
    write_generation_artifacts(
        result,
        candidate_path=args.out,
        raw_path=args.raw,
        manifest_path=args.manifest,
        model_name=args.model,
        api_key_line=args.api_key_line,
    )
    print(
        json.dumps(
            {
                "candidate": str(args.out),
                "status": result.candidate.status,
                "n": result.candidate.n,
                "attempts": len(result.attempts),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
