#!/usr/bin/env swift

// fourlines_mac.swift — compact CPU/GPU/memory status for Apple Silicon, tmux status-right.
//
// Output format:
//   CPU:[<P bars>|<E bars>] MEM:<used>/<total> ANON:<anon> WIRED:<wired> COMP:<comp> DISK:<used>/<total> R:<bar> W:<bar> ETH:↓<bar>↑<bar> WIFI:↓<bar>↑<bar> GPU:<bar>
//
// CPU: one vertical braille column per core (2 cores per braille character),
//      filled from the bottom across 4 dot rows (0-4 levels).
//      Performance cores and Efficiency cores are shown in separate groups,
//      divided by a | separator.
// GPU: one braille character, both dot columns filled together (2 dots per row,
//      0-4 levels) representing GPU utilization.
// MEM:  used/total physical memory (used = active + wired + compressed).
// ANON: anonymous pages (app heap/stack — closest to Linux RSS).
// WIRED: wired-down (non-pageable) memory.
// COMP: compressed memory in the compressor.
// DISK: used/total capacity of the data volume (auto-scales GB/TB).
// R/W:  disk read/write throughput as single braille characters on a log
//       scale: 0=idle, 1=any activity, 2=>1MB/s, 3=>100MB/s, 4=>1GB/s.
// ETH/WIFI: network rx(↓)/tx(↑) throughput per interface, same log scale
//       as disk I/O. Interfaces are configurable via FOUR_LINES_NET_INTERFACES.
// Spinner: a braille dot that rotates on each refresh, so the line doesn't
//       look frozen when no values change.
//
// Tunables (environment variables):
//   FOUR_LINES_CPU            set to 0 to hide the CPU chart (default 1)
//   FOUR_LINES_MEM            set to 0 to hide all memory text (default 1)
//   FOUR_LINES_DISK           set to 0 to hide disk capacity and I/O (default 1)
//   FOUR_LINES_NET            set to 0 to hide network throughput (default 1)
//   FOUR_LINES_NET_INTERFACES comma-separated interface:label pairs
//                             (default "en0:ETH,en1:WIFI")
//   FOUR_LINES_SPINNER        set to 0 to hide the refresh spinner (default 1)
//   FOUR_LINES_CPU_SAMPLE_MS  CPU sampling window in milliseconds (default 200)
//   FOUR_LINES_DEBUG          set to 1 to dump raw values to stderr

import Foundation
import Darwin
import IOKit

// MARK: - Braille rendering

// Braille dot masks for the 4 rows, left and right column of a character.
// Row 0: dot 1 / dot 4, row 1: dot 2 / dot 5,
// row 2: dot 3 / dot 6, row 3: dot 7 / dot 8.
let LEFT_DOTS: [UInt32] = [1, 2, 4, 64]
let RIGHT_DOTS: [UInt32] = [8, 16, 32, 128]

/// Build a vertical bar chart, two items per braille character.
/// Each item gets one braille dot column filled from the bottom up.
/// Levels are clamped to 0...4 dots.
func chartVertical(_ levels: [Int]) -> String {
    var chars: [Character] = []
    var index = 0
    while index < levels.count {
        var code: UInt32 = 0
        for offset in 0..<2 {
            if index + offset >= levels.count { break }
            let level = max(0, min(4, levels[index + offset]))
            let dots = offset == 0 ? LEFT_DOTS : RIGHT_DOTS
            for row in 0..<4 {
                // Fill from the bottom dot row upward.
                if row >= 4 - level {
                    code |= dots[row]
                }
            }
        }
        chars.append(Character(UnicodeScalar(0x2800 + code)!))
        index += 2
    }
    return String(chars)
}

