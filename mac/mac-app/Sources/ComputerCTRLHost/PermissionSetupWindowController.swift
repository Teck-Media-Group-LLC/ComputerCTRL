import AppKit
import Foundation

private final class PermissionRowView: NSView {
    private let statusLabel = NSTextField(labelWithString: "Required")
    private let openButton: NSButton
    private let onOpen: () -> Void

    init(title: String, detail: String, openTitle: String, onOpen: @escaping () -> Void) {
        self.onOpen = onOpen
        self.openButton = NSButton(title: openTitle, target: nil, action: nil)
        super.init(frame: .zero)

        wantsLayer = true
        layer?.cornerRadius = 10
        layer?.borderWidth = 1
        layer?.borderColor = NSColor.separatorColor.cgColor

        let titleLabel = NSTextField(labelWithString: title)
        titleLabel.font = .systemFont(ofSize: 14, weight: .semibold)

        let detailLabel = NSTextField(wrappingLabelWithString: detail)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.font = .systemFont(ofSize: 12)

        statusLabel.font = .systemFont(ofSize: 12, weight: .semibold)
        statusLabel.alignment = .right

        openButton.bezelStyle = .rounded
        openButton.target = self
        openButton.action = #selector(openSettings)

        let labels = NSStackView(views: [titleLabel, detailLabel])
        labels.orientation = .vertical
        labels.alignment = .leading
        labels.spacing = 4

        let actions = NSStackView(views: [statusLabel, openButton])
        actions.orientation = .vertical
        actions.alignment = .trailing
        actions.spacing = 8

        let row = NSStackView(views: [labels, actions])
        row.orientation = .horizontal
        row.alignment = .centerY
        row.spacing = 18
        row.translatesAutoresizingMaskIntoConstraints = false
        labels.setContentHuggingPriority(.defaultLow, for: .horizontal)
        actions.setContentHuggingPriority(.required, for: .horizontal)
        addSubview(row)

        NSLayoutConstraint.activate([
            row.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 16),
            row.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -16),
            row.topAnchor.constraint(equalTo: topAnchor, constant: 13),
            row.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -13),
            heightAnchor.constraint(greaterThanOrEqualToConstant: 78),
            actions.widthAnchor.constraint(greaterThanOrEqualToConstant: 132),
        ])
    }

    required init?(coder: NSCoder) { nil }

    func update(granted: Bool) {
        statusLabel.stringValue = granted ? "✓ Granted" : "● Required"
        statusLabel.textColor = granted ? .systemGreen : .systemOrange
        openButton.title = granted ? "Review setting" : "Open System Settings"
    }

    @objc private func openSettings() { onOpen() }
}

final class PermissionSetupWindowController: NSWindowController, NSWindowDelegate {
    private let stateProvider: () -> JSONObject
    private let onRequest: () -> Void
    private let onRestart: () -> Void
    private let screenRow: PermissionRowView
    private let accessibilityRow: PermissionRowView
    private let inputRow: PermissionRowView
    private let summaryLabel = NSTextField(wrappingLabelWithString: "Checking macOS permissions…")
    private let requestButton = NSButton(title: "Request permissions", target: nil, action: nil)
    private let restartButton = NSButton(title: "Restart ComputerCTRL", target: nil, action: nil)
    private var refreshTimer: Timer?

