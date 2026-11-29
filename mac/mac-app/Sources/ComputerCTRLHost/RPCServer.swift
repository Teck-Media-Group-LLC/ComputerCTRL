import Darwin
import Foundation
import Security

typealias JSONObject = [String: Any]

struct RPCFailure: Error {
    let code: String
    let message: String
    let detail: JSONObject?

    init(_ code: String, _ message: String, detail: JSONObject? = nil) {
        self.code = code
        self.message = message
        self.detail = detail
    }
}

final class RPCServer {
    static let protocolVersion = 1
    static let maximumResponseBytes = 8 * 1_024 * 1_024

    let stateDirectory: URL
    let socketURL: URL
    let handshakeURL: URL
    let lockURL: URL
    let token: String

    private let handler: (JSONObject) throws -> JSONObject
    private let acceptQueue = DispatchQueue(label: "com.teckmediagroup.computerctrl.rpc.accept")
    private let clientQueue = DispatchQueue(
        label: "com.teckmediagroup.computerctrl.rpc.clients",
        attributes: .concurrent
    )
    private let handlerQueue = DispatchQueue(label: "com.teckmediagroup.computerctrl.rpc.handler")
    private let clientSlots: DispatchSemaphore
    private let lifecycleLock = NSLock()
    private let metricsLock = NSLock()
    private var activeClients: Set<Int32> = []
    private var socketFD: Int32 = -1
    private var lockFD: Int32 = -1
    private var running = false
    private let metricsStartedAt = Date()
    private var acceptedConnections = 0
    private var rejectedConnections = 0
    private var peakClients = 0
    private var requests = 0
    private var successfulRequests = 0
    private var failedRequests = 0
    private var timedOutRequests = 0
    private var requestLatencyEWMA = 0.0
    private var handlerLatencyEWMA = 0.0
    private var handlerSamples = 0
    private var lastFailureCode: String?

    init(
        stateDirectory override: URL? = nil,
        maxConcurrentClients: Int = 32,
        handler: @escaping (JSONObject) throws -> JSONObject
    ) throws {
        self.handler = handler
        clientSlots = DispatchSemaphore(value: max(1, min(128, maxConcurrentClients)))
        if let override {
            stateDirectory = override.standardizedFileURL
        } else {
            let appSupport = try FileManager.default.url(
                for: .applicationSupportDirectory,
                in: .userDomainMask,
                appropriateFor: nil,
                create: true
            )
            stateDirectory = appSupport.appendingPathComponent("ComputerCTRL", isDirectory: true)
        }
        socketURL = stateDirectory.appendingPathComponent("host.sock")
        handshakeURL = stateDirectory.appendingPathComponent("broker.json")
        lockURL = stateDirectory.appendingPathComponent("host.lock")
        token = try RPCServer.randomToken()
    }

