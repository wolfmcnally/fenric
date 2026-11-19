// Per-dialog HTTP owner. Foundation and Darwin only; no runtime interpreter.
import Foundation
import Darwin

enum Failure: Error { case refused }
let frameLimit = 131072
let chunkSize = 65536

func require(_ condition: Bool) throws {
    if !condition { throw Failure.refused }
}
func sameUser(_ peer: uid_t) -> Bool { peer == getuid() }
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
func decodeFrame(_ data: Data) throws -> Frame {
    let count = data.count
    try require(count >= 5 && count <= frameLimit)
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
func receive(_ fd: Int32) throws -> Frame {
    let count = integer(try exact(fd, 4), 0)
    try require(count >= 5 && count <= frameLimit)
    return try decodeFrame(exact(fd, count))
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

func validNonce(_ nonce: String) -> Bool {
    nonce.utf8.count == 64 && nonce.utf8.allSatisfy {
        (48...57).contains($0) || (97...102).contains($0)
    }
}
func directControl(_ socketPath: String) throws -> Int32 {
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
    try require(getpeereid(control, &uid, &gid) == 0 && sameUser(uid))
    return control
}
func runDialog(_ control: Int32, _ nonce: String) throws {
    alarm(4)
    try require(validNonce(nonce))
    var uid: uid_t = 0, gid: gid_t = 0
    try require(getpeereid(control, &uid, &gid) == 0 && sameUser(uid))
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
// Only the resident broker installs termination handlers. Workers and direct
// dialogs retain the existing default signal behavior.
var brokerStopping: sig_atomic_t = 0

func ownedEndpoint(_ socketPath: String) throws -> (Int32, Int32, stat) {
    try require(getuid() != 0 && socketPath.hasPrefix("/") && !socketPath.contains("\0"))
    let directory = (socketPath as NSString).deletingLastPathComponent
    let lockPath = directory + "/broker.lock"
    var parent = stat()
    try require(lstat(directory, &parent) == 0 && parent.st_uid == getuid() &&
        parent.st_mode & 0o177777 == 0o40700)
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(socketPath.utf8) + [0]
    try require(bytes.count <= MemoryLayout.size(ofValue: address.sun_path))
    withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
    let lockFD = open(lockPath, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0o600)
    try require(lockFD >= 0)
    var succeeded = false
    defer { if !succeeded { Darwin.close(lockFD) } }
    var lockInfo = stat()
    try require(fstat(lockFD, &lockInfo) == 0 && lockInfo.st_uid == getuid() &&
        lockInfo.st_mode & 0o177777 == 0o100600 && lockInfo.st_nlink == 1 &&
        flock(lockFD, LOCK_EX | LOCK_NB) == 0)
    func lockStillOwned() -> Bool {
        var current = stat(), currentParent = stat()
        return lstat(lockPath, &current) == 0 && current.st_dev == lockInfo.st_dev &&
            current.st_ino == lockInfo.st_ino && current.st_uid == getuid() &&
            current.st_mode & 0o177777 == 0o100600 && current.st_nlink == 1 &&
            lstat(directory, &currentParent) == 0 && currentParent.st_dev == parent.st_dev &&
            currentParent.st_ino == parent.st_ino && currentParent.st_uid == getuid() &&
            currentParent.st_mode & 0o177777 == 0o40700
    }
    var previous = stat()
    if lstat(socketPath, &previous) == 0 {
        try require(previous.st_uid == getuid() && previous.st_mode & 0o177777 == 0o140600)
        let probe = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        try require(probe >= 0)
        defer { Darwin.close(probe) }
        try require(fcntl(probe, F_SETFL, O_NONBLOCK) == 0)
        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(probe, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        let connectionError = errno
        try require(connected == -1 && connectionError == ECONNREFUSED)
        var current = stat()
        try require(lockStillOwned() && lstat(socketPath, &current) == 0 &&
            current.st_dev == previous.st_dev && current.st_ino == previous.st_ino &&
            current.st_uid == getuid() && current.st_mode & 0o177777 == 0o140600)
        try require(unlink(socketPath) == 0)
    } else { try require(errno == ENOENT) }
    try require(lockStillOwned())
    let listener = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
    try require(listener >= 0)
    defer { if !succeeded { Darwin.close(listener) } }
    try require(fcntl(listener, F_SETFD, FD_CLOEXEC) == 0)
    let bound = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.bind(listener, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    try require(bound == 0)
    var endpoint = stat()
    try require(lstat(socketPath, &endpoint) == 0)
    defer {
        if !succeeded {
            var current = stat()
            if lstat(socketPath, &current) == 0 && current.st_dev == endpoint.st_dev &&
                current.st_ino == endpoint.st_ino { unlink(socketPath) }
        }
    }
    try require(chmod(socketPath, 0o600) == 0 && Darwin.listen(listener, 16) == 0)
    var current = stat()
    try require(lockStillOwned() && lstat(socketPath, &current) == 0 &&
        current.st_dev == endpoint.st_dev && current.st_ino == endpoint.st_ino &&
        current.st_uid == getuid() && current.st_mode & 0o177777 == 0o140600)
    succeeded = true
    return (listener, lockFD, endpoint)
}
func residentBroker(_ endpoint: String) throws {
    let (listener, lockFD, identity) = try ownedEndpoint(endpoint)
    defer {
        Darwin.close(listener)
        var current = stat()
        if lstat(endpoint, &current) == 0 && current.st_dev == identity.st_dev &&
            current.st_ino == identity.st_ino { unlink(endpoint) }
        // The stable lock inode is deliberately retained after releasing flock.
        Darwin.close(lockFD)
    }
    signal(SIGTERM) { _ in brokerStopping = 1 }
    signal(SIGINT) { _ in brokerStopping = 1 }
    try broker(listener)
}

func boundedRead(_ fd: Int32, _ count: Int, _ deadline: TimeInterval) throws -> Data {
    var data = Data()
    while data.count < count {
        let remaining = deadline - ProcessInfo.processInfo.systemUptime
        try require(remaining > 0)
        var item = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        try require(poll(&item, 1, Int32(min(remaining * 1000, 1000))) > 0)
        var buffer = [UInt8](repeating: 0, count: count - data.count)
        let read = Darwin.read(fd, &buffer, buffer.count)
        try require(read > 0)
        data.append(contentsOf: buffer.prefix(read))
    }
    return data
}
func broker(_ listener: Int32) throws {
    // A single serial boundary includes admission, spawn accounting, reaping,
    // and quiescence. No in-flight start can cross a successful idle quiesce.
    var workers = Set<pid_t>()
    var quiesced = false
    var length: UInt32 = 4096
    var executableBytes = [CChar](repeating: 0, count: Int(length))
    try require(_NSGetExecutablePath(&executableBytes, &length) == 0)
    let executable = URL(fileURLWithPath: String(cString: executableBytes)).resolvingSymlinksInPath().path
    var identity = stat()
    try require(stat(executable, &identity) == 0 && identity.st_mode & S_IFMT == S_IFREG)
    while brokerStopping == 0 {
        for pid in workers {
            let result = waitpid(pid, nil, WNOHANG)
            if result == pid { workers.remove(pid) }
            else { try require(result == 0) }
        }
        var ready = pollfd(fd: listener, events: Int16(POLLIN), revents: 0)
        let observed = poll(&ready, 1, 100)
        if observed < 0 && errno == EINTR { continue }
        try require(observed >= 0)
        if observed == 0 { continue }
        let client = accept(listener, nil, nil)
        try require(client >= 0)
        do {
            defer { Darwin.close(client) }
            var timeout = timeval(tv_sec: 1, tv_usec: 0)
            setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
            var uid: uid_t = 0, gid: gid_t = 0
            try require(getpeereid(client, &uid, &gid) == 0 && sameUser(uid))
            let deadline = ProcessInfo.processInfo.systemUptime + 1
            let size = integer(try boundedRead(client, 4, deadline), 0)
            try require(size >= 5 && size <= 256)
            let request = try decodeFrame(boundedRead(client, size, deadline))
            try require(request.id == 0 && request.fields.count == 2 && request.fields[0] == Data("1".utf8))
            let nonce = try request.text(1)
            try require(validNonce(nonce) && (30...33).contains(request.tag))
            // Reap again immediately before the quiesce/start decision.
            for pid in workers where waitpid(pid, nil, WNOHANG) == pid { workers.remove(pid) }
            if request.tag == 30 {
                try require(!quiesced && workers.count < 32)
                var current = stat()
                try require(stat(executable, &current) == 0 && current.st_dev == identity.st_dev &&
                    current.st_ino == identity.st_ino && current.st_size == identity.st_size &&
                    current.st_mtimespec.tv_sec == identity.st_mtimespec.tv_sec &&
                    current.st_mtimespec.tv_nsec == identity.st_mtimespec.tv_nsec)
                try sendFrame(client, 34, 0, [Data("1".utf8), Data(nonce.utf8)])
                var actions: posix_spawn_file_actions_t? = nil
                var attributes: posix_spawnattr_t? = nil
                try require(posix_spawn_file_actions_init(&actions) == 0)
                defer { posix_spawn_file_actions_destroy(&actions) }
                try require(posix_spawnattr_init(&attributes) == 0)
                defer { posix_spawnattr_destroy(&attributes) }
                try require(posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT)) == 0 &&
                    posix_spawn_file_actions_adddup2(&actions, client, 3) == 0)
                let arguments = [executable, "--worker", "3", nonce]
                let strings = arguments.map { strdup($0) }
                defer { for value in strings { free(value) } }
                var argv = strings + [nil]
                var pid: pid_t = 0
                let spawned = posix_spawn(&pid, executable, &actions, &attributes, &argv, environ)
                if spawned == 0 { workers.insert(pid) }
                // Failed spawn owns no child, and the accepted descriptor closes.
            } else {
                if request.tag == 32 {
                    try require(workers.isEmpty)
                    quiesced = true
                } else if request.tag == 33 { quiesced = false }
                try sendFrame(client, 35, 0, [Data("1".utf8), Data(nonce.utf8),
                    Data((quiesced ? "1" : "0").utf8), Data(String(workers.count).utf8)])
            }
        } catch { /* Fixed close-only refusal; no request values or diagnostics. */ }
    }
}
func run() throws {
    let args = CommandLine.arguments
    #if FENRIC_TEST_LOOPBACK
    if args.count == 3 && args[1] == "--test-peer-uid" {
        guard let uid = uid_t(args[2]) else { throw Failure.refused }
        try require(sameUser(uid))
        return
    }
    #endif
    if args.count == 3 && args[1] == "--launchd" {
        try residentBroker(args[2])
    } else if args.count == 4 && args[1] == "--worker" {
        try require(args[2] == "3")
        try runDialog(3, args[3])
    } else {
        try require(args.count == 3 && validNonce(args[2]))
        try runDialog(directControl(args[1]), args[2])
    }
}
signal(SIGPIPE, SIG_IGN)
do { try run() } catch { Darwin.exit(1) }
