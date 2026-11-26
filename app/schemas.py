"""请求 / 响应用到的 Pydantic 模型与输入归一化。"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .recipe import parse_coefficient

Kind = Literal["original", "retest"]

MAX_RECIPE_DEFINITIONS = 5_000
MAX_RECIPE_TERMS = 20_000
MAX_RECIPE_TERMS_TOTAL = 50_000
MAX_HELD_OUT_SEG_NOS = 1_000
MAX_CHECK_FEATURES = 500

# 允许直接传中文“原测 / 复测”
KIND_INPUT_ALIASES = {
    "original": "original",
    "原测": "original",
    "retest": "retest",
    "复测": "retest",
}


def _strict_int(v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError("必须是整数（厘米），不接受小数或布尔值")
    return v


class ArchiveIn(BaseModel):
    hole_code: str = Field(default="ZK-001", min_length=1, max_length=64)
    indicator_code: str = Field(default="Au", min_length=1, max_length=32)
    total_depth_m: int = Field(..., description="整米孔深，单位：米，正整数")

    @field_validator("hole_code", "indicator_code")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空")
        return v

    @field_validator("total_depth_m", mode="before")
    @classmethod
    def _depth_int(cls, v: object) -> int:
        v = _strict_int(v)
        if v <= 0:
            raise ValueError("total_depth_m 必须为正整数")
        return v


class AssayIn(BaseModel):
    """新增化验。深度为整数厘米，[start_cm, end_cm)。"""

    seg_no: str = Field(..., min_length=1, max_length=64, description="样段号")
    start_cm: int
    end_cm: int
    grade: float = Field(..., description="品位（任意有限数值，不限制正负）")
    kind: Kind

    @field_validator("seg_no")
    @classmethod
    def _seg_strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("样段号不能为空")
        return v

    @field_validator("start_cm", "end_cm", mode="before")
    @classmethod
    def _cm_int(cls, v: object) -> int:
        return _strict_int(v)

    @field_validator("kind", mode="before")
    @classmethod
    def _kind_alias(cls, v: object) -> object:
        if isinstance(v, str):
            key = v.strip()
            mapped = KIND_INPUT_ALIASES.get(key) or KIND_INPUT_ALIASES.get(key.lower())
            if mapped:
                return mapped
        return v

    @field_validator("grade")
    @classmethod
    def _grade_finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("grade 必须是有限数值")
        return v

    @model_validator(mode="after")
    def _check_range(self) -> "AssayIn":
        if self.start_cm < 0:
            raise ValueError("start_cm 不能为负")
        if self.start_cm >= self.end_cm:
            raise ValueError("必须满足 start_cm < end_cm（含起不含止）")
        return self


class AssayCorrectionIn(BaseModel):
    """更正：所有字段均可只传需要修改的部分。"""

    start_cm: int | None = None
    end_cm: int | None = None
    grade: float | None = None
    kind: Kind | None = None

    @field_validator("start_cm", "end_cm", mode="before")
    @classmethod
    def _cm_int(cls, v: object) -> int | None:
        if v is None:
            return None
        return _strict_int(v)

    @field_validator("kind", mode="before")
    @classmethod
    def _kind_alias(cls, v: object) -> object:
        if isinstance(v, str):
            key = v.strip()
            mapped = KIND_INPUT_ALIASES.get(key) or KIND_INPUT_ALIASES.get(key.lower())
            if mapped:
                return mapped
        return v

    @field_validator("grade")
    @classmethod
    def _grade_finite(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("grade 必须是有限数值")
        return v

    @model_validator(mode="after")
    def _check_range(self) -> "AssayCorrectionIn":
        if self.start_cm is not None and self.start_cm < 0:
            raise ValueError("start_cm 不能为负")
        if (
            self.start_cm is not None
            and self.end_cm is not None
            and self.start_cm >= self.end_cm
        ):
            raise ValueError("必须满足 start_cm < end_cm（含起不含止）")
        return self


class CancelIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class ConfirmIn(BaseModel):
    version: int = Field(..., description="确认处理的版号；必须等于该米当前待处理版号")

    @field_validator("version", mode="before")
    @classmethod
    def _version_int(cls, v: object) -> int:
        return _strict_int(v)


# --------------------------------------------------------------------------- #
# 留出样段取用核查（只读）
# --------------------------------------------------------------------------- #
class RecipeTermIn(BaseModel):
    """配方中的一项：直接取某米段版的品位，或引用另一中间项。"""

    meter_no: int | None = Field(default=None, description="米段号（1 起）")
    version: int | None = Field(default=None, description="版号（精确匹配，不回落现行版）")
    ref: str | None = Field(default=None, max_length=64, description="引用另一中间项/特征的 id")
    weight: Fraction = Field(..., description="精确分数权重，支持 2 / '1/3' / '0.25'")

    @field_validator("weight", mode="before")
    @classmethod
    def _weight(cls, v: object) -> Fraction:
        return parse_coefficient(v)

    @field_validator("ref")
    @classmethod
    def _ref_strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("ref 不能为空字符串")
        return v

    @field_validator("meter_no", "version", mode="before")
    @classmethod
    def _int_or_none(cls, v: object) -> int | None:
        if v is None:
            return None
        return _strict_int(v)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "RecipeTermIn":
        direct = self.meter_no is not None or self.version is not None
        if self.ref is not None and direct:
            raise ValueError("单项只能二选一：直接取米段版，或 ref 引用中间项")
        if self.ref is None:
            if self.meter_no is None or self.version is None:
                raise ValueError("直接项必须同时给出 meter_no 与 version")
            if self.meter_no < 1:
                raise ValueError("meter_no 必须 >= 1")
            if self.version < 0:
                raise ValueError("version 必须 >= 0")
        return self


class RecipeDefinitionIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    terms: list[RecipeTermIn] = Field(..., min_length=1, max_length=MAX_RECIPE_TERMS)

    @field_validator("id")
    @classmethod
    def _id_strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("定义 id 不能为空")
        return v


def _strip_unique(values: list[str], *, field: str, limit: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        v = raw.strip()
        if not v:
            raise ValueError(f"{field} 中不能有空白样段号/特征名")
        if v not in seen:
            seen.add(v)
            out.append(v)
    if not out:
        raise ValueError(f"{field} 不能为空")
    if len(out) > limit:
        raise ValueError(f"{field} 去重后不能超过 {limit} 项")
    return out


class HeldOutUsageCheckIn(BaseModel):
    """只读核查：给定留出样段号、待查特征与取数配方。"""

    held_out_seg_nos: list[str] = Field(
        ..., min_length=1, max_length=MAX_HELD_OUT_SEG_NOS,
        description="留作验证的样段号",
    )
    features: list[str] = Field(
        ..., min_length=1, max_length=MAX_CHECK_FEATURES,
        description="待查特征名；必须是配方中的定义 id",
    )
    recipe: list[RecipeDefinitionIn] = Field(
        ..., min_length=1, max_length=MAX_RECIPE_DEFINITIONS,
        description="取数配方：直接取米段版品位，或用 ref 复用中间项",
    )

    @field_validator("held_out_seg_nos")
    @classmethod
    def _seg_nos(cls, v: list[str]) -> list[str]:
        return _strip_unique(v, field="held_out_seg_nos",
                            limit=MAX_HELD_OUT_SEG_NOS)

    @field_validator("features")
    @classmethod
    def _features(cls, v: list[str]) -> list[str]:
        return _strip_unique(v, field="features", limit=MAX_CHECK_FEATURES)

    @model_validator(mode="after")
    def _recipe_size(self) -> "HeldOutUsageCheckIn":
        total = sum(len(d.terms) for d in self.recipe)
        if total > MAX_RECIPE_TERMS_TOTAL:
            raise ValueError(
                f"配方总项数不能超过 {MAX_RECIPE_TERMS_TOTAL}（当前 {total}）"
            )
        return self
