"""PCR校准软件 - DAQ970A 设备驱动 (针对 DAQM901A 模块)

Keysight DAQ970A + DAQM901A 20通道多路复用器，用于 2 线电阻测量。

V6.0 初始化序列 (connect 方法):
  1. *RST — 恢复出厂设置
  2. *CLS — 清除状态寄存器
  3. SYST:REM — 切换到远程控制模式
  4. *IDN? — 验证设备身份
  5. SYST:ERR? 循环读取 — 清空错误队列

测量模式: 2 线电阻 (SENS:FUNC:RES)，NPLC=10 (提高精度)，偏移补偿开启 (OCOM=ON)
"""

import time
import logging
from typing import Optional

from .serial_port import SerialPort, list_serial_ports, find_daq970a
from .scpi import SCPIDevice, SCPIError

logger = logging.getLogger(__name__)


class DAQ970A:
    """
    Keysight DAQ970A 数据采集仪 + DAQM901A 20 通道多路复用器

    配置:
    - Slot 1: DAQM901A 模块
    - 2 线制电阻测量模式 (SENS:FUNC:RES)
    - RS-232 串口通信

    通道编址: slot * 100 + channel
      例如: slot=1, channel=5 → 地址 105
    """

    # DAQM901A 通道范围
    CHANNEL_MIN = 1
    CHANNEL_MAX = 20
    DEFAULT_SLOT = 1

    def __init__(self, port_name: Optional[str] = None, **serial_kwargs):
        """
        Args:
            port_name: 串口名称 (如 'COM3')，None 时自动发现
            **serial_kwargs: 传递给 SerialPort 的参数 (baudrate, timeout 等)
        """
        self._configured_channels: set[int] = set()  # 已配置的通道号集合，避免重复发送配置命令
        self._scpi: Optional[SCPIDevice] = None

        # 自动发现 DAQ970A，失败则回退到第一个可用串口
        if port_name is None:
            port_name = find_daq970a()
            if port_name is None:
                ports = list_serial_ports()
                if ports:
                    port_name = ports[0]["device"]

        if port_name is None:
            raise SCPIError("未找到可用串口")

        self.port = SerialPort(port_name, **serial_kwargs)

    # ---- 连接管理 ----

    def connect(self):
        """连接并初始化设备 (V6.0 SCPI 初始化序列)"""
        self.port.open()
        self._scpi = SCPIDevice(self.port)

        # V6.0 初始化序列: *RST → *CLS → SYST:REM
        self._scpi.reset()
        time.sleep(0.5)
        self._scpi.clear_status()

        # 验证设备身份
        idn = self._scpi.identify()
        logger.info(f"已连接设备: {idn}")

        # 清除所有错误
        self._clear_all_errors()
        self._configured_channels.clear()

        return idn

    def _clear_all_errors(self):
        """读取所有系统错误直到队列清空 (V6.0: 每次命令后应检查 SYST:ERR?)"""
        for _ in range(10):
            err = self._scpi.check_error()
            if err.startswith('+0,') or err.startswith('0,'):
                break
            logger.warning(f"DAQ 系统错误: {err}")

    def disconnect(self):
        """断开连接"""
        if self._scpi:
            self._scpi = None
        self.port.close()
        self._configured_channels.clear()

    @property
    def is_connected(self) -> bool:
        return self.port.is_open and self._scpi is not None

    def check_connection(self) -> bool:
        """检查连接状态并尝试自动恢复"""
        if not self.is_connected:
            return False
        try:
            self._scpi.identify()
            return True
        except Exception:
            return False

    # ---- 通道配置 ----

    def configure_channel(self, channel: int, slot: int = DEFAULT_SLOT,
                          nplc: float = 10.0):
        """
        配置单个通道为2线电阻测量 (V6.0: NPLC=10, 偏移补偿开启)

        Args:
            channel: 通道号 (1-20)
            slot: 槽位号
            nplc: 积分时间 (PLC cycles, V6.0默认10)
        """
        if not (self.CHANNEL_MIN <= channel <= self.CHANNEL_MAX):
            raise ValueError(f"通道号必须在 {self.CHANNEL_MIN}-{self.CHANNEL_MAX} 之间")

        ch_addr = (slot * 100) + channel
        # V6.0 配置序列: 功能 → NPLC → 偏移补偿
        self._scpi._send(f"SENS:FUNC:RES (@{ch_addr})")
        self._scpi._send(f"SENS:RES:NPLC {nplc},(@{ch_addr})")
        self._scpi._send(f"SENS:RES:OCOM ON,(@{ch_addr})")
        self._configured_channels.add(channel)
        logger.debug(f"通道 {channel} 已配置 (2W-RES, NPLC={nplc}, OCOM=ON)")

    def configure_channels(self, channels: list[int], slot: int = DEFAULT_SLOT):
        """批量配置通道"""
        for ch in channels:
            self.configure_channel(ch, slot)

    def _ch_addr(self, channel: int, slot: int = DEFAULT_SLOT) -> int:
        return (slot * 100) + channel

    # ---- 测量 ----

    def measure_resistance(self, channel: int, slot: int = DEFAULT_SLOT) -> float:
        """
        测量指定通道的电阻值
        
        Returns:
            电阻值 (Ω)
        """
        if channel not in self._configured_channels:
            self.configure_channel(channel, slot)
        
        return self._scpi.measure_resistance(channel, slot)

    def measure_multiple(self, channels: list[int],
                         slot: int = DEFAULT_SLOT) -> dict[int, float]:
        """
        依次测量多个通道的电阻值

        Args:
            channels: 通道号列表

        Returns:
            {channel: resistance_ohm} 字典
        """
        results = {}
        for ch in channels:
            try:
                value = self.measure_resistance(ch, slot)
                results[ch] = value
            except SCPIError as e:
                logger.error(f"通道 {ch} 测量失败: {e}")
                results[ch] = float('nan')
        return results

    def scan_and_fetch(self, channels: list[int],
                       slot: int = DEFAULT_SLOT) -> dict[int, float]:
        """
        V6.0 扫描测量: ROUT:SCAN → INIT → FETC? 单次触发采集所有通道

        与 measure_multiple() 的区别:
          measure_multiple() 逐个通道发送 MEAS:RES?，每次都要等待继电器切换。
          scan_and_fetch() 预配置扫描列表，一次 INIT 触发后硬件自动切换通道，
          FETC? 一次返回所有结果，速度更快、时间戳一致。

        Args:
            channels: 已配置的通道号列表
            slot: 槽位号

        Returns:
            {channel: resistance_ohm} 字典，解析失败用 NaN 填充
        """
        ch_list = ",".join(f"@{slot * 100 + ch}" for ch in channels)
        self._scpi._send(f"ROUT:SCAN (@{ch_list})")
        time.sleep(0.01)
        self._scpi._send("INIT")
        time.sleep(0.5)  # 等待硬件扫描完成 (20通道 × ~20ms 继电器切换)

        resp = self._scpi._query("FETC?", timeout=10.0)
        # FETC? 返回逗号分隔的科学计数法数值，如 "1.234E+03,5.678E+02,..."
        values = []
        for part in resp.split(","):
            try:
                values.append(float(part.strip()))
            except ValueError:
                logger.warning(f"无法解析 FETC? 返回值: '{part}'")
                values.append(float('nan'))

        result = {}
        for i, ch in enumerate(channels):
            if i < len(values):
                result[ch] = values[i]
            else:
                result[ch] = float('nan')

        logger.debug(f"扫描完成: {len(result)} 通道")
        return result

    def measure_with_retry(self, channel: int, retries: int = 3,
                           slot: int = DEFAULT_SLOT) -> float:
        """带重试的测量"""
        last_error = None
        for attempt in range(retries):
            try:
                return self.measure_resistance(channel, slot)
            except SCPIError as e:
                last_error = e
                time.sleep(0.5)
        raise SCPIError(f"通道 {channel} 测量失败 (重试{retries}次): {last_error}")

    # ---- 设备自检 ----

    def self_test(self) -> bool:
        """设备自检"""
        result = self._scpi.self_test()
        return result == 0

    def get_error(self) -> str:
        """获取系统错误"""
        return self._scpi.check_error()

    # ---- 便捷方法 ----

    def reset(self):
        """复位仪器"""
        self._scpi.reset()
        self._configured_channels.clear()

    def auto_configure_available_channels(self, used_channels: list[int]):
        """自动配置所有需要使用的通道"""
        for ch in used_channels:
            if ch not in self._configured_channels:
                self.configure_channel(ch)

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.disconnect()
