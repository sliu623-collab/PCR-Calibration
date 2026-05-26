"""PCR校准软件 - 校准流程向导 (V6.0)

4步向导式界面，集成 CalibrationEngine 状态机驱动校准流程。
状态机: HEATING → STABILIZING → HOLDING → RECORDING → WRITING → DONE

轮询机制: QTimer 定时触发 _engine_tick()，引擎在每个 tick 中推进状态，
通过回调 (_on_engine_*) 更新 UI，引擎本身不依赖 Qt。
"""

import csv
import logging
from datetime import datetime
from typing import Optional

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QTableWidget, QTableWidgetItem, QHeaderView, QGroupBox,
    QFormLayout, QLineEdit, QComboBox, QSpinBox,
    QMessageBox, QProgressBar, QTextEdit, QStackedWidget,
)
from PySide6.QtCore import Qt, QTimer, Signal

from ..config import get_config
from ..database.repository import ProbeRepository, SessionRepository
from ..database.models import StandardProbe, CalibrationSession
from ..engine.calibration_engine import CalibrationEngine, CalibrationPhase
from ..hardware.pcr_device import PcrDevice, ZONE_REGISTER_MAP

logger = logging.getLogger(__name__)

ZONE_LABELS = list(ZONE_REGISTER_MAP.keys())  # 8个温区: A~H


