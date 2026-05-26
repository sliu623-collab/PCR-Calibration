"""PCR校准软件 - 实时监控面板

单通道实时温度监控功能:
  - 选择 DAQ 通道 (1-20) 和标准探头
  - 每 500ms 采集一次阻值，通过查表插值计算温度
  - 基于时间窗口 (5s) 的稳定判据
  - ASCII 文字趋势图 (无需 matplotlib 依赖)
  - 统计: 最小/最大/平均/采样数

注意: 此面板用于手动监控，与校准流程 (CalibrationWizardWidget) 独立运行。
"""

import time
from collections import deque
from datetime import datetime, timedelta
from typing import Optional

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QComboBox, QGroupBox, QSpinBox, QMessageBox,
)
from PySide6.QtCore import Qt, QTimer, Signal, Slot

from ..database.repository import ProbeRepository
from ..engine.interpolation import lookup_temperature
from ..engine.stability import StabilityMonitor


class MonitorWidget(QWidget):
    """实时温度监控面板 — 单通道手动监控模式"""

    temperature_updated = Signal(float, float)  # (temperature, resistance)

    def __init__(self):
        super().__init__()
        self._device = None
        self._monitoring = False
        self._history: deque = deque(maxlen=300)  # 最近 300 个数据点 (约 2.5 分钟)

        # 稳定判据: 5 秒内温度波动 ≤ 0.1°C
        self._monitor = StabilityMonitor(duration=5.0, threshold=0.1)
        self._poll_timer = QTimer()
        self._poll_timer.timeout.connect(self._poll)

        self._probe_points: list[tuple[float, float]] = []

        self._setup_ui()

    def set_device(self, device):
        """设置DAQ设备引用"""
        self._device = device
        if not self._monitoring:
            self._btn_start.setEnabled(device is not None and device.is_connected)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        
        # 控制面板
        ctrl_group = QGroupBox("监控控制")
        ctrl_layout = QHBoxLayout()
        
        ctrl_layout.addWidget(QLabel("通道:"))
        self._channel_spin = QSpinBox()
        self._channel_spin.setMinimum(1)
        self._channel_spin.setMaximum(20)
        self._channel_spin.setValue(1)
        ctrl_layout.addWidget(self._channel_spin)
        
        ctrl_layout.addWidget(QLabel("标准探头:"))
        self._probe_combo = QComboBox()
        self._probe_combo.setMinimumWidth(150)
        ctrl_layout.addWidget(self._probe_combo)
        
        self._btn_refresh_probes = QPushButton("刷新")
        self._btn_refresh_probes.clicked.connect(self._refresh_probe_list)
        ctrl_layout.addWidget(self._btn_refresh_probes)
        
        ctrl_layout.addStretch()
        
        self._btn_start = QPushButton("开始监控")
        self._btn_start.setCheckable(True)
        self._btn_start.clicked.connect(self._toggle_monitoring)
        self._btn_start.setEnabled(False)
        ctrl_layout.addWidget(self._btn_start)
        
        ctrl_group.setLayout(ctrl_layout)
        layout.addWidget(ctrl_group)
        
        # 实时数据显示
        display_group = QGroupBox("实时数据")
        display_layout = QVBoxLayout()
        
        # 当前值
        values_layout = QHBoxLayout()
        
        values_layout.addWidget(QLabel("当前温度:"))
        self._temp_label = QLabel("-- °C")
        self._temp_label.setStyleSheet("font-size: 18pt; font-weight: bold; color: #2196F3;")
        values_layout.addWidget(self._temp_label)
        
        values_layout.addSpacing(40)
        
        values_layout.addWidget(QLabel("当前阻值:"))
        self._res_label = QLabel("-- Ω")
        self._res_label.setStyleSheet("font-size: 18pt; font-weight: bold; color: #4CAF50;")
        values_layout.addWidget(self._res_label)
        
        values_layout.addStretch()
        display_layout.addLayout(values_layout)
        
        # 稳定状态
        status_layout = QHBoxLayout()
        
        self._stable_label = QLabel("● 未监控")
        self._stable_label.setStyleSheet("font-size: 14pt; color: #9E9E9E;")
        status_layout.addWidget(self._stable_label)
        
        self._deviation_label = QLabel("波动: --°C")
        status_layout.addWidget(self._deviation_label)
        
        self._duration_label = QLabel("")
        status_layout.addWidget(self._duration_label)
        
        status_layout.addStretch()
        display_layout.addLayout(status_layout)
        
        display_group.setLayout(display_layout)
        layout.addWidget(display_group)
        
        # 简易文字图表
        chart_group = QGroupBox("温度趋势")
        chart_layout = QVBoxLayout()
        
        self._chart_label = QLabel("等待数据...")
        self._chart_label.setStyleSheet(
            "font-family: 'Consolas', 'Courier New', monospace; "
            "font-size: 10pt; background: #1e1e1e; color: #4CAF50; "
            "padding: 8px; border-radius: 4px;"
        )
        self._chart_label.setMinimumHeight(200)
        chart_layout.addWidget(self._chart_label)
        
        chart_group.setLayout(chart_layout)
        layout.addWidget(chart_group)
        
        # 统计
        stats_group = QGroupBox("统计")
        stats_layout = QHBoxLayout()
        
        self._min_label = QLabel("最小: --°C")
        stats_layout.addWidget(self._min_label)
        
        self._max_label = QLabel("最大: --°C")
        stats_layout.addWidget(self._max_label)
        
        self._avg_label = QLabel("平均: --°C")
        stats_layout.addWidget(self._avg_label)
        
        self._count_label = QLabel("采样: 0")
        stats_layout.addWidget(self._count_label)
        
        stats_layout.addStretch()
        stats_group.setLayout(stats_layout)
        layout.addWidget(stats_group)
        
        # 初始刷新
        self._refresh_probe_list()

    def _refresh_probe_list(self):
        """刷新探头列表"""
        self._probe_combo.clear()
        with ProbeRepository() as repo:
            probes = repo.list_probes()
        
        for p in probes:
            self._probe_combo.addItem(f"{p.name}", p.id)
        
        if probes:
            self._load_probe_points(probes[0].id)
            self._probe_combo.currentIndexChanged.connect(
                lambda idx: self._on_probe_changed()
            )

    def _on_probe_changed(self):
        idx = self._probe_combo.currentIndex()
        if idx >= 0:
            self._load_probe_points(self._probe_combo.itemData(idx))

    def _load_probe_points(self, probe_id: int):
        """加载探头校准点"""
        with ProbeRepository() as repo:
            self._probe_points = repo.get_calibration_points(probe_id)

    def _toggle_monitoring(self):
        """切换监控状态"""
        if self._monitoring:
            self._stop_monitoring()
        else:
            self._start_monitoring()

    def _start_monitoring(self):
        """开始监控"""
        if not self._device or not self._device.is_connected:
            QMessageBox.warning(self, "提示", "设备未连接")
            self._btn_start.setChecked(False)
            return
        
        self._monitoring = True
        self._history.clear()
        self._monitor.reset()
        
        self._poll_timer.start(500)  # 每500ms采样
        self._btn_start.setText("停止监控")
        self._btn_start.setChecked(True)
        self._stable_label.setText("● 监控中...")

    def _stop_monitoring(self):
        """停止监控"""
        self._monitoring = False
        self._poll_timer.stop()
        self._btn_start.setText("开始监控")
        self._btn_start.setChecked(False)
        self._stable_label.setText("● 已停止")

    def _poll(self):
        """定时轮询 (每 500ms): 读取阻值 → 查表插值温度 → 稳定判据 → 更新显示"""
        if not self._device or not self._device.is_connected:
            self._stop_monitoring()
            return

        try:
            channel = self._channel_spin.value()
            resistance = self._device.measure_resistance(channel)

            # 查表 + 线性插值: 阻值 → 温度
            if len(self._probe_points) >= 2:
                temperature = lookup_temperature(resistance, self._probe_points)
            else:
                temperature = 0.0

            timestamp = time.time()
            self._history.append((timestamp, temperature, resistance))

            self._temp_label.setText(f"{temperature:.3f} °C")
            self._res_label.setText(f"{resistance:.1f} Ω")

            # 时间窗口稳定判据
            result = self._monitor.feed(temperature, timestamp)

            if result.is_stable:
                self._stable_label.setText("● 稳定")
                self._stable_label.setStyleSheet(
                    "font-size: 14pt; color: #4CAF50; font-weight: bold;")
            else:
                self._stable_label.setText("● 波动中")
                self._stable_label.setStyleSheet("font-size: 14pt; color: #FF9800;")

            self._deviation_label.setText(f"波动: {result.max_deviation:.3f}°C")
            self._duration_label.setText(f"已稳定: {result.stable_duration:.1f}s")

            self._update_stats()
            self._update_chart()

            self.temperature_updated.emit(temperature, resistance)

        except Exception as e:
            self._stable_label.setText(f"● 错误: {e}")
            self._stable_label.setStyleSheet("font-size: 14pt; color: #F44336;")

    def _update_stats(self):
        """更新统计信息"""
        if not self._history:
            return
        
        temps = [t for _, t, _ in self._history]
        self._min_label.setText(f"最小: {min(temps):.3f}°C")
        self._max_label.setText(f"最大: {max(temps):.3f}°C")
        self._avg_label.setText(f"平均: {sum(temps)/len(temps):.3f}°C")
        self._count_label.setText(f"采样: {len(temps)}")

    def _update_chart(self):
        """更新 ASCII 文字趋势图 (无需 matplotlib 依赖)

        使用等宽字体 + Unicode 方块字符 (█) 渲染温度趋势。
        高度 15 行，宽度自适应 (最多 80 列)。
        每列对应一个采样点，当温度高于该行阈值时填充方块。
        """
        if len(self._history) < 2:
            return

        temps = [t for _, t, _ in self._history]
        times = [ts for ts, _, _ in self._history]

        t_min = min(temps)
        t_max = max(temps)
        # 避免温度范围过小导致除零
        if t_max - t_min < 0.1:
            t_max = t_min + 0.1

        height = 15
        width = min(len(temps), 80)

        # 逐行构建 ASCII 图: 从上到下 (高温 → 低温)
        lines = []
        for row in range(height):
            threshold = t_max - (t_max - t_min) * row / (height - 1)
            line = []
            for i in range(width):
                idx = i * len(temps) // width
                if idx >= len(temps):
                    idx = len(temps) - 1
                val = temps[idx]
                if val >= threshold:
                    line.append("█")
                else:
                    line.append(" ")
            lines.append("".join(line))
        
        # 添加刻度
        start_time = datetime.fromtimestamp(times[0]).strftime("%H:%M:%S") if times else ""
        end_time = datetime.fromtimestamp(times[-1]).strftime("%H:%M:%S") if times else ""
        
        chart = (
            f"{t_max:.2f}°C " + lines[0] + "\n" +
            "\n".join("       " + l for l in lines[1:-1]) + "\n" +
            f"{t_min:.2f}°C " + lines[-1] + "\n" +
            f"{start_time}" + " " * (width - 5) + f"{end_time}"
        )
        
        self._chart_label.setText(chart)

    def closeEvent(self, event):
        self._stop_monitoring()
        event.accept()
