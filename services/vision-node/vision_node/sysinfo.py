"""MemAvailable, SoC temperature and disk use. Real: /proc, /sys and statvfs. Mock: fixed, settable by tests."""
from __future__ import annotations

import math
import shutil
from pathlib import Path


class ProcSysInfo:
    def mem_available_mb(self) -> float:
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    return round(int(line.split()[1]) / 1024, 1)
        except (OSError, ValueError, IndexError):
            pass
        return 0.0       # unknown counts as "not enough": fail closed

    def temp_c(self) -> float | None:
        try:
            return round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
        except (OSError, ValueError):
            return None

    def disk_used_pct(self) -> int | None:
        """The root filesystem as `df` reports it: used / (used + available to users), rounded up."""
        try:
            u = shutil.disk_usage("/")
        except OSError:
            return None
        return min(100, math.ceil(100 * u.used / max(1, u.used + u.free)))


class MockSysInfo:
    def __init__(self, mem_mb: float = 812.0, temp: float | None = None, disk_pct: int | None = 42):
        self.disk = disk_pct
        self.mem = mem_mb
        self.temp = temp

    def mem_available_mb(self) -> float:
        return self.mem

    def temp_c(self) -> float | None:
        return self.temp

    def disk_used_pct(self) -> int | None:
        return self.disk