    init(
        stateProvider: @escaping () -> JSONObject,
        onRequest: @escaping () -> Void,
        onRestart: @escaping () -> Void,
        openScreenRecording: @escaping () -> Void,
        openAccessibility: @escaping () -> Void,
        openInputMonitoring: @escaping () -> Void
    ) {
        self.stateProvider = stateProvider
        self.onRequest = onRequest
        self.onRestart = onRestart
        self.screenRow = PermissionRowView(
            title: "Screen & System Audio Recording",
            detail: "Lets ComputerCTRL return screenshots so an agent can understand the visible interface.",
            openTitle: "Open System Settings",
            onOpen: openScreenRecording
        )
        self.accessibilityRow = PermissionRowView(
            title: "Accessibility",
            detail: "Lets ComputerCTRL inspect approved apps and send the clicks and keystrokes you authorize.",
            openTitle: "Open System Settings",
            onOpen: openAccessibility
        )
        self.inputRow = PermissionRowView(
            title: "Input Monitoring",
            detail: "Lets the emergency-stop shortcut ⌘⇧⌥C remain available while automation is active.",
            openTitle: "Open System Settings",
            onOpen: openInputMonitoring
        )

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 640, height: 610),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        window.title = "ComputerCTRL Setup"
        window.isReleasedWhenClosed = false
        window.center()
        super.init(window: window)
        window.delegate = self
        buildContent()
    }

    required init?(coder: NSCoder) { nil }

    override func showWindow(_ sender: Any?) {
        super.showWindow(sender)
        window?.center()
        window?.makeKeyAndOrderFront(sender)
        NSApp.activate(ignoringOtherApps: true)
        refresh()
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    func windowWillClose(_ notification: Notification) {
        refreshTimer?.invalidate()
        refreshTimer = nil
    }

    func refresh() {
        let state = stateProvider()
        let permissions = state["permissions"] as? JSONObject ?? [:]
        let screenReady = permissions["screenCapture"] as? Bool == true
        let accessibilityReady = permissions["accessibility"] as? Bool == true
            && permissions["postEvent"] as? Bool == true
        let inputReady = permissions["listenEvent"] as? Bool == true
            && state["safetyReady"] as? Bool == true
        let ready = screenReady && accessibilityReady && inputReady

        screenRow.update(granted: screenReady)
        accessibilityRow.update(granted: accessibilityReady)
        inputRow.update(granted: inputReady)
        summaryLabel.stringValue = ready
            ? (state["allowAnyApplication"] as? Bool == true
                ? "ComputerCTRL is ready. Allow control of any app is enabled in the menu-bar settings."
                : "ComputerCTRL is ready. Apps require approval unless you enable Allow control of any app in the menu bar.")
            : "Turn on ComputerCTRL in each pane. If you changed a switch, restart the app, then recheck."
        summaryLabel.textColor = ready ? .systemGreen : .secondaryLabelColor
        requestButton.title = ready ? "Done" : "Request permissions"
        restartButton.isHidden = ready
    }

    private func buildContent() {
        guard let content = window?.contentView else { return }

        let icon = NSImageView()
        icon.image = NSImage(
            systemSymbolName: "cursorarrow.motionlines",
            accessibilityDescription: "ComputerCTRL"
        )
        icon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 44, weight: .medium)

        let title = NSTextField(labelWithString: "Welcome to ComputerCTRL")
        title.font = .systemFont(ofSize: 26, weight: .bold)
        title.alignment = .center

        let subtitle = NSTextField(wrappingLabelWithString:
            "ComputerCTRL keeps privileged Mac access in this local app. Complete these three macOS grants before connecting an agent."
        )
        subtitle.font = .systemFont(ofSize: 14)
        subtitle.textColor = .secondaryLabelColor
        subtitle.alignment = .center

        let note = NSTextField(wrappingLabelWithString:
            "Developer note: rebuilding an ad-hoc signed app can make macOS ask for these grants again. A stable Developer ID signature avoids that for distributed releases."
        )
        note.font = .systemFont(ofSize: 11)
        note.textColor = .tertiaryLabelColor
        note.alignment = .center

        summaryLabel.font = .systemFont(ofSize: 12, weight: .medium)
        summaryLabel.alignment = .center

        requestButton.bezelStyle = .rounded
        requestButton.keyEquivalent = "\r"
        requestButton.target = self
        requestButton.action = #selector(requestPermissions)

        restartButton.bezelStyle = .rounded
        restartButton.target = self
        restartButton.action = #selector(restartApplication)

        let buttons = NSStackView(views: [restartButton, requestButton])
        buttons.orientation = .horizontal
        buttons.alignment = .centerY
        buttons.spacing = 10

        let stack = NSStackView(views: [
            icon, title, subtitle, screenRow, accessibilityRow, inputRow,
            summaryLabel, buttons, note,
        ])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)

        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 28),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -28),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 24),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -20),
            screenRow.widthAnchor.constraint(equalTo: stack.widthAnchor),
            accessibilityRow.widthAnchor.constraint(equalTo: stack.widthAnchor),
            inputRow.widthAnchor.constraint(equalTo: stack.widthAnchor),
            subtitle.widthAnchor.constraint(equalTo: stack.widthAnchor, constant: -48),
            summaryLabel.widthAnchor.constraint(equalTo: stack.widthAnchor, constant: -24),
            note.widthAnchor.constraint(equalTo: stack.widthAnchor, constant: -40),
        ])
    }

    @objc private func requestPermissions() {
        if stateProvider()["permissionReady"] as? Bool == true {
            close()
            return
        }
        onRequest()
        refresh()
    }

    @objc private func restartApplication() { onRestart() }
}