    func start(appVersion: String) throws {
        guard !running else { return }
        try FileManager.default.createDirectory(
            at: stateDirectory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        _ = chmod(stateDirectory.path, 0o700)
        try acquireHostLock()
        var successfullyStarted = false
        defer {
            if !successfullyStarted { releaseHostLock() }
        }
        try? FileManager.default.removeItem(at: socketURL)
        try? FileManager.default.removeItem(at: handshakeURL)

        let pathBytes = Array(socketURL.path.utf8) + [0]
        var address = sockaddr_un()
        guard pathBytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            throw RPCFailure("SOCKET_PATH_TOO_LONG", "The ComputerCTRL application-support path is too long for a Unix socket.")
        }
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        withUnsafeMutableBytes(of: &address.sun_path) { bytes in
            bytes.initializeMemory(as: UInt8.self, repeating: 0)
            bytes.copyBytes(from: pathBytes)
        }

        let descriptor = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else {
            throw RPCFailure("SOCKET_CREATE_FAILED", String(cString: strerror(errno)))
        }
        socketFD = descriptor
        let bindResult = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(descriptor, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindResult == 0 else {
            let reason = String(cString: strerror(errno))
            Darwin.close(descriptor)
            socketFD = -1
            throw RPCFailure("SOCKET_BIND_FAILED", reason)
        }
        _ = chmod(socketURL.path, 0o600)
        guard Darwin.listen(descriptor, 16) == 0 else {
            let reason = String(cString: strerror(errno))
            Darwin.close(descriptor)
            socketFD = -1
            throw RPCFailure("SOCKET_LISTEN_FAILED", reason)
        }

        let handshake: JSONObject = [
            "version": RPCServer.protocolVersion,
            "pid": ProcessInfo.processInfo.processIdentifier,
            "startedAt": Int(Date().timeIntervalSince1970 * 1_000),
            "socketPath": socketURL.path,
            "token": token,
            "appVersion": appVersion,
            "bundleIdentifier": Bundle.main.bundleIdentifier ?? "com.teckmediagroup.computerctrl",
        ]
        let data = try JSONSerialization.data(withJSONObject: handshake, options: [.prettyPrinted, .sortedKeys])
        try data.write(to: handshakeURL, options: .atomic)
        _ = chmod(handshakeURL.path, 0o600)

        lifecycleLock.lock()
        running = true
        lifecycleLock.unlock()
        acceptQueue.async { [weak self] in self?.acceptLoop() }
        successfullyStarted = true
    }

    func stop() {
        lifecycleLock.lock()
        running = false
        let listener = socketFD
        socketFD = -1
        let clients = Array(activeClients)
        lifecycleLock.unlock()
        if listener >= 0 {
            Darwin.shutdown(listener, SHUT_RDWR)
            Darwin.close(listener)
        }
        for client in clients { Darwin.shutdown(client, SHUT_RDWR) }
        try? FileManager.default.removeItem(at: socketURL)
        try? FileManager.default.removeItem(at: handshakeURL)
        releaseHostLock()
    }

    func metricsSummary() -> JSONObject {
        lifecycleLock.lock()
        let active = activeClients.count
        let isRunning = running
        lifecycleLock.unlock()
        metricsLock.lock(); defer { metricsLock.unlock() }
        return [
            "running": isRunning,
            "activeClients": active,
            "peakClients": peakClients,
            "acceptedConnections": acceptedConnections,
            "rejectedConnections": rejectedConnections,
            "requests": requests,
            "successes": successfulRequests,
            "failures": failedRequests,
            "timeouts": timedOutRequests,
            "requestLatencyEWMA": Int(requestLatencyEWMA.rounded()),
            "handlerLatencyEWMA": Int(handlerLatencyEWMA.rounded()),
            "uptimeSeconds": Int(Date().timeIntervalSince(metricsStartedAt)),
            "lastFailureCode": lastFailureCode ?? NSNull(),
            "contentStored": false,
        ]
    }

    private func acquireHostLock() throws {
        func create() -> Int32 {
            Darwin.open(lockURL.path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0o600)
        }
        var descriptor = create()
        if descriptor < 0, errno == EEXIST {
            var ownerAlive = false
            if let text = try? String(contentsOf: lockURL, encoding: .utf8),
               let pid = Int32(text.trimmingCharacters(in: .whitespacesAndNewlines)),
               pid > 1 {
                ownerAlive = Darwin.kill(pid, 0) == 0 || errno == EPERM
            }
            if ownerAlive {
                throw RPCFailure("HOST_ALREADY_RUNNING", "Another ComputerCTRL.app instance is already running.")
            }
            try? FileManager.default.removeItem(at: lockURL)
            descriptor = create()
        }
        guard descriptor >= 0 else {
            throw RPCFailure("HOST_LOCK_FAILED", String(cString: strerror(errno)))
        }
        lockFD = descriptor
        _ = chmod(lockURL.path, 0o600)
        let pid = "\(ProcessInfo.processInfo.processIdentifier)\n"
        let bytes = Array(pid.utf8)
        _ = bytes.withUnsafeBytes { raw in
            Darwin.write(descriptor, raw.baseAddress, raw.count)
        }
        _ = Darwin.fsync(descriptor)
    }

    private func releaseHostLock() {
        if lockFD >= 0 {
            Darwin.close(lockFD)
            lockFD = -1
        }
        try? FileManager.default.removeItem(at: lockURL)
    }

    private func acceptLoop() {
        while isRunning() {
            lifecycleLock.lock()
            let listener = socketFD
            lifecycleLock.unlock()
            guard listener >= 0 else { return }
            let client = Darwin.accept(listener, nil, nil)
            if client < 0 {
                if !isRunning() { return }
                if errno == EINTR { continue }
                continue
            }
            recordAcceptedConnection()
            configureClientSocket(client)
            guard clientSlots.wait(timeout: .now()) == .success else {
                recordRejectedConnection()
                try? writeResponse(
                    client,
                    request: nil,
                    ok: false,
                    failure: RPCFailure(
                        "HOST_BUSY",
                        "ComputerCTRL is handling the maximum number of local clients; retry shortly."
                    )
                )
                Darwin.close(client)
                continue
            }
            lifecycleLock.lock()
            guard running else {
                lifecycleLock.unlock()
                Darwin.close(client)
                clientSlots.signal()
                return
            }
            activeClients.insert(client)
            let activeCount = activeClients.count
            lifecycleLock.unlock()
            recordActiveClients(activeCount)
            clientQueue.async { [weak self] in
                guard let self else {
                    Darwin.close(client)
                    return
                }
                autoreleasepool { self.handleClient(client) }
                self.lifecycleLock.lock()
                self.activeClients.remove(client)
                self.lifecycleLock.unlock()
                Darwin.close(client)
                self.clientSlots.signal()
            }
        }
    }

    private func isRunning() -> Bool {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        return running
    }

    private func configureClientSocket(_ client: Int32) {
        var enabled: Int32 = 1
        _ = setsockopt(
            client, SOL_SOCKET, SO_NOSIGPIPE,
            &enabled, socklen_t(MemoryLayout.size(ofValue: enabled))
        )
        var timeout = timeval(tv_sec: 5, tv_usec: 0)
        _ = setsockopt(
            client, SOL_SOCKET, SO_RCVTIMEO,
            &timeout, socklen_t(MemoryLayout.size(ofValue: timeout))
        )
        _ = setsockopt(
            client, SOL_SOCKET, SO_SNDTIMEO,
            &timeout, socklen_t(MemoryLayout.size(ofValue: timeout))
        )
    }

    private func handleClient(_ client: Int32) {
        let requestStarted = Date()
        var parsedRequest: JSONObject?
        var succeeded = false
        var failureCode: String?
        var handlerLatencyMs: Double?
        defer {
            recordRequest(
                success: succeeded,
                failureCode: failureCode,
                requestLatencyMs: Date().timeIntervalSince(requestStarted) * 1_000,
                handlerLatencyMs: handlerLatencyMs
            )
        }
        do {
            let data = try readLine(client, limit: 1_048_576)
            let decoded: Any
            do {
                decoded = try JSONSerialization.jsonObject(with: data)
            } catch {
                throw RPCFailure("INVALID_REQUEST", "RPC request must contain valid JSON.")
            }
            guard var request = decoded as? JSONObject else {
                throw RPCFailure("INVALID_REQUEST", "RPC request must be a JSON object.")
            }
            parsedRequest = request
            guard (try? intParameter(request, "version")) == RPCServer.protocolVersion else {
                throw RPCFailure("PROTOCOL_MISMATCH", "Unsupported ComputerCTRL host protocol version.")
            }
            guard let suppliedToken = request["token"] as? String,
                  constantTimeEquals(suppliedToken, token) else {
                throw RPCFailure("AUTHENTICATION_FAILED", "Invalid ComputerCTRL host token.")
            }
            let actualClientPID = try peerPID(for: client)
            if request["clientPid"] != nil {
                guard let claimedClientPID = try? intParameter(request, "clientPid"),
                      isVerifiedClientPID(pid_t(claimedClientPID), forPeer: actualClientPID) else {
                    throw RPCFailure(
                        "CLIENT_PID_MISMATCH",
                        "ComputerCTRL rejected a clientPid that is neither the Unix-socket peer nor its verified parent."
                    )
                }
            } else {
                request["clientPid"] = Int(actualClientPID)
            }
            parsedRequest = request
            if let requestID = request["requestId"] {
                guard let value = requestID as? String,
                      !value.isEmpty, value.count <= 128,
                      value.rangeOfCharacter(from: .controlCharacters) == nil else {
                    throw RPCFailure("INVALID_REQUEST", "requestId must be a short printable string.")
                }
            }
            let handlerStarted = Date()
            let result: JSONObject
            do {
                result = try handlerQueue.sync { try handler(request) }
            } catch {
                handlerLatencyMs = Date().timeIntervalSince(handlerStarted) * 1_000
                throw error
            }
            handlerLatencyMs = Date().timeIntervalSince(handlerStarted) * 1_000
            try writeResponse(client, request: request, ok: true, result: result)
            succeeded = true
        } catch let failure as RPCFailure {
            failureCode = failure.code
            try? writeResponse(client, request: parsedRequest, ok: false, failure: failure)
        } catch {
            let failure = RPCFailure("INTERNAL_ERROR", "ComputerCTRL host failed safely.")
            failureCode = failure.code
            try? writeResponse(client, request: parsedRequest, ok: false, failure: failure)
        }
    }

    private func peerPID(for descriptor: Int32) throws -> pid_t {
        var peer: pid_t = 0
        var length = socklen_t(MemoryLayout.size(ofValue: peer))
        guard getsockopt(descriptor, SOL_LOCAL, LOCAL_PEERPID, &peer, &length) == 0,
              length == MemoryLayout.size(ofValue: peer), peer > 1 else {
            throw RPCFailure(
                "PEER_CREDENTIALS_UNAVAILABLE",
                "ComputerCTRL could not verify the local client's process identity."
            )
        }
        return peer
    }

    private func isVerifiedClientPID(_ claimed: pid_t, forPeer peer: pid_t) -> Bool {
        guard claimed > 1 else { return false }
        if claimed == peer { return true }
        var info = proc_bsdinfo()
        let expectedSize = Int32(MemoryLayout.size(ofValue: info))
        let receivedSize = proc_pidinfo(
            peer,
            PROC_PIDTBSDINFO,
            0,
            &info,
            expectedSize
        )
        return receivedSize == expectedSize && info.pbi_ppid == UInt32(claimed)
    }

    private func recordAcceptedConnection() {
        metricsLock.lock()
        acceptedConnections += 1
        metricsLock.unlock()
    }

    private func recordRejectedConnection() {
        metricsLock.lock()
        rejectedConnections += 1
        metricsLock.unlock()
    }

    private func recordActiveClients(_ count: Int) {
        metricsLock.lock()
        peakClients = max(peakClients, count)
        metricsLock.unlock()
    }

    private func recordRequest(
        success: Bool,
        failureCode: String?,
        requestLatencyMs: Double,
        handlerLatencyMs: Double?
    ) {
        metricsLock.lock(); defer { metricsLock.unlock() }
        requests += 1
        if success { successfulRequests += 1 }
        else {
            failedRequests += 1
            lastFailureCode = failureCode.map { String($0.prefix(80)) }
            if failureCode == "REQUEST_TIMEOUT" { timedOutRequests += 1 }
        }
        let boundedRequest = max(0, min(300_000, requestLatencyMs))
        requestLatencyEWMA = requests == 1
            ? boundedRequest
            : requestLatencyEWMA * 0.8 + boundedRequest * 0.2
        if let handlerLatencyMs {
            handlerSamples += 1
            let boundedHandler = max(0, min(300_000, handlerLatencyMs))
            handlerLatencyEWMA = handlerSamples == 1
                ? boundedHandler
                : handlerLatencyEWMA * 0.8 + boundedHandler * 0.2
        }
    }

    private func readLine(_ descriptor: Int32, limit: Int) throws -> Data {
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 8_192)
        var terminated = false
        while data.count < limit {
            let count = Darwin.read(descriptor, &buffer, buffer.count)
            if count == 0 { break }
            if count < 0 {
                if errno == EINTR { continue }
                if errno == EAGAIN || errno == EWOULDBLOCK {
                    throw RPCFailure("REQUEST_TIMEOUT", "ComputerCTRL host timed out waiting for a complete request.")
                }
                throw RPCFailure("SOCKET_READ_FAILED", String(cString: strerror(errno)))
            }
            if let newline = buffer[..<count].firstIndex(of: 10) {
                data.append(contentsOf: buffer[..<newline])
                terminated = true
                break
            }
            data.append(contentsOf: buffer[..<count])
        }
        guard !data.isEmpty else {
            throw RPCFailure("EMPTY_REQUEST", "ComputerCTRL host received an empty request.")
        }
        guard terminated else {
            throw RPCFailure("UNTERMINATED_REQUEST", "ComputerCTRL host requests must end with a newline.")
        }
        guard data.count < limit else {
            throw RPCFailure("REQUEST_TOO_LARGE", "ComputerCTRL host request exceeded 1 MiB.")
        }
        return data
    }

