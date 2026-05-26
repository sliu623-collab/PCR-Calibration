"""PCR校准软件 - 数据仓库 (CRUD 操作) (V6.0)

设计模式: 仓库模式 (Repository Pattern) + 上下文管理器
  - 每个仓库类封装对一张或多张表的 CRUD 操作
  - 上下文管理器 (with ProbeRepository() as repo:) 自动管理会话生命周期
  - 也支持传入外部会话 (用于事务中共享同一个 Session)

两个仓库:
  ProbeRepository  — 标准探头及校准点的增删改查
  SessionRepository — 校准会话、探头分配、测量记录、校准结果的管理
"""

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from .models import (
    get_session, init_db, StandardProbe, CalibrationPoint,
    CalibrationSession, ProbeAssignment, CalibrationRecord,
    CalibrationResult, CalibrationStatus
)


# ==================== 标准探头管理 ====================

class ProbeRepository:
    """标准探头数据仓库 — 管理 NTC 探头及其校准点"""

    def __init__(self, session: Optional[Session] = None):
        self._session = session
        self._own_session = session is None  # 标记是否由本仓库管理会话生命周期

    def __enter__(self):
        if self._own_session:
            self._session = get_session()
        return self

    def __exit__(self, *args):
        if self._own_session and self._session:
            self._session.close()

    # --- 探头CRUD ---

    def list_probes(self) -> list[StandardProbe]:
        return self._session.query(StandardProbe).order_by(StandardProbe.name).all()

    def get_probe(self, probe_id: int) -> Optional[StandardProbe]:
        return self._session.query(StandardProbe).filter_by(id=probe_id).first()

    def get_probe_by_name(self, name: str) -> Optional[StandardProbe]:
        return self._session.query(StandardProbe).filter_by(name=name).first()

    def add_probe(self, name: str, serial_number: str = "",
                  description: str = "") -> StandardProbe:
        probe = StandardProbe(
            name=name,
            serial_number=serial_number,
            description=description,
        )
        self._session.add(probe)
        self._session.commit()
        return probe

    def update_probe(self, probe_id: int, **kwargs) -> Optional[StandardProbe]:
        probe = self.get_probe(probe_id)
        if probe:
            for key, value in kwargs.items():
                setattr(probe, key, value)
            probe.updated_at = datetime.now()
            self._session.commit()
        return probe

    def delete_probe(self, probe_id: int) -> bool:
        probe = self.get_probe(probe_id)
        if probe:
            self._session.delete(probe)
            self._session.commit()
            return True
        return False

    # --- 校准点管理 ---

    def set_calibration_points(self, probe_id: int,
                               points: list[tuple[float, float]]) -> list[CalibrationPoint]:
        """替换探头的校准点列表 [(温度°C, 阻值Ω), ...]

        全量替换策略: 先删除旧点，再插入新点。这样避免逐点比对差异的复杂性。
        flush() 确保删除在插入前生效，避免同一 probe_id 下的主键冲突。
        """
        probe = self.get_probe(probe_id)
        if not probe:
            return []

        # 先删后插 — 全量替换旧校准点
        self._session.query(CalibrationPoint).filter_by(probe_id=probe_id).delete()
        self._session.flush()

        cal_points = []
        for temp, resistance in points:
            cp = CalibrationPoint(
                probe_id=probe_id,
                temperature_c=temp,
                resistance_ohm=resistance,
            )
            self._session.add(cp)
            cal_points.append(cp)

        probe.updated_at = datetime.now()
        self._session.commit()
        return cal_points

    def get_calibration_points(self, probe_id: int) -> list[tuple[float, float]]:
        probe = self.get_probe(probe_id)
        if not probe:
            return []
        return probe.get_lookup_table()

    def export_probe_table(self, probe_id: int) -> list[dict]:
        """导出精度为0.01°C的查表数据"""
        from ..engine.interpolation import generate_lookup_table
        points = self.get_calibration_points(probe_id)
        if len(points) < 2:
            return []
        return generate_lookup_table(points, step=0.01)


# ==================== 校准会话管理 ====================

