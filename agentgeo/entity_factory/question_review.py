"""兼容旧导入。实现见下列模块。"""
from agentgeo.question_bank.review import (
    require_reviewed_questions,
    create_review_queue,
    write_review_queue,
    apply_review_decisions,
    main,
)

__all__ = [
    "require_reviewed_questions",
    "create_review_queue",
    "write_review_queue",
    "apply_review_decisions",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
