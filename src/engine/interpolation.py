"""PCR校准软件 - 查表与线性插值

从阻值推算温度的核心流程:
  1. 标准探头在已知温度下测量阻值 → 建立校准点表 [(温度°C, 阻值Ω), ...]
  2. 实际测量时，根据阻值在表中二分查找位置
  3. 用相邻两点线性插值得到温度

查表插值 vs Steinhart-Hart 拟合:
  - 查表插值: 直接使用校准点，精度取决于校准点密度，无需拟合
  - S-H 拟合: 用 3 参数方程描述 R-T 关系，适合内插和外推
  - 本软件两者都支持: 查表用于标准探头测温，S-H 用于 PCR 内部探头校准
"""

from bisect import bisect_left
from typing import Optional


def linear_interpolate(x: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """
    线性插值: y = y1 + (y2 - y1) * (x - x1) / (x2 - x1)

    对 NTC 热敏电阻，R-T 曲线在局部近似线性，因此两点线性插值即可满足精度。
    """
    if x1 == x2:
        raise ValueError("x1 和 x2 不能相等")
    return y1 + (y2 - y1) * (x - x1) / (x2 - x1)


def lookup_temperature(
    resistance_ohm: float,
    lookup_table: list[tuple[float, float]]
) -> float:
    """
    通过二分查找 + 线性插值从阻值获取温度

    NTC 的阻值随温度单调递减 (温度↑ → 阻值↓)，因此可以用 bisect 在有序列表中定位。

    边界处理:
      - 阻值小于表中最小值 → 外推 (用最小两个点)
      - 阻值大于表中最大值 → 外推 (用最大两个点)
      - 正常范围 → 在相邻两点间线性插值

    Args:
        resistance_ohm: 当前测量阻值 (Ω)
        lookup_table: 按阻值升序排列的 [(温度°C, 阻值Ω), ...]

    Returns:
        插值后的温度 (°C)
    """
    if len(lookup_table) < 2:
        raise ValueError("查表至少需要2个点")

    resistances = [r for _, r in lookup_table]

    # bisect_left: 找到第一个 >= resistance_ohm 的位置
    idx = bisect_left(resistances, resistance_ohm)

    if idx == 0:
        # 阻值比表中最小值还小 → 外推 (温度比最高校准温度还高)
        t1, r1 = lookup_table[0]
        t2, r2 = lookup_table[1]
        return linear_interpolate(resistance_ohm, r1, t1, r2, t2)
    elif idx >= len(resistances):
        # 阻值比表中最大值还大 → 外推 (温度比最低校准温度还低)
        t1, r1 = lookup_table[-2]
        t2, r2 = lookup_table[-1]
        return linear_interpolate(resistance_ohm, r1, t1, r2, t2)
    else:
        # 正常插值: 阻值落在 [resistances[idx-1], resistances[idx]] 之间
        t1, r1 = lookup_table[idx - 1]
        t2, r2 = lookup_table[idx]
        return linear_interpolate(resistance_ohm, r1, t1, r2, t2)


def generate_lookup_table(
    calibration_points: list[tuple[float, float]],
    step: float = 0.01
) -> list[dict]:
    """
    生成高精度查表数据 (用于导出 CSV)

    先用校准点拟合 S-H 系数，再在 [T_min, T_max] 区间以 step 步长
    用牛顿迭代反算每个温度对应的阻值，生成密集查表。

    这样生成的表比原始校准点更密集，适合生产环境快速查表。

    Args:
        calibration_points: [(温度°C, 阻值Ω), ...] 校准点
        step: 温度步长 (°C)，默认 0.01

    Returns:
        [{"temperature_c": float, "resistance_ohm": float}, ...]
    """
    from .steinhart import SteinhartHart

    if len(calibration_points) < 3:
        raise ValueError("至少需要3个校准点生成查表")

    # 拟合 S-H 系数，用于在任意温度反算阻值
    sh = SteinhartHart()
    sh.fit(calibration_points)

    temps = sorted(t for t, _ in calibration_points)
    t_min, t_max = temps[0], temps[-1]

    table = []
    t = t_min
    while t <= t_max + step / 2:
        r = sh.resistance_from_temperature(t)
        table.append({
            "temperature_c": round(t, 2),
            "resistance_ohm": round(r, 3),
        })
        t += step

    return table


def evaluate_interpolation_error(
    lookup_table: list[tuple[float, float]],
    test_points: list[tuple[float, float]],
) -> dict:
    """
    评估查表插值误差

    Args:
        lookup_table: 生成的查表
        test_points: 测试点 [(真实温度°C, 阻值Ω), ...]

    Returns:
        {"max_error_c": float, "mean_error_c": float}
    """
    errors = []
    for true_temp, resistance in test_points:
        estimated = lookup_temperature(resistance, lookup_table)
        errors.append(abs(estimated - true_temp))

    return {
        "max_error_c": max(errors) if errors else 0.0,
        "mean_error_c": sum(errors) / len(errors) if errors else 0.0,
    }
