"""取数配方的精确系数展开（纯领域逻辑，不碰数据库 / Web）。

配方是一个有向无环图：

* 一个「定义」由若干「项」组成；
* 每项要么直接取某个米段版的品位（``meter_no`` + ``version``），
  要么引用另一「定义」（``ref``，即复用中间项）；
* 每项带一个精确分数权重。

本模块把整张图按 (米段号, 版号) 归并成净系数，使用 ``Fraction`` 做
精确有理数运算，因此 ``1/3 + 1/3 + 1/3 - 1`` 一定等于 0，而不是浮点噪声。

复杂度：每个定义只计算一次系数表（记忆化），父项复用子项的整张表，
**不会**沿着每条引用路径逐条展开——多条路径共享同一中间项时，
路径数可能指数爆炸，而这里的代价只与“定义 × 叶子数”有关。
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Mapping, Sequence

# 单个系数字符串的长度上限，避免用超长小数/指数串拖垮解析。
MAX_COEFFICIENT_TEXT = 100
# 十进制指数上限（如 1e10000 需要生成一万位整数，直接拒绝）。
MAX_DECIMAL_EXPONENT = 10_000
# 展开时允许处理的系数条目总量上限（定义数 × 每个定义的叶子数），
# 防止“每层都引用上一层并新增少量项”的配方把合并代价推得过高。
MAX_EXPANSION_WORK = 2_000_000
# 单个净系数的分子/分母位数上限。逐层乘分数会放大分母（如 5000 层 1/3），
# 这里显式拒绝而不是让大整数运算失控。
MAX_COEFFICIENT_BITS = 8_192

MeterVersion = tuple[int, int]
CoefficientMap = dict[MeterVersion, Fraction]


class RecipeError(ValueError):
    """配方结构或系数非法；由 API 层转换成 422。"""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def parse_coefficient(value: object) -> Fraction:
    """把输入的权重解析成精确分数。

    支持：
    * 整数（``2`` / ``-1``）；
    * 分数字符串（``"1/3"``、``"-3/4"``）；
    * 十进制字符串（``"0.25"``、``"1e-3"``）；
    * JSON 浮点数——按它的最短十进制表示解析（``0.1`` -> ``1/10``），
      避免二进制浮点误差影响“净系数是否为零”的判定。

    布尔值、NaN / Infinity、零分母一律拒绝。
    """

    if isinstance(value, bool):
        raise ValueError("weight 必须是数值，不接受布尔值")
    if isinstance(value, int):
        result = Fraction(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("weight 必须是有限数值")
        result = Fraction(Decimal(repr(value)))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("weight 不能为空")
        if len(text) > MAX_COEFFICIENT_TEXT:
            raise ValueError(f"weight 字符串不能超过 {MAX_COEFFICIENT_TEXT} 个字符")
        try:
            dec = Decimal(text)
        except InvalidOperation:
            dec = None
        if dec is not None:
            if not dec.is_finite():
                raise ValueError("weight 必须是有限数值")
            if abs(dec.adjusted()) > MAX_DECIMAL_EXPONENT:
                raise ValueError("weight 的十进制指数过大")
            result = Fraction(dec)
        else:
            try:
                result = Fraction(text)
            except (ValueError, ZeroDivisionError):
                raise ValueError(
                    "weight 需为整数、'a/b' 分数串或十进制数值串"
                ) from None
    else:
        raise ValueError("weight 需为整数、字符串或浮点数")

    if (
        result.numerator.bit_length() > MAX_COEFFICIENT_BITS
        or result.denominator.bit_length() > MAX_COEFFICIENT_BITS
    ):
        raise ValueError("weight 的数值过大")
    return result


def coefficient_text(value: Fraction) -> str:
    """净系数的稳定字符串形式：整数写 '2'，分数写 '1/2'，零写 '0'。"""
    if value == 0:
        return "0"
    return str(value)


def _build_definitions(definitions: Sequence[Any]) -> dict[str, list[Any]]:
    defs: dict[str, list[Any]] = {}
    for definition in definitions:
        def_id = definition.id
        if def_id in defs:
            raise RecipeError(
                "recipe_duplicate_definition",
                f"配方中定义 {def_id} 重复出现",
                definition=def_id,
            )
        defs[def_id] = list(definition.terms)
    return defs


def _topological_order(defs: Mapping[str, Sequence[Any]]) -> list[str]:
    """依赖在前的拓扑序；发现环或未知引用时抛 RecipeError。

    迭代式 DFS（避免深配方触发 Python 递归上限）。
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {name: WHITE for name in defs}
    order: list[str] = []

    for root in defs:
        if color[root] != WHITE:
            continue
        color[root] = GRAY
        stack: list[tuple[str, Any]] = [(root, iter(defs[root]))]
        path: list[str] = [root]

        while stack:
            node, terms = stack[-1]
            descend_into: str | None = None
            for term in terms:
                ref = term.ref
                if ref is None:
                    continue
                if ref not in defs:
                    raise RecipeError(
                        "recipe_unknown_ref",
                        f"定义 {node} 引用了不存在的中间项 {ref}",
                        definition=node,
                        ref=ref,
                    )
                state = color[ref]
                if state == GRAY:
                    start = path.index(ref)
                    cycle = path[start:] + [ref]
                    raise RecipeError(
                        "recipe_cycle",
                        "配方存在循环引用：" + " -> ".join(cycle),
                        cycle=cycle,
                    )
                if state == WHITE:
                    descend_into = ref
                    break

            if descend_into is not None:
                color[descend_into] = GRAY
                path.append(descend_into)
                stack.append((descend_into, iter(defs[descend_into])))
                continue

            stack.pop()
            path.pop()
            color[node] = BLACK
            order.append(node)

    return order