/// Build a single braille character where both columns are filled together.
/// Used for a single-value vertical bar (e.g. one GPU).
/// Level 0-4, each level fills one row across both dot columns (2 dots per row).
func chartSingleColumn(_ level: Int) -> String {
    let clamped = max(0, min(4, level))
    var code: UInt32 = 0
    for row in 0..<4 {
        if row >= 4 - clamped {
            code |= LEFT_DOTS[row] | RIGHT_DOTS[row]
        }
    }
    return String(Character(UnicodeScalar(0x2800 + code)!))
}

// MARK: - Core topology detection

enum CoreType: Int {
    case unknown = -1
    case efficiency = 1
    case performance = 2
}

/// Detect core types by walking the IORegistry device tree.
/// Returns a map of core ID (0..<numCPUs) to CoreType.
func detectCoreTypes() -> [Int: CoreType] {
    var result: [Int: CoreType] = [:]

    /// Recursively walk an IORegistry plane looking for CPU entries.
    func walk(_ entry: io_registry_entry_t, plane: UnsafePointer<CChar>?, depth: Int) {
        if depth > 4 { return }

        var name = [CChar](repeating: 0, count: 128)
        IORegistryEntryGetName(entry, &name)
        let nameStr = String(cString: name)

        if nameStr.lowercased().contains("cpu") || nameStr.lowercased().contains("core") {
            var properties: Unmanaged<CFMutableDictionary>? = nil
            if IORegistryEntryCreateCFProperties(
                entry, &properties, kCFAllocatorDefault, 0
            ) == kIOReturnSuccess,
                let props = properties?.takeRetainedValue() as? [String: Any]
            {
                var coreType: CoreType = .unknown

                if let rawType = props["cluster-type"] as? Data,
                   let typeStr = String(data: rawType, encoding: .utf8)?
                       .trimmingCharacters(in: .whitespacesAndNewlines),
                   let firstChar = typeStr.first
                {
                    switch firstChar {
                    case "E": coreType = .efficiency
                    case "P": coreType = .performance
                    default: break
                    }
                }

                var cpuId: Int = -1
                if let idData = props["cpu-id"] as? Data {
                    cpuId = idData.withUnsafeBytes { Int($0.load(as: Int32.self)) }
                }

                if cpuId >= 0 && coreType != .unknown {
                    result[cpuId] = coreType
                }
            }
        }

        var iterator = io_iterator_t()
        if IORegistryEntryGetChildIterator(entry, plane, &iterator) == kIOReturnSuccess {
            defer { IOObjectRelease(iterator) }
            var child = IOIteratorNext(iterator)
            while child != 0 {
                walk(child, plane: plane, depth: depth + 1)
                IOObjectRelease(child)
                child = IOIteratorNext(iterator)
            }
        }
    }

    // Try IODeviceTreePlane first (most reliable on Apple Silicon).
    let rootEntry = IORegistryGetRootEntry(kIOMainPortDefault)
    walk(rootEntry, plane: kIODeviceTreePlane, depth: 0)

    // Fallback: IOServicePlane.
    if result.isEmpty {
        walk(rootEntry, plane: kIOServicePlane, depth: 0)
    }

    return result
}

// MARK: - CPU monitoring

class CPUMonitor {
    private(set) var coreCount: Int = 0

    init() {
        var numCPUs: natural_t = 0
        var cpuInfo: processor_info_array_t? = nil
        var numCpuInfo: mach_msg_type_number_t = 0
        let result = host_processor_info(
            mach_host_self(), PROCESSOR_CPU_LOAD_INFO,
            &numCPUs, &cpuInfo, &numCpuInfo
        )
        if result == KERN_SUCCESS, let info = cpuInfo {
            coreCount = Int(numCPUs)
            vm_deallocate(
                mach_task_self_,
                vm_address_t(bitPattern: info),
                vm_size_t(MemoryLayout<integer_t>.stride * Int(numCpuInfo))
            )
        }
    }

