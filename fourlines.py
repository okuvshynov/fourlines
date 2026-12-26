#!/usr/bin/env python3
"""fourlines.py — compact CPU/GPU/disk status for tmux status-right.

Stdlib-only Python implementation with text memory and disk segments:

    CPU:[<bars>] RAM:<used>/<total> ANON:<anon> MMAP:<mapped> CACHE:<cache> HUGETLB:<used>/<total> THP:<thp> DISK:<used>/<total> <dev>:R<bar>W<bar> ... GPU:[LOAD:...|MEM:...|TEMP:...|CLK:<levels>|PWR:<bars>]

RAM uses `MemTotal - MemAvailable` and is shown in GiB. ANON is `AnonPages`.
MMAP is the system-wide `Mapped` value from /proc/meminfo (file-backed
mappings). CACHE is the reclaimable filesystem cache: `Buffers + Cached +
SReclaimable` (matches the "buff/cache" column in `free`). HUGETLB is
used/total preallocated hugetlbfs memory. THP is the sum of `AnonHugePages`,
`ShmemHugePages`, and `FileHugePages`. All memory values are shown in GiB.

DISK shows used/total capacity of the root filesystem (or FOUR_LINES_DISK_PATH).
Per-device I/O throughput is shown as R<bar>W<bar> for each block device,
using a log scale: 0=idle, 1=<1MB/s, 2=1-100MB/s, 3=100MB/s-1GB/s, 4=>1GB/s.

CPU: one vertical braille column per SMT thread (2 threads per braille
character), filled from the bottom across 4 dot rows (0-4 levels).

GPU: one vertical braille column per AMD GPU (card0..card3), 2 GPUs per
braille character, filled from the bottom across 4 dot rows (0-4 levels).
CLK shows the active DPM sclk level (0-8) as a single digit per GPU, parsed
from pp_dpm_sclk (the line marked '*'). '-' if unavailable.
PWR shows power draw as a vertical braille column per GPU, mapped from
0 to the GPU's power1_cap (e.g. 200W) onto 0-4 dots. Read from hwmon
power1_input (microwatts).
All values come from sysfs, so no root is needed.

Tunables (environment variables):
  FOUR_LINES_CPU            set to 0 to hide the CPU chart (default 1)
  FOUR_LINES_RAM            set to 0 to hide all memory text (default 1)
  FOUR_LINES_DISK           set to 0 to hide disk capacity and I/O (default 1)
  FOUR_LINES_DISK_DEVICES   comma-separated block devices to show (default: all)
  FOUR_LINES_DISK_PATH      path for capacity statvfs (default: /)
  FOUR_LINES_CPU_SAMPLE_MS  CPU sampling window in milliseconds (default 200)
  FOUR_LINES_TEMP_MIN       temperature mapped to an empty bar (default 30 C)
  FOUR_LINES_TEMP_MAX       temperature mapped to a full bar   (default 100 C)
  FOUR_LINES_TEMP_SENSOR    hwmon file to use: temp1=edge (default),
                            temp2=junction, temp3=HBM
  FOUR_LINES_DEBUG          set to 1 to dump raw GPU values to stderr

The script is intentionally stdlib-only; it reads /proc and sysfs directly
instead of spawning helper processes.
"""

from __future__ import annotations

import glob
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Sequence

# Braille dot masks for the 4 rows, left and right column of a character.
# Row 0: dot 1 / dot 4, row 1: dot 2 / dot 5,
# Row 2: dot 3 / dot 6, row 3: dot 7 / dot 8.
LEFT_DOTS = (1, 2, 4, 64)
RIGHT_DOTS = (8, 16, 32, 128)

_UINT_RE = re.compile(r"[0-9]+")
_SINT_RE = re.compile(r"-?[0-9]+")
_CPU_LINE_RE = re.compile(r"^cpu[0-9]+\s")
_CPU_NAME_RE = re.compile(r"(.*?)([0-9]+)$")


