"""PCR校准软件 - 配置管理 (V6.0)

配置层次:
  1. DEFAULT_CONFIG (硬编码默认值) — 始终存在，保证程序可运行
  2. data/settings.json (用户覆盖) — 可选文件，通过 _deep_merge 叠加到默认值上
  3. 运行时 get_config() 返回合并结果，save_config() 将修改写回文件

单例模式: _config 模块级变量缓存，避免反复读取 JSON 文件。
"""

import os
import json
from pathlib import Path

# 项目根目录 (src/config.py → src/ → 项目根)
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

# 确保数据目录存在 (首次运行时没有 data/ 目录)
DATA_DIR.mkdir(parents=True, exist_ok=True)

# SQLite 数据库路径
DB_PATH = DATA_DIR / "calibration.db"

# 默认配置文件
DEFAULT_CONFIG = {
    "serial": {
        "baudrate": 9600,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "timeout": 5.0,
        "xonxoff": True,            # V6.0: 软件流控 (XON/XOFF)
    },
    "hardware": {
        "instrument_id": "DAQ970A",
        "module_model": "DAQM901A",
        "measurement_type": "RES",
        "measurement_range": "AUTO",
        "nplc": 10,                  # V6.0: NPLC=10 (提高精度)
    },
    "pcr_modbus": {
        "baudrate": 9600,
        "slave_address": 1,          # Modbus从站地址
        "timeout": 3.0,              # 通信超时(秒)
        "max_retries": 3,            # 最大重试次数
        "retry_delay": 0.5,          # 重试间隔(秒)
        "zones": ["A", "B", "C", "D", "E", "F", "G", "H"],  # 温区列表
    },
    "calibration": {
        # V6.0: 7个标准温度点
        "temperature_points": [4.0, 25.0, 42.0, 48.0, 55.0, 72.0, 95.0],
        "max_probe_channels": 15,
        "temperature_precision": 0.01,

        # V6.0 稳定判据: 5点滑动窗口, 极差 <= 0.1°C
        "stability_window_size": 5,
        "stability_threshold": 0.1,

        # V6.0: 稳定后保持 180 秒 (3分钟)
        "hold_duration_s": 180.0,

        # V6.0: 每个温度点最大等待超时 30 分钟
        "timeout_per_point_s": 1800.0,

        # 测量间隔 (秒)
        "measurement_interval_s": 1.0,
    },
    "pcr": {
        "supported_formats": [32, 48, 96],
    },
    "ui": {
        "language": "zh_CN",
        "theme": "light",
        "window_title": "PCR仪温度校准系统 V6.0",
    },
}

_config = None  # 模块级缓存，避免重复从磁盘加载


def get_config() -> dict:
    """获取配置 — 首次调用从文件加载并缓存，后续直接返回缓存"""
    global _config
    if _config is not None:
        return _config

    config_file = DATA_DIR / "settings.json"
    if config_file.exists():
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            _config = _deep_merge(DEFAULT_CONFIG.copy(), loaded)
        except (json.JSONDecodeError, IOError):
            _config = DEFAULT_CONFIG.copy()
    else:
        _config = DEFAULT_CONFIG.copy()
    return _config


def save_config(config: dict) -> None:
    """保存配置到文件"""
    global _config
    config_file = DATA_DIR / "settings.json"
    with open(config_file, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    _config = config


def reset_config() -> dict:
    """重置为默认配置"""
    global _config
    _config = DEFAULT_CONFIG.copy()
    return _config


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并两个字典 — override 中的值覆盖 base 中的同名字段

    使用深拷贝语义: 嵌套字典递归合并而非简单替换。
    这样用户只需在 settings.json 中写修改的字段，其余回退到默认值。
    """
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            base[key] = _deep_merge(base[key], value)
        else:
            base[key] = value
    return base
