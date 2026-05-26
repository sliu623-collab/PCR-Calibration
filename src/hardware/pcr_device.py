"""PCR校准软件 - PCR仪 Modbus-RTU 驱动

RS-485 Modbus-RTU 通信，多温区 (A-H) 温度控制和数据采集。

协议规格 (V6.0 设计文档):
  - 字节序: 大端 (Big-Endian)，高字节在前
  - CRC校验: CRC-16/Modbus (多项式 0xA001，初始值 0xFFFF)
  - 温度转换: raw = (Celsius + 100.0) * 100，使得 -100~555°C 映射到 0~65535
  - 传感器故障值: 0xFFFF

Modbus 功能码:
  - 0x03: 读寄存器 (读取当前温度)
  - 0x10: 写寄存器 (温度设值、使能)
  - 0x42: 扩展写 (写入7点校准数据)
"""

import struct
import time
import logging
from typing import Optional
from dataclasses import dataclass

from .serial_port import SerialPort

logger = logging.getLogger(__name__)

FUNC_READ_REGISTERS = 0x03
FUNC_WRITE_REGISTERS = 0x10
FUNC_WRITE_CALIBRATION = 0x42

SENSOR_FAULT = 0xFFFF

# 温度偏移100°C 使得所有实际温度值 (4~95°C) 在 raw 域中为正整数
TEMP_OFFSET = 100.0
TEMP_SCALE = 100.0


def celsius_to_raw(celsius: float) -> int:
    """摄氏度 → Modbus uint16

    例如: 25°C → (25+100)*100 = 12500
    """
    return int((celsius + TEMP_OFFSET) * TEMP_SCALE)


def raw_to_celsius(raw: int) -> float:
    """Modbus uint16 → 摄氏度

    收到 0xFFFF 时抛出传感器故障异常，调用方应捕获处理。
    """
    if raw == SENSOR_FAULT:
        raise ValueError(f"传感器故障 (原始值=0x{raw:04X})")
    return (raw / TEMP_SCALE) - TEMP_OFFSET


# ==================================================================
#  CRC-16/Modbus
#  算法: 右移、反射多项式 0xA001、初始值 0xFFFF
#  输出: 16位CRC值，发送时低字节在前
#  验证帧: 01 03 00 00 00 01 → CRC = 0x840A → 线序 [0A, 84]
# ==================================================================

