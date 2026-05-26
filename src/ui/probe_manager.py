"""PCR校准软件 - 标准探头管理界面

提供标准 NTC 探头的完整 CRUD 界面:
  - ProbeEditDialog: 添加/编辑探头的对话框 (名称、序列号、4 个校准点)
  - ProbeManagerWidget: 探头列表 + 详情查看 + 查表导出

校准点表格默认预填 4 个温度点 (4/55/72/95°C) 作为常见 PCR 校准温度。
用户可以修改这些值，最少需要 3 个有效校准点。
"""

from typing import Optional

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QTableWidget, QTableWidgetItem, QHeaderView, QGroupBox,
    QFormLayout, QLineEdit, QDialog, QDialogButtonBox,
    QMessageBox, QSpinBox, QDoubleSpinBox, QTextEdit,
    QSplitter, QListWidget, QListWidgetItem,
)
from PySide6.QtCore import Qt, Signal, Slot

from ..database.repository import ProbeRepository
from ..database.models import StandardProbe, CalibrationPoint


class ProbeEditDialog(QDialog):
    """探头编辑对话框 — 支持新建和编辑模式

    编辑模式下 (probe 不为 None) 预填现有数据。
    校准点表格默认显示 4 行 (4/55/72/95°C)，用户可自行修改。
    """

    def __init__(self, parent=None, probe: Optional[StandardProbe] = None,
                 cal_points: Optional[list[tuple[float, float]]] = None):
        super().__init__(parent)
        self._probe = probe
        self.setWindowTitle("编辑标准探头" if probe else "添加标准探头")
        self.setMinimumWidth(450)
        
        layout = QVBoxLayout(self)
        
        # 基本信息
        basic_group = QGroupBox("基本信息")
        basic_form = QFormLayout()
        
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("例如: Probe-NTC-001")
        if probe:
            self._name_edit.setText(probe.name)
        basic_form.addRow("探头名称:", self._name_edit)
        
        self._serial_edit = QLineEdit()
        self._serial_edit.setPlaceholderText("序列号（可选）")
        if probe and probe.serial_number:
            self._serial_edit.setText(probe.serial_number)
        basic_form.addRow("序列号:", self._serial_edit)
        
        self._desc_edit = QTextEdit()
        self._desc_edit.setMaximumHeight(60)
        self._desc_edit.setPlaceholderText("描述信息（可选）")
        if probe and probe.description:
            self._desc_edit.setText(probe.description)
        basic_form.addRow("描述:", self._desc_edit)
        
        basic_group.setLayout(basic_form)
        layout.addWidget(basic_group)
        
        # 校准点
        cal_group = QGroupBox("校准点 (温度°C, 阻值Ω)")
        cal_layout = QVBoxLayout()
        
        self._cal_table = QTableWidget(4, 2)
        self._cal_table.setHorizontalHeaderLabels(["温度 (°C)", "阻值 (Ω)"])
        self._cal_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        
        # 默认温度点: 4, 55, 72, 95
        default_temps = [4.0, 55.0, 72.0, 95.0]
        
        for i, temp in enumerate(default_temps):
            temp_item = QTableWidgetItem(str(temp))
            self._cal_table.setItem(i, 0, temp_item)
            
            if cal_points and i < len(cal_points):
                resist_item = QTableWidgetItem(str(cal_points[i][1]))
            else:
                resist_item = QTableWidgetItem("")
            self._cal_table.setItem(i, 1, resist_item)
        
        cal_layout.addWidget(self._cal_table)
        cal_group.setLayout(cal_layout)
        layout.addWidget(cal_group)
        
        # 按钮
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate_and_accept(self):
        """验证输入后接受"""
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "输入错误", "请输入探头名称")
            return
        
        # 检查至少有一个有效的校准点
        valid_count = 0
        for row in range(self._cal_table.rowCount()):
            temp_item = self._cal_table.item(row, 0)
            res_item = self._cal_table.item(row, 1)
            if (temp_item and temp_item.text().strip()
                    and res_item and res_item.text().strip()):
                try:
                    float(temp_item.text())
                    float(res_item.text())
                    valid_count += 1
                except ValueError:
                    pass
        
        if valid_count < 3:
            QMessageBox.warning(self, "输入错误", "至少需要3个有效的校准点")
            return
        
        self.accept()

    def get_data(self) -> dict:
        """获取表单数据"""
        cal_points = []
        for row in range(self._cal_table.rowCount()):
            temp_item = self._cal_table.item(row, 0)
            res_item = self._cal_table.item(row, 1)
            if (temp_item and temp_item.text().strip()
                    and res_item and res_item.text().strip()):
                try:
                    t = float(temp_item.text())
                    r = float(res_item.text())
                    cal_points.append((t, r))
                except ValueError:
                    pass
        
        return {
            "name": self._name_edit.text().strip(),
            "serial_number": self._serial_edit.text().strip(),
            "description": self._desc_edit.toPlainText().strip(),
            "cal_points": cal_points,
        }


