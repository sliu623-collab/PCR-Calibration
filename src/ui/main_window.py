"""PCR校准软件 - 主窗口 (V6.0)

MainWindow 是应用的顶层容器，负责:
  - 双设备管理: DAQ970A (SCPI) + PCR仪 (Modbus-RTU)
  - 3 个标签页: 校准流程 / 探头管理 / 实时监控
  - 串口自动刷新 (每 3 秒)
  - 菜单栏、工具栏、状态栏
  - 应用程序生命周期管理 (closeEvent 断开设备)

设备连接架构:
  DAQ970A ←→ MainWindow ←→ CalibrationWizardWidget (经由 set_device/set_pcr_device)
  两个设备独立连接/断开，互不影响。
"""

import sys
import logging
from datetime import datetime
from typing import Optional

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QTabWidget, QWidget, QVBoxLayout,
    QHBoxLayout, QLabel, QStatusBar, QMenuBar, QMenu, QMessageBox,
    QToolBar, QPushButton, QComboBox, QGroupBox, QFormLayout,
    QLineEdit, QSpinBox, QCheckBox, QDialog, QFileDialog,
    QTableWidget, QTableWidgetItem, QHeaderView, QTextEdit,
)
from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QIcon

from ..config import get_config, save_config
from ..database.models import init_db
from ..database.repository import ProbeRepository, SessionRepository
from ..hardware.serial_port import list_serial_ports
from ..hardware.daq970a import DAQ970A
from ..hardware.pcr_device import PcrDevice