    private func writeResponse(
        _ descriptor: Int32,
        request: JSONObject?,
        ok: Bool,
        result: JSONObject? = nil,
        failure: RPCFailure? = nil
    ) throws {
        var response: JSONObject = [
            "version": RPCServer.protocolVersion,
            "ok": ok,
        ]
        if let requestID = request?["requestId"] {
            response["requestId"] = requestID
        }
        if let result { response["result"] = result }
        if let failure {
            var error: JSONObject = ["code": failure.code, "message": failure.message]
            if let detail = failure.detail { error["detail"] = detail }
            response["error"] = error
        }
        var data = try JSONSerialization.data(withJSONObject: response, options: [.sortedKeys])
        if data.count + 1 > RPCServer.maximumResponseBytes {
            guard ok else {
                var fallback: JSONObject = [
                    "version": RPCServer.protocolVersion,
                    "ok": false,
                    "error": [
                        "code": failure?.code ?? "RESPONSE_TOO_LARGE",
                        "message": String((failure?.message ?? "ComputerCTRL response exceeded 8 MiB.").prefix(1_000)),
                    ],
                ]
                if let requestID = request?["requestId"] { fallback["requestId"] = requestID }
                data = try JSONSerialization.data(withJSONObject: fallback, options: [.sortedKeys])
                guard data.count + 1 <= RPCServer.maximumResponseBytes else {
                    throw RPCFailure("RESPONSE_TOO_LARGE", "ComputerCTRL response exceeded 8 MiB.")
                }
                data.append(10)
                try writeAll(descriptor, data: data)
                return
            }
            throw RPCFailure("RESPONSE_TOO_LARGE", "ComputerCTRL response exceeded 8 MiB.")
        }
        data.append(10)
        try writeAll(descriptor, data: data)
    }

