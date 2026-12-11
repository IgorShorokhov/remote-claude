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

final class Agent {
    private let folder = support.appendingPathComponent("ClaudePortal")
    private let python = URL(fileURLWithPath: "/usr/bin/python3")
    private let legacy = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents/app.claude-portal.agent.plist")
    private var process: Process?
    private var pairing: Process?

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
        environment["REMOTE_CLAUDE_ELEMENTS"] = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/rc-elements").path
        task.environment = environment
        return task
    }

    func command(_ arguments: [String]) {
        installScript()
        try? make(arguments).run()
    }

    private func retireLegacy() {
        guard FileManager.default.fileExists(atPath: legacy.path) else { return }
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        task.arguments = ["unload", legacy.path]
        try? task.run()
        task.waitUntilExit()
        try? FileManager.default.removeItem(at: legacy)
    }

    func enable(approve: @escaping (URL) -> Void, ready: @escaping () -> Void) {
        enabled = true
        retireLegacy()
        installScript()
        if paired {
            start()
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
                } else {
                    self?.enabled = false
                }
            }
        }
        pairing = task
        try? task.run()
    }

    func start() {
        guard enabled, process == nil, paired else { return }
        installScript()
        let task = make(["run"])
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

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, UNUserNotificationCenterDelegate {
    private let session = Session()
    private let agent = Agent()
    private var window: NSWindow!
    private var web: WKWebView!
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
        configuration.applicationNameForUserAgent = "RemoteClaudeMac"
        configuration.preferences.isElementFullscreenEnabled = true
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = false
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 800), styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Remote Claude"
        window.contentView = web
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
        show()
        choosePortal { [weak self] _, _ in self?.enter() }
        watching = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in self?.verify() }
        network.pathUpdateHandler = { [weak self] _ in
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) { self?.verify() }
        }
        network.start(queue: .global())
        agent.start()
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
            add("Allow screen and keyboard…", #selector(permissions))
            add("Computer settings…", #selector(settings))
        }
        menu.addItem(.separator())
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
        let alert = dialog("Let Claude see the screen, use the mouse and keyboard, run commands and change files on this Mac?", cancel: true)
        alert.informativeText = "Only your own chats can use it. You can pause or switch it off here at any time."
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        agent.enable(approve: { [weak self] url in self?.web.load(URLRequest(url: url)) }, ready: { [weak self] in
            self?.enter()
            self?.permissions()
        })
        if agent.paired { permissions() }
    }

    @objc func togglePause() {
        agent.command([agent.paused ? "resume" : "pause"])
    }

    @objc func permissions() {
        CGRequestScreenCaptureAccess()
        _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
    }

    @objc func settings() {
        agent.command(["settings"])
    }

    @objc func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            dialog(error.localizedDescription, cancel: false).runModal()
        }
    }

    @objc func reload() {
        if onPortal { web.reload() } else { enter() }
    }

    @objc func bigger() { web.pageZoom = min(2, web.pageZoom + 0.1) }
    @objc func smaller() { web.pageZoom = max(0.6, web.pageZoom - 0.1) }
    @objc func normal() { web.pageZoom = 1 }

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
        menu("Remote Claude", [("Hide", #selector(NSApplication.hide(_:)), "h", nil), ("Quit", #selector(NSApplication.terminate(_:)), "q", nil)])
        menu("Edit", [("Undo", Selector(("undo:")), "z", nil), ("Redo", Selector(("redo:")), "Z", nil), ("Cut", #selector(NSText.cut(_:)), "x", nil),
                      ("Copy", #selector(NSText.copy(_:)), "c", nil), ("Paste", #selector(NSText.paste(_:)), "v", nil), ("Select All", #selector(NSText.selectAll(_:)), "a", nil)])
        menu("View", [("Reload", #selector(reload), "r", self), ("Zoom In", #selector(bigger), "+", self), ("Zoom Out", #selector(smaller), "-", self), ("Actual Size", #selector(normal), "0", self)])
        menu("Window", [("Close", #selector(NSWindow.performClose(_:)), "w", nil), ("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m", nil)])
        return bar
    }
}

let application = NSApplication.shared
let delegate = App()
application.delegate = delegate
application.setActivationPolicy(.regular)
application.run()
