"""PCR校准软件 - Steinhart-Hart 方程 NTC 热敏电阻温度计算

Steinhart-Hart 方程: 1/T = A + B·ln(R) + C·[ln(R)]³

其中:
  T = 温度 (K)
  R = 阻值 (Ω)
  A, B, C = 系数 (通过最小二乘法从校准点拟合)

NTC 热敏电阻的阻值与温度呈非线性关系。相比简单的 β 参数模型，
S-H 三阶方程在宽温度范围 (0~100°C) 内拟合精度可达 ±0.01°C。

正向: R → T (temperature_from_resistance) — 直接代入方程
反向: T → R (resistance_from_temperature) — 用牛顿迭代法数值求解
"""

import math
import logging
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


class SteinhartHart:
    """
    Steinhart-Hart 方程拟合与温度/阻值互转

    最少需要 3 个校准点进行拟合，建议 4-7 点以获得更好精度。
    拟合使用 numpy.linalg.lstsq (最小二乘法) 求解超定线性方程组。
    """

    def __init__(self):
        self.A: float = 0.0
        self.B: float = 0.0
        self.C: float = 0.0
        self._fitted = False
        self._cal_points: list[tuple[float, float]] = []  # (temp_c, resistance_ohm)

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def calibration_points(self) -> list[tuple[float, float]]:
        return self._cal_points.copy()

    def fit(self, points: list[tuple[float, float]]):
        """
        从校准点拟合 A, B, C 系数 (最小二乘法)

        将 S-H 方程线性化为: 1/T = A + B·ln(R) + C·[ln(R)]³
        设计矩阵 X = [1, ln(R), ln(R)³]，目标向量 y = 1/T
        用 np.linalg.lstsq 求解超定方程组。

        Args:
            points: [(温度°C, 阻值Ω), ...] 至少3个点

        Raises:
            ValueError: 校准点不足3个
        """
        if len(points) < 3:
            raise ValueError("至少需要3个校准点进行拟合")

        self._cal_points = points.copy()

        # 将摄氏度转换为开尔文 (绝对温标)
        T_k = np.array([t + 273.15 for t, _ in points])
        R = np.array([r for _, r in points])
        ln_R = np.log(R)

        # 设计矩阵: [1, ln(R), ln(R)³] — 对应系数 A, B, C
        X = np.column_stack([np.ones(len(points)), ln_R, ln_R ** 3])
        y = 1.0 / T_k

        # 最小二乘法求解: min ||X·coeffs - y||²
        try:
            coeffs, residuals, rank, singular = np.linalg.lstsq(X, y, rcond=None)
            self.A = float(coeffs[0])
            self.B = float(coeffs[1])
            self.C = float(coeffs[2])
            self._fitted = True

            logger.info(f"Steinhart-Hart 系数拟合完成: A={self.A:.6e}, "
                        f"B={self.B:.6e}, C={self.C:.6e}")
        except np.linalg.LinAlgError as e:
            raise ValueError(f"系数拟合失败: {e}")

    def temperature_from_resistance(self, resistance_ohm: float) -> float:
        """
        从阻值计算温度 (使用拟合系数)
        
        Returns:
            温度 (°C)
        """
        if not self._fitted:
            raise RuntimeError("系数未拟合，请先调用 fit()")

        if resistance_ohm <= 0:
            raise ValueError(f"阻值必须为正数: {resistance_ohm}")

        ln_R = math.log(resistance_ohm)
        inv_T = self.A + self.B * ln_R + self.C * (ln_R ** 3)

        if inv_T <= 0:
            raise ValueError(f"计算出的温度无效 (inv_T={inv_T})")

        T_k = 1.0 / inv_T
        return T_k - 273.15

    def resistance_from_temperature(self, temperature_c: float) -> float:
        """
        从温度反算阻值 (牛顿迭代法数值求解)

        S-H 方程无法解析地写成 R = f(T)，需要解非线性方程:
          A + B·ln(R) + C·[ln(R)]³ - 1/T = 0

        使用牛顿迭代法: x_{n+1} = x_n - f(x_n)/f'(x_n)
        初始猜测 x₀ = 8.0 (对应 ln(2981Ω)，典型 NTC 在室温附近的阻值)

        Args:
            temperature_c: 温度 (°C)

        Returns:
            阻值 (Ω)

        Raises:
            ValueError: 迭代发散或导数为零
        """
        if not self._fitted:
            raise RuntimeError("系数未拟合，请先调用 fit()")

        T_k = temperature_c + 273.15
        inv_T = 1.0 / T_k

        # 求解: f(ln_R) = A + B·ln_R + C·(ln_R)³ - 1/T = 0
        def f(ln_r):
            return self.A + self.B * ln_r + self.C * (ln_r ** 3) - inv_T

        def f_prime(ln_r):
            return self.B + 3 * self.C * (ln_r ** 2)

        # 初始猜测 ln(3000) ≈ 8.0，覆盖典型 NTC 阻值范围 (1kΩ ~ 1MΩ)
        x = 8.0
        for _ in range(50):
            fx = f(x)
            if abs(fx) < 1e-12:
                break
            fp = f_prime(x)
            if fp == 0:
                raise ValueError("牛顿迭代发散: 导数为零")
            x = x - fx / fp

        return math.exp(x)

    @staticmethod
    def fit_from_three_points(p1: tuple[float, float],
                              p2: tuple[float, float],
                              p3: tuple[float, float]) -> "SteinhartHart":
        """
        从3个校准点快速创建并拟合
        
        Args:
            p1, p2, p3: (温度°C, 阻值Ω)
        """
        sh = SteinhartHart()
        sh.fit([p1, p2, p3])
        return sh

    def validate(self, test_points: list[tuple[float, float]]) -> dict:
        """
        使用测试点验证拟合精度
        
        Returns:
            {"max_error_c": float, "mean_error_c": float, "errors": list}
        """
        if not self._fitted:
            raise RuntimeError("系数未拟合")

        errors = []
        for temp_true, resistance in test_points:
            temp_calc = self.temperature_from_resistance(resistance)
            error = abs(temp_calc - temp_true)
            errors.append(error)

        return {
            "max_error_c": max(errors) if errors else 0,
            "mean_error_c": sum(errors) / len(errors) if errors else 0,
            "errors": errors,
        }