    private func writeAll(_ descriptor: Int32, data: Data) throws {
        var sent = 0
        try data.withUnsafeBytes { rawBuffer in
            guard let base = rawBuffer.baseAddress else { return }
            while sent < data.count {
                let count = Darwin.write(descriptor, base.advanced(by: sent), data.count - sent)
                if count < 0, errno == EINTR { continue }
                if count <= 0 {
                    throw RPCFailure("SOCKET_WRITE_FAILED", String(cString: strerror(errno)))
                }
                sent += count
            }
        }
    }

    private func constantTimeEquals(_ left: String, _ right: String) -> Bool {
        let a = Array(left.utf8)
        let b = Array(right.utf8)
        guard a.count == b.count else { return false }
        var difference: UInt8 = 0
        for index in a.indices { difference |= a[index] ^ b[index] }
        return difference == 0
    }

    private static func randomToken() throws -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            throw RPCFailure("TOKEN_GENERATION_FAILED", "Could not generate the local RPC token.")
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }
}

func stringParameter(_ params: JSONObject, _ key: String, required: Bool = true) throws -> String? {
    if let value = params[key] as? String { return value }
    if !required, params[key] == nil { return nil }
    throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be a string.")
}

func intParameter(_ params: JSONObject, _ key: String, required: Bool = true) throws -> Int? {
    if let value = params[key] as? NSNumber,
       CFGetTypeID(value) != CFBooleanGetTypeID() {
        let number = value.doubleValue
        guard number.isFinite,
              number.rounded(.towardZero) == number,
              number >= Double(Int.min), number <= Double(Int.max) else {
            throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be an integer.")
        }
        return value.intValue
    }
    if !required, params[key] == nil { return nil }
    throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be an integer.")
}

