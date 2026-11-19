"""请求体的 Pydantic 模型（结构校验；几何语义校验在 geo.py 中做）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_PARCELS = 40
MAX_WELLS = 100


def _coerce_id(v: Any) -> Any:
    """编号允许字符串或整数，统一归一成字符串。"""
    if isinstance(v, bool):
        raise ValueError("编号必须是非空字符串或整数")
    if isinstance(v, int):
        return str(v)
    return v


class ParcelIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    geometry: dict[str, Any]

    _coerce = field_validator("id", mode="before")(_coerce_id)


class WellIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    geometry: dict[str, Any]

    _coerce = field_validator("id", mode="before")(_coerce_id)


class InitRequest(BaseModel):
    """首次提交：区域 + 全部宗地 + 全部井。"""
    region: dict[str, Any]
    parcels: list[ParcelIn] = Field(min_length=1, max_length=MAX_PARCELS)
    wells: list[WellIn] = Field(default_factory=list, max_length=MAX_WELLS)


class ReplaceRequest(BaseModel):
    """整批替换指定宗地：携带所见修订号 + 这些宗地的完整新边界。"""
    base_revision: int = Field(ge=1)
    parcels: list[ParcelIn] = Field(min_length=1, max_length=MAX_PARCELS)


class SplitMergeRequest(BaseModel):
    """分宗/并宗批次。

    为兼容不同客户端的命名习惯，基准修订号与组列表接受若干常见别名；
    组内旧编号可写成编号列表，新宗地写成 `{id, geometry}` 数组。
    业务语义校验（形态、编号唯一性、范围一致、整版核查）在 lineage.py 中做。
    """
    base_revision: int = Field(ge=1)
    groups: list[Any] = Field(min_length=1, max_length=MAX_PARCELS)

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        from .lineage import BASE_REVISION_KEYS, GROUP_KEYS

        data = dict(data)
        if "base_revision" not in data:
            for key in BASE_REVISION_KEYS:
                if key in data:
                    data["base_revision"] = data[key]
                    break
        if "groups" not in data:
            for key in GROUP_KEYS:
                if key in data:
                    data["groups"] = data[key]
                    break
        # 只提交一组时允许直接传对象；统一下沉为列表。
        groups = data.get("groups")
        if isinstance(groups, dict):
            data["groups"] = [groups]
        return data
