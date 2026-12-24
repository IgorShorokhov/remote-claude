import AppKit
import WebKit
import UserNotifications
import ServiceManagement
import ApplicationServices
import Network

let portals: [URL] = {
    let main = Bundle.main.object(forInfoDictionaryKey: "PortalURL") as? String ?? ""
    let others = Bundle.main.object(forInfoDictionaryKey: "PortalAlternates") as? String ?? ""
    let found = ([main] + others.split(separator: " ").map(String.init)).compactMap { URL(string: $0) }.filter { $0.host != nil }
    return found.isEmpty ? [URL(string: "https://localhost")!] : found
}()
var portal: URL = UserDefaults.standard.url(forKey: "portal").flatMap { saved in portals.first { $0.host == saved.host } } ?? portals[0]

func probe(_ address: URL, done: @escaping (Bool) -> Void) {
    var request = URLRequest(url: address.appendingPathComponent("api/health"), cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 4)
    request.setValue("empty", forHTTPHeaderField: "Sec-Fetch-Dest")
    URLSession.shared.dataTask(with: request) { _, response, _ in
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        DispatchQueue.main.async { done(status > 0 && status < 500) }
    }.resume()
}

func choosePortal(done: @escaping (_ reachable: Bool, _ switched: Bool) -> Void) {
    probe(portal) { works in
        if works { return done(true, false) }
        let others = portals.filter { $0 != portal }
        var left = others.count
        var picked = false
        if left == 0 { return done(false, false) }
        for address in others {
            probe(address) { answers in
                left -= 1
                if answers && !picked {
                    picked = true
                    portal = address
                    UserDefaults.standard.set(address, forKey: "portal")
                    done(true, true)
                } else if left == 0 && !picked {
                    done(false, false)
                }
            }
        }
    }
}
let support = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support")

func readJSON(_ url: URL) -> [String: Any] {
    guard let data = try? Data(contentsOf: url) else { return [:] }
    return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
}

func post(_ path: String, _ body: [String: Any], done: @escaping (Int, [String: Any]) -> Void) {
    var request = URLRequest(url: portal.appendingPathComponent(path))
    request.httpMethod = "POST"
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONSerialization.data(withJSONObject: body)
    URLSession.shared.dataTask(with: request) { data, response, _ in
        let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
        DispatchQueue.main.async { done((response as? HTTPURLResponse)?.statusCode ?? 0, json ?? [:]) }
    }.resume()
}

final class Session {
    private let file = support.appendingPathComponent("RemoteClaude/session.json")

    var token: String? { readJSON(file)["token"] as? String }

    func save(_ token: String) {
        try? FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let data = try? JSONSerialization.data(withJSONObject: ["token": token])
        FileManager.default.createFile(atPath: file.path, contents: data, attributes: [.posixPermissions: 0o600])
    }

    func clear() {
        try? FileManager.default.removeItem(at: file)
    }
}

@discardableResult
func runTool(_ path: String, _ arguments: [String]) -> Bool {
    let task = Process()
    task.executableURL = URL(fileURLWithPath: path)
    task.arguments = arguments
    guard (try? task.run()) != nil else { return false }
    task.waitUntilExit()
    return task.terminationStatus == 0
}

enum Grant: String, CaseIterable {
    case control, folders, screen, disk

    var title: String {
        switch self {
        case .control: return "Mouse and keyboard"
        case .folders: return "Desktop, Documents and Downloads"
        case .screen: return "Screen"
        case .disk: return "All other files (optional)"
        }
    }

    var detail: String {
        switch self {
        case .control: return "Accessibility: Claude can click, type and find buttons by name."
        case .folders: return "Claude can open and change files in these folders when you ask."
        case .screen: return "Screen Recording: Claude can see what is on the screen. macOS may ask to reopen the app."
        case .disk: return "Full Disk Access: Mail, Messages, backups and other protected folders."
        }
    }

    var symbol: String {
        switch self {
        case .control: return "cursorarrow.click"
        case .folders: return "folder"
        case .screen: return "display"
        case .disk: return "internaldrive"
        }
    }

    var pane: String {
        switch self {
        case .control: return "Privacy_Accessibility"
        case .folders: return "Privacy_FilesAndFolders"
        case .screen: return "Privacy_ScreenCapture"
        case .disk: return "Privacy_AllFiles"
        }
    }

    var services: [String] {
        switch self {
        case .control: return ["Accessibility"]
        case .folders: return ["SystemPolicyDesktopFolder", "SystemPolicyDocumentsFolder", "SystemPolicyDownloadsFolder"]
        case .screen: return ["ScreenCapture"]
        case .disk: return ["SystemPolicyAllFiles"]
        }
    }

    static let needed: [Grant] = [.control, .folders, .screen]

