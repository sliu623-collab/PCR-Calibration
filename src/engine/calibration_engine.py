"""PCR校准软件 - 校准流程引擎 (V6.0)

UI无关的状态机引擎，通过4个回调与任何UI框架通信。
每个 tick() 推进状态机一步，由外部定时器驱动。

状态机: IDLE → HEATING → STABILIZING → HOLDING → RECORDING
           ↑________漂移超标则回退_____________|
           ↓                                       ↓
       TIMEOUT/ABORTED                       WRITING → DONE

温度点: [4.0, 25.0, 42.0, 48.0, 55.0, 72.0, 95.0]

稳定判据 (V6.0):
  - 5点滑动窗口, 极差 max-min <= 0.1°C (不是时间窗口，是采样点数)
  - 稳定后保持180秒 (3分钟)，期间继续采集
  - 保持期间任何探头漂移 > 0.1°C 则重置保持计时，回退到 STABILIZING

超时保护:
  - 每个温度点从 HEATING 阶段开始计时，默认30分钟
  - 超时后外部调用 skip_current_point() 或 continue_waiting()

PCR写回:
  - 7点采集完成后，对每个孔位拟合 Steinhart-Hart 系数
  - 通过 Modbus 0x42 扩展命令写回 PCR 仪器
"""

import time
import logging
from enum import Enum, auto
from collections import deque
from typing import Optional, Callable

logger = logging.getLogger(__name__)


class CalibrationPhase(Enum):
    IDLE = auto()
    HEATING = auto()        # 向PCR发送目标温度，等待升温接近
    STABILIZING = auto()    # 5点滑动窗口稳定判据
    HOLDING = auto()        # 稳定后保持180秒，漂移超标则回退
    RECORDING = auto()      # 同步采集标准探头 + PCR内部探头数据
    WRITING = auto()        # 7点全部采集完，拟合系数并写回PCR
    DONE = auto()
    ABORTED = auto()        # 用户主动中止
    TIMEOUT = auto()        # 单温度点超时，需外部决定下一步


class SlidingWindowStability:
    """V6.0 固定点数滑动窗口稳定判据

    与 StabilityMonitor（时间窗口）不同，此判据基于采样点数而非时间。
    窗口满后每增加一个新点自动丢弃最旧点（deque maxlen 自动处理）。
    """

    def __init__(self, window_size: int = 5, threshold: float = 0.1):
        self.window_size = window_size
        self.threshold = threshold
        self._values: deque = deque(maxlen=window_size)
        self._current_temp: float = 0.0

    def reset(self):
        self._values.clear()

    @property
    def is_stable(self) -> bool:
        """窗口不满时返回 False，避免采样不足时误判稳定"""
        if len(self._values) < self.window_size:
            return False
        return (max(self._values) - min(self._values)) <= self.threshold

    @property
    def max_deviation(self) -> float:
        if len(self._values) < 2:
            return 0.0
        return max(self._values) - min(self._values)

    @property
    def current_value(self) -> float:
        return self._current_temp

    def feed(self, temperature: float) -> bool:
        self._current_temp = temperature
        self._values.append(temperature)
        return self.is_stable