class SessionRepository:
    """校准会话数据仓库"""

    def __init__(self, session: Optional[Session] = None):
        self._session = session
        self._own_session = session is None

    def __enter__(self):
        if self._own_session:
            self._session = get_session()
        return self

    def __exit__(self, *args):
        if self._own_session and self._session:
            self._session.close()

    def create_session(self, pcr_format: int, pcr_serial: str = "",
                       description: str = "", pcr_port: str = "",
                       pcr_slave_addr: int = 1, daq_port: str = "") -> CalibrationSession:
        sess = CalibrationSession(
            pcr_format=pcr_format,
            pcr_serial=pcr_serial,
            description=description,
            pcr_port=pcr_port,
            pcr_slave_addr=pcr_slave_addr,
            daq_port=daq_port,
            status=CalibrationStatus.PENDING.value,
        )
        self._session.add(sess)
        self._session.commit()
        return sess

    def get_session(self, session_id: int) -> Optional[CalibrationSession]:
        return self._session.query(CalibrationSession).filter_by(id=session_id).first()

    def list_sessions(self, limit: int = 50) -> list[CalibrationSession]:
        return (self._session.query(CalibrationSession)
                .order_by(CalibrationSession.created_at.desc())
                .limit(limit).all())

    def start_calibration(self, session_id: int) -> Optional[CalibrationSession]:
        sess = self.get_session(session_id)
        if sess:
            sess.status = CalibrationStatus.IN_PROGRESS.value
            sess.started_at = datetime.now()
            self._session.commit()
        return sess

    def complete_calibration(self, session_id: int) -> Optional[CalibrationSession]:
        sess = self.get_session(session_id)
        if sess:
            sess.status = CalibrationStatus.COMPLETED.value
            sess.completed_at = datetime.now()
            self._session.commit()
        return sess

    def fail_calibration(self, session_id: int) -> Optional[CalibrationSession]:
        sess = self.get_session(session_id)
        if sess:
            sess.status = CalibrationStatus.FAILED.value
            sess.completed_at = datetime.now()
            self._session.commit()
        return sess

    # --- 探头分配 ---

    def assign_probes(self, session_id: int,
                      assignments: list[dict]) -> list[ProbeAssignment]:
        """
        assignments: [{"well_position": int, "standard_probe_id": int,
                       "zone_label": str, "daq_channel": int}, ...]
        """
        sess = self.get_session(session_id)
        if not sess:
            return []

        self._session.query(ProbeAssignment).filter_by(session_id=session_id).delete()
        self._session.flush()

        results = []
        for a in assignments:
            pa = ProbeAssignment(
                session_id=session_id,
                well_position=a["well_position"],
                standard_probe_id=a["standard_probe_id"],
                zone_label=a.get("zone_label", ""),
                daq_channel=a.get("daq_channel"),
            )
            self._session.add(pa)
            results.append(pa)

        self._session.commit()
        return results

    def get_assignments(self, session_id: int) -> list[ProbeAssignment]:
        return (self._session.query(ProbeAssignment)
                .filter_by(session_id=session_id)
                .order_by(ProbeAssignment.well_position)
                .all())

    # --- 校准记录 ---

    def add_record(self, session_id: int, well_position: int,
                   standard_probe_name: str = "",
                   stage_temp: Optional[float] = None,
                   standard_temp_c: Optional[float] = None,
                   standard_resistance_ohm: Optional[float] = None,
                   internal_temp_c: Optional[float] = None,
                   internal_resistance_ohm: Optional[float] = None,
                   deviation_c: Optional[float] = None,
                   is_stable: bool = False,
                   stable_duration_s: Optional[float] = None,
                   ) -> CalibrationRecord:
        record = CalibrationRecord(
            session_id=session_id,
            well_position=well_position,
            standard_probe_name=standard_probe_name,
            stage_temp=stage_temp,
            standard_temp_c=standard_temp_c,
            standard_resistance_ohm=standard_resistance_ohm,
            internal_temp_c=internal_temp_c,
            internal_resistance_ohm=internal_resistance_ohm,
            deviation_c=deviation_c,
            is_stable=1 if is_stable else 0,
            stable_duration_s=stable_duration_s,
        )
        self._session.add(record)
        self._session.commit()
        return record

    def update_session_temp_index(self, session_id: int, temp_index: int):
        """V6.0: 更新当前温度点索引"""
        sess = self.get_session(session_id)
        if sess:
            sess.current_temp_index = temp_index
            self._session.commit()

    # --- 校准结果 (CalibrationResult) ---

    def save_calibration_result(self, session_id: int, well_position: int,
                                 zone_label: str, coeff_a: float,
                                 coeff_b: float, coeff_c: float,
                                 residuals_json: str, max_residual_c: float,
                                 is_qualified: bool) -> CalibrationResult:
        """V6.0: 保存单个孔位的 7 点 S-H 拟合结果

        residuals_json: JSON 字符串，格式 {"4.0": 0.01, "25.0": -0.02, ...}
        is_qualified: True 当所有温度点残差 ≤ 0.05°C
        """
        result = CalibrationResult(
            session_id=session_id,
            well_position=well_position,
            zone_label=zone_label,
            coeff_a=coeff_a,
            coeff_b=coeff_b,
            coeff_c=coeff_c,
            residuals_json=residuals_json,
            max_residual_c=max_residual_c,
            is_qualified=1 if is_qualified else 0,
        )
        self._session.add(result)
        self._session.commit()
        return result

    def get_results(self, session_id: int) -> list[CalibrationResult]:
        return (self._session.query(CalibrationResult)
                .filter_by(session_id=session_id)
                .order_by(CalibrationResult.well_position)
                .all())

    def get_records(self, session_id: int) -> list[CalibrationRecord]:
        return (self._session.query(CalibrationRecord)
                .filter_by(session_id=session_id)
                .order_by(CalibrationRecord.well_position)
                .all())

    def clear_records(self, session_id: int):
        self._session.query(CalibrationRecord).filter_by(session_id=session_id).delete()
        self._session.commit()