    var asked: Bool {
        get { UserDefaults.standard.bool(forKey: "asked." + rawValue) }
        nonmutating set { UserDefaults.standard.set(newValue, forKey: "asked." + rawValue) }
    }

    func openPane() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?" + pane) { NSWorkspace.shared.open(url) }
    }
}

let elementsTool = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/rc-elements")

// A fresh helper process answers, because macOS keeps its first answer for the life of a process.
func readAccess(done: @escaping (Set<Grant>) -> Void) {
    let folders = Grant.folders.asked
    DispatchQueue.global(qos: .userInitiated).async {
        let task = Process()
        task.executableURL = elementsTool
        task.arguments = ["--access"] + (folders ? ["--folders"] : [])
        let pipe = Pipe()
        task.standardOutput = pipe
        var given = Set<Grant>()
        if (try? task.run()) != nil {
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            let answer = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
            for grant in Grant.allCases where answer[grant.rawValue] as? Bool == true { given.insert(grant) }
            if given.contains(.disk) { given.insert(.folders) }
        }
        DispatchQueue.main.async { done(given) }
    }
}

final class Agent {
    private let folder = support.appendingPathComponent("ClaudePortal")
    private let python = URL(fileURLWithPath: "/usr/bin/python3")
    private let legacy = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents/app.claude-portal.agent.plist")
    private var process: Process?
    private var pairing: Process?
    private let oldLauncher = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Applications/Claude Portal.app")

    var script: URL { folder.appendingPathComponent("portal_agent.py") }
    var enabled: Bool {
        get { UserDefaults.standard.bool(forKey: "computerControl") }
        set { UserDefaults.standard.set(newValue, forKey: "computerControl") }
    }
    var paused: Bool { FileManager.default.fileExists(atPath: folder.appendingPathComponent("paused").path) }
    var paired: Bool { readJSON(folder.appendingPathComponent("config.json"))["token"] is String }
    var state: String {
        guard enabled else { return "off" }
        if paused { return "paused" }
        return readJSON(folder.appendingPathComponent("status.json"))["state"] as? String ?? "starting"
    }

    private func version(_ url: URL) -> [Int] {
        guard let text = try? String(contentsOf: url, encoding: .utf8),
              let line = text.split(separator: "\n").first(where: { $0.hasPrefix("VERSION = \"") }) else { return [] }
        return line.split(separator: "\"").dropFirst().first.map { $0.split(separator: ".").compactMap { Int($0) } } ?? []
    }

    private func installScript() {
        guard let bundled = Bundle.main.url(forResource: "portal_agent", withExtension: "py") else { return }
        if version(script).lexicographicallyPrecedes(version(bundled)) {
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try? FileManager.default.removeItem(at: script)
            try? FileManager.default.copyItem(at: bundled, to: script)
        }
    }

    private func make(_ arguments: [String]) -> Process {
        let task = Process()
        task.executableURL = python
        task.arguments = [script.path] + arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        environment["REMOTE_CLAUDE_HOSTED"] = "1"
        environment["REMOTE_CLAUDE_ELEMENTS"] = elementsTool.path
        task.environment = environment
        return task
    }

    func command(_ arguments: [String]) {
        installScript()
        try? make(arguments).run()
    }

    private func retireLegacy() {
        guard FileManager.default.fileExists(atPath: legacy.path) else { return }
        runTool("/bin/launchctl", ["unload", legacy.path])
        try? FileManager.default.removeItem(at: legacy)
        if Bundle(url: oldLauncher)?.bundleIdentifier == "app.claude-portal.settings" { try? FileManager.default.removeItem(at: oldLauncher) }
    }

    // The separate agent that used to run on this Mac was already allowed by its user: the app takes its place with the same connection.
    func adopt() -> Bool {
        guard !enabled, paired, FileManager.default.fileExists(atPath: legacy.path) else { return false }
        enabled = true
        retireLegacy()
        return true
    }

    func enable(approve: @escaping (URL) -> Void, ready: @escaping () -> Void, failed: @escaping () -> Void) {
        enabled = true
        retireLegacy()
        installScript()
        if paired {
            start()
            ready()
            return
        }
        let task = make(["pair", "--portal", portal.absoluteString, "--no-browser", "--label", "Mac " + (Host.current().localizedName ?? "")])
        let pipe = Pipe()
        task.standardOutput = pipe
        pipe.fileHandleForReading.readabilityHandler = { handle in
            let text = String(data: handle.availableData, encoding: .utf8) ?? ""
            for line in text.split(separator: "\n") where line.contains("Page: ") {
                if let link = line.components(separatedBy: "Page: ").last, let url = URL(string: link.trimmingCharacters(in: .whitespaces)) {
                    DispatchQueue.main.async { approve(url) }
                }
            }
        }
        task.terminationHandler = { [weak self] finished in
            pipe.fileHandleForReading.readabilityHandler = nil
            DispatchQueue.main.async {
                self?.pairing = nil
                if finished.terminationStatus == 0 {
                    self?.start()
                    ready()
                } else if self?.enabled == true {
                    self?.enabled = false
                    failed()
                }
            }
        }
        pairing = task
        do { try task.run() } catch {
            pairing = nil
            enabled = false
            failed()
        }
    }