class CalibrationEngine:
    """V6.0 校准流程引擎 — UI 无关，通过回调与外部通信

    回调签名:
        on_log(msg: str)                    — 日志输出
        on_phase_change(phase: Phase)       — 阶段切换通知
        on_data_update(data: dict)          — 每次测量后的实时数据
        on_progress(current: int, total: int) — 温度点进度

    用法:
        engine = CalibrationEngine(config, daq, pcr, assignments, probe_repo)
        engine.on_log = print
        engine.start()
        while engine.running:
            engine.tick()
            time.sleep(1.0)
    """

    TEMPERATURE_POINTS = [4.0, 25.0, 42.0, 48.0, 55.0, 72.0, 95.0]

    def __init__(self, config: dict, daq, pcr, assignments: list[dict],
                 probe_repo):
        self.config = config
        self.daq = daq
        self.pcr = pcr               # 可为 None（仅采集标准探头模式）
        self.assignments = assignments
        self.probe_repo = probe_repo

        cal = config["calibration"]
        self.temperature_points = cal.get("temperature_points", self.TEMPERATURE_POINTS)
        self.stability_window = cal.get("stability_window_size", 5)
        self.stability_threshold = cal.get("stability_threshold", 0.1)
        self.hold_duration = cal.get("hold_duration_s", 180.0)
        self.timeout_per_point = cal.get("timeout_per_point_s", 1800.0)
        self.measurement_interval = cal.get("measurement_interval_s", 1.0)

        self.phase: CalibrationPhase = CalibrationPhase.IDLE
        self._temp_index: int = 0
        self._phase_start_time: float = 0.0

        # _hold_start_time 仅在 HOLDING 阶段使用，每个 tick 重新计算 elapsed
        self._hold_start_time: float = 0.0

        # 每个孔位独立维护一个滑动窗口监视器，因为不同探头的响应速度可能不同
        self._monitors: dict[int, SlidingWindowStability] = {}
        for a in assignments:
            well = a["well_position"]
            self._monitors[well] = SlidingWindowStability(
                window_size=self.stability_window,
                threshold=self.stability_threshold)

        # 采集数据按温度点索引组织: {0: [{well_position, T_std, T_raw}, ...], 1: [...]}
        self._collected_data: dict[int, list[dict]] = {}

        self.on_log: Optional[Callable[[str], None]] = None
        self.on_phase_change: Optional[Callable[[CalibrationPhase], None]] = None
        self.on_data_update: Optional[Callable[[dict], None]] = None
        self.on_progress: Optional[Callable[[int, int], None]] = None

        self._last_tick: float = 0.0

    # ==================================================================
    #  状态查询
    # ==================================================================

    @property
    def running(self) -> bool:
        """引擎是否仍在执行中（用于外部循环判断）"""
        return self.phase not in (CalibrationPhase.IDLE, CalibrationPhase.DONE,
                                  CalibrationPhase.ABORTED)

    @property
    def current_target_temp(self) -> float:
        if self._temp_index < len(self.temperature_points):
            return self.temperature_points[self._temp_index]
        return 0.0

    @property
    def progress(self) -> tuple[int, int]:
        return (self._temp_index + 1, len(self.temperature_points))

    # ==================================================================
    #  外部控制接口
    # ==================================================================

    def start(self):
        if not self.daq or not self.daq.is_connected:
            raise RuntimeError("DAQ设备未连接")

        self._temp_index = 0
        self._collected_data.clear()
        for m in self._monitors.values():
            m.reset()

        self._log(f"校准开始, {len(self.temperature_points)}个温度点: {self.temperature_points}")
        self._transition_to(CalibrationPhase.HEATING)

    def tick(self):
        """每个测量周期调用一次，按当前阶段分发到对应处理方法

        tick() 内部的节流（measurement_interval）确保不会因外部定时器过快
        而重复测量。延迟由 self._last_tick 控制。
        """
        now = time.time()
        if self._last_tick > 0 and (now - self._last_tick) < self.measurement_interval:
            return
        self._last_tick = now

        if self.phase == CalibrationPhase.HEATING:
            self._tick_heating(now)
        elif self.phase == CalibrationPhase.STABILIZING:
            self._tick_stabilizing(now)
        elif self.phase == CalibrationPhase.HOLDING:
            self._tick_holding(now)
        elif self.phase == CalibrationPhase.RECORDING:
            self._tick_recording(now)
        elif self.phase == CalibrationPhase.WRITING:
            self._tick_writing(now)

    def stop(self):
        self._log("用户中止校准")
        self._transition_to(CalibrationPhase.ABORTED)

    def skip_current_point(self):
        """跳过当前温度点，跳到下一个或进入 WRITING"""
        self._log(f"跳过温度点 {self.current_target_temp}°C")
        self._advance_to_next_temp()

    def continue_waiting(self):
        """延长当前温度点的超时时间（重新计时）"""
        self._phase_start_time = time.time()
        self._log(f"延长等待时间 (新超时: {self.timeout_per_point / 60:.0f}分钟)")
        if self.phase == CalibrationPhase.ABORTED:
            self._transition_to(CalibrationPhase.STABILIZING)

    # ==================================================================
    #  各阶段的 tick 实现
    # ==================================================================

    def _tick_heating(self, now: float):
        """HEATING: 向PCR发送温度设定，等待所有探头接近目标温度(±5°C)"""
        target = self.current_target_temp

        # 进入 HEATING 的首个 tick：向所有温区发送温度指令
        if self._phase_start_time == now or self._phase_start_time == 0:
            self._log(f"设置目标温度: {target:.1f}°C")
            if self.pcr:
                for a in self.assignments:
                    zone = a.get("zone_label")
                    if zone:
                        try:
                            self.pcr.set_temperature(zone, target)
                        except Exception as e:
                            self._log(f"警告: 设置温区{zone}温度失败: {e}")

        temps = self._measure_all_standard_probes()
        if temps is None:
            return

        if (now - self._phase_start_time) > self.timeout_per_point:
            self._log(f"温度点 {target}°C 超时")
            self._transition_to(CalibrationPhase.TIMEOUT)
            return

        # ±5°C 的门槛是为了在升温过程中尽早进入稳定判定，
        # 避免在HEATING阶段浪费太多时间等待精确到达
        all_near = all(abs(t - target) < 5.0 for t in temps.values())
        if all_near:
            self._log(f"接近目标温度 {target}°C, 进入稳定判定阶段")
            self._transition_to(CalibrationPhase.STABILIZING)

    def _tick_stabilizing(self, now: float):
        """STABILIZING: 每个探头独立维护5点滑动窗口，全部满足才算稳定"""
        temps = self._measure_all_standard_probes()
        if temps is None:
            return

        all_stable = True
        max_dev = 0.0
        for well, temp in temps.items():
            monitor = self._monitors[well]
            stable = monitor.feed(temp)
            if not stable:
                all_stable = False
            max_dev = max(max_dev, monitor.max_deviation)

        if self.on_data_update:
            self.on_data_update(
                {"temps": temps, "max_deviation": max_dev,
                 "all_stable": all_stable})

        if (now - self._phase_start_time) > self.timeout_per_point:
            self._log(f"温度点 {self.current_target_temp}°C 超时 (未达稳定)")
            self._transition_to(CalibrationPhase.TIMEOUT)
            return

        if all_stable:
            self._log(f"全部探头稳定 (波动 <= {self.stability_threshold}°C), "
                      f"进入{self.hold_duration:.0f}秒保持阶段")
            self._transition_to(CalibrationPhase.HOLDING)

    def _tick_holding(self, now: float):
        """HOLDING: 稳定后保持180秒

        关键逻辑: 保持期间若任何探头漂移超过阈值，立即回退到 STABILIZING。
        这是为了防止在"刚好稳定"的边界条件下采集到不可靠的数据。
        """
        temps = self._measure_all_standard_probes()
        if temps is None:
            return

        drift_detected = False
        max_dev = 0.0
        for well, temp in temps.items():
            monitor = self._monitors[well]
            monitor.feed(temp)
            if not monitor.is_stable:
                drift_detected = True
            max_dev = max(max_dev, monitor.max_deviation)

        elapsed = now - self._hold_start_time

        if self.on_data_update:
            self.on_data_update(
                {"temps": temps, "max_deviation": max_dev,
                 "all_stable": not drift_detected,
                 "hold_elapsed": elapsed,
                 "hold_target": self.hold_duration})

        if drift_detected:
            self._log(f"检测到漂移 (波动 {max_dev:.3f}°C > "
                      f"{self.stability_threshold}°C), 重置保持计时")
            self._transition_to(CalibrationPhase.STABILIZING)
            return

        if elapsed >= self.hold_duration:
            self._log(f"保持阶段完成 ({self.hold_duration:.0f}秒), 记录数据")
            self._transition_to(CalibrationPhase.RECORDING)

    def _tick_recording(self, now: float):
        """RECORDING: 在保持结束的瞬间同步采集标准+内部探头数据

        采集在同一个 tick 内完成，确保 T_std 和 T_raw 是同一时刻的数据。
        """
        target = self.current_target_temp

        std_temps = self._measure_all_standard_probes()
        if std_temps is None:
            return

        int_temps: dict[int, float] = {}
        if self.pcr:
            for a in self.assignments:
                zone = a.get("zone_label")
                well = a["well_position"]
                if zone:
                    try:
                        int_temps[well] = self.pcr.read_temperature(zone)
                    except Exception as e:
                        self._log(f"警告: 读取PCR温区{zone}失败: {e}")
                        int_temps[well] = 0.0

        point_data = []
        for a in self.assignments:
            well = a["well_position"]
            t_std = std_temps.get(well, 0.0)
            t_raw = int_temps.get(well, 0.0)
            point_data.append({
                "well_position": well,
                "probe_name": a.get("probe_name", ""),
                "standard_probe_id": a["standard_probe_id"],
                "zone_label": a.get("zone_label", ""),
                "T_std": round(t_std, 3),
                "T_raw": round(t_raw, 3),
            })

        self._collected_data[self._temp_index] = point_data
        self._log(f"温度点 {target}°C 数据已记录 ({len(point_data)}个孔位)")

        if self.on_progress:
            self.on_progress(self._temp_index + 1, len(self.temperature_points))

        self._advance_to_next_temp()

    def _tick_writing(self, now: float):
        """WRITING: 所有7点采集完毕后，拟合系数并写回PCR

        拟合在同一个 tick 内完成全部孔位的计算和写回。
        写入 PCR 使用 0x42 扩展命令，数据格式为:
        前3点 + 中间3点 + 最后1点 + 0xFFFF 终止符
        """
        self._log("开始拟合Steinhart-Hart系数并写回PCR...")

        if self.on_progress:
            self.on_progress(len(self.temperature_points), len(self.temperature_points))

        results = []
        for a in self.assignments:
            well = a["well_position"]
            # 从采集数据中提取该孔位的7组 (T_std, T_raw)
            pairs = []
            for ti in range(len(self.temperature_points)):
                if ti in self._collected_data:
                    for d in self._collected_data[ti]:
                        if d["well_position"] == well:
                            pairs.append((d["T_std"], d["T_raw"]))

            if len(pairs) >= 3:
                coeffs, residuals = self._fit_steinhart_hart(pairs)
                max_residual = max(
                    abs(r) for r in residuals.values()) if residuals else 0.0
                is_ok = max_residual <= 0.05

                results.append({
                    "well_position": well,
                    "zone_label": a.get("zone_label", ""),
                    "coeff_a": coeffs[0], "coeff_b": coeffs[1], "coeff_c": coeffs[2],
                    "residuals": residuals,
                    "max_residual": max_residual,
                    "is_qualified": is_ok,
                })

                status = "合格" if is_ok else "不合格"
                self._log(f"孔位{well}: A={coeffs[0]:.6e}, B={coeffs[1]:.6e}, "
                          f"C={coeffs[2]:.6e}, 最大残差={max_residual:.4f}°C [{status}]")
            else:
                self._log(f"警告: 孔位{well} 数据不足({len(pairs)}点), 跳过拟合")

        # 写回 PCR — 每个温区独立写入
        if self.pcr:
            for r in results:
                zone = r.get("zone_label")
                well = r["well_position"]
                if zone:
                    try:
                        cal_points = []
                        for ti in range(len(self.temperature_points)):
                            if ti in self._collected_data:
                                for d in self._collected_data[ti]:
                                    if d["well_position"] == well:
                                        cal_points.append((d["T_std"], d["T_raw"]))

                        if len(cal_points) == 7:
                            self.pcr.write_calibration_points(zone, cal_points)
                            self._log(f"孔位{well} (温区{zone}) 校准数据已写回PCR")
                    except Exception as e:
                        self._log(f"错误: 写回PCR孔位{well}失败: {e}")

        self._calibration_results = results
        self._log("校准完成!")
        self._transition_to(CalibrationPhase.DONE)

    # ==================================================================
    #  内部辅助方法
    # ==================================================================

    def _measure_all_standard_probes(self) -> Optional[dict[int, float]]:
        """通过DAQ测量所有通道电阻，查表转换为温度

        Returns:
            {well_position: temperature_c}，DAQ通信失败返回 None
        """
        try:
            channels = []
            well_map = {}  # DAQ通道号 → 孔位号 的反向映射
            for a in self.assignments:
                ch = a.get("daq_channel")
                well = a["well_position"]
                if ch:
                    channels.append(ch)
                    well_map[ch] = well

            if not channels:
                self._log("错误: 未配置DAQ通道")
                return None

            resistances = self.daq.measure_multiple(channels)

            result = {}
            for ch, res in resistances.items():
                well = well_map.get(ch)
                if well is None:
                    continue
                # NaN 自反性: res != res 仅在 res is NaN 时为 True
                if res != res:
                    continue

                # 查表: 阻值 → 温度（线性插值）
                probe_id = None
                for a in self.assignments:
                    if a["well_position"] == well:
                        probe_id = a["standard_probe_id"]
                        break

                if probe_id:
                    points = self.probe_repo.get_calibration_points(probe_id)
                    if len(points) >= 2:
                        from ..engine.interpolation import lookup_temperature
                        temp = lookup_temperature(res, points)
                        result[well] = temp
                    else:
                        result[well] = 0.0
                else:
                    result[well] = 0.0

            return result
        except Exception as e:
            self._log(f"DAQ测量错误: {e}")
            return None

    def _fit_steinhart_hart(
            self,
            pairs: list[tuple[float, float]]
    ) -> tuple[tuple[float, float, float], dict[float, float]]:
        """7点最小二乘拟合 Steinhart-Hart 系数

        拟合模型: 1/T_std = A + B*T_raw + C*T_raw³

        注意: 这里不是用传统的 R(阻值) 作为自变量，而是直接用 PCR 内部
        温度原始值 T_raw。因为 PCR 仪器返回的是已转换的温度值（非阻值），
        所以将 Steinhart-Hart 方程的自变量从 ln(R) 替换为 T_raw。

        Args:
            pairs: [(T_std, T_raw), ...] 标准温度 vs PCR原始温度

        Returns:
            ((A, B, C), {T_std: residual, ...})
        """
        import numpy as np

        temps = np.array([p[0] for p in pairs])     # 标准温度 (真值)
        raw_vals = np.array([p[1] for p in pairs])  # PCR内部原始值

        T_k = temps + 273.15
        y = 1.0 / T_k

        X = np.column_stack([np.ones(len(pairs)), raw_vals, raw_vals ** 3])

        try:
            coeffs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
            A, B, C = float(coeffs[0]), float(coeffs[1]), float(coeffs[2])

            residuals = {}
            for t_std, t_raw in pairs:
                T_k_calc = 1.0 / (A + B * t_raw + C * (t_raw ** 3))
                t_calc = T_k_calc - 273.15
                residuals[t_std] = round(t_calc - t_std, 4)

        except np.linalg.LinAlgError:
            self._log("拟合失败: 矩阵奇异")
            return ((0.0, 0.0, 0.0), {})

        return ((A, B, C), residuals)

    def _advance_to_next_temp(self):
        """切换到下一个温度点，或所有点完成后进入 WRITING"""
        self._temp_index += 1
        if self._temp_index < len(self.temperature_points):
            self._log(f"进入下一个温度点: {self.temperature_points[self._temp_index]}°C")
            # 切换温度点后必须重置所有监视器，旧窗口数据已不适用于新温度
            for m in self._monitors.values():
                m.reset()
            self._transition_to(CalibrationPhase.HEATING)
        else:
            self._log("全部温度点采集完成, 开始拟合与写回")
            self._transition_to(CalibrationPhase.WRITING)

    def _transition_to(self, phase: CalibrationPhase):
        old = self.phase
        self.phase = phase
        self._phase_start_time = time.time()

        if phase == CalibrationPhase.HOLDING:
            self._hold_start_time = time.time()

        logger.info(f"状态转换: {old.name} → {phase.name}")
        if self.on_phase_change:
            self.on_phase_change(phase)

    def _log(self, message: str):
        logger.info(message)
        if self.on_log:
            self.on_log(message)

    @property
    def calibration_results(self) -> list[dict]:
        """WRITING 阶段后可用，包含所有孔位的拟合结果"""
        return getattr(self, '_calibration_results', [])
