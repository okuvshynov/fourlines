# fourlines

Compact CPU/GPU status for the 4-GPU Mac Pro, designed for `tmux status-right`.

`fourlines.py` prints one line with bracketed groups and text memory metrics:

```
CPU:[<bars>] RAM:<used>/<total> ANON:<anon> MMAP:<mapped> HUGETLB:<used>/<total> THP:<thp> GPU:[LOAD:<chart>|MEM:<chart>|TEMP:<chart>]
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
CPU:[⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿] GPU:[LOAD:⣿⡇|MEM:⣿⣿|TEMP:⣿⡀]
```

Metrics (all read from sysfs, no root needed):

| Chart | Source |
|-------|--------|
| LOAD  | `gpu_busy_percent` |
| MEM   | `mem_info_vram_used / mem_info_vram_total` |
| TEMP  | `hwmon/temp1_input` (edge sensor by default) |

## Memory

All memory values are shown in GiB. Used/total pairs (`RAM` and `HUGETLB`)
are rounded to whole GiB; single-value metrics use one decimal place.

- `RAM` is `MemTotal - MemAvailable`.
- `ANON` is `AnonPages` (anonymous heap/stack/malloc memory).
- `MMAP` is the system-wide `Mapped` value from `/proc/meminfo` (file-backed
  mappings). It is not a sum of per-process RSS.
- `HUGETLB` is used/total preallocated hugetlbfs memory, derived from `Hugetlb`
  (or `HugePages_Total * Hugepagesize`) and `HugePages_Free * Hugepagesize`.
- `THP` is the total transparent huge-page memory: `AnonHugePages +
  ShmemHugePages + FileHugePages`. These are subsets of other memory
  categories, not additional memory to add to `RAM`.

Set `FOUR_LINES_RAM=0` to hide all memory metrics.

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
| `FOUR_LINES_CPU_SAMPLE_MS` | `200` | CPU sampling window in milliseconds |
| `FOUR_LINES_TEMP_MIN` | `30` | Temperature mapped to an empty bar |
| `FOUR_LINES_TEMP_MAX` | `100` | Temperature mapped to a full bar |
| `FOUR_LINES_TEMP_SENSOR` | `temp1_input` | `temp1_input` = edge, `temp2_input` = junction, `temp3_input` = HBM |
| `FOUR_LINES_DEBUG` | `0` | Set to `1` to dump raw per-GPU values to stderr |

## Reference files

- `gpustat_v2.sh` — full per-card/fan status table for the same machine.
- `metrics_monitor_braille.swift` — original compact braille monitor for
  Apple Silicon.
