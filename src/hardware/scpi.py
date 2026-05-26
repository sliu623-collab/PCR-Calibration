"""PCR校准软件 - SCPI 协议封装 (IEEE-488.2 标准命令)

SCPI (Standard Commands for Programmable Instruments) 基于 ASCII 文本:
  - 命令以换行符终止，响应以换行符结束
  - 查询命令以 ? 结尾 (如 *IDN?)
  - 通道地址格式: (@<slot*100 + channel>)，如 (@101) 表示 slot1/channel1

本模块提供与仪器无关的通用 SCPI 通信层，DAQ970A 特定逻辑在 daq970a.py 中。
"""

import time
from typing import Optional

from .serial_port import SerialPort


class SCPIError(Exception):
    """SCPI通信错误"""
    pass


class SCPIDevice:
    """SCPI 通用设备通信 — 封装命令发送/响应接收的 ASCII 协议"""

    def __init__(self, port: SerialPort):
        self.port = port
        self._eol = b"\n"  # SCPI 标准行终止符

    # ---- 底层通信 ----

    def _send(self, command: str):
        """发送 SCPI 命令（自动追加换行符，编码为 ASCII）"""
        raw = (command.strip() + "\n").encode("ascii")
        self.port.write(raw)

    def _query(self, command: str, timeout: float = 5.0) -> str:
        """发送查询命令并读取 ASCII 响应

        查询前清空输入缓冲，避免读到上次残留数据。
        50ms 延迟给仪器处理命令的时间 (DAQM901A 多路复用器切换需要时间)。
        """
        self.port.flush_input()
        self._send(command)
        time.sleep(0.05)  # 仪器响应前的最小等待时间
        response = self.port.read_until(self._eol, timeout=timeout)
        return response.decode("ascii", errors="replace").strip()

    def _write_raw(self, data: bytes):
        self.port.write(data)

    def _read_raw(self, size: int = 4096) -> bytes:
        return self.port.read(size)

    # ---- IEEE-488.2 通用命令 ----

    def clear_status(self):
        """*CLS - 清除状态"""
        self._send("*CLS")

    def reset(self):
        """*RST - 复位设备"""
        self._send("*RST")
        time.sleep(1.0)  # 等待复位完成

    def identify(self) -> str:
        """*IDN? - 查询设备标识"""
        return self._query("*IDN?")

    def self_test(self) -> int:
        """*TST? - 自检 (0=通过)"""
        resp = self._query("*TST?")
        try:
            return int(resp)
        except ValueError:
            return -1

    def check_error(self) -> str:
        """SYST:ERR? - 查询系统错误"""
        return self._query("SYST:ERR?")

    # ---- CONFigure 配置 ----

    def configure_resistance(self, channel: int, range_val: str = "AUTO",
                             nplc: float = 1.0, slot: int = 1):
        """
        配置通道为2线电阻测量
        
        Args:
            channel: 通道号 (1-20 for DAQM901A)
            range_val: 量程 (AUTO, 100, 1k, 10k, 100k, 1M, 10M, 100M)
            nplc: 积分时间 (PLC cycles, 默认1)
            slot: 槽位号 (默认1, DAQM901A在slot 1)
        """
        ch_addr = (slot * 100) + channel
        cmd = f"CONF:RES {range_val},DEF,(@{ch_addr})"
        self._send(cmd)
        # 设置NPLC
        self._send(f"SENS:RES:NPLC {nplc},(@{ch_addr})")

    def measure_resistance(self, channel: int, slot: int = 1) -> float:
        """
        单次电阻测量 — MEAS:RES? 自动完成配置+测量+返回结果

        MEAS:RES? 是 CONFigure + READ? 的快捷方式，适合单次测量场景。
        超时 10s 因为 NPLC=10 时积分时间较长 (约 200ms/读数)。

        Args:
            channel: 通道号 (1-20 for DAQM901A)
            slot: 槽位号

        Returns:
            电阻值 (Ω)
        """
        ch_addr = (slot * 100) + channel
        resp = self._query(f"MEAS:RES? (@{ch_addr})", timeout=10.0)
        try:
            return float(resp)
        except ValueError:
            raise SCPIError(f"无效的测量响应: {resp}")

    def measure_temperature(self, channel: int, transducer_type: str = "TC",
                            thermocouple_type: str = "K", slot: int = 1) -> float:
        """
        温度测量（使用热电偶/热敏电阻）
        注：对于NTC热敏电阻，先用RES模式测阻值，再软件转换
        
        Args:
            channel: 通道号
            transducer_type: 传感器类型 (TC=热电偶, THER=热敏电阻, RTD=RTD)
            thermocouple_type: 热电偶类型 (J/K/T/E/N/R/S/B)
            slot: 槽位号
        """
        ch_addr = (slot * 100) + channel
        resp = self._query(f"MEAS:TEMP? {transducer_type},{thermocouple_type},(@{ch_addr})",
                           timeout=10.0)
        try:
            return float(resp)
        except ValueError:
            raise SCPIError(f"无效的测量响应: {resp}")

    def scan_channels(self, channels: list[int], slot: int = 1):
        """设置扫描列表"""
        ch_list = ",".join(f"@{slot*100 + ch}" for ch in channels)
        cmd = f"ROUT:SCAN (@{ch_list})"
        self._send(cmd)

    def initiate_scan(self):
        """启动扫描"""
        self._send("INIT")

    def fetch_readings(self) -> str:
        """获取扫描结果"""
        return self._query("FETC?")

    # ---- ROUTe 路由 ----

    def close_channel(self, channel: int, slot: int = 1):
        """闭合通道"""
        ch_addr = (slot * 100) + channel
        self._send(f"ROUT:CLOS (@{ch_addr})")

    def open_channel(self, channel: int, slot: int = 1):
        """断开通道"""
        ch_addr = (slot * 100) + channel
        self._send(f"ROUT:OPEN (@{ch_addr})")

    def open_all_channels(self):
        """断开所有通道"""
        self._send("ROUT:OPEN:ALL")
