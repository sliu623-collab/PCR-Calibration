"""PCR温度校准系统 - 主入口 (V6.0)

启动流程:
  1. 配置日志 (文件 + 控制台)
  2. 初始化 SQLite 数据库 (自动建表)
  3. 创建 QApplication 并设置图标
  4. 显示主窗口，进入 Qt 事件循环

注意: sys.path 必须在 import src.* 之前设置，确保打包后也能找到模块。
"""

import sys
import os
import logging
from pathlib import Path

# 将项目根目录加入 Python 路径，确保 src.* 导入在开发和生产环境均可用
PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QIcon

from src.config import DATA_DIR
from src.database.models import init_db
from src.ui.main_window import MainWindow


def setup_logging():
    """配置双通道日志：文件 (data/logs/app.log) + 控制台输出"""
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            # 文件日志: 持久化，便于事后排查
            logging.FileHandler(log_dir / "app.log", encoding="utf-8"),
            # 控制台日志: 开发时实时查看
            logging.StreamHandler(),
        ],
    )


def main():
    """应用主入口 — 按顺序初始化各子系统"""
    setup_logging()
    logger = logging.getLogger(__name__)
    logger.info("=== PCR温度校准系统 启动 ===")

    # 数据库必须在 QApplication 之前初始化，因为模型定义依赖引擎单例
    init_db()
    logger.info(f"数据库已初始化: {DATA_DIR / 'calibration.db'}")

    # 创建Qt应用
    app = QApplication(sys.argv)
    app.setApplicationName("PCR-Calibration")
    app.setOrganizationName("PCR-Cal")

    # 设置应用图标 (data/app_icon.ico)
    icon_path = DATA_DIR / "app_icon.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    # Qt6 默认启用高DPI缩放，无需手动设置 AA_EnableHighDpiScaling
    window = MainWindow()
    window.show()

    logger.info("主窗口已显示")

    # 进入 Qt 事件循环，阻塞直到窗口关闭
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