    func start() {
        guard enabled, process == nil, paired else { return }
        installScript()
        let task = make(["run", "--wait-lock"])
        task.terminationHandler = { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) {
                guard let self, self.process === task else { return }
                self.process = nil
                self.start()
            }
        }
        process = task
        try? task.run()
    }

    func stop() {
        pairing?.terminate()
        let task = process
        process = nil
        task?.terminate()
    }

    func disable() {
        enabled = false
        stop()
    }
}

final class Permissions: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private var rows: [Grant: (mark: NSImageView, button: NSButton)] = [:]
    private let summary = NSTextField(wrappingLabelWithString: "")
    private let login = NSButton(checkboxWithTitle: "Open at login, so that Claude can always reach this Mac", target: nil, action: nil)
    private var timer: Timer?
    private var checking = false
    private var finished = false
    private var current: Grant?

    var later: Bool {
        get { UserDefaults.standard.bool(forKey: "permissionsLater") }
        set { UserDefaults.standard.set(newValue, forKey: "permissionsLater") }
    }

    func show() {
        later = false
        finished = false
        current = nil
        if window == nil { window = make() }
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 1.5, repeats: true) { [weak self] _ in self?.check() }
        check()
    }

    func windowWillClose(_ notification: Notification) {
        timer?.invalidate()
        timer = nil
        later = !finished
    }

    private func check() {
        guard !checking else { return }
        checking = true
        readAccess { [weak self] given in
            guard let self else { return }
            self.checking = false
            guard self.timer != nil else { return }
            self.draw(given)
        }
    }

    private func draw(_ given: Set<Grant>) {
        for (grant, row) in rows {
            row.mark.isHidden = !given.contains(grant)
            row.button.isHidden = given.contains(grant)
        }
        let missing = Grant.needed.filter { !given.contains($0) }
        // The question about folders is answered by now: a refusal there must not hold back the next one.
        let next = missing.first { $0 != .folders || !$0.asked } ?? missing.first
        if let next {
            summary.stringValue = next.asked ? "Waiting for “\(next.title)”. If no question is on the screen, press Allow and switch on Remote Claude in the list." : "macOS asks about each of these once."
            if current != next {
                current = next
                if !next.asked { ask(next) }
            }
        } else {
            summary.stringValue = "Everything is allowed. Claude can work on this Mac."
            if !finished {
                finished = true
                window?.makeKeyAndOrderFront(nil)
                NSApp.activate(ignoringOtherApps: true)
            }
        }
    }

    private func ask(_ grant: Grant) {
        let first = !grant.asked
        grant.asked = true
        switch grant {
        case .control:
            if first {
                _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
            } else {
                grant.openPane()
            }
        case .screen:
            if first {
                _ = CGRequestScreenCaptureAccess()
            } else {
                grant.openPane()
            }
        case .folders:
            if first {
                check()
            } else {
                grant.openPane()
            }
        case .disk:
            grant.openPane()
        }
    }

    @objc private func press(_ sender: NSButton) {
        let grant = Grant.allCases[sender.tag]
        current = grant
        ask(grant)
    }

    @objc private func toggleLogin() {
        setLogin(login.state == .on)
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    @objc private func close() { window?.close() }

    private func make() -> NSWindow {
        let heading = NSTextField(labelWithString: "Let Claude use this Mac")
        heading.font = .systemFont(ofSize: 20, weight: .semibold)
        let intro = NSTextField(wrappingLabelWithString: "macOS wants your answer for each of these. The app asks one after another; you only press Allow or flip the switch it shows.")
        let stack = NSStackView(views: [heading, intro])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 14
        stack.edgeInsets = NSEdgeInsets(top: 24, left: 24, bottom: 20, right: 24)
        for (index, grant) in Grant.allCases.enumerated() { stack.addArrangedSubview(row(grant, tag: index)) }
        login.target = self
        login.action = #selector(toggleLogin)
        summary.textColor = .secondaryLabelColor
        let done = NSButton(title: "Close", target: self, action: #selector(close))
        done.keyEquivalent = "\r"
        for view in [login, summary, done] as [NSView] { stack.addArrangedSubview(view) }
        for label in [intro, summary] {
            label.preferredMaxLayoutWidth = 472
            label.widthAnchor.constraint(equalToConstant: 472).isActive = true
        }
        summary.heightAnchor.constraint(greaterThanOrEqualToConstant: 34).isActive = true
        let made = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 520, height: 480), styleMask: [.titled, .closable], backing: .buffered, defer: false)
        made.title = "Remote Claude"
        made.isReleasedWhenClosed = false
        made.contentView = stack
        made.setContentSize(stack.fittingSize)
        made.center()
        made.delegate = self
        return made
    }

    private func row(_ grant: Grant, tag: Int) -> NSView {
        let icon = NSImageView()
        icon.image = NSImage(systemSymbolName: grant.symbol, accessibilityDescription: nil)
        icon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 18, weight: .regular)
        icon.widthAnchor.constraint(equalToConstant: 28).isActive = true
        let title = NSTextField(labelWithString: grant.title)
        title.font = .systemFont(ofSize: 13, weight: .semibold)
        let detail = NSTextField(wrappingLabelWithString: grant.detail)
        detail.font = .systemFont(ofSize: 12)
        detail.textColor = .secondaryLabelColor
        detail.preferredMaxLayoutWidth = 330
        detail.widthAnchor.constraint(equalToConstant: 330).isActive = true
        let texts = NSStackView(views: [title, detail])
        texts.orientation = .vertical
        texts.alignment = .leading
        texts.spacing = 2
        let button = NSButton(title: "Allow", target: self, action: #selector(press(_:)))
        button.tag = tag
        button.setAccessibilityLabel("Allow: " + grant.title)
        let mark = NSImageView()
        mark.image = NSImage(systemSymbolName: "checkmark.circle.fill", accessibilityDescription: "Allowed")
        mark.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 18, weight: .regular)
        mark.contentTintColor = .systemGreen
        mark.isHidden = true
        let end = NSStackView(views: [button, mark])
        end.widthAnchor.constraint(equalToConstant: 84).isActive = true
        rows[grant] = (mark, button)
        let line = NSStackView(views: [icon, texts, end])
        line.alignment = .centerY
        line.spacing = 14
        return line
    }
}

