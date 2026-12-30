"""模型编辑工具共用的输入。正文、上下文和修订信息只能由调用方注入。"""
from pydantic import BaseModel, ConfigDict, Field


class ContentToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target_content: str = Field(min_length=1, description="本次可编辑的正文")
    context_before: str = Field("", description="只读上文")
    context_after: str = Field("", description="只读下文")
    core_idea: str = Field("", description="主题及本轮编辑要求")
    previous_modifications: str = Field("", description="须保留的既有修改")