@dataclass(frozen=True)
class Config:
    cpu_enabled: bool = True
    ram_enabled: bool = True
    disk_enabled: bool = True
    disk_devices: tuple[str, ...] | None = None
    disk_path: str = "/"
    cpu_sample_ms: int = 200
    temp_min: int = 30
    temp_max: int = 100
    temp_sensor: str = "temp1_input"
    debug: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        temp_min = _signed_env("FOUR_LINES_TEMP_MIN", 30)
        temp_max = _signed_env("FOUR_LINES_TEMP_MAX", 100)
        if temp_max <= temp_min:
            temp_min, temp_max = 30, 100

        disk_devices_raw = os.environ.get("FOUR_LINES_DISK_DEVICES")
        disk_devices: tuple[str, ...] | None = None
        if disk_devices_raw:
            disk_devices = tuple(
                d.strip() for d in disk_devices_raw.split(",") if d.strip()
            )

        return cls(
            cpu_enabled=(os.environ.get("FOUR_LINES_CPU") or "1") != "0",
            ram_enabled=(os.environ.get("FOUR_LINES_RAM") or "1") != "0",
            disk_enabled=(os.environ.get("FOUR_LINES_DISK") or "1") != "0",
            disk_devices=disk_devices,
            disk_path=os.environ.get("FOUR_LINES_DISK_PATH") or "/",
            cpu_sample_ms=_unsigned_env("FOUR_LINES_CPU_SAMPLE_MS", 200, minimum=20),
            temp_min=temp_min,
            temp_max=temp_max,
            temp_sensor=os.environ.get("FOUR_LINES_TEMP_SENSOR") or "temp1_input",
            debug=(os.environ.get("FOUR_LINES_DEBUG") or "0") == "1",
        )


@dataclass(frozen=True)
class GpuSnapshot:
    load_levels: tuple[int, ...]
    mem_levels: tuple[int, ...]
    temp_levels: tuple[int, ...]
    clk_levels: tuple[int | None, ...]
    power_levels: tuple[int, ...]
    power_watts: tuple[int | None, ...]
    debug_lines: tuple[str, ...]


@dataclass(frozen=True)
class MemorySnapshot:
    total_kib: int
    available_kib: int
    anon_kib: int
    mapped_kib: int | None
    cache_kib: int
    hugetlb_total_kib: int
    hugetlb_free_kib: int
    thp_anon_kib: int
    thp_shmem_kib: int
    thp_file_kib: int

    @property
    def used_kib(self) -> int:
        return max(0, self.total_kib - self.available_kib)

    @property
    def hugetlb_used_kib(self) -> int:
        return max(0, self.hugetlb_total_kib - self.hugetlb_free_kib)

    @property
    def thp_kib(self) -> int:
        return self.thp_anon_kib + self.thp_shmem_kib + self.thp_file_kib


@dataclass(frozen=True)
class DiskIoSnapshot:
    device: str
    read_level: int
    write_level: int
    read_bps: float
    write_bps: float


@dataclass(frozen=True)
class DiskSnapshot:
    capacity_used_bytes: int | None
    capacity_total_bytes: int | None
    io: tuple[DiskIoSnapshot, ...]
    debug_lines: tuple[str, ...]


def _unsigned_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name)
    if not raw or _UINT_RE.fullmatch(raw) is None:
        return default
    value = int(raw)
    return value if value >= minimum else default


def _signed_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw or _SINT_RE.fullmatch(raw) is None:
        return default
    return int(raw)


