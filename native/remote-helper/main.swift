// Per-dialog HTTP owner. Foundation and Darwin only; no runtime interpreter.
import Foundation
import Darwin

enum Failure: Error { case refused }
let frameLimit = 131072
let chunkSize = 65536

func require(_ condition: Bool) throws {
    if !condition { throw Failure.refused }
}
func exact(_ fd: Int32, _ count: Int) throws -> Data {
    var output = Data(count: count)
    try output.withUnsafeMutableBytes { bytes in
        var offset = 0
        while offset < count {
            let n = Darwin.read(fd, bytes.baseAddress!.advanced(by: offset), count - offset)
            if n < 0 && errno == EINTR { continue }
            try require(n > 0)
            offset += n
        }
    }
    return output
}
func writeAll(_ fd: Int32, _ data: Data) throws {
    try data.withUnsafeBytes { bytes in
        var offset = 0
        while offset < data.count {
            let n = Darwin.write(fd, bytes.baseAddress!.advanced(by: offset), data.count - offset)
            if n < 0 && errno == EINTR { continue }
            try require(n > 0)
            offset += n
        }
    }
}
func number(_ value: UInt32) -> Data {
    var big = value.bigEndian
    return withUnsafeBytes(of: &big) { Data($0) }
}
func integer(_ data: Data, _ offset: Int) -> Int {
    data.subdata(in: offset ..< offset + 4).reduce(0) { ($0 << 8) | Int($1) }
}
struct Frame {
    let tag: UInt8
    let id: UInt32
    let fields: [Data]
    func text(_ n: Int) throws -> String {
        guard fields.indices.contains(n), let s = String(data: fields[n], encoding: .utf8) else {
            throw Failure.refused
        }
        return s
    }
}
func receive(_ fd: Int32) throws -> Frame {
    let count = integer(try exact(fd, 4), 0)
    try require(count >= 5 && count <= frameLimit)
    let data = try exact(fd, count)
    var fields: [Data] = []
    var offset = 5
    while offset < count {
        try require(count - offset >= 4)
        let size = integer(data, offset)
        offset += 4
        try require(size <= count - offset)
        fields.append(data.subdata(in: offset ..< offset + size))
        offset += size
    }
    return Frame(tag: data[0], id: UInt32(integer(data, 1)), fields: fields)
}
func sendFrame(_ fd: Int32, _ tag: UInt8, _ id: UInt32, _ fields: [Data]) throws {
    var body = Data([tag]) + number(id)
    for field in fields { body += number(UInt32(field.count)); body += field }
    try require(body.count <= frameLimit)
    try writeAll(fd, number(UInt32(body.count)) + body)
}
func ascii(_ value: String) -> Bool { value.utf8.allSatisfy { $0 >= 33 && $0 <= 126 } }
func boolField(_ data: Data) throws -> Bool {
    try require(data == Data("0".utf8) || data == Data("1".utf8))
    return data == Data("1".utf8)
}

// A single reader multiplexes domain replies, independent of slow actions.
final class Pending: @unchecked Sendable {
    let signal = DispatchSemaphore(value: 0)
    var response: Frame?
}
final class Channel: @unchecked Sendable {
    let fd: Int32
    private let lock = NSLock()
    private let writer = NSLock()
    private var next: UInt32 = 0
    private var pending: [UInt32: Pending] = [:]
    init(_ fd: Int32) { self.fd = fd }
    func start() {
        Thread.detachNewThread { [self] in
            do {
                while true {
                    let frame = try receive(fd)
                    lock.lock()
                    let waiter = pending.removeValue(forKey: frame.id)
                    lock.unlock()
                    try require(waiter != nil && (20...22).contains(frame.tag))
                    waiter!.response = frame
                    waiter!.signal.signal()
                }
            } catch { Darwin.exit(1) } // EOF revokes the listener and every in-flight socket.
        }
    }
    func call(_ tag: UInt8, _ fields: [Data] = []) throws -> Frame {
        let waiter = Pending()
        lock.lock()
        next &+= 1
        let id = next
        pending[id] = waiter
        lock.unlock()
        writer.lock()
        do { try sendFrame(fd, tag, id, fields) }
        catch { writer.unlock(); Darwin.exit(1) }
        writer.unlock()
        // Existing sinks have a 30-second bound; control calls stay independent.
        if waiter.signal.wait(timeout: .now() + (tag == 11 ? 35 : 2)) != .success {
            Darwin.exit(1)
        }
        guard let response = waiter.response, response.tag == tag + 10 else { Darwin.exit(1) }
        return response
    }
    func eligible() throws -> Bool {
        let result = try call(12)
        try require(result.fields.count == 1)
        return try boolField(result.fields[0])
    }
}

