import AppKit
import CoreGraphics
import CoreVideo
import Darwin
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

private let appVersion = "1.0.0"
private let maxRequestLineBytes = 64 * 1024
private let captureTimeoutSeconds: TimeInterval = 10.0

private struct DisplayInfo {
    let index: Int
    let id: CGDirectDisplayID
    let x: Double
    let y: Double
    let width: Double
    let height: Double
    let scale: Double
    let main: Bool

    func toDict() -> [String: Any] {
        [
            "id": index,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "scale": scale,
            "main": main,
        ]
    }
}

private func defaultSocketPath() -> String {
    (NSHomeDirectory() as NSString).appendingPathComponent(".config/ghosthands/eyes.sock")
}

private func jsonLineData(_ object: [String: Any]) -> Data? {
    guard var data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else {
        return nil
    }
    data.append(0x0A)
    return data
}

private func printJSON(_ object: [String: Any]) {
    if let data = jsonLineData(object) {
        FileHandle.standardOutput.write(data)
    } else {
        FileHandle.standardOutput.write(Data("{\"ok\":false,\"code\":\"capture_failed\",\"error\":\"json_encode_failed\"}\n".utf8))
    }
}

private func errorResponse(_ code: String, _ message: String) -> [String: Any] {
    [
        "ok": false,
        "code": code,
        "error": message,
    ]
}

private func activeDisplays() -> [DisplayInfo] {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else {
        return []
    }
    var ids = [CGDirectDisplayID](repeating: 0, count: Int(count))
    guard CGGetActiveDisplayList(count, &ids, &count) == .success else {
        return []
    }
    ids = Array(ids.prefix(Int(count)))

    let raw: [(id: CGDirectDisplayID, bounds: CGRect, scale: Double, main: Bool)] = ids.map { did in
        let bounds = CGDisplayBounds(did)
        let isMain = CGDisplayIsMain(did) != 0
        var scale = 1.0
        if bounds.width > 0, let mode = CGDisplayCopyDisplayMode(did) {
            scale = Double(mode.pixelWidth) / Double(bounds.width)
            if scale <= 0 || !scale.isFinite {
                scale = 1.0
            }
        }
        return (id: did, bounds: bounds, scale: scale, main: isMain)
    }

    let sorted = raw.sorted { lhs, rhs in
        if lhs.main != rhs.main { return lhs.main && !rhs.main }
        if lhs.bounds.origin.x != rhs.bounds.origin.x { return lhs.bounds.origin.x < rhs.bounds.origin.x }
        if lhs.bounds.origin.y != rhs.bounds.origin.y { return lhs.bounds.origin.y < rhs.bounds.origin.y }
        return lhs.id < rhs.id
    }

    return sorted.enumerated().map { idx, item in
        DisplayInfo(
            index: idx,
            id: item.id,
            x: Double(item.bounds.origin.x),
            y: Double(item.bounds.origin.y),
            width: Double(item.bounds.width),
            height: Double(item.bounds.height),
            scale: item.scale,
            main: item.main
        )
    }
}

private func onScreenWindows() -> [[String: Any]] {
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return []
    }

    var results: [[String: Any]] = []
    results.reserveCapacity(list.count)

    for entry in list {
        guard let boundsDict = entry[kCGWindowBounds as String] as? [String: Any] else {
            continue
        }
        let x = (boundsDict["X"] as? NSNumber)?.doubleValue ?? 0.0
        let y = (boundsDict["Y"] as? NSNumber)?.doubleValue ?? 0.0
        let w = (boundsDict["Width"] as? NSNumber)?.doubleValue ?? 0.0
        let h = (boundsDict["Height"] as? NSNumber)?.doubleValue ?? 0.0
        if w <= 0 || h <= 0 {
            continue
        }

        let owner = (entry[kCGWindowOwnerName as String] as? String) ?? ""
        let title = (entry[kCGWindowName as String] as? String) ?? ""
        let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
        let onScreen = (entry[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue ?? true

        results.append([
            "owner": owner,
            "title": title,
            "layer": layer,
            "bounds": [
                "x": x,
                "y": y,
                "w": w,
                "h": h,
            ],
            "on_screen": onScreen,
        ])
    }

    return results
}

private func resizeImageIfNeeded(_ image: CGImage, maxWidth: Int) -> CGImage {
    guard maxWidth > 0, image.width > maxWidth else {
        return image
    }
    let dstWidth = maxWidth
    let dstHeight = max(1, Int(round(Double(image.height) * Double(maxWidth) / Double(image.width))))

    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB() as CGColorSpace? else {
        return image
    }
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue
    guard let ctx = CGContext(
        data: nil,
        width: dstWidth,
        height: dstHeight,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: bitmapInfo
    ) else {
        return image
    }
    ctx.interpolationQuality = .high
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: dstWidth, height: dstHeight))
    return ctx.makeImage() ?? image
}