    /// Take a sample, wait, take another, return 0...4 levels per core.
    func sampleLevels(sampleMs: Int) -> [Int] {
        guard let first = readTicks() else { return [] }
        usleep(useconds_t(sampleMs * 1000))
        guard let second = readTicks() else { return [] }

        let states = Int(CPU_STATE_MAX)
        let n = min(first.count, second.count) / states
        var levels: [Int] = []
        for core in 0..<n {
            let base = core * states
            var busy: Int64 = 0
            var total: Int64 = 0
            for state in 0..<states {
                let delta = Int64(second[base + state]) - Int64(first[base + state])
                total += delta
                if state != CPU_STATE_IDLE {
                    busy += delta
                }
            }
            if busy < 0 { busy = 0 }
            if total < 1 { total = 1 }
            // Round to nearest of 0...4 dots.
            let level = Int((busy * 4 + total / 2) / total)
            levels.append(max(0, min(4, level)))
        }
        return levels
    }

    private func readTicks() -> [Int32]? {
        var numCPUs: natural_t = 0
        var cpuInfo: processor_info_array_t? = nil
        var numCpuInfo: mach_msg_type_number_t = 0
        let result = host_processor_info(
            mach_host_self(), PROCESSOR_CPU_LOAD_INFO,
            &numCPUs, &cpuInfo, &numCpuInfo
        )
        guard result == KERN_SUCCESS, let info = cpuInfo else { return nil }
        defer {
            vm_deallocate(
                mach_task_self_,
                vm_address_t(bitPattern: info),
                vm_size_t(MemoryLayout<integer_t>.stride * Int(numCpuInfo))
            )
        }
        let totalInts = Int(numCpuInfo)
        var ticks = [Int32](repeating: 0, count: totalInts)
        for i in 0..<totalInts {
            ticks[i] = info[i]
        }
        return ticks
    }
}

// MARK: - GPU monitoring

class GPUMonitor {
    /// Returns GPU utilization as 0...4 level, or nil if unavailable.
    func readLevel() -> Int? {
        var iterator = io_iterator_t()
        let result = IOServiceGetMatchingServices(
            kIOMainPortDefault, IOServiceMatching("IOAccelerator"), &iterator
        )
        guard result == kIOReturnSuccess else { return nil }
        defer { IOObjectRelease(iterator) }

        while case let entry = IOIteratorNext(iterator), entry != 0 {
            defer { IOObjectRelease(entry) }
            var properties: Unmanaged<CFMutableDictionary>? = nil
            guard IORegistryEntryCreateCFProperties(
                entry, &properties, kCFAllocatorDefault, 0
            ) == kIOReturnSuccess,
                let props = properties?.takeRetainedValue() as? [String: Any],
                let stats = props["PerformanceStatistics"] as? [String: Any]
            else { continue }

            let utilization: Int? =
                stats["Device Utilization %"] as? Int
                ?? stats["GPU Activity(%)"] as? Int
            if let util = utilization {
                // Round 0-100% onto 0...4 dots.
                return max(0, min(4, (util * 4 + 50) / 100))
            }
        }
        return nil
    }
}

// MARK: - Memory monitoring

struct MemorySnapshot {
    let totalBytes: UInt64
    let activeBytes: UInt64
    let wiredBytes: UInt64
    let compressedBytes: UInt64
    let anonymousBytes: UInt64
    let fileBackedBytes: UInt64

    var usedBytes: UInt64 {
        activeBytes + wiredBytes + compressedBytes
    }
}