class CalibrationWizardWidget(QWidget):
    """V6.0 校准流程向导

    回调模式: 引擎通过 on_log / on_phase_change / on_data_update / on_progress
    四个回调与 UI 通信，引擎本身不感知 Qt，可脱离 UI 独立测试。
    """

    calibration_completed = Signal(int)  # 发射 session_id，供 MainWindow 监听

    def __init__(self):
        super().__init__()
        self._config = get_config()
        self._session_repo = SessionRepository()
        self._probe_repo = ProbeRepository()

        self._current_session: Optional[CalibrationSession] = None
        self._daq = None
        self._pcr: Optional[PcrDevice] = None
        self._engine: Optional[CalibrationEngine] = None

        self._engine_timer = QTimer()
        self._engine_timer.timeout.connect(self._engine_tick)

        self._setup_ui()
        self._current_step = 0
        self._update_step_ui()

    # ---- 设备注入 (MainWindow 调用) ----

    def set_device(self, device):
        """注入 DAQ 设备引用（MainWindow 管理设备生命周期）"""
        self._daq = device

    def set_pcr_device(self, pcr: PcrDevice):
        """注入 PCR 设备引用"""
        self._pcr = pcr

    # ==================================================================
    #  UI 搭建 — 4页堆叠式向导
    # ==================================================================

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        step_group = QGroupBox("校准步骤")
        step_layout = QHBoxLayout()
        self._step_labels = []
        for text in ["1.会话配置", "2.探头分配", "3.执行校准", "4.结果查看"]:
            lbl = QLabel(text)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet("padding: 8px; border-radius: 4px; background: #e0e0e0;")
            step_layout.addWidget(lbl)
            self._step_labels.append(lbl)
        step_group.setLayout(step_layout)
        layout.addWidget(step_group)

        # QStackedWidget 只渲染当前页，避免4页同时挂在DOM中
        self._stack = QStackedWidget()
        self._stack.addWidget(self._create_config_page())
        self._stack.addWidget(self._create_assign_page())
        self._stack.addWidget(self._create_execute_page())
        self._stack.addWidget(self._create_results_page())
        layout.addWidget(self._stack)

        # 底部导航栏 — 按钮的可见性随步骤动态切换
        nav_layout = QHBoxLayout()
        self._btn_prev = QPushButton("上一步")
        self._btn_prev.clicked.connect(self._prev_step)
        nav_layout.addWidget(self._btn_prev)
        nav_layout.addStretch()
        self._btn_next = QPushButton("下一步")
        self._btn_next.clicked.connect(self._next_step)
        nav_layout.addWidget(self._btn_next)
        self._btn_start = QPushButton("开始校准")
        self._btn_start.clicked.connect(self._start_calibration)
        self._btn_start.setVisible(False)
        nav_layout.addWidget(self._btn_start)
        self._btn_stop = QPushButton("停止")
        self._btn_stop.clicked.connect(self._stop_calibration)
        self._btn_stop.setVisible(False)
        nav_layout.addWidget(self._btn_stop)
        layout.addLayout(nav_layout)

    # ---- 第1页: 会话配置 ----

    def _create_config_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        group = QGroupBox("校准会话配置 (V6.0)")
        form = QFormLayout()

        self._pcr_format_combo = QComboBox()
        self._pcr_format_combo.addItems(["32", "48", "96"])
        form.addRow("PCR仪孔数:", self._pcr_format_combo)

        self._pcr_serial_edit = QLineEdit()
        self._pcr_serial_edit.setPlaceholderText("PCR仪序列号")
        form.addRow("PCR仪序列号:", self._pcr_serial_edit)

        self._pcr_port_edit = QLineEdit()
        self._pcr_port_edit.setPlaceholderText("例如: COM4 (Modbus-RTU)")
        form.addRow("PCR仪串口:", self._pcr_port_edit)

        self._pcr_addr_spin = QSpinBox()
        self._pcr_addr_spin.setMinimum(1)
        self._pcr_addr_spin.setMaximum(247)  # Modbus 地址范围 1~247
        self._pcr_addr_spin.setValue(1)
        form.addRow("Modbus从站地址:", self._pcr_addr_spin)

        self._session_desc_edit = QTextEdit()
        self._session_desc_edit.setMaximumHeight(60)
        self._session_desc_edit.setPlaceholderText("校准描述（可选）")
        form.addRow("描述:", self._session_desc_edit)

        group.setLayout(form)
        layout.addWidget(group)
        layout.addStretch()
        return page

    # ---- 第2页: 探头分配 ----

    def _create_assign_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        group = QGroupBox("标准探头到孔位分配 (含温区映射)")
        assign_layout = QVBoxLayout()

        # 一行式录入: 探头 | 孔位 | DAQ通道 | PCR温区 → 一键添加
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("标准探头:"))
        self._probe_combo = QComboBox()
        row1.addWidget(self._probe_combo)
        row1.addWidget(QLabel("孔位:"))
        self._well_spin = QSpinBox()
        self._well_spin.setMinimum(1)
        self._well_spin.setMaximum(96)
        row1.addWidget(self._well_spin)
        row1.addWidget(QLabel("DAQ通道:"))
        self._daq_ch_spin = QSpinBox()
        self._daq_ch_spin.setMinimum(1)
        self._daq_ch_spin.setMaximum(20)  # DAQM901A 共20通道
        row1.addWidget(self._daq_ch_spin)
        row1.addWidget(QLabel("PCR温区:"))
        self._zone_combo = QComboBox()
        self._zone_combo.addItems(ZONE_LABELS)
        row1.addWidget(self._zone_combo)
        self._btn_add_assign = QPushButton("添加 →")
        self._btn_add_assign.clicked.connect(self._add_assignment)
        row1.addWidget(self._btn_add_assign)
        row1.addStretch()
        assign_layout.addLayout(row1)

        self._assign_table = QTableWidget()
        self._assign_table.setColumnCount(4)
        self._assign_table.setHorizontalHeaderLabels(["孔位", "标准探头", "DAQ通道", "PCR温区"])
        self._assign_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._assign_table.setMaximumHeight(250)
        assign_layout.addWidget(self._assign_table)

        self._btn_remove_assign = QPushButton("移除选中分配")
        self._btn_remove_assign.clicked.connect(self._remove_assignment)
        assign_layout.addWidget(self._btn_remove_assign)

        group.setLayout(assign_layout)
        layout.addWidget(group)
        layout.addStretch()
        return page

    # ---- 第3页: 执行校准 ----

    def _create_execute_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        pg = QGroupBox("校准进度")
        pl = QVBoxLayout()
        self._phase_label = QLabel("阶段: 等待开始")
        self._phase_label.setStyleSheet("font-size: 14pt; font-weight: bold;")
        pl.addWidget(self._phase_label)
        self._progress_bar = QProgressBar()
        self._progress_bar.setMinimum(0)
        self._progress_bar.setMaximum(100)
        pl.addWidget(self._progress_bar)
        self._progress_label = QLabel("")
        pl.addWidget(self._progress_label)
        pg.setLayout(pl)
        layout.addWidget(pg)

        dg = QGroupBox("实时测量")
        dl = QVBoxLayout()
        self._live_table = QTableWidget()
        self._live_table.setColumnCount(5)
        self._live_table.setHorizontalHeaderLabels(
            ["孔位", "DAQ通道", "标准温度(°C)", "阶段", "波动(°C)"]
        )
        self._live_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        dl.addWidget(self._live_table)

        self._log_text = QTextEdit()
        self._log_text.setMaximumHeight(120)
        self._log_text.setReadOnly(True)
        dl.addWidget(QLabel("日志:"))
        dl.addWidget(self._log_text)
        dg.setLayout(dl)
        layout.addWidget(dg)

        return page

    # ---- 第4页: 结果查看 ----

    def _create_results_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        g = QGroupBox("校准结果")
        rl = QVBoxLayout()
        self._result_table = QTableWidget()
        self._result_table.setColumnCount(7)
        self._result_table.setHorizontalHeaderLabels([
            "孔位", "温区", "A系数", "B系数", "C系数", "最大残差(°C)", "合格"
        ])
        self._result_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        rl.addWidget(self._result_table)
        self._summary_label = QLabel("")
        self._summary_label.setStyleSheet("font-weight: bold; font-size: 12pt;")
        rl.addWidget(self._summary_label)
        g.setLayout(rl)
        layout.addWidget(g)
        return page

    # ==================================================================
    #  步骤导航
    # ==================================================================

    def _update_step_ui(self):
        """刷新步骤指示器颜色 + 按钮可见性"""
        for i, lbl in enumerate(self._step_labels):
            if i == self._current_step:
                lbl.setStyleSheet(
                    "padding: 8px; border-radius: 4px; background: #4CAF50; "
                    "color: white; font-weight: bold;")
            elif i < self._current_step:
                lbl.setStyleSheet(
                    "padding: 8px; border-radius: 4px; background: #A5D6A7;")
            else:
                lbl.setStyleSheet(
                    "padding: 8px; border-radius: 4px; background: #e0e0e0;")

        self._stack.setCurrentIndex(self._current_step)
        self._btn_prev.setEnabled(self._current_step > 0)
        # 最后一步（执行页）不显示"下一步"，改为显示"开始校准"
        self._btn_next.setVisible(self._current_step < 2)
        self._btn_start.setVisible(self._current_step == 2)
        self._btn_stop.setVisible(self._current_step == 2)

        if self._current_step == 1:
            self._refresh_probe_list()

    def _prev_step(self):
        if self._current_step > 0:
            self._current_step -= 1
            self._update_step_ui()

    def _next_step(self):
        """点击下一步时执行当前页的验证逻辑"""
        if self._current_step == 0:
            if not self._create_session():
                return
        if self._current_step == 1:
            if not self._validate_assignments():
                return
        if self._current_step < 3:
            self._current_step += 1
            self._update_step_ui()

    # ==================================================================
    #  会话管理
    # ==================================================================

    def _create_session(self) -> bool:
        """从第1页采集配置，写入数据库创建 CalibrationSession"""
        pcr_format = int(self._pcr_format_combo.currentText())
        pcr_serial = self._pcr_serial_edit.text().strip()
        pcr_port = self._pcr_port_edit.text().strip()
        pcr_addr = self._pcr_addr_spin.value()
        desc = self._session_desc_edit.toPlainText().strip()
        # _port_combo 由主窗口通过 set_port_reference 注入
        daq_port = self._port_combo.currentText() if hasattr(self, '_port_combo') else ""

        if not self._daq or not self._daq.is_connected:
            self._log_ui("错误: DAQ设备未连接")
            return False

        with SessionRepository() as repo:
            self._current_session = repo.create_session(
                pcr_format=pcr_format, pcr_serial=pcr_serial,
                description=desc, pcr_port=pcr_port,
                pcr_slave_addr=pcr_addr, daq_port=daq_port,
            )
        self._log_ui(f"会话已创建 (ID: {self._current_session.id}, PCR:{pcr_format}孔)")
        return True

    def _validate_assignments(self) -> bool:
        """从第2页分配表提取数据，写入数据库，并缓存到 self._engine_assignments"""
        count = self._assign_table.rowCount()
        if count == 0:
            QMessageBox.warning(self, "提示", "请至少添加一个探头分配")
            return False
        if count > self._config["calibration"]["max_probe_channels"]:
            QMessageBox.warning(self, "提示",
                f"探头数量不能超过 {self._config['calibration']['max_probe_channels']}")
            return False

        assignments = []
        for row in range(count):
            well = int(self._assign_table.item(row, 0).text())
            # probe_id 存在 QTableWidgetItem 的 UserRole 中，而非显示文本
            probe_id = self._assign_table.item(row, 1).data(Qt.UserRole)
            daq_ch = int(self._assign_table.item(row, 2).text())
            zone = self._assign_table.item(row, 3).text()
            probe_name = self._assign_table.item(row, 1).text()
            assignments.append({
                "well_position": well,
                "standard_probe_id": probe_id,
                "daq_channel": daq_ch,
                "zone_label": zone,
                "probe_name": probe_name,
            })

        with SessionRepository() as repo:
            repo.assign_probes(self._current_session.id, assignments)
        self._engine_assignments = assignments
        self._update_live_table(assignments)
        self._log_ui(f"探头分配已保存: {len(assignments)}个通道")
        return True

    # ==================================================================
    #  分配表格操作
    # ==================================================================

    def _refresh_probe_list(self):
        self._probe_combo.clear()
        with ProbeRepository() as repo:
            probes = repo.list_probes()
        self._available_probes = probes
        for p in probes:
            self._probe_combo.addItem(f"{p.name} ({len(p.cal_points)}点)", p.id)
        # 孔位上限跟随 PCR 格式 (32/48/96)
        pcr_fmt = int(self._pcr_format_combo.currentText())
        self._well_spin.setMaximum(pcr_fmt)

    def _add_assignment(self):
        if not self._available_probes:
            QMessageBox.information(self, "提示", "请先在'探头管理'中添加标准探头")
            return
        idx = self._probe_combo.currentIndex()
        if idx < 0:
            return
        probe = self._available_probes[idx]
        well = self._well_spin.value()
        daq_ch = self._daq_ch_spin.value()
        zone = self._zone_combo.currentText()

        # 防止同一孔位重复分配
        for row in range(self._assign_table.rowCount()):
            if self._assign_table.item(row, 0).text() == str(well):
                QMessageBox.warning(self, "提示", f"孔位 {well} 已分配")
                return

        row = self._assign_table.rowCount()
        self._assign_table.insertRow(row)
        self._assign_table.setItem(row, 0, QTableWidgetItem(str(well)))
        item = QTableWidgetItem(probe.name)
        item.setData(Qt.UserRole, probe.id)  # 隐藏存储 probe_id，供后续查询
        self._assign_table.setItem(row, 1, item)
        self._assign_table.setItem(row, 2, QTableWidgetItem(str(daq_ch)))
        self._assign_table.setItem(row, 3, QTableWidgetItem(zone))
        # 孔位自动递增，方便连续录入
        self._well_spin.setValue(well + 1)

    def _remove_assignment(self):
        row = self._assign_table.currentRow()
        if row >= 0:
            self._assign_table.removeRow(row)

    # ==================================================================
    #  执行页 — 与 CalibrationEngine 的桥接
    # ==================================================================

    def _update_live_table(self, assignments: list[dict]):
        """校准开始前，按分配列表初始化实时测量表格"""
        self._live_table.setRowCount(len(assignments))
        for row, a in enumerate(assignments):
            self._live_table.setItem(row, 0, QTableWidgetItem(str(a["well_position"])))
            self._live_table.setItem(row, 1, QTableWidgetItem(str(a.get("daq_channel", "-"))))
            self._live_table.setItem(row, 2, QTableWidgetItem("-"))
            self._live_table.setItem(row, 3, QTableWidgetItem("等待"))
            self._live_table.setItem(row, 4, QTableWidgetItem("-"))

    def _start_calibration(self):
        """创建引擎并启动状态机"""
        if not self._daq or not self._daq.is_connected:
            QMessageBox.warning(self, "提示", "DAQ设备未连接")
            return
        if not self._current_session:
            QMessageBox.warning(self, "提示", "请先创建会话")
            return

        # PCR 连接失败不阻塞流程，允许仅采集标准探头数据
        if self._current_session.pcr_port:
            try:
                self._pcr = PcrDevice(
                    port_name=self._current_session.pcr_port,
                    slave_address=self._current_session.pcr_slave_addr or 1,
                )
                self._pcr.connect()
                self._log_ui(f"PCR设备已连接: {self._current_session.pcr_port}")
            except Exception as e:
                self._log_ui(f"警告: PCR连接失败 ({e}), 将仅采集标准探头数据")
                self._pcr = None

        with SessionRepository() as repo:
            self._current_session = repo.start_calibration(self._current_session.id)

        # 引擎通过回调与UI解耦：引擎不知Qt的存在
        self._engine = CalibrationEngine(
            config=self._config,
            daq=self._daq,
            pcr=self._pcr,
            assignments=self._engine_assignments,
            probe_repo=ProbeRepository(),
        )
        self._engine.on_log = self._log_ui
        self._engine.on_phase_change = self._on_engine_phase_change
        self._engine.on_data_update = self._on_engine_data_update
        self._engine.on_progress = self._on_engine_progress

        self._engine.start()
        # 按配置的测量间隔驱动引擎 tick
        self._engine_timer.start(
            int(self._config["calibration"]["measurement_interval_s"] * 1000))
        self._btn_start.setEnabled(False)
        self._btn_stop.setEnabled(True)

    def _stop_calibration(self):
        """用户主动中止，引擎停止后标记会话为失败"""
        self._engine_timer.stop()
        if self._engine:
            self._engine.stop()

        if self._pcr:
            try:
                self._pcr.disconnect()
            except Exception:
                pass
            self._pcr = None

        with SessionRepository() as repo:
            self._current_session = repo.fail_calibration(self._current_session.id)

        self._btn_start.setEnabled(True)
        self._btn_stop.setEnabled(False)
        self._log_ui("校准已停止")

    def _engine_tick(self):
        """定时器回调 — 驱动引擎状态机前进"""
        if self._engine and self._engine.running:
            try:
                self._engine.tick()
            except Exception as e:
                self._log_ui(f"引擎错误: {e}")
                logger.exception("Calibration engine error")

            if self._engine.phase == CalibrationPhase.DONE:
                self._on_calibration_done()
            elif self._engine.phase == CalibrationPhase.TIMEOUT:
                self._on_timeout()

    # ==================================================================
    #  引擎回调 — 引擎通过这4个回调通知UI更新
    # ==================================================================

    def _on_engine_phase_change(self, phase: CalibrationPhase):
        """阶段切换时更新顶部标签"""
        phase_labels = {
            CalibrationPhase.IDLE: "阶段: 空闲",
            CalibrationPhase.HEATING: "阶段: 升温中...",
            CalibrationPhase.STABILIZING: "阶段: 稳定判定中...",
            CalibrationPhase.HOLDING: "阶段: 稳定保持中...",
            CalibrationPhase.RECORDING: "阶段: 记录数据...",
            CalibrationPhase.WRITING: "阶段: 拟合写回...",
            CalibrationPhase.DONE: "阶段: 校准完成!",
            CalibrationPhase.ABORTED: "阶段: 已停止",
            CalibrationPhase.TIMEOUT: "阶段: 超时!",
        }
        self._phase_label.setText(phase_labels.get(phase, f"阶段: {phase.name}"))

        target = self._engine.current_target_temp if self._engine else 0.0
        if phase in (CalibrationPhase.HEATING, CalibrationPhase.STABILIZING,
                     CalibrationPhase.HOLDING):
            self._progress_label.setText(f"目标温度: {target:.1f}°C")

    def _on_engine_data_update(self, data: dict):
        """每次测量后更新实时表格和进度条"""
        temps = data.get("temps", {})
        max_dev = data.get("max_deviation", 0.0)
        all_stable = data.get("all_stable", False)
        hold_elapsed = data.get("hold_elapsed", 0.0)
        hold_target = data.get("hold_target", 180.0)

        for row in range(self._live_table.rowCount()):
            well_item = self._live_table.item(row, 0)
            if not well_item:
                continue
            well = int(well_item.text())
            temp = temps.get(well)
            if temp is not None:
                self._live_table.item(row, 2).setText(f"{temp:.3f}")

            # 根据当前阶段显示不同状态文本
            phase = self._engine.phase if self._engine else None
            if phase == CalibrationPhase.HOLDING:
                phase_text = f"保持中 {hold_elapsed:.0f}s/{hold_target:.0f}s"
            elif all_stable:
                phase_text = "稳定 ✓"
            else:
                phase_text = "判定中"
            if row < self._live_table.rowCount() and self._live_table.item(row, 3):
                self._live_table.item(row, 3).setText(phase_text)

            if row < self._live_table.rowCount() and self._live_table.item(row, 4):
                self._live_table.item(row, 4).setText(f"{max_dev:.3f}")

        # 保持阶段: 进度条反映 180 秒倒计时；稳定判定阶段: 固定在 80%
        if hold_elapsed > 0 and hold_target > 0:
            self._progress_bar.setValue(int(hold_elapsed / hold_target * 100))
        elif all_stable:
            self._progress_bar.setValue(80)

    def _on_engine_progress(self, current: int, total: int):
        """温度点切换时更新底部进度"""
        self._progress_bar.setValue(int(current / total * 100))
        self._progress_label.setText(f"温度点: {current}/{total}")

    def _on_calibration_done(self):
        """引擎进入 DONE 阶段后的收尾工作"""
        self._engine_timer.stop()

        if self._pcr:
            try:
                self._pcr.disconnect()
            except Exception:
                pass
            self._pcr = None

        with SessionRepository() as repo:
            self._current_session = repo.complete_calibration(self._current_session.id)

        self._show_results()

        self._btn_start.setEnabled(True)
        self._btn_stop.setEnabled(False)
        QMessageBox.information(self, "校准完成", "PCR温度校准已完成!")
        self.calibration_completed.emit(self._current_session.id)

    def _on_timeout(self):
        """超时弹窗: 三个选项对应引擎的三个恢复路径

        QMessageBox.Yes    → continue_waiting() 延长超时
        QMessageBox.No     → skip_current_point() 跳到下一个温度点
        QMessageBox.Abort  → _stop_calibration() 中止
        """
        self._engine_timer.stop()
        reply = QMessageBox.warning(
            self, "温度点超时",
            f"温度点 {self._engine.current_target_temp}°C 在规定时间内未达到稳定。\n\n"
            f"请检查设备状态。",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Abort
        )
        if reply == QMessageBox.Yes:
            if self._engine:
                self._engine.continue_waiting()
            self._engine_timer.start(
                int(self._config["calibration"]["measurement_interval_s"] * 1000))
        elif reply == QMessageBox.No:
            if self._engine:
                self._engine.skip_current_point()
            self._engine_timer.start(
                int(self._config["calibration"]["measurement_interval_s"] * 1000))
        else:
            self._stop_calibration()

    def _show_results(self):
        """将引擎拟合结果填充到第4页的结果表格"""
        if not self._engine:
            return
        results = self._engine.calibration_results

        self._result_table.setRowCount(len(results))
        qualified_count = 0
        for row, r in enumerate(results):
            self._result_table.setItem(row, 0, QTableWidgetItem(str(r["well_position"])))
            self._result_table.setItem(row, 1, QTableWidgetItem(r.get("zone_label", "")))
            self._result_table.setItem(row, 2, QTableWidgetItem(f"{r['coeff_a']:.6e}"))
            self._result_table.setItem(row, 3, QTableWidgetItem(f"{r['coeff_b']:.6e}"))
            self._result_table.setItem(row, 4, QTableWidgetItem(f"{r['coeff_c']:.6e}"))
            self._result_table.setItem(row, 5, QTableWidgetItem(f"{r['max_residual']:.4f}"))
            is_ok = r["is_qualified"]
            self._result_table.setItem(row, 6,
                QTableWidgetItem("合格 ✓" if is_ok else "不合格 ✗"))
            if is_ok:
                qualified_count += 1

        self._summary_label.setText(
            f"总计: {len(results)} 孔位 | 合格: {qualified_count} | "
            f"不合格: {len(results) - qualified_count} | "
            f"阈值: |ΔT| ≤ 0.05°C"
        )

        self._current_step = 3
        self._update_step_ui()

    def _log_ui(self, message: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_text.append(f"[{ts}] {message}")

    # ==================================================================
    #  公开方法
    # ==================================================================

    def start_new_session(self):
        """MainWindow 工具栏"新建校准"调用此方法"""
        self._current_step = 0
        self._update_step_ui()

    def export_report(self, filepath: str):
        """导出 CSV 报告 (MainWindow 菜单调用)"""
        if not self._current_session:
            raise ValueError("没有可导出的会话")
        with SessionRepository() as repo:
            records = repo.get_records(self._current_session.id)
        with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow([
                "孔位", "设定温度(°C)", "标准温度(°C)", "内部温度(°C)",
                "偏差(°C)", "稳定", "记录时间",
            ])
            for r in records:
                writer.writerow([
                    r.well_position, r.stage_temp,
                    r.standard_temp_c, r.internal_temp_c,
                    r.deviation_c,
                    "是" if r.is_stable else "否",
                    r.recorded_at.isoformat() if r.recorded_at else "",
                ])

    def set_port_reference(self, port_combo):
        """MainWindow 在 _setup_ui 后注入 DAQ 端口下拉框引用

        不通过构造函数传入是为了避免循环依赖（MainWindow 创建此组件时
        端口下拉框本身也在此组件的 UI 中）。
        """
        self._port_combo = port_combo
