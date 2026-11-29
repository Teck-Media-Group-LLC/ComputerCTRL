import AppKit
import ApplicationServices
import Foundation

final class EmergencyHotkey {
    private weak var controller: NativeController?
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    init(controller: NativeController) {
        self.controller = controller
    }

    func start() -> Bool {
        stop()
        let mask = CGEventMask(1) << CGEventType.keyDown.rawValue
        guard let eventTap = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .listenOnly,
            eventsOfInterest: mask,
            callback: { _, type, event, refcon in
                guard let refcon else { return Unmanaged.passUnretained(event) }
                let owner = Unmanaged<EmergencyHotkey>.fromOpaque(refcon).takeUnretainedValue()
                if type == .keyDown {
                    let keycode = event.getIntegerValueField(.keyboardEventKeycode)
                    let flags = event.flags
                    if keycode == 8,
                       flags.contains(.maskCommand),
                       flags.contains(.maskShift),
                       flags.contains(.maskAlternate) {
                        owner.controller?.pauseFromUser(reason: "Emergency stop ⌘⇧⌥C")
                    }
                } else if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                    if let tap = owner.tap { CGEvent.tapEnable(tap: tap, enable: true) }
                }
                return Unmanaged.passUnretained(event)
            },
            userInfo: Unmanaged.passUnretained(self).toOpaque()
        ) else { return false }
        tap = eventTap
        let runLoopSource = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, eventTap, 0)
        source = runLoopSource
        CFRunLoopAddSource(CFRunLoopGetMain(), runLoopSource, .commonModes)
        CGEvent.tapEnable(tap: eventTap, enable: true)
        return true
    }

    func stop() {
        if let source { CFRunLoopRemoveSource(CFRunLoopGetMain(), source, .commonModes) }
        if let tap { CFMachPortInvalidate(tap) }
        source = nil
        tap = nil
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let controller = NativeController()
    private var server: RPCServer?
    private var hotkey: EmergencyHotkey?
    private var statusItem: NSStatusItem?
    private var permissionSetup: PermissionSetupWindowController?
    private let menu = NSMenu()
    private let statusLine = NSMenuItem(title: "ComputerCTRL starting…", action: nil, keyEquivalent: "")
    private let pauseItem = NSMenuItem(title: "Pause automation", action: nil, keyEquivalent: "p")
    private let stopItem = NSMenuItem(title: "End control session", action: nil, keyEquivalent: "k")
    private let permissionsItem = NSMenuItem(title: "Permission setup…", action: nil, keyEquivalent: "")
    private let allowAnyApplicationItem = NSMenuItem(title: "Allow control of any app", action: nil, keyEquivalent: "")
    private let clearApprovalsItem = NSMenuItem(title: "Clear always-allowed apps", action: nil, keyEquivalent: "")
    private let clearLearningItem = NSMenuItem(title: "Clear learned app behavior", action: nil, keyEquivalent: "")

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupMenu()

        controller.onStateChange = { [weak self] state in
            DispatchQueue.main.async {
                self?.updateMenu(state)
                self?.permissionSetup?.refresh()
            }
        }
        let hotkey = EmergencyHotkey(controller: controller)
        self.hotkey = hotkey
        controller.hotkeyInstalled = hotkey.start()

        do {
            let server = try RPCServer { [weak controller] request in
                guard let controller else { throw RPCFailure("HOST_STOPPING", "ComputerCTRL is stopping.") }
                return try controller.handle(request)
            }
            controller.transportSummaryProvider = { [weak server] in
                server?.metricsSummary() ?? ["running": false, "contentStored": false]
            }
            try server.start(appVersion: NativeController.appVersion)
            self.server = server
            let state = controller.currentState()
            updateMenu(state)
            if state["permissionReady"] as? Bool != true {
                DispatchQueue.main.async { [weak self] in self?.showPermissionSetup() }
            }
        } catch {
            if let failure = error as? RPCFailure, failure.code == "HOST_ALREADY_RUNNING" {
                NSApp.terminate(nil)
                return
            }
            let alert = NSAlert()
            alert.alertStyle = .critical
            alert.messageText = "ComputerCTRL could not start"
            alert.informativeText = String(describing: error)
            alert.runModal()
            NSApp.terminate(nil)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller.releaseControlFromUser()
        server?.stop()
        hotkey?.stop()
    }

    private func setupMenu() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem = item
        if let button = item.button {
            button.image = NSImage(systemSymbolName: "cursorarrow.motionlines", accessibilityDescription: "ComputerCTRL")
            button.image?.isTemplate = true
            button.toolTip = "ComputerCTRL"
        }

        statusLine.isEnabled = false
        pauseItem.target = self
        pauseItem.action = #selector(togglePause)
        stopItem.target = self
        stopItem.action = #selector(endControlSession)
        permissionsItem.target = self
        permissionsItem.action = #selector(showPermissionSetup)
        allowAnyApplicationItem.target = self
        allowAnyApplicationItem.action = #selector(toggleAllowAnyApplication)
        allowAnyApplicationItem.toolTip = "Skip per-app prompts. macOS Screen Recording and Accessibility grants still apply."
        clearApprovalsItem.target = self
        clearApprovalsItem.action = #selector(clearApprovals)
        clearLearningItem.target = self
        clearLearningItem.action = #selector(clearAdaptiveLearning)

        let openScreen = NSMenuItem(
            title: "Open Screen Recording settings",
            action: #selector(openScreenRecordingSettings),
            keyEquivalent: ""
        )
        openScreen.target = self
        let openAccessibility = NSMenuItem(
            title: "Open Accessibility settings",
            action: #selector(openAccessibilitySettings),
            keyEquivalent: ""
        )
        openAccessibility.target = self
        let openInputMonitoring = NSMenuItem(
            title: "Open Input Monitoring settings",
            action: #selector(openInputMonitoringSettings),
            keyEquivalent: ""
        )
        openInputMonitoring.target = self
        let copyConfig = NSMenuItem(
            title: "Copy MCP configuration",
            action: #selector(copyMCPConfiguration),
            keyEquivalent: "c"
        )
        copyConfig.target = self
        let quit = NSMenuItem(title: "Quit ComputerCTRL", action: #selector(quitApp), keyEquivalent: "q")
        quit.target = self

        menu.addItem(statusLine)
        menu.addItem(.separator())
        menu.addItem(pauseItem)
        menu.addItem(stopItem)
        menu.addItem(.separator())
        menu.addItem(permissionsItem)
        menu.addItem(openScreen)
        menu.addItem(openAccessibility)
        menu.addItem(openInputMonitoring)
        menu.addItem(.separator())
        menu.addItem(allowAnyApplicationItem)
        menu.addItem(clearApprovalsItem)
        menu.addItem(clearLearningItem)
        menu.addItem(.separator())
        menu.addItem(copyConfig)
        menu.addItem(.separator())
        menu.addItem(quit)
        item.menu = menu
    }

    private func updateMenu(_ state: JSONObject) {
        let ready = state["permissionReady"] as? Bool == true
            && state["safetyReady"] as? Bool == true
        let paused = state["paused"] as? Bool == true
        let control = state["control"] as? JSONObject ?? [:]
        let controlKind = control["kind"] as? String ?? "available"
        if paused {
            statusLine.title = "⏸ ComputerCTRL paused"
        } else if controlKind == "blocked" {
            statusLine.title = "● ComputerCTRL controlling the Mac"
        } else if ready {
            statusLine.title = "✓ ComputerCTRL ready"
        } else {
            statusLine.title = "⚠ ComputerCTRL needs permissions"
        }
        pauseItem.title = paused ? "Resume automation" : "Pause automation"
        stopItem.isEnabled = controlKind != "available"
        allowAnyApplicationItem.state = state["allowAnyApplication"] as? Bool == true ? .on : .off
        let approvals = state["approvedApplications"] as? [String] ?? []
        clearApprovalsItem.title = approvals.isEmpty
            ? "Clear always-allowed apps"
            : "Clear always-allowed apps (\(approvals.count))"
        clearApprovalsItem.isEnabled = !approvals.isEmpty
        let learning = state["adaptiveLearning"] as? JSONObject ?? [:]
        let profileCount = learning["profileCount"] as? Int ?? 0
        clearLearningItem.title = profileCount == 0
            ? "Clear learned app behavior"
            : "Clear learned app behavior (\(profileCount))"
        clearLearningItem.isEnabled = profileCount > 0
        statusItem?.button?.image = NSImage(
            systemSymbolName: paused ? "pause.circle.fill" : (ready ? "cursorarrow.motionlines" : "exclamationmark.triangle"),
            accessibilityDescription: "ComputerCTRL"
        )
        statusItem?.button?.image?.isTemplate = true
    }

    @objc private func togglePause() {
        if controller.isPaused() { controller.resumeFromUser() }
        else { controller.pauseFromUser(reason: "Paused from menu bar") }
    }

    @objc private func endControlSession() {
        controller.releaseControlFromUser()
    }

    private func requestPermissions() {
        _ = controller.requestPermissionsFromUser()
        controller.hotkeyInstalled = hotkey?.start() == true
        updateMenu(controller.currentState())
        permissionSetup?.refresh()
    }

    @objc private func showPermissionSetup() {
        if permissionSetup == nil {
            permissionSetup = PermissionSetupWindowController(
                stateProvider: { [weak self] in self?.controller.currentState() ?? [:] },
                onRequest: { [weak self] in self?.requestPermissions() },
                onRestart: { [weak self] in self?.restartApplication() },
                openScreenRecording: { [weak self] in self?.openScreenRecordingSettings() },
                openAccessibility: { [weak self] in self?.openAccessibilitySettings() },
                openInputMonitoring: { [weak self] in self?.openInputMonitoringSettings() }
            )
        }
        permissionSetup?.showWindow(nil)
    }

    @objc private func clearApprovals() {
        controller.clearApprovedApplications()
    }

    @objc private func toggleAllowAnyApplication() {
        controller.setAllowAnyApplication(!controller.isAnyApplicationAllowed())
    }

    @objc private func clearAdaptiveLearning() {
        controller.clearAdaptiveLearning()
    }

    @objc private func openScreenRecordingSettings() {
        openSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")
    }

    @objc private func openAccessibilitySettings() {
        openSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")
    }

    @objc private func openInputMonitoringSettings() {
        openSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent")
    }

    private func openSettings(_ rawURL: String) {
        guard let url = URL(string: rawURL) else { return }
        NSWorkspace.shared.open(url)
    }

    private func restartApplication() {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = [
            "-c",
            "sleep 0.6; /usr/bin/open -n \"$1\"",
            "computerctrl-restart",
            Bundle.main.bundlePath,
        ]
        try? process.run()
        NSApp.terminate(nil)
    }

    @objc private func copyMCPConfiguration() {
        let bundledAdapter = Bundle.main.resourceURL?
            .appendingPathComponent("computerctrl")
            .appendingPathComponent("computerctrl-mcp.mjs")
            .path ?? "/Applications/ComputerCTRL.app/Contents/Resources/computerctrl/computerctrl-mcp.mjs"
        let config = """
        [mcp_servers.computerctrl]
        command = "\(bundledAdapter)"
        """
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(config, forType: .string)
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }
}

let application = NSApplication.shared
let delegate = AppDelegate()
application.delegate = delegate
application.run()