func doubleParameter(_ params: JSONObject, _ key: String, default defaultValue: Double) throws -> Double {
    if params[key] == nil { return defaultValue }
    if let value = params[key] as? NSNumber,
       CFGetTypeID(value) != CFBooleanGetTypeID(),
       value.doubleValue.isFinite {
        return value.doubleValue
    }
    throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be a number.")
}

func boolParameter(_ params: JSONObject, _ key: String, default defaultValue: Bool = false) throws -> Bool {
    if params[key] == nil { return defaultValue }
    if let value = params[key] as? NSNumber,
       CFGetTypeID(value) == CFBooleanGetTypeID() {
        return value.boolValue
    }
    throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be a boolean.")
}

func coordinateParameter(_ params: JSONObject, _ key: String) throws -> Int {
    let value = try intParameter(params, key)!
    guard (-100_000...100_000).contains(value) else {
        throw RPCFailure("INVALID_ARGUMENTS", "\(key) is outside the supported coordinate range.")
    }
    return value
}

func dimensionParameter(_ params: JSONObject, _ key: String) throws -> Int {
    let value = try intParameter(params, key)!
    guard (1...100_000).contains(value) else {
        throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be between 1 and 100000.")
    }
    return value
}

func pidParameter(_ params: JSONObject, _ key: String, required: Bool = true) throws -> pid_t? {
    guard let value = try intParameter(params, key, required: required) else { return nil }
    guard (2...Int(Int32.max)).contains(value) else {
        throw RPCFailure("INVALID_ARGUMENTS", "\(key) is outside the supported process-id range.")
    }
    return pid_t(value)
}

func integerArrayParameter(
    _ params: JSONObject,
    _ key: String,
    maximumCount: Int,
    valueRange: ClosedRange<Int>
) throws -> [Int] {
    guard let values = params[key] as? [Any], values.count <= maximumCount else {
        throw RPCFailure("INVALID_ARGUMENTS", "\(key) must be an integer array with at most \(maximumCount) entries.")
    }
    return try values.enumerated().map { index, raw in
        let value = try intParameter(["value": raw], "value")!
        guard valueRange.contains(value) else {
            throw RPCFailure("INVALID_ARGUMENTS", "\(key)[\(index)] is outside the supported range.")
        }
        return value
    }
}