@discardableResult
func setLogin(_ on: Bool) -> String? {
    do {
        if on {
            try SMAppService.mainApp.register()
        } else {
            try SMAppService.mainApp.unregister()
        }
        return nil
    } catch {
        return error.localizedDescription
    }
}

let build = Bundle.main.object(forInfoDictionaryKey: "PortalBuild") as? String ?? ""

final class Updater {
    private var busy = false

    func start(ticket: String, tell: @escaping (_ state: String, _ text: String) -> Void) {
        guard !busy, var parts = URLComponents(url: portal.appendingPathComponent("ext/enter"), resolvingAgainstBaseURL: false) else { return }
        parts.queryItems = [URLQueryItem(name: "ticket", value: ticket)]
        guard let url = parts.url else { return }
        busy = true
        tell("working", "")
        URLSession.shared.dataTask(with: URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 60)) { data, response, _ in
            DispatchQueue.main.async {
                guard (response as? HTTPURLResponse)?.statusCode == 200, let data, data.starts(with: Data("#!/bin/sh\n# Remote Claude for Mac".utf8)) else {
                    self.busy = false
                    return tell("failed", "The new version did not download. Check the network and try again.")
                }
                self.run(data, tell: tell)
            }
        }.resume()
    }

    private func run(_ script: Data, tell: @escaping (String, String) -> Void) {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("RemoteClaudeUpdate-" + UUID().uuidString)
        let file = folder.appendingPathComponent("setup.sh")
        let log = folder.appendingPathComponent("log.txt")
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try script.write(to: file)
        } catch {
            busy = false
            return tell("failed", error.localizedDescription)
        }
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/sh")
        task.arguments = ["-c", "sh \"$1\" >\"$2\" 2>&1; code=$?; [ $code -ne 0 ] || rm -rf \"$3\"; exit $code", "update", file.path, log.path, folder.path]
        var environment = ProcessInfo.processInfo.environment
        environment["REMOTE_CLAUDE_APP"] = Bundle.main.bundlePath
        task.environment = environment
        task.terminationHandler = { finished in
            let lines = ((try? String(contentsOf: log, encoding: .utf8)) ?? "").split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
            let reason = lines.last { $0.contains("error:") || $0.contains("Install Apple") } ?? lines.last ?? "The build stopped."
            try? FileManager.default.removeItem(at: folder)
            DispatchQueue.main.async {
                self.busy = false
                // The installer closes this app before it opens the new one. Still here after a success means it did not.
                finished.terminationStatus == 0 ? self.reopen() : tell("failed", String(reason.prefix(300)))
            }
        }
        do { try task.run() } catch {
            busy = false
            tell("failed", error.localizedDescription)
        }
    }

    private func reopen() {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/sh")
        task.arguments = ["-c", "while kill -0 \"$1\" 2>/dev/null; do sleep 0.2; done; open \"$2\"", "reopen", String(ProcessInfo.processInfo.processIdentifier), Bundle.main.bundlePath]
        if (try? task.run()) != nil { NSApp.terminate(nil) }
    }
}

