"""PCR校准软件 - 数据库模型 (SQLAlchemy ORM) (V6.0)

核心表结构 (V6.0):
  standard_probes      — 标准 NTC 探头及其校准点
  calibration_sessions — 校准会话 (含 PCR/DAQ 串口信息)
  probe_assignments    — 探头→孔位/温区/DAQ通道 映射
  calibration_records  — 每个温度点的原始测量数据
  calibration_results  — 7点 S-H 拟合结果及合格判定

关系链: Session → Assignments → Records + Results
"""

from datetime import datetime
from sqlalchemy import (
    create_engine, Column, Integer, Float, String, Text,
    DateTime, ForeignKey, Enum as SAEnum
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker, Session
import enum

from ..config import DB_PATH

# SQLAlchemy 2.x 风格: 声明式基类
Base = declarative_base()


# ---------- 枚举 ----------

class CalibrationStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class MeasurementMode(str, enum.Enum):
    TWO_WIRE = "2W"
    FOUR_WIRE = "4W"


# ---------- 数据表 ----------

class StandardProbe(Base):
    """标准探头 - 存储探头基本信息和校准数据"""
    __tablename__ = "standard_probes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True)
    serial_number = Column(String(50), nullable=True)
    description = Column(Text, nullable=True)
    measurement_mode = Column(String(10), default=MeasurementMode.TWO_WIRE.value)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    # 关联校准点
    cal_points = relationship("CalibrationPoint", back_populates="probe",
                              cascade="all, delete-orphan", lazy="selectin")

    def get_lookup_table(self) -> list[tuple[float, float]]:
        """返回 (温度°C, 阻值Ω) 排序列表，用于线性插值"""
        points = sorted(self.cal_points, key=lambda p: p.temperature_c)
        return [(p.temperature_c, p.resistance_ohm) for p in points]


class CalibrationPoint(Base):
    """校准点 - 标准探头在特定温度下的阻值"""
    __tablename__ = "calibration_points"

    id = Column(Integer, primary_key=True, autoincrement=True)
    probe_id = Column(Integer, ForeignKey("standard_probes.id"), nullable=False)
    temperature_c = Column(Float, nullable=False)   # 经过校准的温度(°C)
    resistance_ohm = Column(Float, nullable=False)  # 对应阻值(Ω)

    probe = relationship("StandardProbe", back_populates="cal_points")


class CalibrationSession(Base):
    """校准会话 — 一次完整的 7 点 PCR 温度校准过程 (V6.0)

    关联:
      assignments: 探头分配 (每个孔位对应哪个探头、哪个温区、哪个 DAQ 通道)
      records: 原始测量记录 (每个温度点的采集数据)
      results: 校准结果 (每个孔位的 S-H 系数及合格判定)
    """
    __tablename__ = "calibration_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    pcr_format = Column(Integer, nullable=False)  # 32/48/96
    pcr_serial = Column(String(50), nullable=True)
    pcr_port = Column(String(50), nullable=True)      # V6.0: PCR仪串口
    pcr_slave_addr = Column(Integer, nullable=True)   # V6.0: Modbus从站地址
    daq_port = Column(String(50), nullable=True)      # V6.0: DAQ串口
    description = Column(Text, nullable=True)
    status = Column(String(20), default=CalibrationStatus.PENDING.value)
    current_temp_index = Column(Integer, default=0)   # V6.0: 当前温度点索引
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    # 关联
    assignments = relationship("ProbeAssignment", back_populates="session",
                               cascade="all, delete-orphan", lazy="selectin")
    records = relationship("CalibrationRecord", back_populates="session",
                           cascade="all, delete-orphan", lazy="selectin")
    results = relationship("CalibrationResult", back_populates="session",
                           cascade="all, delete-orphan", lazy="selectin")


class ProbeAssignment(Base):
    """探头分配 - 将标准探头映射到PCR孔位和温区 (V6.0)"""
    __tablename__ = "probe_assignments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("calibration_sessions.id"), nullable=False)
    well_position = Column(Integer, nullable=False)       # PCR孔位编号(1-based)
    zone_label = Column(String(10), nullable=True)        # V6.0: 温区标签 A~H
    daq_channel = Column(Integer, nullable=True)          # V6.0: DAQ通道号 101~115
    standard_probe_id = Column(Integer, ForeignKey("standard_probes.id"), nullable=False)

    session = relationship("CalibrationSession", back_populates="assignments")
    standard_probe = relationship("StandardProbe", lazy="selectin")


class CalibrationRecord(Base):
    """校准测量记录 - 每个温度点的单次采集 (V6.0)"""
    __tablename__ = "calibration_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("calibration_sessions.id"), nullable=False)
    well_position = Column(Integer, nullable=False)
    standard_probe_name = Column(String(100), nullable=True)

    stage_temp = Column(Float, nullable=True)           # V6.0: 设定温度点(°C)
    standard_temp_c = Column(Float, nullable=True)       # 标准探头查表得出的温度
    standard_resistance_ohm = Column(Float, nullable=True)

    internal_temp_c = Column(Float, nullable=True)       # PCR内部探头温度(°C)
    internal_resistance_ohm = Column(Float, nullable=True)

    deviation_c = Column(Float, nullable=True)

    is_stable = Column(Integer, default=0)
    stable_duration_s = Column(Float, nullable=True)

    recorded_at = Column(DateTime, default=datetime.now)

    session = relationship("CalibrationSession", back_populates="records")


class CalibrationResult(Base):
    """校准结果 — 每个孔位的 7 点 S-H 拟合结果及合格判定 (V6.0)

    合格标准: 所有 7 个温度点的残差绝对值 ≤ 0.05°C
    residuals_json 示例: {"4.0": 0.01, "25.0": -0.02, "42.0": 0.00, ...}
    """
    __tablename__ = "calibration_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("calibration_sessions.id"), nullable=False)
    well_position = Column(Integer, nullable=False)
    zone_label = Column(String(10), nullable=True)

    coeff_a = Column(Float, nullable=True)              # Steinhart-Hart A 系数
    coeff_b = Column(Float, nullable=True)              # Steinhart-Hart B 系数
    coeff_c = Column(Float, nullable=True)              # Steinhart-Hart C 系数

    residuals_json = Column(Text, nullable=True)        # JSON: 每个温度点的拟合残差
    max_residual_c = Column(Float, nullable=True)       # 最大残差 (°C)
    is_qualified = Column(Integer, default=1)           # 是否合格 (|ΔT| ≤ 0.05°C)

    created_at = Column(DateTime, default=datetime.now)

    session = relationship("CalibrationSession", back_populates="results")


# ---------- 数据库引擎 (单例模式) ----------

_engine = None          # SQLAlchemy Engine 单例
_SessionLocal = None    # Session 工厂单例


def get_engine():
    """获取或创建 SQLAlchemy Engine (SQLite 文件数据库)"""
    global _engine
    if _engine is None:
        # echo=False: 不打印 SQL 日志 (调试时可改为 True)
        _engine = create_engine(f"sqlite:///{DB_PATH}", echo=False)
    return _engine


def get_session() -> Session:
    """创建新的数据库会话 — 调用方用完需手动 close()"""
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine())
    return _SessionLocal()


def init_db():
    """初始化数据库 — 创建所有未存在的表 (幂等操作)"""
    engine = get_engine()
    Base.metadata.create_all(engine)


def drop_db():
    """删除所有表 (仅用于测试重置，生产环境禁用)"""
    Base.metadata.drop_all(get_engine())
