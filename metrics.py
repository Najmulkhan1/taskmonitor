import ctypes
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

pdh = ctypes.windll.pdh
PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [
        ("szName", wintypes.LPWSTR),
        ("CStatus", wintypes.DWORD),
        ("padding", wintypes.DWORD),
        ("doubleValue", ctypes.c_double),
    ]


@dataclass
class SystemMetrics:
    ram_percent: float
    ram_used_gb: float
    ram_total_gb: float
    gpu_percent: float
    net_down_bps: float
    net_up_bps: float


def get_ram_usage() -> Tuple[float, float, float]:
    """Return (percent, used_gb, total_gb) using Windows GlobalMemoryStatusEx."""
    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return 0.0, 0.0, 0.0
    total_gb = stat.ullTotalPhys / (1024 ** 3)
    avail_gb = stat.ullAvailPhys / (1024 ** 3)
    used_gb = max(0.0, total_gb - avail_gb)
    return float(stat.dwMemoryLoad), used_gb, total_gb


def _aggregate_gpu_utilization(raw_values: Dict[str, float]) -> float:
    """Aggregate PDH GPU Engine values by engine (same approach as Task Manager)."""
    engine_totals: Dict[str, float] = {}
    for instance, val in raw_values.items():
        if val <= 0:
            continue
        idx = instance.find("_phys_")
        key = instance[idx:] if idx != -1 else instance
        engine_totals[key] = engine_totals.get(key, 0.0) + float(val)
    if not engine_totals:
        return 0.0
    return min(100.0, max(engine_totals.values()))


class MetricsCollector:
    """Collects Windows RAM, GPU, and Network throughput metrics via native Win32 DLLs."""

    def __init__(self) -> None:
        self._query: Optional[ctypes.c_void_p] = None
        self._c_gpu: Optional[ctypes.c_void_p] = None
        self._c_rx: Optional[ctypes.c_void_p] = None
        self._c_tx: Optional[ctypes.c_void_p] = None
        self._last_refresh = 0.0
        self._init_pdh()

    def _init_pdh(self) -> None:
        try:
            if self._query is not None:
                try:
                    pdh.PdhCloseQuery(self._query)
                except Exception:
                    pass
            q = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                self._query = None
                return
            self._c_gpu = self._safe_add_counter(q, r"\GPU Engine(*)\Utilization Percentage")
            self._c_rx = self._safe_add_counter(q, r"\Network Interface(*)\Bytes Received/sec")
            self._c_tx = self._safe_add_counter(q, r"\Network Interface(*)\Bytes Sent/sec")
            pdh.PdhCollectQueryData(q)
            self._query = q
            self._last_refresh = time.monotonic()
        except Exception:
            self._query = None

    @staticmethod
    def _safe_add_counter(query: ctypes.c_void_p, path: str) -> Optional[ctypes.c_void_p]:
        try:
            counter = ctypes.c_void_p()
            if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) == 0:
                return counter
            return None
        except Exception:
            return None

    @staticmethod
    def _read_counter_array(counter: Optional[ctypes.c_void_p]) -> Dict[str, float]:
        if counter is None:
            return {}
        try:
            buf_size = wintypes.DWORD(0)
            item_count = wintypes.DWORD(0)
            res = pdh.PdhGetFormattedCounterArrayW(
                counter,
                PDH_FMT_DOUBLE,
                ctypes.byref(buf_size),
                ctypes.byref(item_count),
                None,
            )
            if (res & 0xFFFFFFFF) != PDH_MORE_DATA or buf_size.value == 0:
                return {}
            buf = (ctypes.c_byte * buf_size.value)()
            item_ptr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            res = pdh.PdhGetFormattedCounterArrayW(
                counter,
                PDH_FMT_DOUBLE,
                ctypes.byref(buf_size),
                ctypes.byref(item_count),
                item_ptr,
            )
            if res != 0:
                return {}
            result: Dict[str, float] = {}
            for i in range(item_count.value):
                item = item_ptr[i]
                if item.szName and item.CStatus == 0:
                    result[item.szName] = float(item.doubleValue)
            return result
        except Exception:
            return {}

    def sample(self) -> SystemMetrics:
        ram_pct, ram_used, ram_total = get_ram_usage()
        gpu_pct = 0.0
        down_bps = 0.0
        up_bps = 0.0

        now = time.monotonic()
        if self._query is None or (now - self._last_refresh) > 30.0:
            self._init_pdh()

        if self._query is not None:
            try:
                if pdh.PdhCollectQueryData(self._query) == 0:
                    gpu_vals = self._read_counter_array(self._c_gpu)
                    rx_vals = self._read_counter_array(self._c_rx)
                    tx_vals = self._read_counter_array(self._c_tx)

                    gpu_pct = _aggregate_gpu_utilization(gpu_vals)
                    down_bps = sum(max(0.0, float(v)) for v in rx_vals.values())
                    up_bps = sum(max(0.0, float(v)) for v in tx_vals.values())
                else:
                    self._init_pdh()
            except Exception:
                self._init_pdh()

        return SystemMetrics(
            ram_percent=ram_pct,
            ram_used_gb=ram_used,
            ram_total_gb=ram_total,
            gpu_percent=gpu_pct,
            net_down_bps=down_bps,
            net_up_bps=up_bps,
        )

    def close(self) -> None:
        if self._query is not None:
            try:
                pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._query = None


def format_speed(bytes_per_sec: float, use_bits: bool = False) -> str:
    """Format network throughput into compact human-readable string."""
    if use_bits:
        val = bytes_per_sec * 8.0
        units = ("b/s", "Kb/s", "Mb/s", "Gb/s")
    else:
        val = bytes_per_sec
        units = ("B/s", "KB/s", "MB/s", "GB/s")

    idx = 0
    while val >= 1000.0 and idx < len(units) - 1:
        val /= 1024.0 if not use_bits else 1000.0
        idx += 1

    if idx == 0:
        return f"{int(val):>3}{units[idx]}"
    if val >= 100:
        return f"{val:3.0f}{units[idx]}"
    return f"{val:3.1f}{units[idx]}"