struct Resource {
    let kind: String
    var data: Data
}
let kinds: [String: String] = [
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8",
    "json": "application/json; charset=utf-8", "svg": "image/svg+xml; charset=utf-8",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "woff": "font/woff", "woff2": "font/woff2",
    "wav": "audio/wav", "mp4": "video/mp4", "webm": "video/webm",
]
let media = Set(["audio/wav", "video/mp4", "video/webm"])
func member(_ name: String) -> Bool {
    !name.isEmpty && name.utf8.count <= 1024 &&
    !name.contains(where: { "\\\0?#".contains($0) }) &&
    name.split(separator: "/", omittingEmptySubsequences: false).allSatisfy {
        !$0.isEmpty && $0 != "." && $0 != ".."
    } && kinds[(name as NSString).pathExtension.lowercased()] != nil
}

struct Request {
    let method: String
    let target: String
    let headers: [String: [String]]
    func values(_ name: String) -> [String] { headers[name.lowercased()] ?? [] }
}
func request(_ fd: Int32) throws -> Request {
    var data = Data()
    while !data.suffix(4).elementsEqual([13, 10, 13, 10]) {
        try require(data.count < 10300)
        data += try exact(fd, 1)
    }
    guard let text = String(data: data, encoding: .utf8) else { throw Failure.refused }
    let lines = text.components(separatedBy: "\r\n")
    try require(lines[0].utf8.count <= 2048)
    let first = lines[0].split(separator: " ", omittingEmptySubsequences: false)
    try require(first.count == 3 && (first[2] == "HTTP/1.1" || first[2] == "HTTP/1.0"))
    var headers: [String: [String]] = [:]
    var size = 0
    for line in lines.dropFirst() where !line.isEmpty {
        guard let colon = line.firstIndex(of: ":") else { throw Failure.refused }
        let key = String(line[..<colon])
        let value = String(line[line.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
        try require(!key.isEmpty && key.utf8.allSatisfy {
            (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45
        } && !value.contains(where: { $0.asciiValue.map { $0 < 32 || $0 == 127 } ?? false }))
        size += key.utf8.count + value.utf8.count
        try require(size <= 8192)
        headers[key.lowercased(), default: []].append(value)
    }
    return Request(method: String(first[0]), target: String(first[1]), headers: headers)
}

final class Server: @unchecked Sendable {
    let channel: Channel
    let authority: String
    let pagePath: String
    let filesPath: String
    let policy: String
    let page: Data
    let resources: [Data: Resource]
    let slots = DispatchSemaphore(value: 16)
    init(_ channel: Channel, _ authority: String, _ pagePath: String, _ filesPath: String,
         _ policy: String, _ page: Data, _ resources: [Data: Resource]) {
        self.channel = channel; self.authority = authority; self.pagePath = pagePath
        self.filesPath = filesPath; self.policy = policy; self.page = page; self.resources = resources
    }
    func allowed(_ req: Request) -> Bool {
        guard req.values("Host") == [authority], req.values("Transfer-Encoding").isEmpty,
              ["X-Forwarded-Host", "X-Forwarded-Proto", "Tailscale-User-Login",
               "Tailscale-Funnel-Request"].allSatisfy({ req.values($0).isEmpty }) else { return false }
        let markers = req.values("Fenric-Request")
        if !markers.isEmpty {
            guard markers.count == 1, let id = UUID(uuidString: markers[0]),
                  id.uuidString.lowercased() == markers[0],
                  markers[0].split(separator: "-")[2].first == "4",
                  ["8", "9", "a", "b"].contains(String(markers[0].split(separator: "-")[3].first!))
            else { return false }
        }
        return req.method != "POST" || (markers.count == 1 &&
            req.values("Origin") == ["http://" + authority] &&
            req.values("Content-Type") == ["application/json"])
    }
    func state(_ frame: Frame, _ offset: Int = 0) throws -> Data {
        try require(frame.fields.count == offset + 4)
        let touched = try boolField(frame.fields[offset])
        let elsewhere = try boolField(frame.fields[offset + 3])
        let status = try frame.text(offset + 2)
        try require(["", "ok", "error", "cancelled", "unavailable"].contains(status))
        let remaining = try frame.text(offset + 1)
        var value: [String: Any] = ["touched": touched, "settled_elsewhere": elsewhere,
                                    "status": status.isEmpty ? NSNull() : status]
        if remaining.isEmpty { value["remaining"] = NSNull() }
        else {
            guard let number = Double(remaining), number.isFinite, number >= 0 else {
                throw Failure.refused
            }
            value["remaining"] = number
        }
        return try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    }
    func reply(_ fd: Int32, _ code: Int, _ body: Data,
               _ kind: String = "application/json", head: Bool = false,
               resource: Bool = false, ranges: Bool = false, contentRange: String? = nil) throws {
        var headers = "HTTP/1.1 \(code) Response\r\nContent-Type: \(kind)\r\nContent-Length: \(body.count)\r\n"
        headers += "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
        headers += "X-Content-Type-Options: nosniff\r\nConnection: close\r\n"
        if resource { headers += "Content-Security-Policy: \(policy)\r\nAccess-Control-Allow-Origin: null\r\n" }
        if ranges { headers += "Accept-Ranges: bytes\r\n" }
        if let range = contentRange { headers += "Content-Range: \(range)\r\n" }
        if !resource && !head {
            try writeAll(fd, Data((headers + "\r\n").utf8) + body)
            return
        }
        try writeAll(fd, Data((headers + "\r\n").utf8))
        if head { return }
        for start in stride(from: 0, to: body.count, by: chunkSize) {
            if try resource && !channel.eligible() { return }
            try writeAll(fd, body.subdata(in: start ..< min(body.count, start + chunkSize)))
        }
    }
    func handle(_ fd: Int32) {
        defer { Darwin.close(fd); slots.signal() }
        do {
            let req = try request(fd)
            guard allowed(req) else { throw Failure.refused }
            if req.method == "POST" { try require(req.target == pagePath + "/action") }
            var actionBody = Data()
            if req.method == "POST" {
                let lengths = req.values("Content-Length")
                try require(lengths.count == 1 && !lengths[0].isEmpty &&
                    lengths[0].utf8.allSatisfy { (48...57).contains($0) })
                guard let length = Int(lengths[0]), length > 0 && length <= chunkSize else {
                    throw Failure.refused
                }
                actionBody = try exact(fd, length)
            }
            let marker = Data((req.values("Fenric-Request").first ?? "").utf8)
            if req.method == "POST" && req.target == pagePath + "/action" {
                let response = try channel.call(11, [marker, actionBody])
                try require(response.fields.count == 5 && boolField(response.fields[0]))
                try reply(fd, 200, state(response, 1))
            } else if req.method == "GET" && (req.target == pagePath || req.target == pagePath + "/state") {
                let response = try channel.call(10, [marker])
                let stateData = try state(response)
                if try req.target == pagePath && response.text(2).isEmpty {
                    try reply(fd, 200, page, "text/html; charset=utf-8")
                } else { try reply(fd, 200, stateData) }
            } else if (req.method == "GET" || req.method == "HEAD") && !filesPath.isEmpty {
                let target = String(req.target.split(separator: "?", maxSplits: 1,
                    omittingEmptySubsequences: false)[0])
                try require(target.hasPrefix(filesPath) && channel.eligible())
                guard let name = String(target.dropFirst(filesPath.count)).removingPercentEncoding,
                      member(name), let item = resources[Data(name.utf8)] else { throw Failure.refused }
                let size = item.data.count
                let isMedia = media.contains(item.kind)
                let ranges = req.values("Range")
                if req.method == "GET" && isMedia && !ranges.isEmpty &&
                    req.values("If-Range").isEmpty && ranges.allSatisfy({
                        $0.components(separatedBy: "=")[0].lowercased() == "bytes" && !$0.contains(",")
                    }) {
                    if ranges.count == 1, let bounds = byteRange(ranges[0], size) {
                        try reply(fd, 206, item.data.subdata(in: bounds), item.kind, resource: true,
                            ranges: true, contentRange: "bytes \(bounds.lowerBound)-\(bounds.upperBound - 1)/\(size)")
                    } else {
                        try reply(fd, 416, Data(), item.kind, resource: true, ranges: true,
                            contentRange: "bytes */\(size)")
                    }
                } else {
                    try reply(fd, 200, item.data, item.kind, head: req.method == "HEAD",
                        resource: true, ranges: isMedia)
                }
            } else { throw Failure.refused }
        } catch { try? reply(fd, 403, Data("{\"error\":\"refused\"}".utf8)) }
    }
}
func byteRange(_ value: String, _ size: Int) -> Range<Int>? {
    guard value.utf8.count <= 128, let equal = value.firstIndex(of: "=") else { return nil }
    let raw = value[value.index(after: equal)...]
    let parts = raw.split(separator: "-", omittingEmptySubsequences: false)
    guard parts.count == 2, parts.allSatisfy({ $0.utf8.allSatisfy { (48...57).contains($0) } }),
          !(parts[0].isEmpty && parts[1].isEmpty), size > 0 else { return nil }
    // Decimal values larger than Int.max still have well-defined clamping semantics.
    func bounded(_ text: Substring) -> Int {
        text.utf8.reduce(0) { value, digit in
            let next = Int(digit - 48)
            return value > (Int.max - next) / 10 ? Int.max : value * 10 + next
        }
    }
    let start: Int
    let end: Int
    if parts[0].isEmpty {
        let count = bounded(parts[1])
        guard count > 0 else { return nil }
        start = max(0, size - count); end = size - 1
    } else {
        start = bounded(parts[0]); end = parts[1].isEmpty ? size - 1 : bounded(parts[1])
    }
    guard start < size && end >= start else { return nil }
    return start ..< min(end, size - 1) + 1
}

func run() throws {
    alarm(4) // Independent absolute setup lifetime, including partial control frames.
    try require(CommandLine.arguments.count == 3)
    let socketPath = CommandLine.arguments[1]
    let nonce = CommandLine.arguments[2]
    try require(nonce.utf8.count == 64 && nonce.utf8.allSatisfy {
        (48...57).contains($0) || (97...102).contains($0)
    })
    var directoryInfo = stat(), socketInfo = stat()
    let directory = (socketPath as NSString).deletingLastPathComponent
    try require(lstat(directory, &directoryInfo) == 0 && directoryInfo.st_uid == getuid() &&
        directoryInfo.st_mode & 0o177777 == 0o40700 && lstat(socketPath, &socketInfo) == 0 &&
        socketInfo.st_uid == getuid() && socketInfo.st_mode & 0o177777 == 0o140600)
    let control = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
    try require(control >= 0)
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(socketPath.utf8) + [0]
    try require(bytes.count <= MemoryLayout.size(ofValue: address.sun_path))
    withUnsafeMutableBytes(of: &address.sun_path) { buffer in buffer.copyBytes(from: bytes) }
    let connected = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.connect(control, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    try require(connected == 0)
    var uid: uid_t = 0, gid: gid_t = 0
    try require(getpeereid(control, &uid, &gid) == 0 && uid == getuid())
    var setupTimeout = timeval(tv_sec: 4, tv_usec: 0)
    setsockopt(control, SOL_SOCKET, SO_RCVTIMEO, &setupTimeout, socklen_t(MemoryLayout<timeval>.size))
    let listener = Darwin.socket(AF_INET, SOCK_STREAM, 0)
    try require(listener >= 0)
    var incoming = sockaddr_in()
    incoming.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    incoming.sin_family = sa_family_t(AF_INET)
    #if FENRIC_TEST_LOOPBACK
    incoming.sin_addr.s_addr = inet_addr("127.0.0.1")
    #else
    incoming.sin_addr.s_addr = INADDR_ANY
    #endif
    let bound = withUnsafePointer(to: &incoming) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.bind(listener, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    try require(bound == 0 && Darwin.listen(listener, 16) == 0)
    var assigned = sockaddr_in()
    var addressSize = socklen_t(MemoryLayout<sockaddr_in>.size)
    let observed = withUnsafeMutablePointer(to: &assigned) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(listener, $0, &addressSize) }
    }
    try require(observed == 0)
    let boundHost = assigned.sin_addr.s_addr == inet_addr("127.0.0.1") ? "127.0.0.1" : "0.0.0.0"
    try sendFrame(control, 1, 0, ["1", nonce, String(UInt16(bigEndian: assigned.sin_port)), boundHost].map { Data($0.utf8) })
    let config = try receive(control)
    try require(config.tag == 2 && config.id == 0 && config.fields.count == 4)
    let authority = try config.text(0), pagePath = try config.text(1)
    let filesPath = try config.text(2), policy = try config.text(3)
    try require(ascii(authority) && ascii(pagePath) && (filesPath.isEmpty || ascii(filesPath)))
    // Only Python-authored immutable metadata; still reject header injection.
    try require(!policy.contains("\r") && !policy.contains("\n") && authority.utf8.count <= 260 &&
        pagePath.hasPrefix("/") && !pagePath.dropFirst().contains("/"))
    // Swift String equality folds canonical Unicode equivalents. Manifest names
    // are exact UTF-8 members, so custody and lookup keys must remain bytes.
    var page = Data(), resources: [Data: Resource] = [:]
    var current: Data? = nil
    var total = 0, mediaCount = 0, mediaNameBytes = 0
    while true {
        let frame = try receive(control)
        try require(frame.id == 0)
        if frame.tag == 6 {
            try require(frame.fields.isEmpty)
            break
        } else if frame.tag == 3 {
            try require(current == nil && resources.isEmpty && frame.fields.count == 1 &&
                frame.fields[0].count <= chunkSize)
            page += frame.fields[0] // No invented outer-document size/type restriction.
        } else if frame.tag == 4 {
            try require(frame.fields.count == 2 && resources.count < 4096 && !filesPath.isEmpty)
            let name = try frame.text(0), kind = try frame.text(1)
            let key = Data(name.utf8)
            try require(member(name) && resources[key] == nil &&
                kinds[(name as NSString).pathExtension.lowercased()] == kind)
            if media.contains(kind) {
                mediaCount += 1
                let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")
                mediaNameBytes += name.addingPercentEncoding(withAllowedCharacters: allowed)!.utf8.count
                try require(mediaCount <= 8 && mediaNameBytes <= 1024)
            }
            resources[key] = Resource(kind: kind, data: Data()); current = key
        } else if frame.tag == 5 {
            guard let name = current else { throw Failure.refused }
            try require(frame.fields.count == 1 && frame.fields[0].count <= chunkSize)
            total += frame.fields[0].count
            let limit = resources[name]!.kind.hasPrefix("video/") ? 64 * 1024 * 1024 : 16 * 1024 * 1024
            try require(total <= 128 * 1024 * 1024 && resources[name]!.data.count + frame.fields[0].count <= limit)
            resources[name]!.data += frame.fields[0]
        } else { throw Failure.refused }
    }
    let channel = Channel(control)
    let server = Server(channel, authority, pagePath, filesPath, policy, page, resources)
    setupTimeout = timeval(tv_sec: 0, tv_usec: 0)
    setsockopt(control, SOL_SOCKET, SO_RCVTIMEO, &setupTimeout, socklen_t(MemoryLayout<timeval>.size))
    try sendFrame(control, 7, 0, [])
    alarm(0)
    channel.start()
    while true {
        let fd = Darwin.accept(listener, nil, nil)
        if fd < 0 && errno == EINTR { continue }
        try require(fd >= 0)
        guard server.slots.wait(timeout: .now()) == .success else { Darwin.close(fd); continue }
        var timeout = timeval(tv_sec: 2, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        Thread.detachNewThread { server.handle(fd) }
    }
}
signal(SIGPIPE, SIG_IGN)
do { try run() } catch { Darwin.exit(1) }