def _reachable(defs: Mapping[str, Sequence[Any]], roots: Sequence[str]) -> set[str]:
    need: set[str] = set()
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in need:
            continue
        need.add(name)
        for term in defs[name]:
            if term.ref is not None:
                stack.append(term.ref)
    return need


def _guard_coefficient_size(
    def_id: str, coefficients: Mapping[MeterVersion, Fraction]
) -> None:
    for value in coefficients.values():
        if (
            value.numerator.bit_length() > MAX_COEFFICIENT_BITS
            or value.denominator.bit_length() > MAX_COEFFICIENT_BITS
        ):
            raise RecipeError(
                "recipe_coefficient_too_large",
                f"定义 {def_id} 展开后的系数过大，请减少嵌套层数或改用更简单的权重",
                definition=def_id,
            )


def expand_feature_coefficients(
    definitions: Sequence[Any],
    features: Sequence[str],
) -> dict[str, CoefficientMap]:
    """把配方展开成“每个特征 -> {(米段号, 版号): 精确净系数}”。

    * 同一 (米段号, 版号) 的多条来源（直接项或经过任意条中间项路径）
      全部精确相加；
    * 净系数为 0 的键仍保留在返回表里（值为 0），由调用方决定
      “不算取用”的表达方式；
    * 每个定义只算一次，复用时直接搬运整张系数表。
    """

    defs = _build_definitions(definitions)
    missing_features = [f for f in features if f not in defs]
    if missing_features:
        raise RecipeError(
            "recipe_feature_not_defined",
            "待查特征在配方中没有定义：" + ", ".join(missing_features),
            features=missing_features,
        )

    order = _topological_order(defs)
    need = _reachable(defs, features)

    cache: dict[str, CoefficientMap] = {}
    work = 0
    for def_id in order:
        if def_id not in need:
            continue
        coefficients: CoefficientMap = {}
        for term in defs[def_id]:
            weight: Fraction = term.weight
            if term.ref is None:
                key = (int(term.meter_no), int(term.version))
                coefficients[key] = coefficients.get(key, Fraction(0)) + weight
                work += 1
            else:
                # 关键：复用子定义的整张系数表，而不是展开它的所有路径。
                child = cache[term.ref]
                work += len(child)
                if work > MAX_EXPANSION_WORK:
                    raise RecipeError(
                        "recipe_too_complex",
                        "配方的系数合并量超过上限，请拆分后分次核查",
                        limit=MAX_EXPANSION_WORK,
                    )
                for key, child_coefficient in child.items():
                    coefficients[key] = (
                        coefficients.get(key, Fraction(0))
                        + weight * child_coefficient
                    )
        _guard_coefficient_size(def_id, coefficients)
        cache[def_id] = coefficients

    return {feature: cache[feature] for feature in features}


def split_zero(
    coefficients: Mapping[MeterVersion, Fraction],
) -> tuple[list[tuple[MeterVersion, Fraction]], list[MeterVersion]]:
    """拆成（非零项, 净系数为零的键），按键排序保证输出稳定。"""
    non_zero = [
        (key, value)
        for key, value in sorted(coefficients.items())
        if value != 0
    ]
    zero = [key for key, value in sorted(coefficients.items()) if value == 0]
    return non_zero, zero