private func encodeImage(_ image: CGImage, format: String, quality: Double) -> (data: Data, mime: String, format: String)? {
    let mutableData = NSMutableData()
    let isPNG = (format == "png")
    let uti = isPNG ? UTType.png.identifier : UTType.jpeg.identifier

    guard let dest = CGImageDestinationCreateWithData(mutableData, uti as CFString, 1, nil) else {
        return nil
    }
    if isPNG {
        CGImageDestinationAddImage(dest, image, nil)
    } else {
        let clampedQuality = min(max(quality, 0.05), 1.0)
        let options: [CFString: Any] = [
            kCGImageDestinationLossyCompressionQuality: clampedQuality,
        ]
        CGImageDestinationAddImage(dest, image, options as CFDictionary)
    }
    guard CGImageDestinationFinalize(dest) else {
        return nil
    }
    return (
        data: mutableData as Data,
        mime: isPNG ? "image/png" : "image/jpeg",
        format: isPNG ? "png" : "jpeg"
    )
}

private func captureFrame(displaySelector: Int, maxWidth: Int, format: String, quality: Double) -> [String: Any] {
    guard CGPreflightScreenCaptureAccess() else {
        return errorResponse("no_permission", "Screen Recording permission not granted to GhosthandsEyes.app")
    }

    let displays = activeDisplays()
    guard !displays.isEmpty else {
        return errorResponse("no_display", "No active displays found")
    }

    let target: DisplayInfo?
    if displaySelector == 0 {
        target = displays[0]
    } else if let byIndex = displays.first(where: { $0.index == displaySelector }) {
        target = byIndex
    } else if displaySelector > 0, let byID = displays.first(where: { $0.id == CGDirectDisplayID(displaySelector) }) {
        target = byID
    } else {
        target = nil
    }

    guard let chosen = target else {
        return errorResponse("no_display", "Display \(displaySelector) not found")
    }

    let semaphore = DispatchSemaphore(value: 0)
    final class OutcomeBox: @unchecked Sendable {
        private let lock = NSLock()
        private var value: [String: Any] = errorResponse("capture_failed", "Capture timed out")

        func set(_ newValue: [String: Any]) {
            lock.withLock { value = newValue }
        }

        func get() -> [String: Any] {
            lock.withLock { value }
        }
    }
    let box = OutcomeBox()

    Task.detached(priority: .userInitiated) {
        let response: [String: Any]
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let scDisplay = content.displays.first(where: { $0.displayID == chosen.id }) else {
                box.set(errorResponse("no_display", "ScreenCaptureKit could not find display \(chosen.index)"))
                semaphore.signal()
                return
            }

            let filter = SCContentFilter(display: scDisplay, excludingWindows: [])
            let config = SCStreamConfiguration()
            let fullWidth = max(1, Int(round(chosen.width * chosen.scale)))
            let fullHeight = max(1, Int(round(chosen.height * chosen.scale)))
            if maxWidth > 0 && fullWidth > maxWidth {
                config.width = maxWidth
                config.height = max(1, Int(round(Double(fullHeight) * Double(maxWidth) / Double(fullWidth))))
            } else {
                config.width = fullWidth
                config.height = fullHeight
            }
            config.showsCursor = true
            config.scalesToFit = true
            config.pixelFormat = kCVPixelFormatType_32BGRA

            let rawImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
            let finalImage = resizeImageIfNeeded(rawImage, maxWidth: maxWidth)
            guard let encoded = encodeImage(finalImage, format: format, quality: quality) else {
                box.set(errorResponse("capture_failed", "Failed to encode captured frame as \(format)"))
                semaphore.signal()
                return
            }

            response = [
                "ok": true,
                "format": encoded.format,
                "mime": encoded.mime,
                "width": finalImage.width,
                "height": finalImage.height,
                "display_width": chosen.width,
                "display_height": chosen.height,
                "ts": Date().timeIntervalSince1970,
                "data_b64": encoded.data.base64EncodedString(),
            ]
        } catch {
            response = errorResponse("capture_failed", error.localizedDescription)
        }

        box.set(response)
        semaphore.signal()
    }

    let waitResult = semaphore.wait(timeout: .now() + captureTimeoutSeconds)
    if waitResult == .timedOut {
        return errorResponse("capture_failed", "Screen capture timed out after \(Int(captureTimeoutSeconds))s")
    }

    return box.get()
}

