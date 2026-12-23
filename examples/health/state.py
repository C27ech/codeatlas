"""合成状态模型：用于验证字段命名、同形计算与撤销传播。

@domain int
@assume 字段初值与扣减量均为数学整数；函数 docstring 中的 @pre 是正常返回前提
"""
from dataclasses import dataclass


@dataclass
class PlayerState:
    field_18: int
    field_24: int


@dataclass
class InventoryState:
    field_18: int


def clamp_sub(amount: int, d: int) -> int:
    """通用钳位扣减：结果下界为零，不包含任何业务名称。"""
    return max(0, amount - d)


def update_health(state: PlayerState, d: int) -> int:
    """更新玩家状态中的 field_18。

    @pre d >= 0
    """
    before = state.field_18
    after = clamp_sub(before, d)
    state.field_18 = after
    return after


def update_shield(state: PlayerState, d: int) -> int:
    """更新同一类型中的 field_24；与生命值算法同形但业务用途不同。

    @pre d >= 0
    """
    before = state.field_24
    after = clamp_sub(before, d)
    state.field_24 = after
    return after


def update_inventory(state: InventoryState, d: int) -> int:
    """扣减同名但不同属主的 InventoryState.field_18，没有界面线索。

    @pre d >= 0
    """
    before = state.field_18
    after = clamp_sub(before, d)
    state.field_18 = after
    return after


def read_health_bar(state: PlayerState) -> int:
    """把 PlayerState.field_18 的读取值送入 health_bar 显示组件。"""
    return health_bar(state.field_18)


def read_shield_bar(state: PlayerState) -> int:
    """把 PlayerState.field_24 的读取值送入 shield_bar 显示组件。"""
    return shield_bar(state.field_24)


def read_around_unknown(state: PlayerState, probe: "Rule") -> int:
    """读取旧值，经未知回调后再读同一字段；外部写入可能改变字段，两次读取必须分开。

    @pre probe 若返回，则其返回值不参与字段计算
    """
    first = state.field_18
    probe(state.field_24)
    second = state.field_18
    return second - first