class ProbeManagerWidget(QWidget):
    """探头管理面板 — 左侧列表 + 右侧校准点详情

    使用 Qt 信号 probe_list_changed 通知其他组件探头数据已变更
    (例如校准向导需要刷新探头下拉列表)。
    """

    probe_list_changed = Signal()

    def __init__(self):
        super().__init__()
        self._repo = ProbeRepository()
        self._setup_ui()
        self._refresh_list()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        
        # 工具栏
        toolbar = QHBoxLayout()
        
        self._btn_add = QPushButton("添加探头")
        self._btn_add.clicked.connect(self._add_probe)
        toolbar.addWidget(self._btn_add)
        
        self._btn_edit = QPushButton("编辑")
        self._btn_edit.clicked.connect(self._edit_probe)
        toolbar.addWidget(self._btn_edit)
        
        self._btn_delete = QPushButton("删除")
        self._btn_delete.clicked.connect(self._delete_probe)
        toolbar.addWidget(self._btn_delete)
        
        self._btn_export = QPushButton("导出查表")
        self._btn_export.clicked.connect(self._export_lookup)
        toolbar.addWidget(self._btn_export)
        
        toolbar.addStretch()
        layout.addLayout(toolbar)
        
        # 探头列表
        self._probe_list = QListWidget()
        self._probe_list.currentRowChanged.connect(self._on_selection_changed)
        layout.addWidget(self._probe_list)
        
        # 详情区
        detail_group = QGroupBox("校准点详情")
        detail_layout = QVBoxLayout()
        
        self._detail_table = QTableWidget()
        self._detail_table.setColumnCount(2)
        self._detail_table.setHorizontalHeaderLabels(["温度 (°C)", "阻值 (Ω)"])
        self._detail_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._detail_table.setMaximumHeight(200)
        detail_layout.addWidget(self._detail_table)
        
        self._detail_label = QLabel("选择探头查看校准点")
        detail_layout.addWidget(self._detail_label)
        
        detail_group.setLayout(detail_layout)
        layout.addWidget(detail_group)

    def _refresh_list(self):
        """刷新探头列表"""
        self._probe_list.clear()
        self._probes = []
        
        with ProbeRepository() as repo:
            probes = repo.list_probes()
        
        for p in probes:
            item = QListWidgetItem(f"{p.name}  [{len(p.cal_points)}个校准点]")
            item.setData(Qt.UserRole, p.id)
            self._probe_list.addItem(item)
            self._probes.append(p)
        
        self._detail_label.setText(f"共 {len(probes)} 个标准探头")
        self.probe_list_changed.emit()

    def _on_selection_changed(self, row: int):
        """选择变化时更新详情"""
        if row < 0 or row >= len(self._probes):
            self._detail_table.setRowCount(0)
            return
        
        probe = self._probes[row]
        points = probe.get_lookup_table()
        self._detail_table.setRowCount(len(points))
        
        for i, (temp, res) in enumerate(points):
            self._detail_table.setItem(i, 0, QTableWidgetItem(f"{temp:.2f}"))
            self._detail_table.setItem(i, 1, QTableWidgetItem(f"{res:.3f}"))
        
        self._detail_label.setText(
            f"{probe.name} - {len(points)}个校准点"
        )

    def _add_probe(self):
        """添加探头"""
        dialog = ProbeEditDialog(self)
        if dialog.exec() == QDialog.Accepted:
            data = dialog.get_data()
            with ProbeRepository() as repo:
                probe = repo.add_probe(
                    name=data["name"],
                    serial_number=data["serial_number"],
                    description=data["description"],
                )
                repo.set_calibration_points(probe.id, data["cal_points"])
            self._refresh_list()

    def _edit_probe(self):
        """编辑探头"""
        row = self._probe_list.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先选择一个探头")
            return
        
        probe = self._probes[row]
        points = probe.get_lookup_table()
        
        dialog = ProbeEditDialog(self, probe=probe, cal_points=points)
        if dialog.exec() == QDialog.Accepted:
            data = dialog.get_data()
            with ProbeRepository() as repo:
                repo.update_probe(
                    probe.id,
                    name=data["name"],
                    serial_number=data["serial_number"],
                    description=data["description"],
                )
                repo.set_calibration_points(probe.id, data["cal_points"])
            self._refresh_list()

    def _delete_probe(self):
        """删除探头"""
        row = self._probe_list.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先选择一个探头")
            return
        
        probe = self._probes[row]
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除探头 \"{probe.name}\" 吗？\n此操作不可撤销。",
            QMessageBox.Yes | QMessageBox.No
        )
        
        if reply == QMessageBox.Yes:
            with ProbeRepository() as repo:
                repo.delete_probe(probe.id)
            self._refresh_list()

    def _export_lookup(self):
        """导出查表数据"""
        row = self._probe_list.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先选择一个探头")
            return
        
        probe = self._probes[row]
        
        from PySide6.QtWidgets import QFileDialog
        filepath, _ = QFileDialog.getSaveFileName(
            self, f"导出查表 - {probe.name}", f"{probe.name}_lookup.csv",
            "CSV文件 (*.csv)"
        )
        
        if filepath:
            with ProbeRepository() as repo:
                table = repo.export_probe_table(probe.id)
            
            with open(filepath, "w", encoding="utf-8") as f:
                f.write("Temperature_C,Resistance_Ohm\n")
                for row_data in table:
                    f.write(f"{row_data['temperature_c']:.2f},{row_data['resistance_ohm']:.3f}\n")
            
            QMessageBox.information(
                self, "导出成功",
                f"查表已导出到:\n{filepath}\n共 {len(table)} 行 (精度0.01°C)"
            )

    def get_selected_probe_id(self) -> Optional[int]:
        """获取当前选中探头ID"""
        row = self._probe_list.currentRow()
        if row >= 0 and row < len(self._probes):
            return self._probes[row].id
        return None

    def get_all_probes(self) -> list[StandardProbe]:
        """获取所有探头"""
        return self._probes.copy()