private func handleCommand(_ req: [String: Any]) -> [String: Any] {
    guard let cmd = req["cmd"] as? String else {
        return errorResponse("bad_request", "Missing string field 'cmd'")
    }

    switch cmd {
    case "ping":
        return [
            "ok": true,
            "screen_recording": CGPreflightScreenCaptureAccess(),
            "version": appVersion,
            "displays": activeDisplays().count,
        ]

    case "displays":
        return [
            "ok": true,
            "displays": activeDisplays().map { $0.toDict() },
        ]

    case "windows":
        return [
            "ok": true,
            "windows": onScreenWindows(),
        ]

    case "frame":
        let rawFormat = ((req["format"] as? String) ?? "jpeg").lowercased()
        let format: String
        switch rawFormat {
        case "jpeg", "jpg":
            format = "jpeg"
        case "png":
            format = "png"
        default:
            return errorResponse("bad_request", "Unsupported format '\(rawFormat)'; expected 'jpeg' or 'png'")
        }
        let maxWidth = max(0, (req["max_width"] as? NSNumber)?.intValue ?? 0)
        let quality = (req["quality"] as? NSNumber)?.doubleValue ?? 0.78
        let displaySelector = (req["display"] as? NSNumber)?.intValue ?? 0
        return captureFrame(displaySelector: displaySelector, maxWidth: maxWidth, format: format, quality: quality)

    default:
        return errorResponse("bad_request", "Unknown command '\(cmd)'")
    }
}

private func writeAll(fd: Int32, data: Data) -> Bool {
    return data.withUnsafeBytes { rawBuf in
        guard let base = rawBuf.baseAddress else { return true }
        var sent = 0
        let total = rawBuf.count
        while sent < total {
            let n = Darwin.write(fd, base.advanced(by: sent), total - sent)
            if n > 0 {
                sent += n
            } else if n < 0 && errno == EINTR {
                continue
            } else {
                return false
            }
        }
        return true
    }
}

private func handleClient(fd: Int32) {
    defer { Darwin.close(fd) }

    var buffer = Data()
    var readChunk = [UInt8](repeating: 0, count: 4096)

    while true {
        let n = Darwin.read(fd, &readChunk, readChunk.count)
        if n > 0 {
            buffer.append(contentsOf: readChunk.prefix(n))
            while let newlineIdx = buffer.firstIndex(of: 0x0A) {
                let lineData = buffer.prefix(upTo: newlineIdx)
                buffer.removeSubrange(...newlineIdx)

                let trimmed = lineData.filter { $0 != 0x0D }
                if trimmed.isEmpty {
                    continue
                }

                let response: [String: Any]
                if let parsed = try? JSONSerialization.jsonObject(with: Data(trimmed), options: []),
                   let dict = parsed as? [String: Any] {
                    response = handleCommand(dict)
                } else {
                    response = errorResponse("bad_request", "Invalid JSON object")
                }

                if let out = jsonLineData(response) {
                    if !writeAll(fd: fd, data: out) {
                        return
                    }
                }
            }
            if buffer.count > maxRequestLineBytes {
                if let out = jsonLineData(errorResponse("bad_request", "Request line exceeds \(maxRequestLineBytes) bytes")) {
                    _ = writeAll(fd: fd, data: out)
                }
                return
            }
        } else if n < 0 && errno == EINTR {
            continue
        } else {
            return
        }
    }
}

private func ensureSocketParentDirectory(_ socketPath: String) throws {
    let parent = (socketPath as NSString).deletingLastPathComponent
    let fm = FileManager.default
    var isDir: ObjCBool = false
    if fm.fileExists(atPath: parent, isDirectory: &isDir) {
        guard isDir.boolValue else {
            throw NSError(domain: "GhosthandsEyes", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "Socket parent path exists and is not a directory: \(parent)",
            ])
        }
        let defaultParent = (defaultSocketPath() as NSString).deletingLastPathComponent
        if parent == defaultParent {
            Darwin.chmod(parent, 0o700)
        }
        return
    }
    try fm.createDirectory(atPath: parent, withIntermediateDirectories: true, attributes: [
        .posixPermissions: 0o700,
    ])
}