def _trunc_div(numerator: int, denominator: int) -> int:
    """Integer division truncated toward zero."""
    if numerator >= 0:
        return numerator // denominator
    return -((-numerator) // denominator)


def chart_vertical(levels: Sequence[int]) -> str:
    """Build a vertical bar chart, two items per braille character.

    Each item gets one braille dot column filled from the bottom up. Levels
    are clamped to 0..4 dots.
    """
    chars: list[str] = []
    for index in range(0, len(levels), 2):
        code = 0
        for offset in range(2):
            if index + offset >= len(levels):
                break
            level = max(0, min(4, levels[index + offset]))
            dots = LEFT_DOTS if offset == 0 else RIGHT_DOTS
            for row in range(4):
                # Fill from the bottom dot row upward.
                if row >= 4 - level:
                    code |= dots[row]
        chars.append(chr(0x2800 + code))
    return "".join(chars)


def chart_single_column(level: int) -> str:
    """Build a single braille character with both dot columns filled together.

    Used for a single-value vertical bar (e.g. one disk's I/O throughput).
    Level 0-4, each level fills one row across both dot columns (2 dots per row).
    """
    clamped = max(0, min(4, level))
    code = 0
    for row in range(4):
        if row >= 4 - clamped:
            code |= LEFT_DOTS[row] | RIGHT_DOTS[row]
    return chr(0x2800 + code)


def io_level(bytes_per_sec: float) -> int:
    """Map bytes/sec to a 0..4 level on a log scale.

    0          -> 0 (idle)
    1 B/s  – 1 MB/s   -> 1 (any activity)
    1 MB/s – 100 MB/s -> 2 (moderate)
    100 MB/s – 1 GB/s -> 3 (high)
    1 GB/s+           -> 4 (saturating)
    """
    if bytes_per_sec <= 0:
        return 0
    if bytes_per_sec < 1_000_000:
        return 1
    if bytes_per_sec < 100_000_000:
        return 2
    if bytes_per_sec < 1_000_000_000:
        return 3
    return 4


def read_cpu_counters(path: str = "/proc/stat") -> dict[str, tuple[int, ...]]:
    """Read per-CPU cumulative counters from /proc/stat.

    Guest/guest_nice are already included in user/nice, so only the first
    eight numeric fields are needed.
    """
    counters: dict[str, tuple[int, ...]] = {}
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                if not _CPU_LINE_RE.match(line):
                    continue
                fields = line.split()
                if len(fields) < 9:
                    continue
                try:
                    values = tuple(int(value) for value in fields[1:9])
                except ValueError:
                    continue
                counters[fields[0]] = values
    except OSError:
        pass
    return counters


def _cpu_sort_key(name: str) -> tuple[str, int]:
    """Natural sort key, equivalent to `sort -V` for cpuN names."""
    match = _CPU_NAME_RE.fullmatch(name)
    if match is None:
        return name, -1
    return match.group(1), int(match.group(2))


def collect_cpu_levels(sample_ms: int) -> list[int]:
    """Compute one 0..4 level per SMT thread.

    /proc/stat contains cumulative counters, so take two snapshots separated by
    sample_ms.
    """
    previous = read_cpu_counters()
    if not previous:
        return []

    time.sleep(sample_ms / 1000.0)
    current = read_cpu_counters()

    cpu_dots = 4
    levels: list[int] = []
    for name in sorted(current, key=_cpu_sort_key):
        if name not in previous:
            continue

        prev = previous[name]
        curr = current[name]
        # user, nice, system, irq, softirq, steal
        busy = (
            (curr[0] - prev[0])
            + (curr[1] - prev[1])
            + (curr[2] - prev[2])
            + (curr[5] - prev[5])
            + (curr[6] - prev[6])
            + (curr[7] - prev[7])
        )
        # idle, iowait
        idle = (curr[3] - prev[3]) + (curr[4] - prev[4])
        total = busy + idle

        # A counter reset (reboot, CPU hotplug) would produce nonsense; skip it.
        if busy < 0:
            busy = 0
        if total < 1:
            total = 1

        level = _trunc_div(busy * cpu_dots + total // 2, total)
        levels.append(max(0, min(cpu_dots, level)))

    return levels


def _read_int(path: str, default: int = 0) -> int:
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return default


def _read_dpm_sclk_level(path: str) -> int | None:
    """Read the active DPM sclk level from pp_dpm_sclk (the line marked '*').

    Format: '0: 999Mhz \\n1: 1000Mhz \\n...6: 1608Mhz *\\n...'
    Returns the level number (0-8) or None if unavailable.
    """
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                if "*" in line:
                    # Line looks like: '6: 1608Mhz *'
                    match = re.match(r"\s*(\d+):", line)
                    if match:
                        return int(match.group(1))
    except OSError:
        pass
    return None


def _hwmon_path(device: str) -> str:
    """Return the first hwmon directory, or a literal path that will fail."""
    matches = sorted(glob.glob(os.path.join(device, "hwmon", "hwmon*")))
    if matches:
        return matches[0]
    return os.path.join(device, "hwmon", "hwmon*")


def collect_gpu_levels(config: Config) -> GpuSnapshot:
    load_levels: list[int] = []
    mem_levels: list[int] = []
    temp_levels: list[int] = []
    clk_levels: list[int | None] = []
    power_levels: list[int] = []
    power_watts: list[int | None] = []
    debug_lines: list[str] = []
    dots = 4

    for device in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
        if not os.path.isfile(os.path.join(device, "gpu_busy_percent")):
            continue

        card = os.path.basename(os.path.dirname(device))
        hwmon = _hwmon_path(device)

        busy = _read_int(os.path.join(device, "gpu_busy_percent"))
        vram_used = _read_int(os.path.join(device, "mem_info_vram_used"))
        vram_total = _read_int(os.path.join(device, "mem_info_vram_total"))
        temp_raw = _read_int(os.path.join(hwmon, config.temp_sensor))
        temp = _trunc_div(temp_raw, 1000)
        clk_level = _read_dpm_sclk_level(os.path.join(device, "pp_dpm_sclk"))

        # Power draw in microwatts from hwmon; cap is the GPU's power limit.
        power_uw_raw = _read_int(os.path.join(hwmon, "power1_input"), default=-1)
        power_cap_uw = _read_int(os.path.join(hwmon, "power1_cap"), default=0)
        power_uw: int | None = power_uw_raw if power_uw_raw >= 0 else None
        power_w: int | None = (
            _trunc_div(power_uw, 1_000_000) if power_uw is not None else None
        )

        if vram_total > 0:
            mempct = _trunc_div(vram_used * 100, vram_total)
        else:
            mempct = 0

        # Round each metric onto the 0..dots bar length.
        load_level = _trunc_div(busy * dots + 50, 100)
        mem_level = _trunc_div(mempct * dots + 50, 100)

        if temp <= config.temp_min:
            temp_level = 0
        elif temp >= config.temp_max:
            temp_level = dots
        else:
            span = config.temp_max - config.temp_min
            temp_level = _trunc_div(
                (temp - config.temp_min) * dots + span // 2, span
            )

        # Power: map 0..power_cap_uw onto 0..dots. No cap → level 0.
        if power_uw is not None and power_cap_uw > 0:
            power_level = _trunc_div(power_uw * dots + power_cap_uw // 2, power_cap_uw)
        else:
            power_level = 0

        # Keep values inside the chart even if sysfs reports something odd.
        load_level = max(0, min(dots, load_level))
        mem_level = max(0, min(dots, mem_level))
        temp_level = max(0, min(dots, temp_level))
        power_level = max(0, min(dots, power_level))

        load_levels.append(load_level)
        mem_levels.append(mem_level)
        temp_levels.append(temp_level)
        clk_levels.append(clk_level)
        power_levels.append(power_level)
        power_watts.append(power_w)
        clk_str = str(clk_level) if clk_level is not None else "-"
        pwr_str = f"{power_w}W" if power_w is not None else "-"
        debug_lines.append(
            f"{card} load={busy}% mem={mempct}% temp={temp}C "
            f"clk={clk_str} power={pwr_str}"
        )

        # Braille charts are only 4 dot rows tall.
        if len(load_levels) >= 4:
            break

    return GpuSnapshot(
        load_levels=tuple(load_levels),
        mem_levels=tuple(mem_levels),
        temp_levels=tuple(temp_levels),
        clk_levels=tuple(clk_levels),
        power_levels=tuple(power_levels),
        power_watts=tuple(power_watts),
        debug_lines=tuple(debug_lines),
    )


_KIB_PER_GIB = 1024 * 1024
_BYTES_PER_GB = 1024 * 1024 * 1024
_BYTES_PER_TB = 1024 * _BYTES_PER_GB


def _format_gib(kib: int, decimals: int = 0) -> str:
    """Format a KiB value as GiB, rounded to `decimals` places."""
    scale = 10**decimals
    value = (max(0, kib) * scale + _KIB_PER_GIB // 2) // _KIB_PER_GIB
    if decimals == 0:
        return f"{value}G"
    whole, fraction = divmod(value, scale)
    return f"{whole}.{fraction:0{decimals}d}G"


def _format_bytes_capacity(data_bytes: int) -> str:
    """Format bytes auto-scaling between GB and TB, e.g. "355G" or "1.8T"."""
    if data_bytes >= _BYTES_PER_TB:
        tb = data_bytes / _BYTES_PER_TB
        return f"{tb:.1f}T"
    gb = (data_bytes + _BYTES_PER_GB // 2) // _BYTES_PER_GB
    return f"{gb}G"


def read_meminfo(path: str = "/proc/meminfo") -> dict[str, int]:
    """Read /proc/meminfo into a mapping of field name to KiB."""
    values: dict[str, int] = {}
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 2 or not fields[0].endswith(":"):
                    continue
                try:
                    values[fields[0][:-1]] = int(fields[1])
                except ValueError:
                    continue
    except OSError:
        pass
    return values


def collect_memory(path: str = "/proc/meminfo") -> MemorySnapshot | None:
    """Collect system memory, anonymous, mapped, and huge-page usage."""
    info = read_meminfo(path)
    total = info.get("MemTotal", 0)
    if total <= 0:
        return None

    available = info.get("MemAvailable")
    if available is None:
        # Fallback for kernels without MemAvailable (pre-3.14).
        available = (
            info.get("MemFree", 0)
            + info.get("Buffers", 0)
            + info.get("Cached", 0)
            + info.get("SReclaimable", 0)
            - info.get("Shmem", 0)
        )
    available = max(0, min(total, available))

    anon = max(0, min(total, info.get("AnonPages", 0)))

    mapped = info.get("Mapped")
    if mapped is not None:
        mapped = max(0, min(total, mapped))

    # Reclaimable cache: page cache + buffers + reclaimable slab.
    # Matches the "buff/cache" column in `free`. Cached includes Shmem
    # (tmpfs), which is not truly reclaimable, but the overlap is small
    # on typical workloads.
    cache = (
        max(0, info.get("Buffers", 0))
        + max(0, info.get("Cached", 0))
        + max(0, info.get("SReclaimable", 0))
    )
    cache = min(total, cache)

    hugepage_size = info.get("Hugepagesize", 0)
    hugetlb_total = info.get("Hugetlb")
    if hugetlb_total is None:
        hugetlb_total = info.get("HugePages_Total", 0) * hugepage_size
    hugetlb_total = max(0, min(total, hugetlb_total))
    hugetlb_free = info.get("HugePages_Free", 0) * hugepage_size
    hugetlb_free = max(0, min(hugetlb_total, hugetlb_free))

    thp_anon = max(0, min(total, info.get("AnonHugePages", 0)))
    thp_shmem = max(0, min(total, info.get("ShmemHugePages", 0)))
    thp_file = max(0, min(total, info.get("FileHugePages", 0)))

    return MemorySnapshot(
        total,
        available,
        anon,
        mapped,
        cache,
        hugetlb_total,
        hugetlb_free,
        thp_anon,
        thp_shmem,
        thp_file,
    )


_SECTOR_SIZE = 512


def _read_disk_stat(path: str) -> tuple[int, int] | None:
    """Read (sectors_read, sectors_written) from a /sys/block/<dev>/stat file.

    Format: reads_completed reads_merged sectors_read ms_reading
            writes_completed writes_merged sectors_written ms_writing
            ios_in_progress ms_doing_io weighted_ms_doing_io
    """
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            fields = handle.read().split()
        if len(fields) < 7:
            return None
        sectors_read = int(fields[2])
        sectors_written = int(fields[6])
        return (sectors_read, sectors_written)
    except (OSError, ValueError, IndexError):
        return None


_VIRTUAL_DEVICE_PREFIXES = ("loop", "ram", "zram")


def _list_block_devices() -> list[str]:
    """List whole block device names from /sys/block (excludes partitions).

    Filters out virtual devices (loop, ram, zram).
    """
    try:
        devices = sorted(os.listdir("/sys/block"))
    except OSError:
        return []
    return [
        d
        for d in devices
        if not any(d.startswith(prefix) for prefix in _VIRTUAL_DEVICE_PREFIXES)
    ]


def _read_disk_capacity(path: str) -> tuple[int, int] | None:
    """Read (used_bytes, total_bytes) via statvfs on the given path."""
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bfree * st.f_frsize
        if total <= 0:
            return None
        return (total - free, total)
    except OSError:
        return None


def collect_disk(
    config: Config,
    sample_ms: int,
    devices_filter: list[str] | None = None,
    capacity_path: str = "/",
) -> DiskSnapshot:
    """Collect disk capacity and per-device I/O throughput levels.

    I/O counters are read from /sys/block/<dev>/stat, sampled twice over
    sample_ms. Throughput is mapped to 0..4 levels on a log scale.
    """
    debug_lines: list[str] = []

    # Capacity
    capacity = _read_disk_capacity(capacity_path)
    cap_used: int | None = None
    cap_total: int | None = None
    if capacity is not None:
        cap_used, cap_total = capacity
        debug_lines.append(
            f"disk capacity: used={cap_used} total={cap_total} path={capacity_path}"
        )

    # Per-device I/O
    all_devices = _list_block_devices()
    if devices_filter is not None:
        devices = [d for d in all_devices if d in devices_filter]
    else:
        devices = all_devices

    io_snapshots: list[DiskIoSnapshot] = []

    if devices:
        # First sample
        first: dict[str, tuple[int, int]] = {}
        for dev in devices:
            stat_path = os.path.join("/sys/block", dev, "stat")
            result = _read_disk_stat(stat_path)
            if result is not None:
                first[dev] = result

        if first:
            time.sleep(sample_ms / 1000.0)
            interval_sec = sample_ms / 1000.0

            # Second sample and compute deltas
            for dev in devices:
                if dev not in first:
                    continue
                stat_path = os.path.join("/sys/block", dev, "stat")
                result = _read_disk_stat(stat_path)
                if result is None:
                    continue

                prev_read, prev_write = first[dev]
                curr_read, curr_write = result

                read_delta = max(0, curr_read - prev_read) * _SECTOR_SIZE
                write_delta = max(0, curr_write - prev_write) * _SECTOR_SIZE

                read_bps = read_delta / interval_sec
                write_bps = write_delta / interval_sec

                read_level = io_level(read_bps)
                write_level = io_level(write_bps)

                io_snapshots.append(
                    DiskIoSnapshot(
                        device=dev,
                        read_level=read_level,
                        write_level=write_level,
                        read_bps=read_bps,
                        write_bps=write_bps,
                    )
                )
                debug_lines.append(
                    f"disk {dev}: read={read_bps:.0f}B/s ({read_level}) "
                    f"write={write_bps:.0f}B/s ({write_level})"
                )

    return DiskSnapshot(
        capacity_used_bytes=cap_used,
        capacity_total_bytes=cap_total,
        io=tuple(io_snapshots),
        debug_lines=tuple(debug_lines),
    )


def render(
    config: Config,
    cpu_levels: Sequence[int],
    memory: MemorySnapshot | None,
    disk: DiskSnapshot | None,
    gpu: GpuSnapshot,
) -> str:
    segments: list[str] = []

    if cpu_levels:
        segments.append(f"CPU:[{chart_vertical(cpu_levels)}]")

    if config.ram_enabled and memory is not None:
        used = _format_gib(memory.used_kib)
        total = _format_gib(memory.total_kib)
        segments.append(f"RAM:{used}/{total}")

        anon = _format_gib(memory.anon_kib, decimals=1)
        segments.append(f"ANON:{anon}")

        if memory.mapped_kib is not None:
            mapped = _format_gib(memory.mapped_kib, decimals=1)
            segments.append(f"MMAP:{mapped}")

        cache = _format_gib(memory.cache_kib, decimals=1)
        segments.append(f"CACHE:{cache}")

        hugetlb_used = _format_gib(memory.hugetlb_used_kib)
        hugetlb_total = _format_gib(memory.hugetlb_total_kib)
        segments.append(f"HUGETLB:{hugetlb_used}/{hugetlb_total}")

        thp = _format_gib(memory.thp_kib, decimals=1)
        segments.append(f"THP:{thp}")

    if config.disk_enabled and disk is not None:
        if disk.capacity_used_bytes is not None and disk.capacity_total_bytes is not None:
            used_str = _format_bytes_capacity(disk.capacity_used_bytes)
            total_str = _format_bytes_capacity(disk.capacity_total_bytes)
            segments.append(f"DISK:{used_str}/{total_str}")

        for io in disk.io:
            r_bar = chart_single_column(io.read_level)
            w_bar = chart_single_column(io.write_level)
            segments.append(f"{io.device}:R{r_bar}W{w_bar}")

    gpu_segments: list[str] = [
        f"LOAD:{chart_vertical(gpu.load_levels)}",
        f"MEM:{chart_vertical(gpu.mem_levels)}",
        f"TEMP:{chart_vertical(gpu.temp_levels)}",
    ]

    # CLK: single digit per GPU (0-8), '-' if unavailable.
    if gpu.clk_levels:
        clk_str = "".join(
            str(level) if level is not None else "-" for level in gpu.clk_levels
        )
        gpu_segments.append(f"CLK:{clk_str}")

    # PWR: vertical braille column per GPU, 0..power_cap mapped to 0..4 dots.
    if gpu.power_levels:
        gpu_segments.append(f"PWR:{chart_vertical(gpu.power_levels)}")

    segments.append("GPU:[" + "|".join(gpu_segments) + "]")

    return " ".join(segments)


def main() -> int:
    config = Config.from_env()
    memory = collect_memory() if config.ram_enabled else None
    gpu = collect_gpu_levels(config)

    disk: DiskSnapshot | None = None
    if config.disk_enabled:
        disk = collect_disk(
            config,
            sample_ms=config.cpu_sample_ms,
            devices_filter=list(config.disk_devices) if config.disk_devices else None,
            capacity_path=config.disk_path,
        )

    if config.debug:
        if gpu.debug_lines:
            for line in gpu.debug_lines:
                print(line, file=sys.stderr)
        if disk is not None and disk.debug_lines:
            for line in disk.debug_lines:
                print(line, file=sys.stderr)

    if config.cpu_enabled:
        cpu_levels = collect_cpu_levels(config.cpu_sample_ms)
    else:
        cpu_levels = []

    line = render(config, cpu_levels, memory, disk, gpu)
    # Emit UTF-8 directly so the output does not depend on the locale.
    sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