from .probe_manager import ProbeManagerWidget
from .calibration_wizard import CalibrationWizardWidget
from .monitor_widget import MonitorWidget

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """PCR 温度校准系统主窗口 — 双设备管理 + 3 标签页"""

    # 信号 (目前未在外部使用，预留用于未来扩展)
    device_connected = Signal(bool)
    status_message = Signal(str)

    def __init__(self):
        super().__init__()

        self._config = get_config()
        self._daq: Optional[DAQ970A] = None
        self._pcr: Optional[PcrDevice] = None
        self._probe_repo = ProbeRepository()

        self._setup_ui()
        self._setup_menu()
        self._setup_toolbar()
        self._setup_statusbar()

        # 将 DAQ 端口选择下拉框注入到校准向导 (解决循环依赖:
        # 向导在 MainWindow 中创建，但需要引用 MainWindow 持有的端口列表)
        self._calibration_widget.set_port_reference(self._port_combo)

        # 初始化数据库 (幂等，如果表已存在则跳过)
        init_db()

        # 每 3 秒刷新可用串口列表 (USB 串口可能随时插拔)
        self._refresh_timer = QTimer()
        self._refresh_timer.timeout.connect(self._refresh_ports)
        self._refresh_timer.start(3000)

        self._refresh_ports()

        self.setWindowTitle(self._config["ui"]["window_title"])
        self.resize(1200, 800)

    def _setup_ui(self):
        """设置主界面"""
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        # 顶部连接面板 (DAQ + PCR)
        conn_group = QGroupBox("设备连接")
        conn_layout = QHBoxLayout()

        conn_layout.addWidget(QLabel("DAQ串口:"))
        self._port_combo = QComboBox()
        self._port_combo.setMinimumWidth(100)
        conn_layout.addWidget(self._port_combo)

        conn_layout.addWidget(QLabel("波特率:"))
        self._baud_combo = QComboBox()
        self._baud_combo.addItems(["9600", "19200", "38400", "57600", "115200"])
        self._baud_combo.setCurrentText("9600")
        conn_layout.addWidget(self._baud_combo)

        self._btn_connect = QPushButton("连接DAQ")
        self._btn_connect.clicked.connect(self._toggle_connection)
        conn_layout.addWidget(self._btn_connect)

        conn_layout.addWidget(QLabel("  PCR串口:"))
        self._pcr_port_combo = QComboBox()
        self._pcr_port_combo.setMinimumWidth(100)
        conn_layout.addWidget(self._pcr_port_combo)

        self._btn_pcr_connect = QPushButton("连接PCR")
        self._btn_pcr_connect.clicked.connect(self._toggle_pcr_connection)
        conn_layout.addWidget(self._btn_pcr_connect)

        conn_layout.addStretch()
        conn_group.setLayout(conn_layout)
        layout.addWidget(conn_group)

        # 标签页
        self._tabs = QTabWidget()

        # Tab 1: 校准向导
        self._calibration_widget = CalibrationWizardWidget()
        self._tabs.addTab(self._calibration_widget, "校准流程")

        # Tab 2: 探头管理
        self._probe_widget = ProbeManagerWidget()
        self._tabs.addTab(self._probe_widget, "探头管理")

        # Tab 3: 实时监控
        self._monitor_widget = MonitorWidget()
        self._tabs.addTab(self._monitor_widget, "实时监控")

        # 传递端口引用给校准向导
        self._calibration_widget.set_port_reference(self._port_combo)
        
        layout.addWidget(self._tabs)

    def _setup_menu(self):
        """设置菜单栏"""
        menubar = self.menuBar()
        
        # 文件菜单
        file_menu = menubar.addMenu("文件(&F)")
        
        export_action = QAction("导出校准报告...", self)
        export_action.triggered.connect(self._export_report)
        file_menu.addAction(export_action)
        
        file_menu.addSeparator()
        
        exit_action = QAction("退出(&X)", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)
        
        # 设置菜单
        settings_menu = menubar.addMenu("设置(&S)")
        
        config_action = QAction("串口设置...", self)
        config_action.triggered.connect(self._show_settings)
        settings_menu.addAction(config_action)
        
        # 帮助菜单
        help_menu = menubar.addMenu("帮助(&H)")
        
        about_action = QAction("关于...", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _setup_toolbar(self):
        """设置工具栏"""
        toolbar = QToolBar("主工具栏")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        
        toolbar.addAction(QAction("刷新串口", self, triggered=self._refresh_ports))
        toolbar.addAction(QAction("设备自检", self, triggered=self._device_self_test))
        toolbar.addSeparator()
        toolbar.addAction(QAction("新建校准", self, triggered=self._new_calibration))

    def _setup_statusbar(self):
        """设置状态栏"""
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        
        self._status_label = QLabel("就绪")
        self._status_bar.addWidget(self._status_label, 1)
        
        self._device_label = QLabel("未连接")
        self._status_bar.addPermanentWidget(self._device_label)

    # ---- 事件处理 ----

    def _refresh_ports(self):
        """刷新可用串口列表 (DAQ 和 PCR)"""
        ports = list_serial_ports()
        devices = [p["device"] for p in ports]

        # DAQ 串口
        current_daq = self._port_combo.currentText()
        self._port_combo.clear()
        for d in devices:
            self._port_combo.addItem(d)
        if current_daq:
            idx = self._port_combo.findText(current_daq)
            if idx >= 0:
                self._port_combo.setCurrentIndex(idx)

        # PCR 串口
        current_pcr = self._pcr_port_combo.currentText()
        self._pcr_port_combo.clear()
        for d in devices:
            self._pcr_port_combo.addItem(d)
        if current_pcr:
            idx = self._pcr_port_combo.findText(current_pcr)
            if idx >= 0:
                self._pcr_port_combo.setCurrentIndex(idx)

    def _toggle_connection(self):
        """连接/断开设备"""
        if self._daq and self._daq.is_connected:
            self._disconnect_device()
        else:
            self._connect_device()

    def _connect_device(self):
        """连接设备"""
        port = self._port_combo.currentText()
        baud = int(self._baud_combo.currentText())
        
        if not port:
            QMessageBox.warning(self, "连接失败", "请选择串口")
            return
        
        try:
            self._status_label.setText(f"正在连接 {port}...")
            self._btn_connect.setEnabled(False)
            QApplication.processEvents()
            
            self._daq = DAQ970A(port_name=port, baudrate=baud)
            idn = self._daq.connect()
            
            self._btn_connect.setText("断开")
            self._device_label.setText(f"已连接: {idn[:40]}...")
            self._status_label.setText(f"已连接 {port}")
            
            # 通知子组件
            self._calibration_widget.set_device(self._daq)
            self._monitor_widget.set_device(self._daq)
            
            self.device_connected.emit(True)
            
        except Exception as e:
            QMessageBox.critical(self, "连接失败", f"无法连接设备:\n{e}")
            self._status_label.setText("连接失败")
            self._daq = None
        
        finally:
            self._btn_connect.setEnabled(True)

    def _disconnect_device(self):
        """断开DAQ设备"""
        if self._daq:
            try:
                self._daq.disconnect()
            except Exception:
                pass
            self._daq = None

        self._btn_connect.setText("连接DAQ")
        self._device_label.setText("DAQ未连接")
        self._status_label.setText("DAQ已断开")

        self._calibration_widget.set_device(None)
        self._monitor_widget.set_device(None)
        self.device_connected.emit(False)

    def _toggle_pcr_connection(self):
        """连接/断开PCR设备"""
        if self._pcr and self._pcr.is_connected:
            self._disconnect_pcr()
        else:
            self._connect_pcr()

    def _connect_pcr(self):
        """连接 PCR 设备 (Modbus-RTU over RS-485)

        PCR 连接是可选的 — 校准流程在没有 PCR 时仍可运行 (仅标准探头模式)。
        连接成功后，PcrDevice 引用注入到 CalibrationWizardWidget 中。
        """
        port = self._pcr_port_combo.currentText()
        if not port:
            QMessageBox.warning(self, "连接失败", "请选择PCR串口")
            return

        config = get_config()
        try:
            self._status_label.setText(f"正在连接PCR {port}...")
            self._pcr = PcrDevice(
                port_name=port,
                slave_address=config["pcr_modbus"]["slave_address"],
                baudrate=config["pcr_modbus"]["baudrate"],
            )
            info = self._pcr.connect()
            self._btn_pcr_connect.setText("断开PCR")
            self._device_label.setText(f"PCR: {info}")
            self._status_label.setText(f"PCR已连接: {port}")
            # 将 PCR 设备引用注入到校准向导 (用于控温 + 校准写入)
            self._calibration_widget.set_pcr_device(self._pcr)
        except Exception as e:
            QMessageBox.critical(self, "PCR连接失败", f"无法连接PCR设备:\n{e}")
            self._status_label.setText("PCR连接失败")
            self._pcr = None

    def _disconnect_pcr(self):
        """断开PCR设备"""
        if self._pcr:
            try:
                self._pcr.disconnect()
            except Exception:
                pass
            self._pcr = None
        self._btn_pcr_connect.setText("连接PCR")
        self._device_label.setText("PCR未连接")
        self._status_label.setText("PCR已断开")
        self._calibration_widget.set_pcr_device(None)

    def _device_self_test(self):
        """设备自检"""
        if not self._daq or not self._daq.is_connected:
            QMessageBox.information(self, "设备自检", "请先连接设备")
            return
        
        self._status_label.setText("正在自检...")
        QApplication.processEvents()
        
        try:
            if self._daq.self_test():
                QMessageBox.information(self, "设备自检", "自检通过 ✓")
                self._status_label.setText("自检通过")
            else:
                QMessageBox.warning(self, "设备自检", "自检失败，请检查设备")
                self._status_label.setText("自检失败")
        except Exception as e:
            QMessageBox.critical(self, "设备自检", f"自检出错:\n{e}")
            self._status_label.setText("自检出错了")

    def _new_calibration(self):
        """新建校准会话"""
        self._tabs.setCurrentIndex(0)
        self._calibration_widget.start_new_session()

    def _export_report(self):
        """导出校准报告"""
        filepath, _ = QFileDialog.getSaveFileName(
            self, "导出校准报告", "",
            "CSV文件 (*.csv);;文本文件 (*.txt);;所有文件 (*)"
        )
        if filepath:
            try:
                self._calibration_widget.export_report(filepath)
                QMessageBox.information(self, "导出成功", f"报告已保存到:\n{filepath}")
            except Exception as e:
                QMessageBox.critical(self, "导出失败", str(e))

    def _show_settings(self):
        """显示设置对话框"""
        QMessageBox.information(
            self, "串口设置",
            "串口参数:\n"
            "- 波特率: 9600 (默认)\n"
            "- 数据位: 8\n"
            "- 校验位: None\n"
            "- 停止位: 1\n\n"
            "如需修改默认值，请编辑 data/settings.json"
        )

    def _show_about(self):
        """显示关于对话框"""
        QMessageBox.about(
            self, "关于 PCR温度校准系统",
            "<h3>PCR仪温度校准系统 v1.0</h3>"
            "<p>用于PCR仪（32/48/96孔）的温度校准软件。</p>"
            "<p>支持 Keysight DAQ970A + DAQM901A 模块。<br>"
            "使用 NTC 热敏电阻，Steinhart-Hart 方程计算温度。</p>"
            "<hr>"
            "<p>Windows 10/11 64位</p>"
        )

    def closeEvent(self, event):
        """关闭窗口前检查是否有活跃设备连接

        如果 DAQ 或 PCR 任一在线，弹窗确认断开。
        用户确认后依次断开所有设备再退出。
        """
        if (self._daq and self._daq.is_connected) or \
           (self._pcr and self._pcr.is_connected):
            reply = QMessageBox.question(
                self, "确认退出",
                "正在连接设备，确定要断开并退出吗？",
                QMessageBox.Yes | QMessageBox.No
            )
            if reply == QMessageBox.Yes:
                self._disconnect_device()
                self._disconnect_pcr()
                event.accept()
            else:
                event.ignore()
        else:
            event.accept()
