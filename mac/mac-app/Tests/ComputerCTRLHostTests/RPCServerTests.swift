import Darwin
import Foundation
import XCTest
@testable import ComputerCTRLHost

final class RPCServerTests: XCTestCase {
    func testParameterTypesFailClosed() throws {
        XCTAssertThrowsError(try intParameter(["value": true], "value"))
        XCTAssertThrowsError(try intParameter(["value": 1.5], "value"))
        XCTAssertThrowsError(try doubleParameter(["value": false], "value", default: 0))
        XCTAssertThrowsError(try boolParameter(["value": 1], "value"))
        XCTAssertEqual(try intParameter(["value": 7], "value"), 7)
        XCTAssertEqual(try doubleParameter(["value": 1.5], "value", default: 0), 1.5)
        XCTAssertEqual(try boolParameter(["value": true], "value"), true)
        XCTAssertEqual(try coordinateParameter(["x": -400], "x"), -400)
        XCTAssertThrowsError(try coordinateParameter(["x": 100_001], "x"))
        XCTAssertEqual(try dimensionParameter(["width": 1], "width"), 1)
        XCTAssertThrowsError(try dimensionParameter(["width": 0], "width"))
        XCTAssertEqual(try pidParameter(["pid": 42], "pid"), 42)
        XCTAssertThrowsError(try pidParameter(["pid": Int(Int32.max) + 1], "pid"))
        XCTAssertEqual(
            try integerArrayParameter(["path": [0, 2, 1]], "path", maximumCount: 4, valueRange: 0...3),
            [0, 2, 1]
        )
        XCTAssertThrowsError(
            try integerArrayParameter(["path": [true]], "path", maximumCount: 4, valueRange: 0...3)
        )
        XCTAssertThrowsError(
            try integerArrayParameter(["path": [1.5]], "path", maximumCount: 4, valueRange: 0...3)
        )
    }

    private func temporaryDirectory() -> URL {
        URL(fileURLWithPath: "/tmp", isDirectory: true)
            .appendingPathComponent("cctrl-rpc-\(UUID().uuidString.prefix(8))", isDirectory: true)
    }

