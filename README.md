# fourlines

Compact CPU/GPU/disk status for the 4-GPU Mac Pro, designed for `tmux status-right`.

`fourlines.py` prints one line with bracketed groups, text memory metrics, and per-device disk I/O:

```
CPU:[<bars>] RAM:<used>/<total> ANON:<anon> MMAP:<mapped> CACHE:<cache> HUGETLB:<used>/<total> THP:<thp> DISK:<used>/<total> <dev>:R<bar>W<bar> ... GPU:[LOAD:<chart>|MEM:<chart>|TEMP:<chart>|CLK:<levels>|PWR:<chart>]
```

## CPU

One vertical braille column per SMT thread (32 on this machine), two threads
per braille character. Each column is filled from the bottom up across the 4
dot rows (0–4 levels), giving 16 characters for 32 threads:

```
CPU:[⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿]
```

The 16-core / 32-thread Xeon is sampled twice from `/proc/stat` over a short
window (200 ms by default), so no state file is needed.

## GPU

One vertical braille column per AMD GPU (`card0`..`card3`), two GPUs per
braille character. Each column is filled from the bottom up across the 4 dot
rows (0–4 levels), giving 2 characters per chart for 4 GPUs.

```
CPU:[⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿] GPU:[LOAD:⣿⡇|MEM:⣿⣿|TEMP:⣿⡀|CLK:6666|PWR:⣤⣤]
```

Metrics (all read from sysfs, no root needed):

| Chart | Source |
|-------|--------|
| LOAD  | `gpu_busy_percent` |
| MEM   | `mem_info_vram_used / mem_info_vram_total` |
| TEMP  | `hwmon/temp1_input` (edge sensor by default) |
| CLK   | `pp_dpm_sclk` — active DPM level (0-8) as one digit per GPU, `-` if unavailable |
| PWR   | `hwmon/power1_input` — power draw mapped from 0 to `power1_cap` (e.g. 200W) onto 0–4 dots |

## Memory

All memory values are shown in GiB. Used/total pairs (`RAM` and `HUGETLB`)
are rounded to whole GiB; single-value metrics use one decimal place.

- `RAM` is `MemTotal - MemAvailable`.
- `ANON` is `AnonPages` (anonymous heap/stack/malloc memory).
- `MMAP` is the system-wide `Mapped` value from `/proc/meminfo` (file-backed
  mappings). It is not a sum of per-process RSS.
- `CACHE` is the reclaimable filesystem cache: `Buffers + Cached + SReclaimable`.
  This matches the "buff/cache" column in `free`. Note that `Cached` includes
  `Shmem` (tmpfs), which is not truly reclaimable, but the overlap is typically
  small.
- `HUGETLB` is used/total preallocated hugetlbfs memory, derived from `Hugetlb`
  (or `HugePages_Total * Hugepagesize`) and `HugePages_Free * Hugepagesize`.
- `THP` is the total transparent huge-page memory: `AnonHugePages +
  ShmemHugePages + FileHugePages`. These are subsets of other memory
  categories, not additional memory to add to `RAM`.

Set `FOUR_LINES_RAM=0` to hide all memory metrics.

## Disk

`DISK` shows used/total capacity of the filesystem at `FOUR_LINES_DISK_PATH`
(default `/`), auto-scaling between GB and TB (e.g. `355G` or `1.8T`).

Per-device I/O throughput is shown as `<dev>:R<bar>W<bar>` for each block
device found in `/sys/block` (virtual devices like `loop`, `ram`, `zram` are
excluded). Each bar is a single braille character on a log scale:

| Level | Throughput     |
|-------|----------------|
| 0     | idle           |
| 1     | < 1 MB/s       |
| 2     | 1–100 MB/s     |
| 3     | 100 MB/s–1 GB/s|
| 4     | > 1 GB/s       |

Counters are read from `/sys/block/<dev>/stat` (512-byte sectors), sampled
twice over the CPU sample window. Set `FOUR_LINES_DISK=0` to hide all disk
metrics, or `FOUR_LINES_DISK_DEVICES=sda,nvme0n1` to show only specific devices.

## Usage

```sh
./fourlines.py
```

Add it to `~/.tmux.conf`:

```tmux
set -g status-right '#(/path/to/fourlines/fourlines.py)'
# or with something else on the right:
set -g status-right '#(/path/to/fourlines/fourlines.py) %H:%M'
```

No third-party packages are required; Python 3.10+ is needed.

## Tunables

| Variable | Default | Meaning |
|----------|---------|---------|
| `FOUR_LINES_CPU` | `1` | Set to `0` to hide the CPU chart |
| `FOUR_LINES_RAM` | `1` | Set to `0` to hide all memory text |
| `FOUR_LINES_DISK` | `1` | Set to `0` to hide disk capacity and I/O |
| `FOUR_LINES_DISK_DEVICES` | (all) | Comma-separated block devices to show (e.g. `sda,nvme0n1`) |
| `FOUR_LINES_DISK_PATH` | `/` | Path for disk capacity statvfs |
| `FOUR_LINES_CPU_SAMPLE_MS` | `200` | CPU sampling window in milliseconds |
| `FOUR_LINES_TEMP_MIN` | `30` | Temperature mapped to an empty bar |
| `FOUR_LINES_TEMP_MAX` | `100` | Temperature mapped to a full bar |
| `FOUR_LINES_TEMP_SENSOR` | `temp1_input` | `temp1_input` = edge, `temp2_input` = junction, `temp3_input` = HBM |
| `FOUR_LINES_DEBUG` | `0` | Set to `1` to dump raw per-GPU values to stderr |

## Reference files

- `gpustat_v2.sh` — full per-card/fan status table for the same machine.
- `metrics_monitor_braille.swift` — original compact braille monitor for
  Apple Silicon.
