"""单工具离线评测共用的两次固定响应及用量记账。"""
from decimal import Decimal

from pydantic import Field

from agentgeo.core import BudgetLimits, ContractModel

from .base import ChatResponse


class RecordedReply(ContractModel):
    content: str = Field(min_length=1)
    tokens: int = Field(ge=1)
    cost_cny: Decimal = Field(ge=0, allow_inf_nan=False)


class Replay(ContractModel):
    model: str = Field(min_length=1)
    replies: tuple[RecordedReply, RecordedReply]

    def check_budget(self, limits: BudgetLimits) -> None:
        if (min(limits.max_rounds, limits.max_tool_calls, limits.max_model_calls) < 2
                or sum(r.tokens for r in self.replies) > limits.max_tokens
                or (limits.max_cost_cny is not None
                    and sum(r.cost_cny for r in self.replies) > limits.max_cost_cny)):
            raise ValueError("模型回放的两次用量超过冻结额度")


class ReplayModel:
    """只消费已录制的响应。即使配置了模型密钥，也不创建外部客户端。"""
    def __init__(self, replay: Replay):
        self.model = replay.model
        self.replies = iter(replay.replies)

    def invoke(self, request, *, budget):
        reply = next(self.replies)
        reservation = budget.reserve_model_call(reply.tokens, reply.cost_cny)
        reservation.settle(tokens=reply.tokens, cost_cny=reply.cost_cny)
        return ChatResponse(content=reply.content, model=self.model)