private func createUnixListener(at socketPath: String) throws -> Int32 {
    try ensureSocketParentDirectory(socketPath)

    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(socketPath.utf8)
    let maxSunPath = MemoryLayout.size(ofValue: addr.sun_path)
    guard pathBytes.count < maxSunPath else {
        throw NSError(domain: "GhosthandsEyes", code: 2, userInfo: [
            NSLocalizedDescriptionKey: "Socket path too long (\(pathBytes.count) >= \(maxSunPath)): \(socketPath)",
        ])
    }

    withUnsafeMutableBytes(of: &addr.sun_path) { raw in
        raw.copyBytes(from: pathBytes)
        raw[pathBytes.count] = 0
    }
    addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)

    let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else {
        throw NSError(domain: "GhosthandsEyes", code: Int(errno), userInfo: [
            NSLocalizedDescriptionKey: "socket() failed: \(String(cString: strerror(errno)))",
        ])
    }

    // Remove stale socket file if present.
    _ = Darwin.unlink(socketPath)

    // Set umask to 0177 around bind so the socket is created 0600 with no race window.
    let oldUmask = Darwin.umask(0o177)
    let bindResult = withUnsafePointer(to: &addr) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
            Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    Darwin.umask(oldUmask)

    guard bindResult == 0 else {
        let err = errno
        Darwin.close(fd)
        throw NSError(domain: "GhosthandsEyes", code: Int(err), userInfo: [
            NSLocalizedDescriptionKey: "bind(\(socketPath)) failed: \(String(cString: strerror(err)))",
        ])
    }

    _ = Darwin.chmod(socketPath, 0o600)

    guard Darwin.listen(fd, 16) == 0 else {
        let err = errno
        Darwin.close(fd)
        _ = Darwin.unlink(socketPath)
        throw NSError(domain: "GhosthandsEyes", code: Int(err), userInfo: [
            NSLocalizedDescriptionKey: "listen() failed: \(String(cString: strerror(err)))",
        ])
    }

    return fd
}

// Parse CLI flags.
var socketPath = defaultSocketPath()
var modeSelfTest = false
var modeRequestPermission = false

let args = Array(CommandLine.arguments.dropFirst())
var i = 0
while i < args.count {
    switch args[i] {
    case "--self-test":
        modeSelfTest = true
    case "--request-permission":
        modeRequestPermission = true
    case "--socket":
        i += 1
        guard i < args.count else {
            FileHandle.standardError.write(Data("error: --socket requires a path\n".utf8))
            exit(2)
        }
        socketPath = (args[i] as NSString).expandingTildeInPath
    case "--help", "-h":
        let usage = """
        Usage: GhosthandsEyes [--socket <path>] [--self-test] [--request-permission]
        """
        print(usage)
        exit(0)
    default:
        FileHandle.standardError.write(Data("error: unknown argument: \(args[i])\n".utf8))
        exit(2)
    }
    i += 1
}

if modeSelfTest {
    printJSON([
        "ok": true,
        "screen_recording": CGPreflightScreenCaptureAccess(),
        "displays": activeDisplays().count,
        "version": appVersion,
    ])
    exit(0)
}

if modeRequestPermission {
    let granted = CGRequestScreenCaptureAccess()
    printJSON([
        "ok": true,
        "requested": true,
        "screen_recording": granted,
        "version": appVersion,
    ])
    exit(0)
}

// Daemon mode.
signal(SIGPIPE, SIG_IGN)
signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)

let serverFD: Int32
do {
    serverFD = try createUnixListener(at: socketPath)
} catch {
    FileHandle.standardError.write(Data("GhosthandsEyes startup error: \(error.localizedDescription)\n".utf8))
    exit(1)
}

let shutdownLock = NSLock()
var isShuttingDown = false

func shutdownAndExit() {
    shutdownLock.lock()
    if isShuttingDown {
        shutdownLock.unlock()
        return
    }
    isShuttingDown = true
    shutdownLock.unlock()

    _ = Darwin.close(serverFD)
    _ = Darwin.unlink(socketPath)
    exit(0)
}

let termSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global(qos: .utility))
termSource.setEventHandler { shutdownAndExit() }
termSource.resume()

let intSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .global(qos: .utility))
intSource.setEventHandler { shutdownAndExit() }
intSource.resume()

let clientQueue = DispatchQueue(label: "com.brkd.ghosthands-eyes.clients", attributes: .concurrent)

DispatchQueue.global(qos: .userInitiated).async {
    while true {
        let clientFD = Darwin.accept(serverFD, nil, nil)
        if clientFD >= 0 {
            clientQueue.async {
                handleClient(fd: clientFD)
            }
        } else {
            let err = errno
            if err == EINTR {
                continue
            }
            shutdownLock.lock()
            let exiting = isShuttingDown
            shutdownLock.unlock()
            if exiting || err == EBADF || err == EINVAL {
                break
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
    }
}

dispatchMain()
