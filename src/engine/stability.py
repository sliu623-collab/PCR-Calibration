"""PCR校准软件 - 温度稳定判据 (时间窗口模式)

与 calibration_engine.py 中 SlidingWindowStability 的区别:
  - StabilityMonitor: 基于时间窗口 (time-based)，用于实时监控面板显示
  - SlidingWindowStability: 基于采样点计数 (sample-count-based)，用于校准引擎状态机

两者判定逻辑相同: 窗口内温度极差 (max-min) ≤ 阈值 → 视为稳定。
不同之处在于窗口定义: 一个按秒，一个按采样点数。
"""

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class StabilityResult:
    """稳定判据结果"""
    is_stable: bool = False
    current_temp: float = 0.0
    max_deviation: float = 0.0          # 窗口内最大偏差 (max-min)
    stable_duration: float = 0.0        # 已连续稳定的时长 (秒)
    target_duration: float = 5.0        # 目标稳定时长 (秒)
    threshold: float = 0.1              # 稳定阈值 (°C)


class StabilityMonitor:
    """
    温度稳定判据 (时间窗口模式): 在最近 duration 秒内，温度极差 ≤ threshold

    用于实时监控面板 (MonitorWidget) 的稳定性指示。
    每收到一个新温度读数，清理超出窗口的旧数据，重新计算极差。

    默认: 连续 5 秒内温度波动 ≤ 0.1°C
    """

    def __init__(self, duration: float = 5.0, threshold: float = 0.1):
        """
        Args:
            duration: 稳定判定时间窗口 (秒), 默认 5 秒
            threshold: 稳定阈值 (°C), 默认 0.1°C
        """
        self.duration = duration
        self.threshold = threshold
        self._history: deque = deque()  # 时间序列: [(timestamp, temperature), ...]
        self._stable_start: Optional[float] = None  # 进入稳定状态的时间戳

    def reset(self):
        """重置监视器状态"""
        self._history.clear()
        self._stable_start = None

    def feed(self, temperature: float, timestamp: Optional[float] = None) -> StabilityResult:
        """
        输入一个新的温度读数，返回当前稳定状态

        每次调用:
          1. 追加新数据点
          2. 淘汰超出时间窗口的旧数据
          3. 计算窗口内极差 (max-min)
          4. 如果极差 ≤ 阈值，累加稳定时长；否则重置稳定计时

        Args:
            temperature: 当前温度 (°C)
            timestamp: 时间戳 (默认 time.time())

        Returns:
            StabilityResult: 当前稳定判据结果
        """
        if timestamp is None:
            timestamp = time.time()

        self._history.append((timestamp, temperature))

        # 滑动窗口: 移除所有早于 cutoff 的数据点
        cutoff = timestamp - self.duration
        while self._history and self._history[0][0] < cutoff:
            self._history.popleft()

        # 数据不足时无法判定
        if len(self._history) < 2:
            return StabilityResult(
                is_stable=False,
                current_temp=temperature,
                max_deviation=0.0,
                stable_duration=0.0,
                target_duration=self.duration,
                threshold=self.threshold,
            )

        temps = [t for _, t in self._history]
        max_temp = max(temps)
        min_temp = min(temps)
        max_deviation = max_temp - min_temp

        is_stable = max_deviation <= self.threshold

        if is_stable:
            # 首次进入稳定状态时记录起始时间戳
            if self._stable_start is None:
                self._stable_start = timestamp
            stable_duration = timestamp - self._stable_start
        else:
            # 波动超出阈值 → 重置稳定计时
            self._stable_start = None
            stable_duration = 0.0

        return StabilityResult(
            is_stable=is_stable,
            current_temp=temperature,
            max_deviation=max_deviation,
            stable_duration=stable_duration,
            target_duration=self.duration,
            threshold=self.threshold,
        )

    def is_fully_stable(self, temperature: float,
                        timestamp: Optional[float] = None) -> bool:
        """
        检查是否已达到完全稳定 (稳定时长 >= 要求时长)

        Returns:
            True 如果已达到完全稳定条件
        """
        result = self.feed(temperature, timestamp)
        return (result.is_stable
                and result.stable_duration >= self.duration)

    def get_snapshot(self) -> list[tuple[float, float]]:
        """获取当前窗口内的温度历史快照 [(时间戳, 温度), ...]"""
        return list(self._history)
