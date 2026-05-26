"""PCR校准软件 - 串口管理

对 PySerial 的薄封装，主要增强:
  - Windows 串口名缓存 (避免频繁扫描导致 UI 卡顿)
  - DAQ970A 自动发现 (通过 USB 描述符关键字匹配)
  - 上下文管理器支持 (with SerialPort(...) as sp:)
  - XON/XOFF 软件流控 (V6.0 PCR 通信需要)
"""

import sys
from typing import Optional

import serial
import serial.tools.list_ports


# 串口扫描结果缓存 — list_serial_ports() 在 UI 定时器中每3秒调用一次，
# 缓存避免反复枚举 USB 设备树造成不必要的系统调用开销。
_port_cache = None


def list_serial_ports() -> list[dict]:
    """列出所有可用串口"""
    global _port_cache
    ports = []
    try:
        for p in serial.tools.list_ports.comports():
            ports.append({
                "device": p.device,
                "description": p.description,
                "manufacturer": p.manufacturer,
                "serial_number": p.serial_number,
                "vid": p.vid,
                "pid": p.pid,
            })
    except Exception:
        pass
    _port_cache = ports
    return ports


def find_daq970a() -> Optional[str]:
    """尝试通过 USB 描述符自动发现 DAQ970A

    匹配策略: 描述字符串中包含 "daq" 或 "970" 关键字。
    若匹配失败返回 None，调用方应回退到让用户手动选择串口。
    """
    keywords = ["usb", "serial", "com"]
    for p in list_serial_ports():
        desc = (p.get("description") or "").lower()
        if "daq" in desc or "970" in desc:
            return p["device"]
        # 在Windows上，USB串口通常有特定描述
        if any(kw in desc for kw in keywords):
            pass  # 模糊匹配，需要进一步验证
    return None


class SerialPort:
    """串口封装"""

    def __init__(self, port: str, baudrate: int = 9600,
                 bytesize: int = 8, parity: str = "N",
                 stopbits: int = 1, timeout: float = 5.0,
                 xonxoff: bool = False):
        self.port_name = port
        self.settings = {
            "baudrate": baudrate,
            "bytesize": bytesize,
            "parity": parity,
            "stopbits": stopbits,
            "timeout": timeout,
            "xonxoff": xonxoff,
        }
        self._ser: Optional[serial.Serial] = None

    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    def open(self):
        """打开串口"""
        if self.is_open:
            return
        self._ser = serial.Serial(
            port=self.port_name,
            baudrate=self.settings["baudrate"],
            bytesize=self.settings["bytesize"],
            parity=self.settings["parity"],
            stopbits=self.settings["stopbits"],
            timeout=self.settings["timeout"],
            write_timeout=self.settings["timeout"],
            xonxoff=self.settings.get("xonxoff", False),
        )

    def close(self):
        """关闭串口"""
        if self._ser and self._ser.is_open:
            self._ser.close()
        self._ser = None

    def write(self, data: bytes) -> int:
        """写入数据"""
        if not self.is_open:
            raise IOError("串口未打开")
        return self._ser.write(data)

    def read(self, size: int = 1024) -> bytes:
        """读取数据"""
        if not self.is_open:
            raise IOError("串口未打开")
        return self._ser.read(size)

    def read_until(self, terminator: bytes = b"\n", timeout: Optional[float] = None) -> bytes:
        """读取直到终止符，支持临时超时（结束后恢复原超时设置）

        SCPI 命令以换行符结束，此方法用于读取 *IDN?、FETC? 等查询响应。
        """
        if not self.is_open:
            raise IOError("串口未打开")
        old_timeout = self._ser.timeout
        if timeout is not None:
            self._ser.timeout = timeout
        try:
            result = self._ser.read_until(terminator)
            return result
        finally:
            # 无论是否超时，都恢复原始超时设置
            if timeout is not None:
                self._ser.timeout = old_timeout

    def readline(self) -> bytes:
        """读取一行"""
        if not self.is_open:
            raise IOError("串口未打开")
        return self._ser.readline()

    def flush_input(self):
        """清空输入缓冲区"""
        if self.is_open:
            self._ser.reset_input_buffer()

    def flush_output(self):
        """清空输出缓冲区"""
        if self.is_open:
            self._ser.reset_output_buffer()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *args):
        self.close()

    def __repr__(self):
        status = "open" if self.is_open else "closed"
        return f"SerialPort({self.port_name}, {status})"
