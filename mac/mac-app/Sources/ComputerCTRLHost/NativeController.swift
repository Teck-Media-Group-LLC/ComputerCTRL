import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers
import Vision

struct ControlLeaseOwner: Hashable {
    let sessionID: String
    let clientPID: pid_t
}

private struct ControlLease {
    let owner: ControlLeaseOwner
    var expiresAt: Date
}

private struct ComputerUseElementSnapshot {
    let path: [Int]
    let role: String
    let name: String
    let frame: CGRect?
    let actions: [String]
}

private struct ComputerUseSnapshot {
    let pid: pid_t
    let clientPID: pid_t
    let bundleIdentifier: String
    var updatedAt: Date
    var elements: [Int: ComputerUseElementSnapshot]
}

private struct ResolvedComputerUseElement {
    let descriptor: ComputerUseElementSnapshot
    let element: AXUIElement
    let healed: Bool
}

final class NativeController {
    static let appVersion = "0.9.0"
    static let leaseTTL: TimeInterval = 300

    private let stateLock = NSLock()
    private let snapshotLock = NSLock()
    var onStateChange: ((JSONObject) -> Void)?
    var hotkeyInstalled: Bool {
        get {
            stateLock.lock(); defer { stateLock.unlock() }
            return _hotkeyInstalled
        }
        set {
            stateLock.lock()
            _hotkeyInstalled = newValue
            stateLock.unlock()
        }
    }

    private var _hotkeyInstalled = false
    private var lease: ControlLease?
    private var paused = false
    private var pauseReason: String?
    private var approvedOnce = Set<String>()
    private var computerUseSnapshots: [ControlLeaseOwner: ComputerUseSnapshot] = [:]
    private let adaptiveStrategies = AdaptiveStrategyStore()
    var transportSummaryProvider: (() -> JSONObject)?

    private let roleMap: [String: String] = [
        kAXButtonRole as String: "push button",
        kAXCheckBoxRole as String: "check box",
        kAXRadioButtonRole as String: "radio button",
        kAXPopUpButtonRole as String: "combo box",
        kAXComboBoxRole as String: "combo box",
        kAXMenuItemRole as String: "menu item",
        kAXMenuBarItemRole as String: "menu item",
        "AXLink": "link",
        kAXTabGroupRole as String: "tab",
        kAXTextFieldRole as String: "entry",
        kAXTextAreaRole as String: "text",
        kAXStaticTextRole as String: "label",
        kAXSliderRole as String: "slider",
        kAXIncrementorRole as String: "spin button",
        kAXImageRole as String: "icon",
        kAXDisclosureTriangleRole as String: "toggle button",
        kAXRowRole as String: "list item",
        kAXCellRole as String: "list item",
        kAXHeadingRole as String: "heading",
    ]

    private let interactiveRoles: Set<String> = [
        kAXButtonRole as String, kAXCheckBoxRole as String,
        kAXRadioButtonRole as String, kAXPopUpButtonRole as String,
        kAXComboBoxRole as String, kAXMenuItemRole as String,
        kAXMenuBarItemRole as String, "AXLink",
        kAXTabGroupRole as String, kAXTextFieldRole as String,
        kAXSliderRole as String, kAXIncrementorRole as String,
        kAXDisclosureTriangleRole as String,
    ]

    func handle(_ request: JSONObject) throws -> JSONObject {
        guard let method = request["method"] as? String,
              !method.isEmpty, method.count <= 100,
              method.rangeOfCharacter(from: .controlCharacters) == nil else {
            throw RPCFailure("INVALID_REQUEST", "RPC method is required.")
        }
        let params: JSONObject
        if request["params"] == nil { params = [:] }
        else if let value = request["params"] as? JSONObject { params = value }
        else { throw RPCFailure("INVALID_REQUEST", "RPC params must be a JSON object.") }
        let sessionID = (request["sessionId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let rawClientPID = try intParameter(request, "clientPid", required: false) ?? 0
        guard rawClientPID >= 0, rawClientPID <= Int(Int32.max) else {
            throw RPCFailure("INVALID_SESSION", "clientPid is outside the supported process-id range.")
        }
        let clientPID = pid_t(rawClientPID)
        guard sessionID.count <= 200,
              sessionID.rangeOfCharacter(from: .controlCharacters) == nil else {
            throw RPCFailure("INVALID_SESSION", "sessionId must be at most 200 characters without control characters.")
        }

        switch method {
        case "ping":
            return ["alive": true, "appVersion": NativeController.appVersion]
        case "status":
            return status(sessionID: sessionID, clientPID: clientPID)
        case "computerUseListApps":
            return ["apps": computerUseApplications()]
        case "computerUseGetAppState":
            guard !sessionID.isEmpty, clientPID > 1 else {
                throw RPCFailure("INVALID_SESSION", "Computer Use state requires a sessionId and clientPid.")
            }
            let target = try stringParameter(params, "app")!
            let includeScreenshot = try boolParameter(params, "includeScreenshot", default: true)
            let includeValues = try boolParameter(params, "includeValues", default: true)
            return try computerUseAppState(
                target: target,
                sessionID: sessionID,
                clientPID: clientPID,
                includeScreenshot: includeScreenshot,
                includeValues: includeValues
            )
        case "computerUseAction":
            guard !sessionID.isEmpty, clientPID > 1 else {
                throw RPCFailure("INVALID_SESSION", "Computer Use actions require a sessionId and clientPid.")
            }
            return try computerUseAction(params, sessionID: sessionID, clientPID: clientPID)
        case "authorize":
            guard !sessionID.isEmpty, clientPID > 1 else {
                throw RPCFailure("INVALID_SESSION", "Authorization requires a sessionId and clientPid.")
            }
            return try authorize(sessionID: sessionID, clientPID: clientPID)
        case "endSession":
            return endSession(sessionID: sessionID, clientPID: clientPID)
        case "capture":
            let path = try stringParameter(params, "path")!
            guard path.hasPrefix("/"), path.utf8.count <= 1_000 else {
                throw RPCFailure("INVALID_ARGUMENTS", "Capture path must be an absolute path no longer than 1000 bytes.")
            }
            let region = params["region"] as? JSONObject
            let windowID = try intParameter(params, "windowId", required: false)
            if let windowID, !(1...Int(UInt32.max)).contains(windowID) {
                throw RPCFailure("INVALID_ARGUMENTS", "windowId is outside the supported window-id range.")
            }
            try capture(path: path, region: region, windowID: windowID)
            return ["path": path]
        case "visionOCR":
            let path = try stringParameter(params, "path")!
            guard path.hasPrefix("/"), path.utf8.count <= 1_000 else {
                throw RPCFailure("INVALID_ARGUMENTS", "OCR path must be absolute and no longer than 1000 bytes.")
            }
            return ["marks": try visionOCR(path: path)]
        case "displaySize":
            let size = displaySize()
            return ["width": size.width, "height": size.height]
        case "cursor":
            let location = CGEvent(source: nil)?.location ?? .zero
            return ["x": Int(location.x.rounded()), "y": Int(location.y.rounded())]
        case "windows":
            return ["windows": windows()]
        case "describe":
            let x = try coordinateParameter(params, "x")
            let y = try coordinateParameter(params, "y")
            return ["window": describe(x: x, y: y) ?? NSNull()]
        case "accessibilityMarks":
            let width = params["width"] == nil ? displaySize().width : try dimensionParameter(params, "width")
            let height = params["height"] == nil ? displaySize().height : try dimensionParameter(params, "height")
            let pid = try pidParameter(params, "pid", required: false)
            let result = accessibilityMarks(width: width, height: height, pid: pid)
            return ["marks": result.marks, "hostRects": result.hostRects]
        case "actionByPath":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            let pid = try pidParameter(params, "pid")!
            try ensureApplicationApproved(pid: pid)
            let path = try integerArrayParameter(params, "path", maximumCount: 64, valueRange: 0...299)
            let role = try stringParameter(params, "role")!
            let name = try stringParameter(params, "name")!
            return ["action": actionByPath(pid: pid, path: path, role: role, name: name) ?? NSNull()]
        case "computerActions":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            guard let actions = params["actions"] as? [JSONObject],
                  !actions.isEmpty, actions.count <= 20 else {
                throw RPCFailure("INVALID_ARGUMENTS", "actions must contain 1 to 20 objects.")
            }
            return try executeComputerActions(actions, sessionID: sessionID, clientPID: clientPID)
        case "move":
            try prepareMutation(sessionID: sessionID, clientPID: clientPID)
            rawMove(x: try coordinateParameter(params, "x"), y: try coordinateParameter(params, "y"))
            return [:]
        case "click":
            let x = try coordinateParameter(params, "x")
            let y = try coordinateParameter(params, "y")
            try prepareMutation(sessionID: sessionID, clientPID: clientPID, targetPID: targetPID(x: x, y: y))
            try click(
                x: x,
                y: y,
                button: try stringParameter(params, "button", required: false) ?? "left",
                double: try boolParameter(params, "double"),
                hold: try doubleParameter(params, "holdSeconds", default: 0.02)
            )
            return [:]
        case "drag":
            let x1 = try coordinateParameter(params, "x1")
            let y1 = try coordinateParameter(params, "y1")
            try prepareMutation(sessionID: sessionID, clientPID: clientPID, targetPID: targetPID(x: x1, y: y1))
            try drag(
                x1: x1, y1: y1,
                x2: try coordinateParameter(params, "x2"), y2: try coordinateParameter(params, "y2"),
                steps: try intParameter(params, "steps", required: false) ?? 16,
                stepSeconds: try doubleParameter(params, "stepSeconds", default: 0.012),
                dragAndDrop: try boolParameter(params, "dragAndDrop")
            )
            return [:]
        case "scroll":
            let cursor = CGEvent(source: nil)?.location ?? .zero
            try prepareMutation(
                sessionID: sessionID,
                clientPID: clientPID,
                targetPID: targetPID(x: Int(cursor.x), y: Int(cursor.y))
            )
            try scroll(amount: try intParameter(params, "amount")!)
            return [:]
        case "key":
            try prepareMutation(sessionID: sessionID, clientPID: clientPID)
            try key(sequence: try stringParameter(params, "sequence")!)
            return [:]
        case "type":
            try prepareMutation(sessionID: sessionID, clientPID: clientPID)
            let delay = try doubleParameter(params, "delaySeconds", default: 0)
            guard (0...1).contains(delay) else {
                throw RPCFailure("INVALID_ARGUMENTS", "delaySeconds must be between 0 and 1.")
            }
            try typeText(
                try stringParameter(params, "text")!,
                delay: delay
            )
            return [:]
        case "activateWindow":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            let window = try resolveWindow(params["ref"])
            try ensureApplicationApproved(pid: pid_t(window["pid"] as? Int ?? 0))
            try ensureAutomationActive()
            return ["id": activateWindow(window) ?? NSNull()]
        case "moveWindow":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            let window = try resolveWindow(params["ref"])
            try ensureApplicationApproved(pid: pid_t(window["pid"] as? Int ?? 0))
            try ensureAutomationActive()
            let ok = setWindowGeometry(window, attribute: kAXPositionAttribute as CFString, point: CGPoint(
                x: try coordinateParameter(params, "x"), y: try coordinateParameter(params, "y")
            ))
            return ["id": ok ? (window["id"] ?? NSNull()) : NSNull()]
        case "sizeWindow":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            let window = try resolveWindow(params["ref"])
            try ensureApplicationApproved(pid: pid_t(window["pid"] as? Int ?? 0))
            try ensureAutomationActive()
            let ok = setWindowGeometry(window, attribute: kAXSizeAttribute as CFString, size: CGSize(
                width: try dimensionParameter(params, "width"), height: try dimensionParameter(params, "height")
            ))
            return ["id": ok ? (window["id"] ?? NSNull()) : NSNull()]
        case "closeWindow":
            try requireControl(sessionID: sessionID, clientPID: clientPID)
            let window = try resolveWindow(params["ref"])
            try ensureApplicationApproved(pid: pid_t(window["pid"] as? Int ?? 0))
            try ensureAutomationActive()
            return ["id": closeWindow(window) ?? NSNull()]
        default:
            throw RPCFailure("UNKNOWN_METHOD", "Unknown ComputerCTRL host method: \(method).")
        }
    }

    func pauseFromUser(reason: String) {
        stateLock.lock()
        paused = true
        pauseReason = reason
        stateLock.unlock()
        notifyStateChanged()
    }

    func resumeFromUser() {
        stateLock.lock()
        paused = false
        pauseReason = nil
        stateLock.unlock()
        notifyStateChanged()
    }

    func releaseControlFromUser() {
        stateLock.lock()
        let owner = lease?.owner
        lease = nil
        stateLock.unlock()
        if let owner {
            snapshotLock.lock()
            computerUseSnapshots.removeValue(forKey: owner)
            snapshotLock.unlock()
        }
        notifyStateChanged()
    }

    func isPaused() -> Bool {
        stateLock.lock(); defer { stateLock.unlock() }
        return paused
    }

    func currentState() -> JSONObject { status(sessionID: "", clientPID: 0) }

    func requestPermissionsFromUser() -> JSONObject {
        let permissions = requestPermissions()
        notifyStateChanged()
        return permissions
    }

    func clearApprovedApplications() {
        stateLock.lock()
        approvedOnce.removeAll()
        stateLock.unlock()
        UserDefaults.standard.removeObject(forKey: "approvedBundleIdentifiers")
        notifyStateChanged()
    }

    func clearAdaptiveLearning() {
        adaptiveStrategies.clear()
        notifyStateChanged()
    }

    func adaptiveLearningSummary() -> JSONObject {
        adaptiveStrategies.summary()
    }

    func setAllowAnyApplication(_ allowed: Bool) {
        UserDefaults.standard.set(allowed, forKey: "allowAnyApplication")
        notifyStateChanged()
    }

    func isAnyApplicationAllowed() -> Bool {
        UserDefaults.standard.bool(forKey: "allowAnyApplication")
    }

    // MARK: - Permissions and control lease

    private func permissionStatus() -> JSONObject {
        [
            "screenCapture": CGPreflightScreenCaptureAccess(),
            "accessibility": AXIsProcessTrusted(),
            "postEvent": CGPreflightPostEventAccess(),
            "listenEvent": CGPreflightListenEventAccess(),
        ]
    }

    private func permissionReady(_ permissions: JSONObject) -> Bool {
        ["screenCapture", "accessibility", "postEvent", "listenEvent"].allSatisfy {
            permissions[$0] as? Bool == true
        }
    }

    private func requestPermissions() -> JSONObject {
        let request = {
            _ = CGRequestScreenCaptureAccess()
            _ = CGRequestPostEventAccess()
            _ = CGRequestListenEventAccess()
            let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(options)
        }
        if Thread.isMainThread { request() }
        else { DispatchQueue.main.sync(execute: request) }
        return permissionStatus()
    }

    private func authorize(sessionID: String, clientPID: pid_t) throws -> JSONObject {
        let permissions = requestPermissions()
        guard permissionReady(permissions), hotkeyInstalled else {
            return [
                "ready": false,
                "permissions": permissions,
                "restartRequired": true,
                "safetyReady": hotkeyInstalled,
                "control": leaseStatus(caller: sessionID, clientPID: clientPID),
            ]
        }
        try acquireLease(sessionID: sessionID, clientPID: clientPID)
        notifyStateChanged()
        return [
            "ready": true,
            "permissions": permissions,
            "restartRequired": false,
            "safetyReady": true,
            "control": leaseStatus(caller: sessionID, clientPID: clientPID),
        ]
    }

    private func status(sessionID: String, clientPID: pid_t) -> JSONObject {
        let permissions = permissionStatus()
        stateLock.lock()
        expireLeaseLocked()
        let isPaused = paused
        let reason = pauseReason
        stateLock.unlock()
        var result: JSONObject = [
            "backend": "macos-app",
            "alive": true,
            "appVersion": NativeController.appVersion,
            "permissions": permissions,
            "permissionReady": permissionReady(permissions),
            "safetyReady": hotkeyInstalled,
            "paused": isPaused,
            "pauseReason": reason ?? NSNull(),
            "killChord": "⌘⇧⌥C",
            "hotkeyInstalled": hotkeyInstalled,
            "control": leaseStatus(caller: sessionID, clientPID: clientPID),
            "allowAnyApplication": isAnyApplicationAllowed(),
            "approvedApplications": persistentApprovedBundleIDs().sorted(),
            "adaptiveLearning": adaptiveStrategies.summary(),
            "snapshotCache": computerUseSnapshotSummary(),
            "capabilities": [
                "visionOCR": true,
                "atomicCaptureWrites": true,
                "interruptibleActions": true,
            ],
        ]
        if let transportSummaryProvider { result["rpc"] = transportSummaryProvider() }
        return result
    }

    // Internal so the safety gate can be exercised directly by the host's tests.
    // These remain module-private and are not exposed over RPC.
    func acquireLease(sessionID: String, clientPID: pid_t) throws {
        stateLock.lock(); defer { stateLock.unlock() }
        expireLeaseLocked()
        if let current = lease,
           current.owner != ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID) {
            throw RPCFailure(
                "SESSION_LOCKED",
                "ComputerCTRL is controlled by another agent session.",
                detail: ["sessionId": current.owner.sessionID, "clientPid": current.owner.clientPID]
            )
        }
        lease = ControlLease(
            owner: ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID),
            expiresAt: Date().addingTimeInterval(NativeController.leaseTTL)
        )
    }