class MemoryMonitor {
    func read() -> MemorySnapshot? {
        var totalBytes: UInt64 = 0
        var size = MemoryLayout<UInt64>.size
        sysctlbyname("hw.memsize", &totalBytes, &size, nil, 0)
        guard totalBytes > 0 else { return nil }

        var vmInfo = vm_statistics64()
        var count = mach_msg_type_number_t(
            MemoryLayout<vm_statistics64>.size / MemoryLayout<integer_t>.size
        )
        let result = withUnsafeMutablePointer(to: &vmInfo) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(
                    mach_host_self(), HOST_VM_INFO64, $0, &count
                )
            }
        }
        guard result == KERN_SUCCESS else { return nil }

        let page = UInt64(vm_page_size)
        return MemorySnapshot(
            totalBytes: totalBytes,
            activeBytes: UInt64(vmInfo.active_count) * page,
            wiredBytes: UInt64(vmInfo.wire_count) * page,
            compressedBytes: UInt64(vmInfo.compressor_page_count) * page,
            anonymousBytes: UInt64(vmInfo.internal_page_count) * page,
            fileBackedBytes: UInt64(vmInfo.external_page_count) * page
        )
    }
}

// MARK: - Disk monitoring

struct DiskCapacity {
    let usedBytes: UInt64
    let totalBytes: UInt64
}

class DiskMonitor {
    /// Read capacity of the data volume via statfs.
    func readCapacity() -> DiskCapacity? {
        var stats = statfs()
        guard statfs("/System/Volumes/Data", &stats) == 0 else { return nil }
        let blockSize = UInt64(stats.f_bsize)
        let total = UInt64(stats.f_blocks) * blockSize
        let free = UInt64(stats.f_bfree) * blockSize
        guard total > 0 else { return nil }
        return DiskCapacity(usedBytes: total - free, totalBytes: total)
    }

    /// Read cumulative disk I/O counters from IOBlockStorageDriver statistics.
    /// Sums across all drivers. Returns (bytesRead, bytesWritten) or nil.
    func readIOCounters() -> (read: UInt64, write: UInt64)? {
        var iterator = io_iterator_t()
        let result = IOServiceGetMatchingServices(
            kIOMainPortDefault, IOServiceMatching("IOBlockStorageDriver"), &iterator
        )
        guard result == kIOReturnSuccess else { return nil }
        defer { IOObjectRelease(iterator) }

        var totalRead: UInt64 = 0
        var totalWrite: UInt64 = 0
        var found = false

        while case let entry = IOIteratorNext(iterator), entry != 0 {
            defer { IOObjectRelease(entry) }
            var properties: Unmanaged<CFMutableDictionary>? = nil
            guard IORegistryEntryCreateCFProperties(
                entry, &properties, kCFAllocatorDefault, 0
            ) == kIOReturnSuccess,
                let props = properties?.takeRetainedValue() as? [String: Any],
                let stats = props["Statistics"] as? [String: Any]
            else { continue }

            let bytesRead = (stats["Bytes (Read)"] as? NSNumber)?.uint64Value ?? 0
            let bytesWritten = (stats["Bytes (Write)"] as? NSNumber)?.uint64Value ?? 0
            if bytesRead > 0 || bytesWritten > 0 { found = true }
            totalRead += bytesRead
            totalWrite += bytesWritten
        }

        return found ? (totalRead, totalWrite) : nil
    }

    /// Sample I/O counters twice and return log-scale levels (0...4) for read/write.
    func sampleIOLevels(sampleMs: Int) -> (read: Int, write: Int)? {
        guard let first = readIOCounters() else { return nil }
        usleep(useconds_t(sampleMs * 1000))
        guard let second = readIOCounters() else { return nil }

        let intervalSec = Double(sampleMs) / 1000.0
        let readDelta = second.read >= first.read ? second.read - first.read : 0
        let writeDelta = second.write >= first.write ? second.write - first.write : 0
        let readBps = Double(readDelta) / intervalSec
        let writeBps = Double(writeDelta) / intervalSec

        return (ioLevel(readBps), ioLevel(writeBps))
    }
}