final class Relay: NSObject, WKScriptMessageHandler {
    private let take: ([String: Any]) -> Void

    init(_ take: @escaping ([String: Any]) -> Void) { self.take = take }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.frameInfo.isMainFrame, origin.host == portal.host, origin.`protocol` == portal.scheme, let body = message.body as? [String: Any] else { return }
        take(body)
    }
}

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, UNUserNotificationCenterDelegate {
    private let updater = Updater()
    private var stopping: DispatchSourceSignal?
    private var fingers: Any?
    private let session = Session()
    private let agent = Agent()
    private let access = Permissions()
    private var window: NSWindow!
    private var web: WKWebView!
    private var browser: Browser!
    private var status: NSStatusItem!
    private var polling: Timer?
    private var signing: Timer?
    private var renewedAt = Date.distantPast
    private var noticed = Date().timeIntervalSince1970
    private var activity: NSObjectProtocol?
    private let network = NWPathMonitor()
    private var watching: Timer?
    private var broken = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        let configuration = WKWebViewConfiguration()
        configuration.applicationNameForUserAgent = "RemoteClaudeMac/" + (build.isEmpty ? "local" : build)
        configuration.userContentController.add(Relay { [weak self] in self?.handle($0) }, name: "app")
        configuration.preferences.isElementFullscreenEnabled = true
        configuration.userContentController.addUserScript(WKUserScript(source: "window.portalBrowser = 1", injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = false
        web.allowsMagnification = true
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 800), styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Remote Claude"
        let stage = NSView(frame: NSRect(x: 0, y: 0, width: 1200, height: 800))
        web.frame = stage.bounds
        web.autoresizingMask = [.width, .height]
        stage.addSubview(web)
        window.contentView = stage
        browser = Browser(window: window, main: web, downloads: self) { Relay($0) }
        stage.addSubview(browser.panel)
        window.isReleasedWhenClosed = false
        window.center()
        window.setFrameAutosaveName("main")
        NSApp.mainMenu = mainMenu()
        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        status.button?.image = NSImage(systemSymbolName: "sparkle", accessibilityDescription: "Remote Claude")
        let menu = NSMenu()
        menu.delegate = self
        status.menu = menu
        UNUserNotificationCenter.current().delegate = self
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
        activity = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep, reason: "Waiting for Claude")
        polling = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.checkNotice() }
        if !startedAtLogin { show() }
        choosePortal { [weak self] _, _ in self?.enter() }
        watching = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in self?.verify() }
        network.pathUpdateHandler = { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self?.verify() }
        }
        network.start(queue: .global())
        if agent.adopt() { setLogin(true) }
        agent.start()
        fingers = NSEvent.addLocalMonitorForEvents(matching: [.scrollWheel, .keyDown]) { [weak self] event in
            guard let self else { return event }
            if event.type == .keyDown { return event.window === self.window && self.browser.key(event) ? nil : event }
            if self.overBrowser(event) { return event }
            if event.phase == .began { self.tellFingers(true) }
            if event.phase == .ended || event.phase == .cancelled { self.tellFingers(false) }
            return event
        }
        signal(SIGTERM, SIG_IGN)
        stopping = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        stopping?.setEventHandler { NSApp.terminate(nil) }
        stopping?.resume()
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.afterUpdate() }
    }

    // A page sees only a stream of scroll steps; when the fingers touch and leave the trackpad is known here.
    private func tellFingers(_ down: Bool) {
        guard window.isKeyWindow, onPortal else { return }
        web.evaluateJavaScript("window.dispatchEvent(new CustomEvent('portal-fingers', {detail: \(down)}))", completionHandler: nil)
    }

    // A swipe that began over the browser belongs to the page in it, the portal hears nothing of it.
    private var swipeInBrowser = false
    private func overBrowser(_ event: NSEvent) -> Bool {
        if event.phase == .began || event.phase == .mayBegin || (event.phase == [] && event.momentumPhase == []) {
            swipeInBrowser = browser.open && event.window === window && browser.panel.frame.contains(browser.panel.superview?.convert(event.locationInWindow, from: nil) ?? .zero)
        }
        return swipeInBrowser
    }

    private func handle(_ body: [String: Any]) {
        switch body["do"] as? String {
        case "browser":
            browser.take(body)
        case "tap":
            NSHapticFeedbackManager.defaultPerformer.perform(.levelChange, performanceTime: .now)
        case "update":
            guard let ticket = body["ticket"] as? String else { return }
            updater.start(ticket: ticket) { [weak self] state, text in
                self?.web.callAsyncJavaScript("window.dispatchEvent(new CustomEvent('portal-app-update', {detail: {state, text}}))", arguments: ["state": state, "text": text], in: nil, in: .page)
            }
        default:
            break
        }
    }

    private var startedAtLogin: Bool {
        guard let event = NSAppleEventManager.shared().currentAppleEvent, event.eventID == AEEventID(kAEOpenApplication) else { return false }
        return event.paramDescriptor(forKeyword: AEKeyword(keyAEPropData))?.enumCodeValue == OSType(keyAELaunchedAsLogInItem)
    }

    // The signature stays the same between updates (build.sh), and the permissions with it. When it did change, the old entries
    // in System Settings look switched on but no longer work, so they are removed and asked for again.
    private func afterUpdate() {
        let before = UserDefaults.standard.string(forKey: "build") ?? ""
        UserDefaults.standard.set(build, forKey: "build")
        guard agent.enabled else { return }
        readAccess { [weak self] given in
            guard let self, Grant.needed.contains(where: { !given.contains($0) }) else { return }
            if before != build, !given.contains(.control) || !given.contains(.screen), let id = Bundle.main.bundleIdentifier {
                for grant in Grant.allCases {
                    for service in grant.services { runTool("/usr/bin/tccutil", ["reset", service, id]) }
                    grant.asked = false
                }
                self.access.later = false
            }
            if !self.access.later { self.access.show() }
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        if agent.enabled, urls.contains(where: { $0.scheme == "remoteclaude" && $0.host == "permissions" }) { access.show() }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if onPortal {
            DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in self?.browser.warm() }
        }
        guard onPortal, session.token != nil, !agent.enabled, !UserDefaults.standard.bool(forKey: "offered") else { return }
        UserDefaults.standard.set(true, forKey: "offered")
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in
            if self?.agent.enabled == false { self?.toggleAgent() }
        }
    }

    @objc func checkUpdate() {
        show()
        guard onPortal else { return }
        web.callAsyncJavaScript("window.dispatchEvent(new Event('portal-app-check'))", arguments: [:], in: nil, in: .page)
    }

    func applicationWillTerminate(_ notification: Notification) {
        agent.stop()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        show()
        return true
    }

    @objc func show() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func page(_ title: String, _ text: String, button: String?) {
        let action = button.map { "<a href=\"remoteclaude://signin\">\($0)</a>" } ?? ""
        let html = "<!doctype html><meta charset=utf-8><style>:root{color-scheme:light dark}body{font:15px/1.5 -apple-system;display:flex;flex-direction:column;align-items:center;justify-content:center;height:90vh;margin:0;text-align:center;padding:0 24px}h1{font-size:22px;margin:0 0 8px}p{max-width:420px;opacity:.7}a{margin-top:12px;padding:10px 22px;border:1px solid;border-radius:10px;color:inherit;text-decoration:none}</style><h1>\(title)</h1><p>\(text)</p>\(action)"
        web.loadHTMLString(html, baseURL: nil)
    }

    private func verify() {
        guard session.token != nil else { return }
        choosePortal { [weak self] reachable, switched in
            guard let self, reachable, switched || (self.broken && !self.onPortal) else { return }
            self.broken = false
            self.enter()
        }
    }

    private func enter() {
        guard let token = session.token else {
            page("Remote Claude", "Sign in once in your browser. This app then stays signed in.", button: "Sign in")
            return
        }
        post("ext/ticket", ["token": token]) { [weak self] code, json in
            guard let self else { return }
            if let ticket = json["ticket"] as? String, var parts = URLComponents(url: portal.appendingPathComponent("ext/enter"), resolvingAgainstBaseURL: false) {
                parts.queryItems = [URLQueryItem(name: "ticket", value: ticket)]
                if let url = parts.url { self.web.load(URLRequest(url: url)) }
            } else if code == 401 {
                self.session.clear()
                self.enter()
            } else {
                self.broken = true
                self.page("No connection", "Neither address answered. The app keeps trying.", button: "Try again")
            }
        }
    }

    private func signIn() {
        if session.token != nil {
            enter()
            return
        }
        signing?.invalidate()
        choosePortal { [weak self] _, _ in self?.requestCode() }
    }

    private func requestCode() {
        post("ext/device", ["label": "Mac app " + (Host.current().localizedName ?? ""), "kind": "app"]) { [weak self] status, json in
            guard let self, let device = json["device_code"] as? String, let code = json["user_code"] as? String,
                  let uri = json["verification_uri"] as? String, var parts = URLComponents(string: uri) else {
                let reason = status == 422 ? "This portal is older than the app. Its owner has to update it first." : status == 0 ? "The portal did not answer. Check the network." : "The portal refused with code \(status)."
                self?.page("Sign in did not start", reason, button: "Try again")
                return
            }
            parts.queryItems = [URLQueryItem(name: "code", value: code)]
            if let url = parts.url { NSWorkspace.shared.open(url) }
            self.page("Approve in your browser", "Check that the page shows the code \(code), then press Approve.", button: "Start again")
            self.signing = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { timer in
                post("ext/poll", ["device_code": device]) { _, answer in
                    guard timer.isValid else { return }
                    if let token = answer["token"] as? String {
                        timer.invalidate()
                        self.session.save(token)
                        self.show()
                        self.enter()
                    } else if answer["status"] as? String == "expired" {
                        timer.invalidate()
                        self.page("The code expired", "Start again to get a new one.", button: "Sign in")
                    }
                }
            }
        }
    }

    @objc func signOut() {
        signing?.invalidate()
        if let token = session.token { post("ext/revoke", ["token": token]) { _, _ in } }
        session.clear()
        browser.clear()
        WKWebsiteDataStore.default().removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast) { [weak self] in self?.enter() }
    }

    private var onPortal: Bool { web.url?.host == portal.host }

    private func checkNotice() {
        guard onPortal else { return }
        web.callAsyncJavaScript("const r = await fetch('/api/prefs/notifications/latest'); return r.ok ? (await r.json()).message : null", arguments: [:], in: nil, in: .page) { [weak self] result in
            guard let self, case .success(let value) = result, let message = value as? [String: Any], let at = message["at"] as? Double, at > self.noticed else { return }
            self.noticed = at
            let content = UNMutableNotificationContent()
            content.title = message["title"] as? String ?? "Claude"
            content.body = message["body"] as? String ?? ""
            content.sound = .default
            content.userInfo = ["url": message["url"] as? String ?? "/"]
            UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: message["tag"] as? String ?? UUID().uuidString, content: content, trigger: nil))
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification, withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse, withCompletionHandler completionHandler: @escaping () -> Void) {
        let target = response.notification.request.content.userInfo["url"] as? String ?? "/"
        DispatchQueue.main.async {
            self.show()
            if self.onPortal, target.hasPrefix("/#") {
                self.web.callAsyncJavaScript("location.hash = hash", arguments: ["hash": String(target.dropFirst())], in: nil, in: .page)
            }
            completionHandler()
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if url.scheme == "remoteclaude" {
            decisionHandler(.cancel)
            return signIn()
        }
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if ["about", "blob", "data"].contains(url.scheme ?? "") { return decisionHandler(.allow) }
        if url.scheme == portal.scheme, url.host == portal.host, url.port == portal.port {
            if url.path == "/oauth2/sign_out" {
                decisionHandler(.cancel)
                return signOut()
            }
            if url.path.hasPrefix("/oauth2/") {
                decisionHandler(.cancel)
                if Date().timeIntervalSince(renewedAt) < 20 {
                    return page("Sign in again", "The session could not be renewed.", button: "Try again")
                }
                renewedAt = Date()
                return enter()
            }
            return decisionHandler(.allow)
        }
        if action.targetFrame?.isMainFrame == false { return decisionHandler(.allow) }
        if let other = portals.first(where: { $0.host == url.host && url.scheme == $0.scheme }) {
            decisionHandler(.cancel)
            portal = other
            UserDefaults.standard.set(other, forKey: "portal")
            return enter()
        }
        if ["http", "https", "mailto"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code == NSURLErrorCancelled { return }
        broken = true
        verify()
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        decisionHandler(disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType ? .download : .allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    private var saved: [ObjectIdentifier: URL] = [:]

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let folder = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let name = (suggestedFilename as NSString).lastPathComponent
        let stem = (name as NSString).deletingPathExtension
        let ext = (name as NSString).pathExtension
        var target = folder.appendingPathComponent(name.isEmpty ? "download" : name)
        var number = 2
        while FileManager.default.fileExists(atPath: target.path) {
            target = folder.appendingPathComponent(ext.isEmpty ? "\(stem) \(number)" : "\(stem) \(number).\(ext)")
            number += 1
        }
        saved[ObjectIdentifier(download)] = target
        completionHandler(target)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let target = saved.removeValue(forKey: ObjectIdentifier(download)) {
            NSWorkspace.shared.activateFileViewerSelecting([target])
        }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, ["http", "https", "mailto"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
        return nil
    }

    private func dialog(_ message: String, cancel: Bool) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        if cancel { alert.addButton(withTitle: "Cancel") }
        return alert
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        dialog(message, cancel: false).runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        completionHandler(dialog(message, cancel: true).runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = dialog(prompt, cancel: true)
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        completionHandler(alert.runModal() == .alertFirstButtonReturn ? field.stringValue : nil)
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.begin { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(portals.contains { $0.host == origin.host } && type == .microphone ? .grant : .deny)
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        func add(_ title: String, _ action: Selector?, checked: Bool = false) {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            item.state = checked ? .on : .off
            menu.addItem(item)
        }
        add("Open Remote Claude", #selector(show))
        menu.addItem(.separator())
        add("Computer control: \(agent.state)", nil)
        add("Let Claude use this Mac", #selector(toggleAgent), checked: agent.enabled)
        if agent.enabled {
            add(agent.paused ? "Resume Claude on this Mac" : "Pause Claude on this Mac", #selector(togglePause))
            add("Permissions…", #selector(permissions))
            add("Computer settings…", #selector(settings))
        }
        menu.addItem(.separator())
        add("Check for updates…", #selector(checkUpdate))
        add("Open at login", #selector(toggleLogin), checked: SMAppService.mainApp.status == .enabled)
        add("Sign out", #selector(signOut))
        menu.addItem(NSMenuItem(title: "Quit", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
    }

    @objc func toggleAgent() {
        if agent.enabled {
            agent.disable()
            return
        }
        show()
        guard session.token != nil else { return signIn() }
        let alert = NSAlert()
        alert.messageText = "Let Claude use this Mac?"
        alert.informativeText = "Claude will be able to see the screen, use the mouse and keyboard, run commands and change files here. Only your own chats can do this. You can pause it or switch it off from the menu bar icon at any time."
        alert.addButton(withTitle: "Turn On")
        alert.addButton(withTitle: "Not Now")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        agent.enable(approve: { [weak self] url in self?.approve(url) }, ready: { [weak self] in
            setLogin(true)
            if self?.web.url?.path.hasPrefix("/ext/") == true { self?.enter() }
            self?.access.show()
        }, failed: { [weak self] in
            self?.dialog("This Mac could not be connected. Check the network and choose Let Claude use this Mac in the menu bar again.", cancel: false).runModal()
        })
    }

    // The user has just agreed in this app and is signed in here, so the code is approved in place; the page with the button is the way out.
    private func approve(_ url: URL) {
        let code = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "code" }?.value ?? ""
        guard onPortal else { return openPage(url) }
        let script = "const r = await fetch('/ext/approve', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Portal': '1'}, body: JSON.stringify({code})}); return r.ok"
        web.callAsyncJavaScript(script, arguments: ["code": code], in: nil, in: .page) { [weak self] result in
            if case .success(let value) = result, value as? Bool == true { return }
            self?.openPage(url)
        }
    }

    private func openPage(_ url: URL) { web.load(URLRequest(url: url)) }

    @objc func togglePause() {
        agent.command([agent.paused ? "resume" : "pause"])
    }

    @objc func permissions() { access.show() }

    @objc func settings() {
        agent.command(["settings"])
    }

    @objc func toggleLogin() {
        if let problem = setLogin(SMAppService.mainApp.status != .enabled) { dialog(problem, cancel: false).runModal() }
    }

    @objc func toggleBrowser() {
        show()
        browser.tellPage(["what": "toggle"])
    }

    @objc func reload() {
        if browser.focused { return browser.reload() }
        if onPortal { web.reload() } else { enter() }
    }

    @objc func bigger() { browser.focused ? browser.zoom(0.1) : zoom(web.pageZoom + 0.1) }
    @objc func smaller() { browser.focused ? browser.zoom(-0.1) : zoom(web.pageZoom - 0.1) }
    @objc func normal() { browser.focused ? browser.zoom(nil) : zoom(1) }
    private func zoom(_ value: CGFloat) { web.pageZoom = min(2, max(0.6, value)) }

    private func mainMenu() -> NSMenu {
        let bar = NSMenu()
        func menu(_ title: String, _ items: [(String, Selector, String, AnyObject?)]) {
            let holder = NSMenuItem()
            let inner = NSMenu(title: title)
            for (name, action, key, target) in items {
                let item = NSMenuItem(title: name, action: action, keyEquivalent: key)
                item.target = target
                inner.addItem(item)
            }
            holder.submenu = inner
            bar.addItem(holder)
        }
        menu("Remote Claude", [("Check for Updates…", #selector(checkUpdate), "", self), ("Hide", #selector(NSApplication.hide(_:)), "h", nil), ("Quit", #selector(NSApplication.terminate(_:)), "q", nil)])
        menu("Edit", [("Undo", Selector(("undo:")), "z", nil), ("Redo", Selector(("redo:")), "Z", nil), ("Cut", #selector(NSText.cut(_:)), "x", nil),
                      ("Copy", #selector(NSText.copy(_:)), "c", nil), ("Paste", #selector(NSText.paste(_:)), "v", nil), ("Select All", #selector(NSText.selectAll(_:)), "a", nil)])
        menu("View", [("Reload", #selector(reload), "r", self), ("Zoom In", #selector(bigger), "+", self), ("Zoom Out", #selector(smaller), "-", self), ("Actual Size", #selector(normal), "0", self), ("Browser", #selector(toggleBrowser), "B", self)])
        menu("Window", [("Close", #selector(NSWindow.performClose(_:)), "w", nil), ("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m", nil)])
        return bar
    }
}

let application = NSApplication.shared
let delegate = App()
application.delegate = delegate
application.setActivationPolicy(.regular)
application.run()