    private func connect(to socketURL: URL, timeoutSeconds: Int = 2) throws -> Int32 {
        let descriptor = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw POSIXError(.ENOTSOCK) }
        var address = sockaddr_un()
        let pathBytes = Array(socketURL.path.utf8) + [0]
        guard pathBytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            Darwin.close(descriptor)
            throw POSIXError(.ENAMETOOLONG)
        }
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        withUnsafeMutableBytes(of: &address.sun_path) { bytes in
            bytes.initializeMemory(as: UInt8.self, repeating: 0)
            bytes.copyBytes(from: pathBytes)
        }
        let result = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(descriptor, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard result == 0 else {
            let code = POSIXErrorCode(rawValue: errno) ?? .ECONNREFUSED
            Darwin.close(descriptor)
            throw POSIXError(code)
        }
        var noSignal: Int32 = 1
        _ = setsockopt(
            descriptor, SOL_SOCKET, SO_NOSIGPIPE,
            &noSignal, socklen_t(MemoryLayout.size(ofValue: noSignal))
        )
        var timeout = timeval(tv_sec: timeoutSeconds, tv_usec: 0)
        _ = setsockopt(
            descriptor, SOL_SOCKET, SO_RCVTIMEO,
            &timeout, socklen_t(MemoryLayout.size(ofValue: timeout))
        )
        return descriptor
    }

    private func request(
        server: RPCServer,
        method: String = "status",
        clientPID: Int? = nil
    ) throws -> [String: Any] {
        let descriptor = try connect(to: server.socketURL)
        defer { Darwin.close(descriptor) }
        var request: [String: Any] = [
            "version": RPCServer.protocolVersion,
            "token": server.token,
            "requestId": UUID().uuidString,
            "method": method,
            "params": [:],
        ]
        if let clientPID { request["clientPid"] = clientPID }
        var payload = try JSONSerialization.data(withJSONObject: request)
        payload.append(10)
        payload.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            // A saturated server can send HOST_BUSY and close before this raw
            // POSIX client finishes writing. Read the already-framed response;
            // all non-busy write failures still fail below when no response arrives.
            _ = Darwin.write(descriptor, base, raw.count)
        }
        var response = Data()
        var byte: UInt8 = 0
        while true {
            let count = Darwin.read(descriptor, &byte, 1)
            guard count == 1 else { throw POSIXError(.ETIMEDOUT) }
            if byte == 10 { break }
            response.append(byte)
        }
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: response) as? [String: Any]
        )
    }

    func testKernelPeerPIDIsInjectedAndSpoofingIsRejected() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { request in
            ["clientPid": request["clientPid"] ?? NSNull()]
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let accepted = try request(server: server)
        let result = try XCTUnwrap(accepted["result"] as? [String: Any])
        XCTAssertEqual(result["clientPid"] as? Int, Int(getpid()))

        let parentAccepted = try request(server: server, clientPID: Int(getppid()))
        let parentResult = try XCTUnwrap(parentAccepted["result"] as? [String: Any])
        XCTAssertEqual(parentResult["clientPid"] as? Int, Int(getppid()))

        let rejected = try request(server: server, clientPID: Int(getpid()) + 1)
        XCTAssertEqual(rejected["ok"] as? Bool, false)
        let error = try XCTUnwrap(rejected["error"] as? [String: Any])
        XCTAssertEqual(error["code"] as? String, "CLIENT_PID_MISMATCH")
    }

    func testUnterminatedRequestIsRejected() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { _ in ["unexpected": true] }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let descriptor = try connect(to: server.socketURL)
        defer { Darwin.close(descriptor) }
        let request: [String: Any] = [
            "version": RPCServer.protocolVersion,
            "token": server.token,
            "requestId": UUID().uuidString,
            "method": "status",
            "params": [:],
        ]
        let payload = try JSONSerialization.data(withJSONObject: request)
        payload.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            _ = Darwin.write(descriptor, base, raw.count)
        }
        XCTAssertEqual(Darwin.shutdown(descriptor, SHUT_WR), 0)

        var response = Data()
        var byte: UInt8 = 0
        while Darwin.read(descriptor, &byte, 1) == 1, byte != 10 {
            response.append(byte)
        }
        let decoded = try XCTUnwrap(
            JSONSerialization.jsonObject(with: response) as? [String: Any]
        )
        XCTAssertEqual(decoded["ok"] as? Bool, false)
        let error = try XCTUnwrap(decoded["error"] as? [String: Any])
        XCTAssertEqual(error["code"] as? String, "UNTERMINATED_REQUEST")
    }

    func testStalledClientDoesNotBlockOtherRequests() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { request in
            ["method": request["method"] as? String ?? ""]
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let stalled = try connect(to: server.socketURL)
        defer { Darwin.close(stalled) }
        let started = Date()
        let response = try request(server: server)

        XCTAssertEqual(response["ok"] as? Bool, true)
        XCTAssertLessThan(Date().timeIntervalSince(started), 1.0)
        let metrics = server.metricsSummary()
        XCTAssertEqual(metrics["acceptedConnections"] as? Int, 2)
        XCTAssertEqual(metrics["contentStored"] as? Bool, false)
        XCTAssertGreaterThanOrEqual(metrics["peakClients"] as? Int ?? 0, 2)
    }

    func testClientLimitReturnsStructuredBusyFailure() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory, maxConcurrentClients: 1) { _ in [:] }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let stalled = try connect(to: server.socketURL)
        defer { Darwin.close(stalled) }
        let deadline = Date().addingTimeInterval(1)
        while (server.metricsSummary()["activeClients"] as? Int ?? 0) < 1, Date() < deadline {
            Thread.sleep(forTimeInterval: 0.005)
        }
        let response = try request(server: server)
        XCTAssertEqual(response["ok"] as? Bool, false)
        XCTAssertEqual((response["error"] as? [String: Any])?["code"] as? String, "HOST_BUSY")
        XCTAssertEqual(server.metricsSummary()["rejectedConnections"] as? Int, 1)
    }

    func testDisconnectedClientCannotTerminateOrPoisonServer() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { request in
            if request["method"] as? String == "abandon" {
                Thread.sleep(forTimeInterval: 0.05)
            }
            return ["alive": true]
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let abandoned = try connect(to: server.socketURL)
        let payload = try JSONSerialization.data(withJSONObject: [
            "version": RPCServer.protocolVersion,
            "token": server.token,
            "method": "abandon",
            "params": [:],
        ]) + Data([10])
        _ = payload.withUnsafeBytes { raw in
            Darwin.write(abandoned, raw.baseAddress, raw.count)
        }
        Darwin.shutdown(abandoned, SHUT_RDWR)
        Darwin.close(abandoned)

        let response = try request(server: server)
        XCTAssertEqual(response["ok"] as? Bool, true)
        XCTAssertEqual((response["result"] as? [String: Any])?["alive"] as? Bool, true)
    }

    func testOversizedSuccessBecomesBoundedStructuredFailure() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { _ in
            ["payload": String(repeating: "x", count: RPCServer.maximumResponseBytes)]
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let response = try request(server: server)
        XCTAssertEqual(response["ok"] as? Bool, false)
        let error = try XCTUnwrap(response["error"] as? [String: Any])
        XCTAssertEqual(error["code"] as? String, "RESPONSE_TOO_LARGE")
        XCTAssertEqual(error["message"] as? String, "ComputerCTRL response exceeded 8 MiB.")
    }

    func testHandlerFailureContributesToHandlerLatencyTelemetry() throws {
        let directory = temporaryDirectory()
        let server = try RPCServer(stateDirectory: directory) { _ in
            Thread.sleep(forTimeInterval: 0.02)
            throw RPCFailure("EXPECTED_FAILURE", "Expected test failure.")
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let response = try request(server: server)
        XCTAssertEqual(response["ok"] as? Bool, false)
        let metrics = server.metricsSummary()
        XCTAssertGreaterThan(metrics["handlerLatencyEWMA"] as? Int ?? 0, 0)
    }

    func testHandlersRemainSerializedAcrossConcurrentClients() throws {
        let directory = temporaryDirectory()
        let lock = NSLock()
        var activeHandlers = 0
        var maximumHandlers = 0
        let server = try RPCServer(stateDirectory: directory) { _ in
            lock.lock()
            activeHandlers += 1
            maximumHandlers = max(maximumHandlers, activeHandlers)
            lock.unlock()
            Thread.sleep(forTimeInterval: 0.025)
            lock.lock()
            activeHandlers -= 1
            lock.unlock()
            return ["handled": true]
        }
        try server.start(appVersion: "test")
        defer {
            server.stop()
            try? FileManager.default.removeItem(at: directory)
        }

        let group = DispatchGroup()
        let errorsLock = NSLock()
        var errors: [Error] = []
        for _ in 0..<8 {
            group.enter()
            DispatchQueue.global().async {
                defer { group.leave() }
                do { _ = try self.request(server: server) }
                catch {
                    errorsLock.lock()
                    errors.append(error)
                    errorsLock.unlock()
                }
            }
        }
        XCTAssertEqual(group.wait(timeout: .now() + 3), .success)
        XCTAssertTrue(errors.isEmpty, "Unexpected client errors: \(errors)")
        XCTAssertEqual(maximumHandlers, 1)
        Thread.sleep(forTimeInterval: 0.05)
        let metrics = server.metricsSummary()
        XCTAssertEqual(metrics["successes"] as? Int, 8)
        XCTAssertEqual(metrics["failures"] as? Int, 0)
    }
}