/// Map bytes/sec to a 0...4 level on a log scale.
///   0          → 0 (idle)
///   1 B/s  – 1 MB/s   → 1 (any activity)
///   1 MB/s – 100 MB/s → 2 (moderate)
///   100 MB/s – 1 GB/s → 3 (high)
///   1 GB/s+           → 4 (saturating)
func ioLevel(_ bytesPerSec: Double) -> Int {
    if bytesPerSec <= 0 { return 0 }
    if bytesPerSec < 1_000_000 { return 1 }
    if bytesPerSec < 100_000_000 { return 2 }
    if bytesPerSec < 1_000_000_000 { return 3 }
    return 4
}

// MARK: - Network monitoring

struct NetInterface {
    let device: String  // e.g. "en0"
    let label: String   // e.g. "ETH"
}

class NetworkMonitor {
    /// Read cumulative rx/tx byte counters for an interface via netstat.
    /// Returns (rxBytes, txBytes) or nil if the interface is not found.
    func readCounters(_ device: String) -> (rx: UInt64, tx: UInt64)? {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/sbin/netstat")
        task.arguments = ["-b", "-I", device]

        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice

        do {
            try task.run()
        } catch {
            return nil
        }

        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        task.waitUntilExit()

        guard let output = String(data: data, encoding: .utf8) else { return nil }

        // Find the <Link#> line which carries the raw interface counters.
        // Fields: name mtu network address ipkts ierrs ibytes opkts oerrs obytes coll
        for line in output.split(separator: "\n") {
            if line.contains("<Link#") {
                let fields = line.split(separator: " ", omittingEmptySubsequences: true)
                if fields.count >= 10,
                   let rx = UInt64(fields[6]),
                   let tx = UInt64(fields[9])
                {
                    return (rx, tx)
                }
            }
        }
        return nil
    }

    /// Sample rx/tx counters for all configured interfaces and return
    /// log-scale levels. Returns array of (label, rxLevel, txLevel).
    func sampleLevels(_ interfaces: [NetInterface], sampleMs: Int) -> [(String, Int, Int)] {
        // Take first sample for all interfaces.
        var first: [String: (UInt64, UInt64)] = [:]
        for iface in interfaces {
            if let counters = readCounters(iface.device) {
                first[iface.device] = counters
            }
        }

        usleep(useconds_t(sampleMs * 1000))

        // Take second sample and compute deltas.
        var results: [(String, Int, Int)] = []
        let intervalSec = Double(sampleMs) / 1000.0

        for iface in interfaces {
            guard let start = first[iface.device],
                  let end = readCounters(iface.device)
            else { continue }

            let rxDelta = end.0 >= start.0 ? end.0 - start.0 : 0
            let txDelta = end.1 >= start.1 ? end.1 - start.1 : 0
            let rxBps = Double(rxDelta) / intervalSec
            let txBps = Double(txDelta) / intervalSec

            results.append((iface.label, ioLevel(rxBps), ioLevel(txBps)))
        }

        return results
    }
}

// MARK: - Refresh spinner

/// Braille dot bit values, indexed by dot number (1-8).
/// Layout: 1 4 / 2 5 / 3 6 / 7 8
let SPINNER_DOT_BITS: [UInt32] = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80]

/// Perimeter order clockwise from top-left: dot1→dot4→dot5→dot6→dot8→dot7→dot3→dot2.
/// Values are indices into SPINNER_DOT_BITS (0-based).
let SPINNER_PERIMETER: [Int] = [0, 3, 4, 5, 7, 6, 2, 1]

/// Generate spinner frames for a "snake" of `length` dots rotating clockwise
/// around the braille character perimeter.
func generateSpinnerFrames(length: Int) -> [Character] {
    var frames: [Character] = []
    for start in 0..<SPINNER_PERIMETER.count {
        var code: UInt32 = 0
        for offset in 0..<length {
            let pos = (start + offset) % SPINNER_PERIMETER.count
            code |= SPINNER_DOT_BITS[SPINNER_PERIMETER[pos]]
        }
        frames.append(Character(UnicodeScalar(0x2800 + code)!))
    }
    return frames
}