def crc16_modbus(data: bytes) -> int:
    """CRC-16/Modbus 校验

    Returns:
        16位CRC寄存器值（已字节交换为标准Modbus表示）
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    # 反射算法的输出需要字节交换才是Modbus寄存器中的表示
    return ((crc & 0xFF) << 8) | (crc >> 8)


def _pack_crc(data: bytes) -> bytes:
    """在数据末尾追加 CRC，Modbus 规定低字节在前"""
    crc = crc16_modbus(data)
    lo = crc & 0xFF
    hi = (crc >> 8) & 0xFF
    return data + bytes([lo, hi])


def _verify_crc(frame: bytes) -> bool:
    """验证 CRC: 接收帧最后2字节为低字节在前的CRC值"""
    if len(frame) < 3:
        return False
    data = frame[:-2]
    crc_received = frame[-2] | (frame[-1] << 8)
    return crc16_modbus(data) == crc_received


# ==================================================================
#  温区寄存器映射 (V6.0 设计文档 §3.2.2)
#
#  每个温区有4组属性ID对应不同的Modbus操作:
#    read_attr_id       → 0x03 读取当前温度
#    control_attr_id    → 0x10 写入目标温度 (bit15置1表示手动控温)
#    enable_attr_id     → 0x10 使能/禁用温区
#    calibration_attr_id → 0x42 写入7点校准数据
# ==================================================================

@dataclass
class ZoneRegisters:
    """单个温区的 Modbus 寄存器地址映射"""
    read_attr_id: int
    control_attr_id: int
    enable_attr_id: int
    calibration_attr_id: int


ZONE_REGISTER_MAP: dict[str, ZoneRegisters] = {
    "A": ZoneRegisters(0x0107, 0x011B, 0x012A, 0x013A),
    "B": ZoneRegisters(0x0108, 0x011C, 0x012B, 0x013B),
    "C": ZoneRegisters(0x0109, 0x011D, 0x012C, 0x013C),
    "D": ZoneRegisters(0x010D, 0x011E, 0x012D, 0x013D),
    "E": ZoneRegisters(0x010E, 0x0120, 0x012E, 0x013E),
    "F": ZoneRegisters(0x010F, 0x0121, 0x012F, 0x013F),
    "G": ZoneRegisters(0x0110, 0x0122, 0x0131, 0x0141),
    "H": ZoneRegisters(0x0111, 0x0123, 0x0132, 0x0142),
}


# ---- 异常层次 ----

class ModbusError(Exception):
    """基类异常"""
    pass


class ModbusCRCError(ModbusError):
    """CRC校验不匹配 — 通常是线路噪声导致"""
    pass


class ModbusTimeoutError(ModbusError):
    """设备无应答 — 接线/地址/波特率问题"""
    pass


class ModbusSensorFault(ModbusError):
    """传感器返回 0xFFFF 故障值"""
    pass


# ==================================================================
#  PcrDevice — Modbus-RTU 设备驱动
# ==================================================================

class PcrDevice:
    """PCR仪 Modbus-RTU 设备驱动

    重试策略: 每次通信失败最多重试 MAX_RETRIES 次，间隔 RETRY_DELAY 秒。
    仅对超时和CRC错误重试，其他异常直接抛出。

    连接验证: connect() 会尝试读取A区温度，失败仅警告不阻塞连接，
    因为 PCR 可能处于待机状态暂时无响应。

    用法:
        pcr = PcrDevice("COM4", slave_address=1)
        pcr.connect()
        temp = pcr.read_temperature("A")
        pcr.set_temperature("A", 55.0)
        pcr.write_calibration_points("A", [(4.0, 5.2), ...])
        pcr.disconnect()
    """

    DEFAULT_BAUDRATE = 9600
    DEFAULT_TIMEOUT = 3.0        # Modbus 响应超时 (秒)
    MAX_RETRIES = 3               # 通信失败最大重试次数
    RETRY_DELAY = 0.5             # 重试间隔 (秒)

    def __init__(self, port_name: str, slave_address: int = 1,
                 baudrate: int = DEFAULT_BAUDRATE):
        self.port_name = port_name
        self.slave_address = slave_address
        self.baudrate = baudrate
        self.port: Optional[SerialPort] = None

    # ---- 连接管理 ----

    def connect(self) -> str:
        self.port = SerialPort(
            port=self.port_name, baudrate=self.baudrate,
            bytesize=8, parity="N", stopbits=1,
            timeout=self.DEFAULT_TIMEOUT,
        )
        self.port.open()
        logger.info(f"PCR设备已连接: {self.port_name}, 从站地址={self.slave_address}")

        try:
            temp = self.read_temperature("A")
            logger.info(f"PCR连接验证成功, A区温度={temp:.2f}°C")
            return f"PCR (Modbus-RTU, addr={self.slave_address})"
        except Exception as e:
            logger.warning(f"PCR连接验证: 读取A区温度失败 ({e}), 但仍保持连接")
            return f"PCR (Modbus-RTU, addr={self.slave_address})"

    def disconnect(self):
        if self.port and self.port.is_open:
            self.port.close()
        self.port = None
        logger.info("PCR设备已断开")

    @property
    def is_connected(self) -> bool:
        return self.port is not None and self.port.is_open

    # ---- 帧构建 ----

    def _build_read_frame(self, attr_id: int, length: int = 2) -> bytes:
        """0x03 读寄存器帧: [Addr, 0x03, AttrID_H, AttrID_L, Len_H, Len_L, CRC]"""
        data = struct.pack(">BBH", self.slave_address, FUNC_READ_REGISTERS, attr_id)
        data += struct.pack(">H", length)
        return _pack_crc(data)

    def _build_write_10h_frame(self, attr_id: int, values: list[int]) -> bytes:
        """0x10 写寄存器帧: [Addr, 0x10, AttrID_H, AttrID_L, WordCnt, ByteCnt, Data..., CRC]"""
        word_count = len(values)
        byte_count = word_count * 2
        header = struct.pack(">BBHHB",
            self.slave_address, FUNC_WRITE_REGISTERS,
            attr_id, word_count, byte_count)
        for v in values:
            header += struct.pack(">H", v)
        return _pack_crc(header)

    def _build_write_42h_frame(self, attr_id: int, length: int,
                                data_bytes: bytes) -> bytes:
        """0x42 扩展写帧: [Addr, 0x42, AttrID, Len, ByteCnt, Data..., CRC]

        与 0x10 的区别: 0x42 是厂商扩展命令，用于写入校准点数据块。
        """
        header = struct.pack(">BBHHB",
            self.slave_address, FUNC_WRITE_CALIBRATION,
            attr_id, length, len(data_bytes))
        return _pack_crc(header + data_bytes)

    # ---- 底层收发 ----

    def _send_frame(self, frame: bytes):
        if not self.is_connected:
            raise ModbusError("PCR设备未连接")
        logger.debug(f"Modbus TX: {frame.hex(' ').upper()}")
        # 发送前清空输入缓冲，避免读到上次残留数据
        self.port.flush_input()
        self.port.write(frame)

    def _read_response(self, expected_len: int = 5) -> bytes:
        """按期望长度读取响应帧

        Modbus-RTU 使用 3.5 字符时间的沉默间隔分隔帧，但理论上我们发送命令后
        设备应在超时时间内返回确定的帧长度。这里直接用 read() 读取期望字节数，
        若不足则等待 100ms 补充读取。
        """
        if not self.is_connected:
            raise ModbusError("PCR设备未连接")
        raw = self.port.read(expected_len)
        if len(raw) < expected_len:
            time.sleep(0.1)
            raw += self.port.read(expected_len - len(raw))
        if len(raw) < 4:  # 最小有效帧: Addr(1)+Func(1)+CRC(2)=4
            raise ModbusTimeoutError(f"PCR响应超时 (收到 {len(raw)} bytes)")
        if not _verify_crc(raw):
            raise ModbusCRCError("CRC校验失败")
        logger.debug(f"Modbus RX: {raw.hex(' ').upper()}")
        return raw

    def _send_and_receive(self, frame: bytes, expected_len: int = 7) -> bytes:
        """发送帧并接收响应，带重试

        expected_len 因功能码而异:
          - 0x03 读1寄存器: 7字节 (Addr+Func+ByteCnt+2data+2CRC)
          - 0x10 写: 8字节 (Addr+Func+AttrID+WordCnt+2CRC)
          - 0x42 写: 8字节
        """
        last_error = None
        for attempt in range(self.MAX_RETRIES):
            try:
                self._send_frame(frame)
                return self._read_response(expected_len)
            except (ModbusTimeoutError, ModbusCRCError) as e:
                last_error = e
                logger.warning(
                    f"Modbus通信重试 {attempt + 1}/{self.MAX_RETRIES}: {e}")
                if attempt < self.MAX_RETRIES - 1:
                    time.sleep(self.RETRY_DELAY)
        raise ModbusError(
            f"PCR设备通信失败 (重试{self.MAX_RETRIES}次): {last_error}")

    # ---- 高层操作 ----

    def read_temperature(self, zone: str) -> float:
        """读取指定温区的当前温度

        发送 0x03 读2个寄存器（4字节），解析为 uint16 后转换。
        """
        regs = _get_zone_registers(zone)
        frame = self._build_read_frame(regs.read_attr_id, 2)
        response = self._send_and_receive(frame, expected_len=7)

        # 响应结构: [Addr, 0x03, ByteCnt(=2), DataHi, DataLo, CRCLo, CRCHi]
        if response[1] != FUNC_READ_REGISTERS:
            raise ModbusError(f"意外的功能码: 0x{response[1]:02X}")

        byte_count = response[2]
        data_bytes = response[3:3 + byte_count]
        raw_val = struct.unpack(">H", data_bytes[:2])[0]

        return raw_to_celsius(raw_val)

    def set_temperature(self, zone: str, celsius: float):
        """设置温区目标温度

        bit15 置 1 (=0x8000) 表示启用手动控温模式。
        不加 bit15 则 PCR 可能忽略设置值或在自动模式下运行。
        """
        regs = _get_zone_registers(zone)
        raw_val = celsius_to_raw(celsius)
        control_val = raw_val | 0x8000

        frame = self._build_write_10h_frame(regs.control_attr_id, [control_val])
        self._send_and_receive(frame, expected_len=8)

        logger.info(
            f"PCR 温区{zone} 目标温度设为 {celsius:.1f}°C (raw=0x{control_val:04X})")

    def enable_zone(self, zone: str, enable: bool = True):
        """启/禁用指定温区"""
        regs = _get_zone_registers(zone)
        val = 0x01 if enable else 0x00
        frame = self._build_write_10h_frame(regs.enable_attr_id, [val])
        self._send_and_receive(frame, expected_len=8)

    def write_calibration_points(self, zone: str,
                                  points: list[tuple[float, float]]):
        """0x42 扩展命令写入7点校准数据

        V6.0 PCR 校准数据格式:
          每个点 4 字节 (T_std: uint16, T_raw: uint16)
          7点 = 28 字节 + 2字节终止符(0xFFFF) = 30字节
          分组: 前3点 + 中间3点 + 最后1点 (PCR固件要求此分组格式)

        Args:
            zone: 温区标签 "A"~"H"
            points: 7组 (标准温度°C, PCR内部原始温度°C) 的校准点对
        """
        if len(points) != 7:
            raise ValueError(f"校准需要恰好7个点，提供了{len(points)}个")

        regs = _get_zone_registers(zone)
        data = bytearray()

        # 前3点
        for i in range(3):
            t_std_raw = celsius_to_raw(points[i][0])
            t_raw_raw = celsius_to_raw(points[i][1])
            data += struct.pack(">HH", t_std_raw, t_raw_raw)

        # 中间3点
        for i in range(3, 6):
            t_std_raw = celsius_to_raw(points[i][0])
            t_raw_raw = celsius_to_raw(points[i][1])
            data += struct.pack(">HH", t_std_raw, t_raw_raw)

        # 最后一个点
        t_std_raw = celsius_to_raw(points[6][0])
        t_raw_raw = celsius_to_raw(points[6][1])
        data += struct.pack(">HH", t_std_raw, t_raw_raw)

        # 0xFFFF 终止符标记数据结束
        data += struct.pack(">H", SENSOR_FAULT)

        total_words = len(data) // 2
        frame = self._build_write_42h_frame(
            regs.calibration_attr_id, total_words, bytes(data))
        self._send_and_receive(frame, expected_len=8)

        # 写入后必须使能温区使校准生效
        self.enable_zone(zone, True)
        logger.info(f"PCR 温区{zone} 校准点已写入 (0x42, {len(points)}点)")


def _get_zone_registers(zone: str) -> ZoneRegisters:
    """获取温区寄存器映射，带校验"""
    zone = zone.upper()
    if zone not in ZONE_REGISTER_MAP:
        raise ValueError(
            f"无效的温区: {zone}，有效值: {list(ZONE_REGISTER_MAP.keys())}")
    return ZONE_REGISTER_MAP[zone]