    private func requireControl(sessionID: String, clientPID: pid_t) throws {
        guard !sessionID.isEmpty, clientPID > 1 else {
            throw RPCFailure("INPUT_AUTHORIZATION_REQUIRED", "A ComputerCTRL session lease is required.")
        }
        stateLock.lock(); defer { stateLock.unlock() }
        expireLeaseLocked()
        guard var current = lease,
              current.owner == ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID) else {
            throw RPCFailure("INPUT_AUTHORIZATION_REQUIRED", "Call computer_authorize_input before controlling the desktop.")
        }
        guard !paused else {
            throw RPCFailure("AUTOMATION_PAUSED", "ComputerCTRL is paused. Resume it from the menu-bar app.")
        }
        current.expiresAt = Date().addingTimeInterval(NativeController.leaseTTL)
        lease = current
    }

    private func prepareMutation(
        sessionID: String,
        clientPID: pid_t,
        targetPID: pid_t? = nil
    ) throws {
        try requireControl(sessionID: sessionID, clientPID: clientPID)
        try ensureApplicationApproved(
            pid: targetPID ?? NSWorkspace.shared.frontmostApplication?.processIdentifier
        )
        try ensureAutomationActive()
    }

    private func ensureAutomationActive() throws {
        stateLock.lock(); defer { stateLock.unlock() }
        expireLeaseLocked()
        guard lease != nil else {
            throw RPCFailure("INPUT_AUTHORIZATION_REQUIRED", "The ComputerCTRL control session ended during the action.")
        }
        guard !paused else {
            throw RPCFailure("AUTOMATION_PAUSED", "ComputerCTRL stopped the in-progress action because automation was paused.")
        }
    }

    func interruptibleSleep(_ seconds: TimeInterval) throws {
        let deadline = Date().addingTimeInterval(max(0, seconds))
        repeat {
            try ensureAutomationActive()
            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 { return }
            Thread.sleep(forTimeInterval: min(0.05, remaining))
        } while true
    }

    // MARK: - Computer Use-style target-bound interface

    private func computerUseApplications() -> [JSONObject] {
        NSWorkspace.shared.runningApplications
            .filter {
                $0.processIdentifier != ProcessInfo.processInfo.processIdentifier &&
                $0.activationPolicy == .regular && !$0.isTerminated
            }
            .sorted {
                ($0.localizedName ?? $0.bundleIdentifier ?? "").localizedCaseInsensitiveCompare(
                    $1.localizedName ?? $1.bundleIdentifier ?? ""
                ) == .orderedAscending
            }
            .map { app in
                [
                    "id": app.bundleIdentifier ?? "pid:\(app.processIdentifier)",
                    "displayName": app.localizedName ?? app.bundleIdentifier ?? "Unknown",
                    "isRunning": true,
                    "pid": Int(app.processIdentifier),
                    "path": app.bundleURL?.path ?? "",
                ]
            }
    }

    private func resolveComputerUseApplication(_ target: String, launch: Bool) throws -> NSRunningApplication {
        let query = target.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !query.isEmpty, query.count <= 1_000 else {
            throw RPCFailure("INVALID_ARGUMENTS", "app must be a non-empty application name, bundle id, or path.")
        }
        let normalized = query.lowercased()
        let candidates = NSWorkspace.shared.runningApplications.filter { !$0.isTerminated }
        if let exact = candidates.first(where: { app in
            let values = [
                app.bundleIdentifier ?? "",
                app.localizedName ?? "",
                app.bundleURL?.path ?? "",
                app.bundleURL?.deletingPathExtension().lastPathComponent ?? "",
            ].map { $0.lowercased() }
            return values.contains(normalized)
        }) { return exact }
        let partials = candidates.filter { app in
            guard app.activationPolicy == .regular else { return false }
            let name = (app.localizedName ?? "").lowercased()
            return !name.isEmpty && name.contains(normalized)
        }
        let groups = Dictionary(grouping: partials) { app in
            app.bundleIdentifier ?? "pid:\(app.processIdentifier)"
        }
        if groups.count == 1, let matches = groups.values.first {
            if let frontmost = NSWorkspace.shared.frontmostApplication,
               matches.contains(where: { $0.processIdentifier == frontmost.processIdentifier }) {
                return frontmost
            }
            if let first = matches.first { return first }
        }
        if groups.count > 1 {
            let names = groups.values.compactMap { $0.first?.localizedName }.sorted().prefix(10)
            throw RPCFailure(
                "AMBIGUOUS_APP",
                "More than one running application matches \(query); use an exact app name or bundle identifier.",
                detail: ["matches": Array(names)]
            )
        }
        guard launch else {
            throw RPCFailure("APP_NOT_RUNNING", "No running application matches \(query).")
        }

        var applicationURL: URL?
        if query.hasPrefix("/") {
            applicationURL = URL(fileURLWithPath: query)
        } else if query.contains("."), let byIdentifier = NSWorkspace.shared.urlForApplication(withBundleIdentifier: query) {
            applicationURL = byIdentifier
        } else {
            let roots = [
                URL(fileURLWithPath: "/Applications", isDirectory: true),
                URL(fileURLWithPath: "/System/Applications", isDirectory: true),
                FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Applications", isDirectory: true),
            ]
            applicationURL = roots.lazy.compactMap { root -> URL? in
                let direct = root.appendingPathComponent(query.hasSuffix(".app") ? query : "\(query).app")
                return FileManager.default.fileExists(atPath: direct.path) ? direct : nil
            }.first
        }
        guard let url = applicationURL else {
            throw RPCFailure("APP_NOT_FOUND", "No installed application matches \(query).")
        }
        let semaphore = DispatchSemaphore(value: 0)
        var launched: NSRunningApplication?
        var launchError: Error?
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = false
        NSWorkspace.shared.openApplication(at: url, configuration: configuration) { app, error in
            launched = app
            launchError = error
            semaphore.signal()
        }
        guard semaphore.wait(timeout: .now() + 8) == .success, let launched else {
            throw RPCFailure("APP_LAUNCH_FAILED", launchError?.localizedDescription ?? "Timed out launching \(query).")
        }
        return launched
    }

    private func computerUseWindow(pid: pid_t) -> JSONObject? {
        windows().first { ($0["pid"] as? Int) == Int(pid) && ($0["w"] as? Int ?? 0) > 80 && ($0["h"] as? Int ?? 0) > 60 }
    }

    private func axActionNames(_ element: AXUIElement) -> [String] {
        var raw: CFArray?
        guard AXUIElementCopyActionNames(element, &raw) == .success else { return [] }
        return (raw as? [String] ?? []).sorted()
    }

    private func computerUseRole(_ element: AXUIElement) -> String {
        let raw = axString(element, kAXRoleAttribute as CFString)
        let subrole = axString(element, kAXSubroleAttribute as CFString)
        if subrole == "AXSearchField" { return "search text field" }
        if let mapped = roleMap[raw] { return mapped }
        return raw.hasPrefix("AX")
            ? raw.dropFirst(2).reduce(into: "") { result, character in
                if character.isUppercase && !result.isEmpty { result.append(" ") }
                result.append(character.lowercased())
            }
            : raw.lowercased()
    }

    private func computerUseNames(_ element: AXUIElement) -> [String] {
        let stableAttributes = [
            kAXTitleAttribute as CFString,
            kAXDescriptionAttribute as CFString,
            kAXPlaceholderValueAttribute as CFString,
            kAXIdentifierAttribute as CFString,
        ]
        var seen = Set<String>()
        let stable = stableAttributes.compactMap { attribute -> String? in
            let value = axString(element, attribute)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !value.isEmpty else { return nil }
            let bounded = String(value.prefix(500))
            return seen.insert(bounded).inserted ? bounded : nil
        }
        if !stable.isEmpty { return stable }
        let editableRoles: Set<String> = [
            kAXTextFieldRole as String,
            kAXTextAreaRole as String,
            kAXComboBoxRole as String,
        ]
        let rawRole = axString(element, kAXRoleAttribute as CFString)
        guard !editableRoles.contains(rawRole) else { return [] }
        let value = axString(element, kAXValueAttribute as CFString)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return value.isEmpty ? [] : [String(value.prefix(500))]
    }

    private func computerUseAppState(
        target: String,
        sessionID: String,
        clientPID: pid_t,
        includeScreenshot: Bool,
        includeValues: Bool
    ) throws -> JSONObject {
        let app = try resolveComputerUseApplication(target, launch: true)
        let pid = app.processIdentifier
        guard pid != ProcessInfo.processInfo.processIdentifier else {
            throw RPCFailure("TARGET_APP_UNAVAILABLE", "ComputerCTRL cannot target its own privileged UI.")
        }
        guard AXIsProcessTrusted() else {
            throw RPCFailure("ACCESSIBILITY_PERMISSION_REQUIRED", "Grant ComputerCTRL Accessibility permission in System Settings.")
        }

        let root = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(root, 0.6)
        var elementSnapshots: [Int: ComputerUseElementSnapshot] = [:]
        var lines: [String] = []
        var nextIndex = 0
        var windowTitle = ""

        func treeText(_ value: String, maximum: Int) -> String {
            let bounded = String(value.prefix(maximum))
            return bounded.unicodeScalars.map { scalar in
                switch scalar.value {
                case 0x09: return "\\t"
                case 0x0A: return "\\n"
                case 0x0D: return "\\r"
                case 0x00...0x1F, 0x7F: return String(format: "\\u{%02X}", scalar.value)
                default: return String(scalar)
                }
            }.joined()
        }

        let rootChildren = axChildren(root)
        let focusedWindow = axElement(axCopy(root, kAXFocusedWindowAttribute as CFString))
        let presentedWindow = rootChildren.first {
            axString($0, kAXRoleAttribute as CFString) == (kAXWindowRole as String)
        } ?? focusedWindow

        func walk(_ element: AXUIElement, path: [Int], depth: Int) {
            guard depth <= 45, nextIndex < 1_000 else { return }
            let rawRole = axString(element, kAXRoleAttribute as CFString)
            let role = computerUseRole(element)
            let title = axString(element, kAXTitleAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
            let description = axString(element, kAXDescriptionAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
            let placeholder = axString(element, kAXPlaceholderValueAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
            let value = axString(element, kAXValueAttribute as CFString)
            let identityNames = computerUseNames(element)
            let name = identityNames.first ?? ""
            let editable = [
                kAXTextFieldRole as String,
                kAXTextAreaRole as String,
                kAXComboBoxRole as String,
            ].contains(rawRole)
            let displayName = !title.isEmpty
                ? title
                : (!description.isEmpty
                    ? description
                    : (!placeholder.isEmpty
                        ? placeholder
                        : (!editable && !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? value : "")))
            let position = axPoint(element, kAXPositionAttribute as CFString)
            let size = axSize(element, kAXSizeAttribute as CFString)
            let frame = position.flatMap { point in size.map { CGRect(origin: point, size: $0) } }
            let actions = axActionNames(element)
            let include = !rawRole.isEmpty && (
                depth <= 2 || !displayName.isEmpty || !actions.isEmpty || interactiveRoles.contains(rawRole)
            )
            if include {
                let index = nextIndex
                nextIndex += 1
                if rawRole == (kAXWindowRole as String), windowTitle.isEmpty { windowTitle = displayName }
                elementSnapshots[index] = ComputerUseElementSnapshot(
                    path: path, role: role, name: name, frame: frame, actions: actions
                )
                var line = "\(String(repeating: "\t", count: min(depth, 12)))\(index) \(role)"
                if !displayName.isEmpty { line += " \(treeText(displayName, maximum: 500))" }
                if includeValues, editable, !value.isEmpty {
                    line += " Value: \(treeText(value, maximum: 2_000))"
                }
                if !actions.isEmpty {
                    line += " Secondary Actions: " + actions.map { $0.replacingOccurrences(of: "AX", with: "") }.joined(separator: ", ")
                }
                lines.append(line)
            }
            let children = depth == 0 ? rootChildren : axChildren(element)
            for (childIndex, child) in children.prefix(300).enumerated() {
                // App roots contain every window plus the complete menu hierarchy. Computer
                // Use decisions need the focused window; unrelated windows and menus add
                // tens of kilobytes and make semantic element selection noisy.
                if depth == 0, let presentedWindow, !CFEqual(child, presentedWindow) { continue }
                walk(child, path: path + [childIndex], depth: depth + 1)
                if nextIndex >= 1_000 { break }
            }
        }
        walk(root, path: [], depth: 0)

        let identifier = app.bundleIdentifier ?? "pid:\(pid)"
        snapshotLock.lock()
        pruneComputerUseSnapshotsLocked()
        let owner = ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID)
        computerUseSnapshots[owner] = ComputerUseSnapshot(
            pid: pid,
            clientPID: clientPID,
            bundleIdentifier: identifier,
            updatedAt: Date(),
            elements: elementSnapshots
        )
        snapshotLock.unlock()
        var result: JSONObject = [
            "app": identifier,
            "displayName": app.localizedName ?? identifier,
            "pid": Int(pid),
            "windowTitle": windowTitle,
            "text": "Window: \"\(windowTitle)\", App: \(app.localizedName ?? identifier).\n" + lines.joined(separator: "\n"),
            "elementCount": elementSnapshots.count,
            "truncated": nextIndex >= 1_000,
        ]
        if includeScreenshot {
            guard CGPreflightScreenCaptureAccess() else {
                throw RPCFailure("SCREEN_CAPTURE_PERMISSION_REQUIRED", "Grant ComputerCTRL Screen Recording permission in System Settings.")
            }
            if let window = computerUseWindow(pid: pid),
               let rawID = window["id"] as? String, let windowID = Int(rawID),
               let image = CGWindowListCreateImage(
                    .null, [.optionIncludingWindow], CGWindowID(windowID),
                    [.boundsIgnoreFraming, .nominalResolution]
               ), let data = pngData(image) {
                result["screenshotBase64"] = data.base64EncodedString()
                result["screenshotMimeType"] = "image/png"
                result["window"] = window
            }
        }
        return result
    }

    private func pngData(_ image: CGImage) -> Data? {
        let data = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(
            data as CFMutableData, UTType.png.identifier as CFString, 1, nil
        ) else { return nil }
        CGImageDestinationAddImage(destination, image, nil)
        return CGImageDestinationFinalize(destination) ? data as Data : nil
    }

    private func activateComputerUseTarget(_ app: NSRunningApplication) throws {
        _ = app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        if let window = computerUseWindow(pid: app.processIdentifier), let element = axWindow(window) {
            _ = AXUIElementPerformAction(element, kAXRaiseAction as CFString)
        }
        let deadline = Date().addingTimeInterval(1.5)
        while Date() < deadline {
            if NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier { return }
            Thread.sleep(forTimeInterval: 0.03)
        }
        throw RPCFailure("TARGET_FOCUS_FAILED", "Could not make \(app.localizedName ?? "the target app") frontmost.")
    }

    private func smoothMove(to target: CGPoint, instant: Bool) throws {
        try ensureAutomationActive()
        guard !instant else {
            rawMove(x: Int(target.x.rounded()), y: Int(target.y.rounded()))
            return
        }
        let start = CGEvent(source: nil)?.location ?? target
        let dx = target.x - start.x, dy = target.y - start.y
        let distance = hypot(dx, dy)
        guard distance >= 1 else { return }
        let duration = min(0.55, max(0.14, 0.11 + log2(1 + distance / 45) * 0.075))
        let steps = max(12, min(55, Int(duration / 0.010)))
        let perpendicular = CGPoint(x: -dy / distance, y: dx / distance)
        let bow = min(18, distance * 0.035)
        for index in 1...steps {
            try ensureAutomationActive()
            let t = Double(index) / Double(steps)
            let eased = t * t * t * (10 - 15 * t + 6 * t * t)
            let arc = sin(eased * .pi) * bow
            let point = CGPoint(
                x: start.x + dx * eased + perpendicular.x * arc,
                y: start.y + dy * eased + perpendicular.y * arc
            )
            rawMove(x: Int(point.x.rounded()), y: Int(point.y.rounded()))
            try interruptibleSleep(duration / Double(steps))
        }
    }

    private func computerUseElement(
        sessionID: String, clientPID: pid_t, app: NSRunningApplication, index: Int
    ) throws -> ResolvedComputerUseElement {
        snapshotLock.lock()
        pruneComputerUseSnapshotsLocked()
        let owner = ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID)
        let snapshot = computerUseSnapshots[owner]
        snapshotLock.unlock()
        guard let snapshot,
              snapshot.clientPID == clientPID,
              snapshot.pid == app.processIdentifier,
              let descriptor = snapshot.elements[index] else {
            throw RPCFailure("STALE_APP_STATE", "Call get_app_state for this app before using element_index.")
        }
        if let element = elementByPath(pid: app.processIdentifier, path: descriptor.path),
           let refreshed = refreshedComputerUseDescriptor(descriptor, element: element) {
            if refreshed.frame != descriptor.frame || refreshed.actions != descriptor.actions {
                var updated = snapshot
                updated.elements[index] = refreshed
                updated.updatedAt = Date()
                snapshotLock.lock()
                if computerUseSnapshots[owner] != nil {
                    computerUseSnapshots[owner] = updated
                }
                snapshotLock.unlock()
            }
            return ResolvedComputerUseElement(descriptor: refreshed, element: element, healed: false)
        }
        let started = Date()
        if let healed = healComputerUseElement(app: app, descriptor: descriptor) {
            var updated = snapshot
            updated.elements[index] = healed.descriptor
            updated.updatedAt = Date()
            snapshotLock.lock()
            computerUseSnapshots[owner] = updated
            snapshotLock.unlock()
            adaptiveStrategies.record(
                bundleIdentifier: snapshot.bundleIdentifier,
                role: descriptor.role,
                action: "element_resolution",
                strategy: "semantic_fingerprint",
                success: true,
                latencyMs: Date().timeIntervalSince(started) * 1_000,
                recovered: true
            )
            return healed
        }
        adaptiveStrategies.record(
            bundleIdentifier: snapshot.bundleIdentifier,
            role: descriptor.role,
            action: "element_resolution",
            strategy: "semantic_fingerprint",
            success: false,
            latencyMs: Date().timeIntervalSince(started) * 1_000,
            failureCode: "AMBIGUOUS_OR_MISSING"
        )
        throw RPCFailure(
            "STALE_ELEMENT",
            "The selected element changed and could not be healed unambiguously; refresh app state before acting."
        )
    }

    private func refreshedComputerUseDescriptor(
        _ descriptor: ComputerUseElementSnapshot,
        element: AXUIElement
    ) -> ComputerUseElementSnapshot? {
        let position = axPoint(element, kAXPositionAttribute as CFString)
        let size = axSize(element, kAXSizeAttribute as CFString)
        let frame = position.flatMap { point in size.map { CGRect(origin: point, size: $0) } }
        let actions = axActionNames(element)
        let score = semanticElementScore(
            expected: SemanticElementFingerprint(
                role: descriptor.role,
                name: descriptor.name,
                frame: descriptor.frame,
                actions: Set(descriptor.actions)
            ),
            candidate: SemanticElementCandidate(
                role: computerUseRole(element),
                names: computerUseNames(element),
                frame: frame,
                actions: Set(actions)
            )
        )
        guard let score, score >= (descriptor.name.isEmpty ? 35 : 100) else { return nil }
        return ComputerUseElementSnapshot(
            path: descriptor.path,
            role: descriptor.role,
            name: descriptor.name,
            frame: frame,
            actions: actions
        )
    }

    private func healComputerUseElement(
        app: NSRunningApplication,
        descriptor: ComputerUseElementSnapshot
    ) -> ResolvedComputerUseElement? {
        let root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, 0.5)
        let rootChildren = axChildren(root)
        let focusedWindow = axElement(axCopy(root, kAXFocusedWindowAttribute as CFString))
        let presentedWindow = rootChildren.first {
            axString($0, kAXRoleAttribute as CFString) == (kAXWindowRole as String)
        } ?? focusedWindow
        guard let presentedWindow,
              let rootIndex = rootChildren.firstIndex(where: { CFEqual($0, presentedWindow) }) else {
            return nil
        }

        struct Candidate {
            let element: AXUIElement
            let path: [Int]
            let frame: CGRect?
            let actions: [String]
            let score: Double
        }
        var candidates: [Candidate] = []
        var visited = 0
        let expectedFingerprint = SemanticElementFingerprint(
            role: descriptor.role,
            name: descriptor.name,
            frame: descriptor.frame,
            actions: Set(descriptor.actions)
        )

        func walk(_ element: AXUIElement, path: [Int], depth: Int) {
            guard depth <= 45, visited < 1_000 else { return }
            visited += 1
            let position = axPoint(element, kAXPositionAttribute as CFString)
            let size = axSize(element, kAXSizeAttribute as CFString)
            let frame = position.flatMap { point in size.map { CGRect(origin: point, size: $0) } }
            let actions = axActionNames(element)
            if let score = semanticElementScore(
                expected: expectedFingerprint,
                candidate: SemanticElementCandidate(
                    role: computerUseRole(element),
                    names: computerUseNames(element),
                    frame: frame,
                    actions: Set(actions)
                )
            ) {
                    candidates.append(Candidate(
                        element: element, path: path, frame: frame, actions: actions, score: score
                    ))
            }
            for (childIndex, child) in axChildren(element).prefix(300).enumerated() {
                walk(child, path: path + [childIndex], depth: depth + 1)
                if visited >= 1_000 { break }
            }
        }
        walk(presentedWindow, path: [rootIndex], depth: 1)
        guard let bestIndex = uniqueSemanticMatchIndex(
            scores: candidates.map(\.score),
            minimum: descriptor.name.isEmpty ? 35 : 100
        ) else {
            return nil
        }
        let best = candidates[bestIndex]
        let healedDescriptor = ComputerUseElementSnapshot(
            path: best.path,
            role: descriptor.role,
            name: descriptor.name,
            frame: best.frame,
            actions: best.actions
        )
        return ResolvedComputerUseElement(
            descriptor: healedDescriptor,
            element: best.element,
            healed: true
        )
    }

    private func waitForComputerUseValue(
        _ expected: String,
        resolved: ResolvedComputerUseElement,
        app: NSRunningApplication,
        timeout: TimeInterval
    ) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        var currentElement = resolved.element
        var currentPath = resolved.descriptor.path
        // Rich editors often update the original AX reference asynchronously.
        // Give cheap exact readback a brief head start before traversing the tree.
        var nextSemanticRebind = Date().addingTimeInterval(min(0.45, timeout * 0.4))
        repeat {
            let current = elementByPath(pid: app.processIdentifier, path: currentPath) ?? currentElement
            if axString(current, kAXValueAttribute as CFString) == expected { return true }
            if Date() >= nextSemanticRebind {
                if focusedSemanticValueMatches(
                    expected, app: app, descriptor: resolved.descriptor
                ) { return true }
                if freshSemanticValueMatches(
                    expected, app: app, descriptor: resolved.descriptor
                ) { return true }
                if let rebound = healComputerUseElement(app: app, descriptor: resolved.descriptor) {
                    currentElement = rebound.element
                    currentPath = rebound.descriptor.path
                    if axString(currentElement, kAXValueAttribute as CFString) == expected { return true }
                }
                nextSemanticRebind = Date().addingTimeInterval(0.20)
            }
            Thread.sleep(forTimeInterval: 0.04)
        } while Date() < deadline
        let current = elementByPath(pid: app.processIdentifier, path: currentPath) ?? currentElement
        return axString(current, kAXValueAttribute as CFString) == expected
    }

    /// Fast verification for applications that replace their editor node while
    /// typing. Focus is singular, but role/name/frame still have to match before
    /// an exact value is accepted as the postcondition.
    private func focusedSemanticValueMatches(
        _ expected: String,
        app: NSRunningApplication,
        descriptor: ComputerUseElementSnapshot
    ) -> Bool {
        let systemWide = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(systemWide, 0.4)
        guard let focused = axElement(axCopy(systemWide, kAXFocusedUIElementAttribute as CFString)) else {
            return false
        }
        var focusedPID: pid_t = 0
        guard AXUIElementGetPid(focused, &focusedPID) == .success,
              focusedPID == app.processIdentifier,
              computerUseRole(focused) == descriptor.role else {
            return false
        }
        let position = axPoint(focused, kAXPositionAttribute as CFString)
        let size = axSize(focused, kAXSizeAttribute as CFString)
        let frame = position.flatMap { point in size.map { CGRect(origin: point, size: $0) } }
        let score = semanticElementScore(
            expected: SemanticElementFingerprint(
                role: descriptor.role,
                name: descriptor.name,
                frame: descriptor.frame,
                actions: Set(descriptor.actions)
            ),
            candidate: SemanticElementCandidate(
                role: descriptor.role,
                names: computerUseNames(focused),
                frame: frame,
                actions: Set(axActionNames(focused))
            )
        )
        guard let score,
              score >= (descriptor.name.isEmpty ? 35 : 100) else {
            return false
        }
        return axString(focused, kAXValueAttribute as CFString) == expected
    }

    /// Verification-only disambiguation. Unlike action healing, this never
    /// chooses an input target: it confirms that one unique semantic candidate
    /// already has the exact requested value.
    private func freshSemanticValueMatches(
        _ expected: String,
        app: NSRunningApplication,
        descriptor: ComputerUseElementSnapshot
    ) -> Bool {
        let root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, 0.8)
        let rootChildren = axChildren(root)
        let focusedWindow = axElement(axCopy(root, kAXFocusedWindowAttribute as CFString))
        let presentedWindow = rootChildren.first {
            axString($0, kAXRoleAttribute as CFString) == (kAXWindowRole as String)
        } ?? focusedWindow
        guard let presentedWindow else { return false }
        let fingerprint = SemanticElementFingerprint(
            role: descriptor.role,
            name: descriptor.name,
            frame: descriptor.frame,
            actions: Set(descriptor.actions)
        )
        var scores: [Double] = []
        var visited = 0
        func walk(_ element: AXUIElement, depth: Int) {
            guard depth <= 45, visited < 1_000 else { return }
            visited += 1
            if computerUseRole(element) == descriptor.role {
                let position = axPoint(element, kAXPositionAttribute as CFString)
                let size = axSize(element, kAXSizeAttribute as CFString)
                let frame = position.flatMap { point in size.map { CGRect(origin: point, size: $0) } }
                if let score = semanticElementScore(
                    expected: fingerprint,
                    candidate: SemanticElementCandidate(
                        role: descriptor.role,
                        names: computerUseNames(element),
                        frame: frame,
                        actions: Set(axActionNames(element))
                    )
                ), axString(element, kAXValueAttribute as CFString) == expected {
                    scores.append(score)
                }
            }
            for child in axChildren(element).prefix(300) {
                walk(child, depth: depth + 1)
                if visited >= 1_000 { break }
            }
        }
        walk(presentedWindow, depth: 1)
        return uniqueSemanticMatchIndex(
            scores: scores,
            minimum: descriptor.name.isEmpty ? 35 : 100
        ) != nil
    }

    private func replaceComputerUseValueByTyping(
        _ value: String,
        resolved: ResolvedComputerUseElement,
        app: NSRunningApplication,
        instant: Bool
    ) throws {
        let editableRoles: Set<String> = ["entry", "search text field", "text", "combo box"]
        guard editableRoles.contains(resolved.descriptor.role) else {
            throw RPCFailure(
                "NO_SAFE_VALUE_FALLBACK",
                "The selected role does not support a safe exact-value typing fallback."
            )
        }
        guard let frame = resolved.descriptor.frame else {
            throw RPCFailure("ELEMENT_HAS_NO_FRAME", "The editable element has no focusable frame.")
        }
        let point = CGPoint(x: frame.midX, y: frame.midY)
        try smoothMove(to: point, instant: instant)
        try click(x: Int(point.x), y: Int(point.y), button: "left", double: false, hold: 0.05)
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier else {
            throw RPCFailure("TARGET_FOCUS_LOST", "The target application lost focus during value recovery.")
        }
        _ = AXUIElementSetAttributeValue(
            resolved.element, kAXFocusedAttribute as CFString, kCFBooleanTrue
        )
        let current = axString(resolved.element, kAXValueAttribute as CFString)
        var fullRange = CFRange(location: 0, length: (current as NSString).length)
        guard let rangeValue = AXValueCreate(.cfRange, &fullRange),
              AXUIElementSetAttributeValue(
                resolved.element, kAXSelectedTextRangeAttribute as CFString, rangeValue
              ) == .success else {
            throw RPCFailure(
                "NO_SAFE_VALUE_FALLBACK",
                "The application would not scope replacement to the selected editable element."
            )
        }
        if value.isEmpty {
            if !current.isEmpty { try key(sequence: "Backspace") }
        } else {
            try typeText(value, delay: 0)
        }
        let timeout = min(5.0, max(1.0, Double(value.count) / 900.0 + 0.75))
        guard waitForComputerUseValue(
            value,
            resolved: resolved,
            app: app,
            timeout: timeout
        ) else {
            let rebound = healComputerUseElement(app: app, descriptor: resolved.descriptor)
            let observed = axString(
                rebound?.element ?? resolved.element,
                kAXValueAttribute as CFString
            )
            throw RPCFailure(
                "VALUE_RECOVERY_NOT_VERIFIED",
                "The fallback input was sent, but exact value readback did not verify it.",
                detail: [
                    "expectedUTF16Length": (value as NSString).length,
                    "observedUTF16Length": (observed as NSString).length,
                    "observedNewlines": observed.filter { $0 == "\n" }.count,
                    "observedCarriageReturns": observed.filter { $0 == "\r" }.count,
                    "observedParagraphSeparators": observed.filter { $0 == "\u{2029}" }.count,
                ]
            )
        }
    }

    private func computerUseAction(
        _ params: JSONObject,
        sessionID: String,
        clientPID: pid_t
    ) throws -> JSONObject {
        let target = try stringParameter(params, "app")!
        let type = try stringParameter(params, "type")!
        let app = try resolveComputerUseApplication(target, launch: false)
        try requireControl(sessionID: sessionID, clientPID: clientPID)
        try ensureApplicationApproved(pid: app.processIdentifier)
        try activateComputerUseTarget(app)
        try ensureAutomationActive()
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier else {
            throw RPCFailure("TARGET_FOCUS_LOST", "The target application lost focus before input could be sent.")
        }
        let movement = (params["movement"] as? String)?.lowercased() ?? "smooth"
        guard movement == "smooth" || movement == "instant" else {
            throw RPCFailure("INVALID_ARGUMENTS", "movement must be smooth or instant.")
        }
        let instant = movement == "instant"
        let elementIndex = try intParameter(params, "elementIndex", required: false)
        let bundleIdentifier = app.bundleIdentifier ?? "pid:\(app.processIdentifier)"
        var healedElement = false
        var actionStrategy = "direct"
        var actionVerified = false

        switch type {
        case "click":
            let point: CGPoint
            if let elementIndex {
                let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
                healedElement = resolved.healed
                guard let frame = resolved.descriptor.frame else { throw RPCFailure("ELEMENT_HAS_NO_FRAME", "The selected element has no clickable frame.") }
                point = CGPoint(x: frame.midX, y: frame.midY)
            } else {
                point = CGPoint(
                    x: try coordinateParameter(params, "x"),
                    y: try coordinateParameter(params, "y")
                )
            }
            try smoothMove(to: point, instant: instant)
            let clickCount = try intParameter(params, "clickCount", required: false) ?? 1
            guard clickCount == 1 || clickCount == 2 else {
                throw RPCFailure("INVALID_ARGUMENTS", "clickCount must be 1 or 2.")
            }
            try click(
                x: Int(point.x.rounded()), y: Int(point.y.rounded()),
                button: try stringParameter(params, "button", required: false) ?? "left",
                double: clickCount == 2,
                hold: 0.06
            )
        case "type_text":
            if let elementIndex {
                let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
                healedElement = resolved.healed
                if let frame = resolved.descriptor.frame {
                    let point = CGPoint(x: frame.midX, y: frame.midY)
                    try smoothMove(to: point, instant: instant)
                    try click(x: Int(point.x), y: Int(point.y), button: "left", double: false, hold: 0.05)
                }
            }
            try typeText(try stringParameter(params, "text")!, delay: 0)
        case "set_value":
            guard let elementIndex else { throw RPCFailure("INVALID_ARGUMENTS", "set_value requires elementIndex.") }
            let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
            healedElement = resolved.healed
            let value = try stringParameter(params, "value")!
            guard value.count <= 100_000 else {
                throw RPCFailure("INVALID_ARGUMENTS", "value exceeds the 100,000-character host limit.")
            }
            let shouldAvoidDirect = adaptiveStrategies.shouldAvoid(
                bundleIdentifier: bundleIdentifier,
                role: resolved.descriptor.role,
                action: "set_value",
                strategy: "ax_direct"
            )
            var directFailed = false
            if !shouldAvoidDirect {
                let started = Date()
                let accepted = AXUIElementSetAttributeValue(
                    resolved.element, kAXValueAttribute as CFString, value as CFTypeRef
                ) == .success
                let applied = accepted && waitForComputerUseValue(
                    value,
                    resolved: resolved,
                    app: app,
                    timeout: 0.25
                )
                adaptiveStrategies.record(
                    bundleIdentifier: bundleIdentifier,
                    role: resolved.descriptor.role,
                    action: "set_value",
                    strategy: "ax_direct",
                    success: applied,
                    latencyMs: Date().timeIntervalSince(started) * 1_000,
                    failureCode: accepted ? "SET_VALUE_NOT_APPLIED" : "SET_VALUE_FAILED"
                )
                if applied {
                    actionStrategy = "ax_direct"
                    actionVerified = true
                } else {
                    directFailed = true
                }
            }
            if !actionVerified {
                let started = Date()
                do {
                    try replaceComputerUseValueByTyping(
                        value, resolved: resolved, app: app, instant: instant
                    )
                    actionStrategy = "focused_exact_replace"
                    actionVerified = true
                    adaptiveStrategies.record(
                        bundleIdentifier: bundleIdentifier,
                        role: resolved.descriptor.role,
                        action: "set_value",
                        strategy: "focused_exact_replace",
                        success: true,
                        latencyMs: Date().timeIntervalSince(started) * 1_000,
                        recovered: directFailed || shouldAvoidDirect
                    )
                } catch let failure as RPCFailure {
                    adaptiveStrategies.record(
                        bundleIdentifier: bundleIdentifier,
                        role: resolved.descriptor.role,
                        action: "set_value",
                        strategy: "focused_exact_replace",
                        success: false,
                        latencyMs: Date().timeIntervalSince(started) * 1_000,
                        failureCode: failure.code
                    )
                    throw failure
                }
            }
        case "select_text":
            guard let elementIndex else { throw RPCFailure("INVALID_ARGUMENTS", "select_text requires elementIndex.") }
            let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
            healedElement = resolved.healed
            let element = resolved.element
            let needle = try stringParameter(params, "text")!
            guard !needle.isEmpty, needle.count <= 20_000 else {
                throw RPCFailure("INVALID_ARGUMENTS", "select_text text must contain 1 to 20000 characters.")
            }
            let value = axString(element, kAXValueAttribute as CFString)
            let prefix = try stringParameter(params, "prefix", required: false) ?? ""
            let suffix = try stringParameter(params, "suffix", required: false) ?? ""
            guard prefix.count <= 20_000, suffix.count <= 20_000 else {
                throw RPCFailure("INVALID_ARGUMENTS", "select_text prefix and suffix may contain at most 20000 characters.")
            }
            let search = prefix + needle + suffix
            let enclosingRange = (value as NSString).range(of: search)
            guard enclosingRange.location != NSNotFound else {
                throw RPCFailure("TEXT_NOT_FOUND", "The requested text is not present in the selected element.")
            }
            let baseLocation = enclosingRange.location + (prefix as NSString).length
            let selectionType = (try stringParameter(params, "selectionType", required: false) ?? "text").lowercased()
            var selectedRange: CFRange
            switch selectionType {
            case "text": selectedRange = CFRange(location: baseLocation, length: (needle as NSString).length)
            case "cursor_before": selectedRange = CFRange(location: baseLocation, length: 0)
            case "cursor_after": selectedRange = CFRange(location: baseLocation + (needle as NSString).length, length: 0)
            default: throw RPCFailure("INVALID_ARGUMENTS", "selectionType must be text, cursor_before, or cursor_after.")
            }
            guard let rangeValue = AXValueCreate(.cfRange, &selectedRange),
                  AXUIElementSetAttributeValue(element, kAXSelectedTextRangeAttribute as CFString, rangeValue) == .success else {
                throw RPCFailure("SELECT_TEXT_FAILED", "The selected element does not support text selection.")
            }
        case "press_key":
            try key(sequence: try stringParameter(params, "key")!)
        case "scroll":
            let point: CGPoint
            if let elementIndex {
                let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
                healedElement = resolved.healed
                point = resolved.descriptor.frame.map { CGPoint(x: $0.midX, y: $0.midY) } ?? (CGEvent(source: nil)?.location ?? .zero)
            } else {
                point = CGEvent(source: nil)?.location ?? .zero
            }
            try smoothMove(to: point, instant: instant)
            let pages = max(1, min(20, try intParameter(params, "pages", required: false) ?? 1))
            let direction = (try stringParameter(params, "direction", required: false) ?? "down").lowercased()
            let horizontal: Int
            let vertical: Int
            switch direction {
            case "up", "u": horizontal = 0; vertical = -600 * pages
            case "down", "d": horizontal = 0; vertical = 600 * pages
            case "left", "l": horizontal = -600 * pages; vertical = 0
            case "right", "r": horizontal = 600 * pages; vertical = 0
            default: throw RPCFailure("INVALID_ARGUMENTS", "direction must be up, down, left, or right.")
            }
            try pixelScroll(horizontal: horizontal, vertical: vertical, flags: [])
        case "drag":
            let from = CGPoint(
                x: try coordinateParameter(params, "fromX"),
                y: try coordinateParameter(params, "fromY")
            )
            let to = CGPoint(
                x: try coordinateParameter(params, "toX"),
                y: try coordinateParameter(params, "toY")
            )
            try smoothMove(to: from, instant: instant)
            try dragPath([
                (Int(from.x), Int(from.y)),
                (Int((from.x + to.x) / 2), Int((from.y + to.y) / 2)),
                (Int(to.x), Int(to.y)),
            ], flags: [])
        case "secondary_action":
            guard let elementIndex else { throw RPCFailure("INVALID_ARGUMENTS", "secondary_action requires elementIndex.") }
            let resolved = try computerUseElement(sessionID: sessionID, clientPID: clientPID, app: app, index: elementIndex)
            healedElement = resolved.healed
            let descriptor = resolved.descriptor
            let element = resolved.element
            let requested = try stringParameter(params, "action")!
            guard !requested.isEmpty, requested.count <= 200 else {
                throw RPCFailure("INVALID_ARGUMENTS", "secondary action must contain 1 to 200 characters.")
            }
            let normalized = requested.hasPrefix("AX") ? requested : "AX" + requested.replacingOccurrences(of: " ", with: "")
            guard descriptor.actions.contains(normalized),
                  AXUIElementPerformAction(element, normalized as CFString) == .success else {
                throw RPCFailure("SECONDARY_ACTION_FAILED", "The selected element does not expose \(requested).")
            }
        default:
            throw RPCFailure("INVALID_ARGUMENTS", "Unsupported Computer Use action type: \(type).")
        }
        var result: JSONObject = [
            "success": true,
            "app": bundleIdentifier,
            "type": type,
            "healedElement": healedElement,
            "pointer": [
                "x": Int((CGEvent(source: nil)?.location.x ?? 0).rounded()),
                "y": Int((CGEvent(source: nil)?.location.y ?? 0).rounded()),
            ],
        ]
        if type == "set_value" {
            result["strategy"] = actionStrategy
            result["verified"] = actionVerified
            result["adaptiveLearning"] = adaptiveStrategies.summary()
        }
        return result
    }

    private func endSession(sessionID: String, clientPID: pid_t) -> JSONObject {
        var released = false
        stateLock.lock()
        expireLeaseLocked()
        if lease?.owner == ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID) {
            lease = nil
            released = true
        }
        stateLock.unlock()
        snapshotLock.lock()
        computerUseSnapshots.removeValue(
            forKey: ControlLeaseOwner(sessionID: sessionID, clientPID: clientPID)
        )
        snapshotLock.unlock()
        if released { notifyStateChanged() }
        return [
            "released": released,
            "control": leaseStatus(caller: sessionID, clientPID: clientPID),
        ]
    }

    private func leaseStatus(caller: String, clientPID: pid_t) -> JSONObject {
        stateLock.lock(); defer { stateLock.unlock() }
        expireLeaseLocked()
        guard let current = lease else {
            return ["kind": "available", "ownedByCaller": false]
        }
        return [
            "kind": current.owner == ControlLeaseOwner(sessionID: caller, clientPID: clientPID) ? "owned" : "blocked",
            "sessionId": current.owner.sessionID,
            "clientPid": current.owner.clientPID,
            "expiresAt": Int(current.expiresAt.timeIntervalSince1970 * 1_000),
            "ownedByCaller": current.owner == ControlLeaseOwner(sessionID: caller, clientPID: clientPID),
        ]
    }

    private func expireLeaseLocked() {
        guard let current = lease else { return }
        let processAlive = Darwin.kill(current.owner.clientPID, 0) == 0 || errno == EPERM
        if current.expiresAt <= Date() || !processAlive {
            lease = nil
            snapshotLock.lock()
            computerUseSnapshots.removeValue(forKey: current.owner)
            snapshotLock.unlock()
        }
    }

    private func pruneComputerUseSnapshotsLocked(now: Date = Date()) {
        let cutoff = now.addingTimeInterval(-900)
        computerUseSnapshots = computerUseSnapshots.filter { $0.value.updatedAt >= cutoff }
        if computerUseSnapshots.count >= 64 {
            let overflow = computerUseSnapshots.count - 63
            let oldest = computerUseSnapshots
                .sorted { $0.value.updatedAt < $1.value.updatedAt }
                .prefix(overflow)
            for item in oldest { computerUseSnapshots.removeValue(forKey: item.key) }
        }
    }

    private func computerUseSnapshotSummary() -> JSONObject {
        snapshotLock.lock(); defer { snapshotLock.unlock() }
        pruneComputerUseSnapshotsLocked()
        return [
            "sessionCount": computerUseSnapshots.count,
            "elementCount": computerUseSnapshots.values.reduce(0) { $0 + $1.elements.count },
            "capacity": 64,
            "ttlSeconds": 900,
            "contentPersisted": false,
        ]
    }

    // MARK: - Per-application approval

    private func persistentApprovedBundleIDs() -> Set<String> {
        Set(UserDefaults.standard.stringArray(forKey: "approvedBundleIdentifiers") ?? [])
    }

    private func ensureApplicationApproved(pid: pid_t?) throws {
        guard let pid, pid > 0, pid != ProcessInfo.processInfo.processIdentifier,
              let app = NSRunningApplication(processIdentifier: pid) else {
            throw RPCFailure("TARGET_APP_UNAVAILABLE", "Could not identify the target application.")
        }
        let identifier = app.bundleIdentifier ?? "pid:\(pid)"
        if isAnyApplicationAllowed() { return }
        stateLock.lock()
        let allowedOnce = approvedOnce.contains(identifier)
        stateLock.unlock()
        if allowedOnce || persistentApprovedBundleIDs().contains(identifier) { return }

        var decision: NSApplication.ModalResponse = .abort
        DispatchQueue.main.sync {
            let name = app.localizedName ?? identifier
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "Allow ComputerCTRL to control \(name)?"
            alert.informativeText = "An agent requested input in \(name) (\(identifier)). The pending action will not run unless you approve it here."
            alert.addButton(withTitle: "Allow Once")
            alert.addButton(withTitle: "Always Allow")
            alert.addButton(withTitle: "Deny")
            NSApp.activate(ignoringOtherApps: true)
            decision = alert.runModal()
            _ = app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        }

        if decision == .alertFirstButtonReturn {
            stateLock.lock()
            approvedOnce.insert(identifier)
            stateLock.unlock()
            return
        }
        if decision == .alertSecondButtonReturn {
            var approved = persistentApprovedBundleIDs()
            approved.insert(identifier)
            UserDefaults.standard.set(Array(approved).sorted(), forKey: "approvedBundleIdentifiers")
            notifyStateChanged()
            return
        }
        throw RPCFailure("APP_CONTROL_DENIED", "The user denied control of \(app.localizedName ?? identifier).")
    }

    // MARK: - Capture and windows

    private func displaySize() -> (width: Int, height: Int) {
        let bounds = CGDisplayBounds(CGMainDisplayID())
        return (Int(bounds.width.rounded()), Int(bounds.height.rounded()))
    }

    private func capture(path: String, region: JSONObject?, windowID: Int?) throws {
        guard CGPreflightScreenCaptureAccess() else {
            throw RPCFailure("SCREEN_CAPTURE_PERMISSION_REQUIRED", "Grant ComputerCTRL Screen Recording permission in System Settings.")
        }
        let source: CGImage
        if let windowID {
            guard let image = CGWindowListCreateImage(
                .null,
                [.optionIncludingWindow],
                CGWindowID(windowID),
                [.boundsIgnoreFraming, .nominalResolution]
            ) else {
                throw RPCFailure("CAPTURE_FAILED", "Could not capture window \(windowID).")
            }
            source = image
        } else {
            let bounds: CGRect
            if let region {
                let x = try coordinateParameter(region, "x")
                let y = try coordinateParameter(region, "y")
                let width = try dimensionParameter(region, "width")
                let height = try dimensionParameter(region, "height")
                guard Int64(width) * Int64(height) <= 100_000_000 else {
                    throw RPCFailure("INVALID_CAPTURE_REGION", "Capture regions may contain at most 100 million pixels.")
                }
                bounds = CGRect(x: x, y: y, width: width, height: height)
            } else {
                bounds = CGDisplayBounds(CGMainDisplayID())
            }
            guard let image = CGWindowListCreateImage(
                bounds,
                [.optionOnScreenOnly],
                kCGNullWindowID,
                [.nominalResolution]
            ) else {
                throw RPCFailure("CAPTURE_FAILED", "Could not capture the requested display region.")
            }
            source = image
        }

        let url = URL(fileURLWithPath: path)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        guard let data = pngData(source) else {
            throw RPCFailure("CAPTURE_WRITE_FAILED", "Could not encode the PNG capture.")
        }
        do {
            try data.write(to: url, options: .atomic)
        } catch {
            throw RPCFailure("CAPTURE_WRITE_FAILED", "Could not write the PNG capture.")
        }
        guard chmod(path, 0o600) == 0 else {
            throw RPCFailure("CAPTURE_WRITE_FAILED", "Could not secure the PNG capture permissions.")
        }
    }

    private func visionOCR(path: String) throws -> [JSONObject] {
        var info = stat()
        guard lstat(path, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_uid == geteuid(),
              info.st_size > 0, info.st_size <= 64 * 1_024 * 1_024 else {
            throw RPCFailure(
                "UNSAFE_OCR_SOURCE",
                "Vision OCR requires an owned regular image no larger than 64 MiB."
            )
        }
        let url = URL(fileURLWithPath: path)
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
              image.width > 0, image.height > 0,
              Int64(image.width) * Int64(image.height) <= 100_000_000 else {
            throw RPCFailure("OCR_IMAGE_INVALID", "Vision could not decode the bounded OCR image.")
        }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = true
        request.minimumTextHeight = 0.006
        do {
            try VNImageRequestHandler(cgImage: image, orientation: .up).perform([request])
        } catch {
            throw RPCFailure("OCR_FAILED", "Apple Vision could not recognize the image safely.")
        }
        let observations = (request.results ?? []).prefix(500)
        return observations.compactMap { observation -> JSONObject? in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            let text = candidate.string
                .replacingOccurrences(of: "\r", with: " ")
                .replacingOccurrences(of: "\n", with: " ")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { return nil }
            let box = observation.boundingBox
            let x = Int((box.minX * CGFloat(image.width)).rounded())
            let y = Int(((1 - box.maxY) * CGFloat(image.height)).rounded())
            let width = max(1, Int((box.width * CGFloat(image.width)).rounded()))
            let height = max(1, Int((box.height * CGFloat(image.height)).rounded()))
            return [
                "text": String(text.prefix(500)),
                "x": x, "y": y, "w": width, "h": height,
                "cx": x + width / 2, "cy": y + height / 2,
                "conf": Int((candidate.confidence * 100).rounded()),
                "src": "ocr", "native": "macos-vision",
            ]
        }
    }

    private func windows() -> [JSONObject] {
        guard let raw = CGWindowListCopyWindowInfo(
            [.optionOnScreenOnly, .excludeDesktopElements],
            kCGNullWindowID
        ) as? [[String: Any]] else { return [] }
        var result: [JSONObject] = []
        for item in raw {
            let layer = (item[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
            guard layer == 0,
                  let windowID = (item[kCGWindowNumber as String] as? NSNumber)?.intValue,
                  let pid = (item[kCGWindowOwnerPID as String] as? NSNumber)?.intValue,
                  let boundsDictionary = item[kCGWindowBounds as String] as? NSDictionary,
                  let bounds = CGRect(dictionaryRepresentation: boundsDictionary),
                  bounds.width > 1, bounds.height > 1 else { continue }
            let owner = item[kCGWindowOwnerName as String] as? String ?? ""
            let title = item[kCGWindowName as String] as? String ?? ""
            guard !owner.isEmpty || !title.isEmpty else { continue }
            result.append([
                "id": String(windowID), "pid": pid, "owner": owner,
                "name": String((title.isEmpty ? owner : title).prefix(200)),
                "title": String(title.prefix(200)),
                "x": Int(bounds.origin.x.rounded()), "y": Int(bounds.origin.y.rounded()),
                "w": Int(bounds.width.rounded()), "h": Int(bounds.height.rounded()),
            ])
        }
        return result
    }

    private func describe(x: Int, y: Int) -> JSONObject? {
        windows().first {
            guard let left = $0["x"] as? Int, let top = $0["y"] as? Int,
                  let width = $0["w"] as? Int, let height = $0["h"] as? Int else { return false }
            return x >= left && x <= left + width && y >= top && y <= top + height
        }
    }

    private func targetPID(x: Int, y: Int) -> pid_t? {
        (describe(x: x, y: y)?["pid"] as? Int).map(pid_t.init)
    }

    private func resolveWindow(_ rawReference: Any?) throws -> JSONObject {
        guard let reference = rawReference else {
            throw RPCFailure("INVALID_ARGUMENTS", "ref is required.")
        }
        let query = String(describing: reference).lowercased()
        let listing = windows()
        if let exact = listing.first(where: { ($0["id"] as? String) == String(describing: reference) }) { return exact }
        if let match = listing.first(where: {
            (($0["name"] as? String)?.lowercased().contains(query) == true) ||
            (($0["owner"] as? String)?.lowercased().contains(query) == true)
        }) { return match }
        throw RPCFailure("WINDOW_NOT_FOUND", "No visible window matches \(reference).")
    }

    // MARK: - Input

    private func rawMove(x: Int, y: Int, flags: CGEventFlags = []) {
        let event = CGEvent(
            mouseEventSource: nil,
            mouseType: .mouseMoved,
            mouseCursorPosition: CGPoint(x: x, y: y),
            mouseButton: .left
        )
        event?.flags = flags
        event?.post(tap: .cghidEventTap)
    }

    private func mouseDefinition(_ button: String) throws -> (CGMouseButton, CGEventType, CGEventType, CGEventType) {
        switch button.lowercased() {
        case "left": return (.left, .leftMouseDown, .leftMouseUp, .leftMouseDragged)
        case "right": return (.right, .rightMouseDown, .rightMouseUp, .rightMouseDragged)
        case "middle": return (.center, .otherMouseDown, .otherMouseUp, .otherMouseDragged)
        default: throw RPCFailure("INVALID_ARGUMENTS", "button must be left, right, or middle.")
        }
    }

    private func rawMouse(
        type: CGEventType,
        button: CGMouseButton,
        x: Int,
        y: Int,
        clickState: Int64 = 1,
        flags: CGEventFlags = []
    ) {
        let event = CGEvent(
            mouseEventSource: nil,
            mouseType: type,
            mouseCursorPosition: CGPoint(x: x, y: y),
            mouseButton: button
        )
        event?.setIntegerValueField(.mouseEventClickState, value: clickState)
        event?.flags = flags
        event?.post(tap: .cghidEventTap)
    }

    private func click(
        x: Int,
        y: Int,
        button: String,
        double: Bool,
        hold: Double,
        flags: CGEventFlags = []
    ) throws {
        let (mouseButton, down, up, _) = try mouseDefinition(button)
        rawMove(x: x, y: y, flags: flags)
        for index in 0..<(double ? 2 : 1) {
            try ensureAutomationActive()
            let state: Int64 = double ? Int64(index + 1) : 1
            rawMouse(type: down, button: mouseButton, x: x, y: y, clickState: state, flags: flags)
            do {
                try interruptibleSleep(max(0, min(hold, 1)))
            } catch {
                rawMouse(type: up, button: mouseButton, x: x, y: y, clickState: state, flags: flags)
                throw error
            }
            rawMouse(type: up, button: mouseButton, x: x, y: y, clickState: state, flags: flags)
            if double, index == 0 { try interruptibleSleep(0.08) }
        }
    }

    private func drag(
        x1: Int,
        y1: Int,
        x2: Int,
        y2: Int,
        steps: Int,
        stepSeconds: Double,
        dragAndDrop: Bool,
        flags: CGEventFlags = []
    ) throws {
        let (button, down, up, dragged) = try mouseDefinition("left")
        let count = max(2, min(steps, 500))
        try ensureAutomationActive()
        rawMove(x: x1, y: y1, flags: flags)
        rawMouse(type: down, button: button, x: x1, y: y1, flags: flags)
        var last = (x: x1, y: y1)
        do {
            if dragAndDrop { try interruptibleSleep(0.15) }
            for index in 1...count {
                try ensureAutomationActive()
                let x = Int((Double(x1) + Double(x2 - x1) * Double(index) / Double(count)).rounded())
                let y = Int((Double(y1) + Double(y2 - y1) * Double(index) / Double(count)).rounded())
                last = (x, y)
                rawMouse(type: dragged, button: button, x: x, y: y, flags: flags)
                try interruptibleSleep(max(0, min(stepSeconds, 0.25)))
            }
            if dragAndDrop { try interruptibleSleep(0.35) }
        } catch {
            rawMouse(type: up, button: button, x: last.x, y: last.y, flags: flags)
            throw error
        }
        rawMouse(type: up, button: button, x: x2, y: y2, flags: flags)
    }

    private func scroll(amount: Int) throws {
        guard amount != 0, (-100...100).contains(amount) else {
            throw RPCFailure("INVALID_ARGUMENTS", "amount must be between -100 and 100 and non-zero.")
        }
        for _ in 0..<abs(amount) {
            try ensureAutomationActive()
            CGEvent(
                scrollWheelEvent2Source: nil,
                units: .line,
                wheelCount: 1,
                wheel1: Int32(amount > 0 ? 1 : -1),
                wheel2: 0,
                wheel3: 0
            )?.post(tap: .cghidEventTap)
        }
    }

    private func modifierFlags(_ rawKeys: Any?) throws -> CGEventFlags {
        guard let rawKeys else { return [] }
        guard let keys = rawKeys as? [String], keys.count <= 8 else {
            throw RPCFailure("INVALID_ARGUMENTS", "Mouse action keys must be an array of at most 8 modifiers.")
        }
        var flags: CGEventFlags = []
        for raw in keys {
            switch raw.lowercased() {
            case "shift": flags.insert(.maskShift)
            case "ctrl", "control": flags.insert(.maskControl)
            case "alt", "option": flags.insert(.maskAlternate)
            case "cmd", "command", "super", "meta": flags.insert(.maskCommand)
            default: throw RPCFailure("UNSUPPORTED_KEY", "Unsupported mouse modifier: \(raw).")
            }
        }
        return flags
    }

    private func actionPoint(_ raw: Any?) throws -> (x: Int, y: Int) {
        guard let point = raw as? JSONObject else {
            throw RPCFailure("INVALID_ARGUMENTS", "Drag path entries must be coordinate objects.")
        }
        let x = try coordinateParameter(point, "x")
        let y = try coordinateParameter(point, "y")
        return (x, y)
    }

    private func dragPath(_ points: [(x: Int, y: Int)], flags: CGEventFlags) throws {
        guard points.count >= 2, points.count <= 500 else {
            throw RPCFailure("INVALID_ARGUMENTS", "Drag path must contain 2 to 500 points.")
        }
        let (button, down, up, dragged) = try mouseDefinition("left")
        let first = points[0]
        try ensureAutomationActive()
        rawMove(x: first.x, y: first.y, flags: flags)
        rawMouse(type: down, button: button, x: first.x, y: first.y, flags: flags)
        var last = first
        do {
            for point in points.dropFirst() {
                try ensureAutomationActive()
                last = point
                rawMouse(type: dragged, button: button, x: point.x, y: point.y, flags: flags)
                try interruptibleSleep(0.012)
            }
        } catch {
            rawMouse(type: up, button: button, x: last.x, y: last.y, flags: flags)
            throw error
        }
        rawMouse(type: up, button: button, x: last.x, y: last.y, flags: flags)
    }

    private func pixelScroll(horizontal: Int, vertical: Int, flags: CGEventFlags) throws {
        guard (-100_000...100_000).contains(horizontal),
              (-100_000...100_000).contains(vertical) else {
            throw RPCFailure("INVALID_ARGUMENTS", "Scroll deltas exceed the supported range.")
        }
        let clamp: (Int) -> Int32 = { value in
            Int32(max(Int(Int32.min), min(Int(Int32.max), value)))
        }
        let event = CGEvent(
            scrollWheelEvent2Source: nil,
            units: .pixel,
            wheelCount: 2,
            wheel1: clamp(-vertical),
            wheel2: clamp(-horizontal),
            wheel3: 0
        )
        event?.flags = flags
        event?.post(tap: .cghidEventTap)
    }

    private func normalizedComputerKey(_ raw: String) -> String {
        let aliases = [
            "esc": "escape", "spacebar": "space", "arrowup": "up",
            "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
        ]
        return raw.split(separator: "+").map { component in
            let lowered = component.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return aliases[lowered] ?? lowered
        }.joined(separator: "+")
    }

    private func executeComputerActions(
        _ actions: [JSONObject],
        sessionID: String,
        clientPID: pid_t
    ) throws -> JSONObject {
        var summaries: [JSONObject] = []
        for (index, action) in actions.enumerated() {
            let type = try stringParameter(action, "type")!
            do {
                switch type {
                case "click", "double_click":
                    let x = try coordinateParameter(action, "x")
                    let y = try coordinateParameter(action, "y")
                    try prepareMutation(sessionID: sessionID, clientPID: clientPID, targetPID: targetPID(x: x, y: y))
                    try click(
                        x: x, y: y,
                        button: try stringParameter(action, "button", required: false) ?? "left",
                        double: type == "double_click", hold: 0.02,
                        flags: try modifierFlags(action["keys"])
                    )
                case "move":
                    try prepareMutation(sessionID: sessionID, clientPID: clientPID)
                    rawMove(
                        x: try coordinateParameter(action, "x"),
                        y: try coordinateParameter(action, "y")
                    )
                case "drag":
                    guard let rawPath = action["path"] as? [Any] else {
                        throw RPCFailure("INVALID_ARGUMENTS", "drag.path must be an array.")
                    }
                    guard (2...500).contains(rawPath.count) else {
                        throw RPCFailure("INVALID_ARGUMENTS", "Drag path must contain 2 to 500 points.")
                    }
                    let points = try rawPath.map(actionPoint)
                    try prepareMutation(
                        sessionID: sessionID,
                        clientPID: clientPID,
                        targetPID: targetPID(x: points[0].x, y: points[0].y)
                    )
                    try dragPath(points, flags: try modifierFlags(action["keys"]))
                case "scroll":
                    let x = try coordinateParameter(action, "x")
                    let y = try coordinateParameter(action, "y")
                    try prepareMutation(sessionID: sessionID, clientPID: clientPID, targetPID: targetPID(x: x, y: y))
                    let flags = try modifierFlags(action["keys"])
                    rawMove(x: x, y: y, flags: flags)
                    try pixelScroll(
                        horizontal: try intParameter(action, "scroll_x", required: false) ?? 0,
                        vertical: try intParameter(action, "scroll_y")!,
                        flags: flags
                    )
                case "keypress":
                    guard let keys = action["keys"] as? [String], !keys.isEmpty, keys.count <= 20 else {
                        throw RPCFailure("INVALID_ARGUMENTS", "keypress.keys must contain 1 to 20 strings.")
                    }
                    try prepareMutation(sessionID: sessionID, clientPID: clientPID)
                    for item in keys { try key(sequence: normalizedComputerKey(item)) }
                case "type", "paste":
                    try prepareMutation(sessionID: sessionID, clientPID: clientPID)
                    try typeText(try stringParameter(action, "text")!, delay: 0)
                case "wait":
                    let seconds = try doubleParameter(action, "seconds", default: 2)
                    guard seconds >= 0, seconds <= 5 else {
                        throw RPCFailure("INVALID_ARGUMENTS", "wait.seconds must be between 0 and 5.")
                    }
                    try interruptibleSleep(seconds)
                case "screenshot":
                    break
                default:
                    throw RPCFailure("INVALID_ARGUMENTS", "Unsupported computer action type: \(type).")
                }
                summaries.append(["index": index, "type": type])
            } catch let failure as RPCFailure {
                throw RPCFailure(
                    failure.code,
                    "Computer action batch stopped safely at action \(index) (\(type)): \(failure.message)",
                    detail: ["index": index, "type": type]
                )
            }
        }
        return ["success": true, "optimized": true, "count": summaries.count, "actions": summaries]
    }

    private let keycodes: [String: CGKeyCode] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
        "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
        "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
        "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29,
        "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
        "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
        ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49,
        "`": 50, "backspace": 51, "escape": 53, "delete": 117, "home": 115,
        "pageup": 116, "end": 119, "pagedown": 121, "left": 123, "right": 124,
        "down": 125, "up": 126, "f1": 122, "f2": 120, "f3": 99, "f4": 118,
        "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
        "f11": 103, "f12": 111, "command": 55, "cmd": 55,
        "shift": 56, "option": 58, "alt": 58, "control": 59, "ctrl": 59,
    ]

    private func key(sequence: String) throws {
        try ensureAutomationActive()
        guard !sequence.isEmpty, sequence.count <= 100 else {
            throw RPCFailure("INVALID_ARGUMENTS", "Key sequences must contain 1 to 100 characters.")
        }
        let parts = sequence.lowercased().split(separator: "+").map(String.init)
        guard let rawTarget = parts.last else { return }
        let aliases = ["esc": "escape", "spacebar": "space"]
        let target = aliases[rawTarget] ?? rawTarget
        guard let code = keycodes[target] else {
            throw RPCFailure("UNSUPPORTED_KEY", "Unsupported macOS key: \(rawTarget).")
        }
        var flags: CGEventFlags = []
        for modifier in parts.dropLast() {
            switch modifier {
            case "shift": flags.insert(.maskShift)
            case "ctrl", "control": flags.insert(.maskControl)
            case "alt", "option": flags.insert(.maskAlternate)
            case "cmd", "command", "super", "meta": flags.insert(.maskCommand)
            default: throw RPCFailure("UNSUPPORTED_KEY", "Unsupported macOS modifier: \(modifier).")
            }
        }
        let down = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true)
        let up = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false)
        down?.flags = flags; up?.flags = flags
        down?.post(tap: .cghidEventTap)
        do {
            try interruptibleSleep(0.012)
        } catch {
            up?.post(tap: .cghidEventTap)
            throw error
        }
        up?.post(tap: .cghidEventTap)
    }

    private func typeText(_ text: String, delay: Double) throws {
        guard text.count <= 100_000 else {
            throw RPCFailure("INVALID_ARGUMENTS", "Text exceeds the 100,000-character host limit.")
        }
        for (index, character) in text.enumerated() {
            try ensureAutomationActive()
            let units = Array(String(character).utf16)
            let down = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true)
            let up = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false)
            units.withUnsafeBufferPointer { buffer in
                guard let base = buffer.baseAddress else { return }
                down?.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: base)
                up?.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: base)
            }
            down?.post(tap: .cghidEventTap); up?.post(tap: .cghidEventTap)
            if delay > 0 {
                try interruptibleSleep(min(delay, 1))
            } else if (index + 1).isMultiple(of: 64) {
                // Keep the event queue bounded. Without short drains, rich editors can accept
                // the post calls but drop the tail of long text bursts asynchronously.
                try interruptibleSleep(0.02)
            }
        }
    }

    // MARK: - Accessibility

    private func axCopy(_ element: AXUIElement, _ attribute: CFString) -> CFTypeRef? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, attribute, &value) == .success else { return nil }
        return value
    }

    private func axString(_ element: AXUIElement, _ attribute: CFString) -> String {
        axCopy(element, attribute) as? String ?? ""
    }

    private func axPoint(_ element: AXUIElement, _ attribute: CFString) -> CGPoint? {
        guard let raw = axCopy(element, attribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        var point = CGPoint.zero
        return AXValueGetValue(raw as! AXValue, .cgPoint, &point) ? point : nil
    }

    private func axSize(_ element: AXUIElement, _ attribute: CFString) -> CGSize? {
        guard let raw = axCopy(element, attribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        var size = CGSize.zero
        return AXValueGetValue(raw as! AXValue, .cgSize, &size) ? size : nil
    }

    private func axChildren(_ element: AXUIElement) -> [AXUIElement] {
        axCopy(element, kAXChildrenAttribute as CFString) as? [AXUIElement] ?? []
    }

    private func axElement(_ value: CFTypeRef?) -> AXUIElement? {
        guard let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        return unsafeBitCast(value, to: AXUIElement.self)
    }

    private func frontmostPID() -> pid_t? {
        NSWorkspace.shared.frontmostApplication?.processIdentifier ??
        windows().first.flatMap { ($0["pid"] as? Int).map(pid_t.init) }
    }

    private func accessibilityMarks(width: Int, height: Int, pid: pid_t?) -> (marks: [JSONObject], hostRects: [[Int]]) {
        guard AXIsProcessTrusted(), let targetPID = pid ?? frontmostPID() else { return ([], []) }
        let root = AXUIElementCreateApplication(targetPID)
        AXUIElementSetMessagingTimeout(root, 0.35)
        var marks: [JSONObject] = []
        var hostRects: [[Int]] = []
        let namedRoles = Set(roleMap.keys).union([kAXWindowRole as String])

        func walk(_ element: AXUIElement, path: [Int], depth: Int) {
            guard depth <= 45, marks.count < 500 else { return }
            let role = axString(element, kAXRoleAttribute as CFString)
            let title = axString(element, kAXTitleAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
            let description = axString(element, kAXDescriptionAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
            let value = [kAXStaticTextRole as String, kAXTextFieldRole as String].contains(role)
                ? axString(element, kAXValueAttribute as CFString).trimmingCharacters(in: .whitespacesAndNewlines)
                : ""
            let name = !title.isEmpty ? title : (!description.isEmpty ? description : value)
            let position = axPoint(element, kAXPositionAttribute as CFString)
            let size = axSize(element, kAXSizeAttribute as CFString)

            if role == (kAXWindowRole as String), !name.isEmpty, let position, let size {
                let label = name.lowercased()
                if ["grok", "claude", "computerctrl", "computer-use", "codex", "cursor", "chatgpt"].contains(where: label.contains) {
                    hostRects.append([Int(position.x), Int(position.y), Int(size.width), Int(size.height)])
                    return
                }
            }

            if let mapped = roleMap[role], let position, let size {
                let x = Int(position.x.rounded()), y = Int(position.y.rounded())
                let w = Int(size.width.rounded()), h = Int(size.height.rounded())
                let visible = w > 0 && h > 0 && x + w >= 0 && y + h >= 0 && x < width && y < height
                let keep = interactiveRoles.contains(role) || (namedRoles.contains(role) && !name.isEmpty)
                if visible && keep {
                    marks.append([
                        "text": name.isEmpty ? mapped : name,
                        "role": mapped,
                        "x": x, "y": y, "w": w, "h": h,
                        "cx": x + w / 2, "cy": y + h / 2,
                        "conf": 100, "src": "a11y", "apath": path,
                        "native": "macos-app", "pid": Int(targetPID),
                    ])
                }
            }

            for (index, child) in axChildren(element).prefix(200).enumerated() {
                walk(child, path: path + [index], depth: depth + 1)
                if marks.count >= 500 { break }
            }
        }

        walk(root, path: [], depth: 0)
        return (marks, hostRects)
    }

    private func elementByPath(pid: pid_t, path: [Int]) -> AXUIElement? {
        var element = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(element, 0.5)
        for index in path {
            let children = axChildren(element)
            guard index >= 0, index < children.count else { return nil }
            element = children[index]
        }
        AXUIElementSetMessagingTimeout(element, 1.5)
        return element
    }

    private func actionByPath(pid: pid_t, path: [Int], role: String, name: String) -> String? {
        guard let element = elementByPath(pid: pid, path: path) else { return nil }
        let mapped = roleMap[axString(element, kAXRoleAttribute as CFString)]
        let actualName = [
            axString(element, kAXTitleAttribute as CFString),
            axString(element, kAXDescriptionAttribute as CFString),
            mapped ?? "",
        ].first { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty } ?? ""
        guard mapped == role, actualName == name else { return nil }
        var rawActions: CFArray?
        guard AXUIElementCopyActionNames(element, &rawActions) == .success,
              let actions = rawActions as? [String],
              let preferred = [kAXPressAction as String, kAXPickAction as String, kAXConfirmAction as String]
                .first(where: actions.contains) else { return nil }
        return AXUIElementPerformAction(element, preferred as CFString) == .success ? preferred : nil
    }

    private func axWindow(_ window: JSONObject) -> AXUIElement? {
        guard let pid = window["pid"] as? Int else { return nil }
        let app = AXUIElementCreateApplication(pid_t(pid))
        AXUIElementSetMessagingTimeout(app, 0.7)
        let candidates = axCopy(app, kAXWindowsAttribute as CFString) as? [AXUIElement] ?? []
        let title = window["title"] as? String ?? ""
        return candidates.first(where: { !title.isEmpty && axString($0, kAXTitleAttribute as CFString) == title }) ?? candidates.first
    }

    private func activateWindow(_ window: JSONObject) -> Any? {
        guard let pid = window["pid"] as? Int,
              let app = NSRunningApplication(processIdentifier: pid_t(pid)) else { return nil }
        _ = app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        if let element = axWindow(window) { _ = AXUIElementPerformAction(element, kAXRaiseAction as CFString) }
        return window["id"]
    }

    private func setWindowGeometry(
        _ window: JSONObject,
        attribute: CFString,
        point: CGPoint? = nil,
        size: CGSize? = nil
    ) -> Bool {
        guard let element = axWindow(window) else { return false }
        if var point, let value = AXValueCreate(.cgPoint, &point) {
            return AXUIElementSetAttributeValue(element, attribute, value) == .success
        }
        if var size, let value = AXValueCreate(.cgSize, &size) {
            return AXUIElementSetAttributeValue(element, attribute, value) == .success
        }
        return false
    }

    private func closeWindow(_ window: JSONObject) -> Any? {
        guard let element = axWindow(window),
              let closeButton = axElement(axCopy(element, kAXCloseButtonAttribute as CFString)),
              AXUIElementPerformAction(closeButton, kAXPressAction as CFString) == .success else { return nil }
        return window["id"]
    }

    private func notifyStateChanged() {
        let snapshot = status(sessionID: "", clientPID: 0)
        DispatchQueue.main.async { [weak self] in self?.onStateChange?(snapshot) }
    }
}