/// 4-dot snake frames: ⠹ ⢸ ⣰ ⣤ ⣆ ⡇ ⠏ ⠛
let SPINNER_FRAMES = generateSpinnerFrames(length: 4)

/// Pick the current spinner frame based on the current time, so the frame
/// advances each time the status line refreshes.
func currentSpinnerFrame() -> Character {
    let frame = Int(Date().timeIntervalSince1970) % SPINNER_FRAMES.count
    return SPINNER_FRAMES[frame]
}

// MARK: - Formatting

let BYTES_PER_GB = 1024.0 * 1024.0 * 1024.0
let BYTES_PER_TB = 1024.0 * BYTES_PER_GB

/// Format bytes as whole GB, e.g. "38G".
func formatGB(_ bytes: UInt64) -> String {
    let gb = (Double(bytes) + BYTES_PER_GB / 2) / BYTES_PER_GB
    return "\(Int(gb))G"
}

/// Format bytes as GB with one decimal, e.g. "4.6G".
func formatGB1(_ bytes: UInt64) -> String {
    let gb = Double(bytes) / BYTES_PER_GB
    return String(format: "%.1fG", gb)
}

/// Format bytes auto-scaling between GB and TB, e.g. "355G" or "1.8T".
func formatCapacity(_ bytes: UInt64) -> String {
    if bytes >= UInt64(BYTES_PER_TB) {
        let tb = Double(bytes) / BYTES_PER_TB
        return String(format: "%.1fT", tb)
    }
    let gb = (Double(bytes) + BYTES_PER_GB / 2) / BYTES_PER_GB
    return "\(Int(gb))G"
}

// MARK: - Configuration

struct Config {
    let cpuEnabled: Bool
    let memEnabled: Bool
    let diskEnabled: Bool
    let netEnabled: Bool
    let netInterfaces: [NetInterface]
    let spinnerEnabled: Bool
    let cpuSampleMs: Int
    let debug: Bool

    static func fromEnv() -> Config {
        let env = ProcessInfo.processInfo.environment
        var sampleMs = 200
        if let raw = env["FOUR_LINES_CPU_SAMPLE_MS"],
           let val = Int(raw), val >= 20
        {
            sampleMs = val
        }

        // Parse network interfaces: "en0:ETH,en1:WIFI" → [(en0,ETH), (en1,WIFI)]
        var netInterfaces: [NetInterface] = []
        let rawIfaces = env["FOUR_LINES_NET_INTERFACES"] ?? "en0:ETH,en1:WIFI"
        for pair in rawIfaces.split(separator: ",") {
            let parts = pair.split(separator: ":", maxSplits: 1)
            if parts.count == 2 {
                netInterfaces.append(NetInterface(
                    device: String(parts[0]),
                    label: String(parts[1])
                ))
            }
        }

        return Config(
            cpuEnabled: (env["FOUR_LINES_CPU"] ?? "1") != "0",
            memEnabled: (env["FOUR_LINES_MEM"] ?? "1") != "0",
            diskEnabled: (env["FOUR_LINES_DISK"] ?? "1") != "0",
            netEnabled: (env["FOUR_LINES_NET"] ?? "1") != "0",
            netInterfaces: netInterfaces,
            spinnerEnabled: (env["FOUR_LINES_SPINNER"] ?? "1") != "0",
            cpuSampleMs: sampleMs,
            debug: (env["FOUR_LINES_DEBUG"] ?? "0") == "1"
        )
    }
}

// MARK: - Main

let config = Config.fromEnv()
var segments: [String] = []

// CPU — split into Performance and Efficiency core groups.
if config.cpuEnabled {
    let monitor = CPUMonitor()
    let levels = monitor.sampleLevels(sampleMs: config.cpuSampleMs)
    if !levels.isEmpty {
        let coreTypes = detectCoreTypes()

        var pLevels: [Int] = []
        var eLevels: [Int] = []
        var unknownLevels: [Int] = []

        for (coreId, level) in levels.enumerated() {
            switch coreTypes[coreId] {
            case .performance:
                pLevels.append(level)
            case .efficiency:
                eLevels.append(level)
            default:
                unknownLevels.append(level)
            }
        }

        var cpuChart = ""
        if !pLevels.isEmpty {
            cpuChart += chartVertical(pLevels)
        }
        if !eLevels.isEmpty {
            if !cpuChart.isEmpty { cpuChart += "|" }
            cpuChart += chartVertical(eLevels)
        }
        if !unknownLevels.isEmpty {
            if !cpuChart.isEmpty { cpuChart += "|" }
            cpuChart += chartVertical(unknownLevels)
        }

        segments.append("CPU:[\(cpuChart)]")

        if config.debug {
            let debugStr = "cpu: p=\(pLevels.count) e=\(eLevels.count) unknown=\(unknownLevels.count) levels=\(levels)\n"
            FileHandle.standardError.write(Data(debugStr.utf8))
        }
    }
}

// Memory
if config.memEnabled {
    let monitor = MemoryMonitor()
    if let mem = monitor.read() {
        segments.append("MEM:\(formatGB(mem.usedBytes))/\(formatGB(mem.totalBytes))")
        segments.append("ANON:\(formatGB1(mem.anonymousBytes))")
        segments.append("WIRED:\(formatGB1(mem.wiredBytes))")
        segments.append("COMP:\(formatGB1(mem.compressedBytes))")
        if config.debug {
            let debugStr = "mem: active=\(mem.activeBytes) wired=\(mem.wiredBytes) compressed=\(mem.compressedBytes) anon=\(mem.anonymousBytes) fileBacked=\(mem.fileBackedBytes) total=\(mem.totalBytes)\n"
            FileHandle.standardError.write(Data(debugStr.utf8))
        }
    }
}

// Disk — capacity text + log-scale read/write I/O bars.
if config.diskEnabled {
    let monitor = DiskMonitor()
    if let capacity = monitor.readCapacity() {
        segments.append(
            "DISK:\(formatCapacity(capacity.usedBytes))/\(formatCapacity(capacity.totalBytes))"
        )
    }
    if let io = monitor.sampleIOLevels(sampleMs: config.cpuSampleMs) {
        segments.append("R:\(chartSingleColumn(io.read))")
        segments.append("W:\(chartSingleColumn(io.write))")
        if config.debug {
            let debugStr = "disk io: readLevel=\(io.read) writeLevel=\(io.write)\n"
            FileHandle.standardError.write(Data(debugStr.utf8))
        }
    }
}

// Network — per-interface rx/tx throughput bars.
if config.netEnabled && !config.netInterfaces.isEmpty {
    let monitor = NetworkMonitor()
    let results = monitor.sampleLevels(config.netInterfaces, sampleMs: config.cpuSampleMs)
    for (label, rxLevel, txLevel) in results {
        segments.append("\(label):↓\(chartSingleColumn(rxLevel))↑\(chartSingleColumn(txLevel))")
        if config.debug {
            let debugStr = "net \(label): rxLevel=\(rxLevel) txLevel=\(txLevel)\n"
            FileHandle.standardError.write(Data(debugStr.utf8))
        }
    }
}

// GPU — single braille character, both columns filled together.
let gpuMonitor = GPUMonitor()
if let gpuLevel = gpuMonitor.readLevel() {
    segments.append("GPU:\(chartSingleColumn(gpuLevel))")
    if config.debug {
        FileHandle.standardError.write(Data("gpu level: \(gpuLevel)\n".utf8))
    }
}

// Emit UTF-8 directly so output does not depend on locale.
var line = segments.joined(separator: " ")
if config.spinnerEnabled {
    line = "\(currentSpinnerFrame()) \(line)"
}
FileHandle.standardOutput.write(Data((line + "\n").utf8))
