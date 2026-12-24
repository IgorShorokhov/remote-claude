import AppKit
import WebKit

final class Hand: NSObject, WKScriptMessageHandler {
    private let take: (WKScriptMessage) -> Void
    init(_ take: @escaping (WKScriptMessage) -> Void) { self.take = take }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) { take(message) }
}

final class Tab {
    let id: Int
    let web: WKWebView
    var watch: [NSKeyValueObservation] = []
    var icon = ""
    var iconHost = ""
    var waiting: URL?
    var dialog = ""
    var files: [URL]?
    var failed: URL?

    init(id: Int, web: WKWebView) {
        self.id = id
        self.web = web
    }

    var address: String { (waiting ?? failed ?? web.url)?.absoluteString ?? "" }
    var blank: Bool { address.isEmpty || address == "about:blank" }
}

final class Browser: NSObject, WKNavigationDelegate, WKUIDelegate {
    static let barHeight: CGFloat = 84
    let panel = NSView()
    private unowned let window: NSWindow
    private unowned let main: WKWebView
    private let downloads: WKDownloadDelegate
    private let relay: (@escaping ([String: Any]) -> Void) -> WKScriptMessageHandler
    private var bar: WKWebView?
    private var tabs: [Tab] = []
    private var active: Tab?
    private var next = 0
    private var width: CGFloat = 560
    private var top: CGFloat = 44
    private var share: Double = 0
    private var turn = 0
    private var theme: [String: Any] = [:]
    private var pushing = false
    private var agentUntil = Date.distantPast
    private var agentTimer: Timer?
    private var workshop: NSWindow?
    private let world = WKContentWorld.world(name: "claude")

    private lazy var store: WKWebsiteDataStore = {
        if #available(macOS 14.0, *) { return WKWebsiteDataStore(forIdentifier: UUID(uuidString: "6B1F5D0A-6D0E-4C55-9E0B-3C1B0C4F7A21")!) }
        return .nonPersistent()
    }()

    init(window: NSWindow, main: WKWebView, downloads: WKDownloadDelegate, relay: @escaping (@escaping ([String: Any]) -> Void) -> WKScriptMessageHandler) {
        self.window = window
        self.main = main
        self.downloads = downloads
        self.relay = relay
        super.init()
        panel.wantsLayer = true
        panel.isHidden = true
        panel.autoresizingMask = [.minXMargin, .height]
    }

    var open: Bool { share > 0 }
    var focused: Bool { open && (window.firstResponder as? NSView)?.isDescendant(of: panel) == true }

    // MARK: place and movement

    func warm() {
        guard bar == nil, main.superview != nil else { return }
        if share == 0 { put(0) }
        let configuration = WKWebViewConfiguration()
        configuration.applicationNameForUserAgent = main.configuration.applicationNameForUserAgent
        configuration.userContentController.add(relay { [weak self] in self?.press($0) }, name: "app")
        let view = WKWebView(frame: panel.bounds, configuration: configuration)
        view.autoresizingMask = [.width, .height]
        view.setValue(false, forKey: "drawsBackground")
        panel.addSubview(view, positioned: .below, relativeTo: nil)
        bar = view
        loadBar()
        restore()
    }

    func loadBar() {
        guard let bar, let url = URL(string: "/app/browser-bar.html", relativeTo: portal) else { return }
        bar.load(URLRequest(url: url))
    }

    private var stage: NSRect { main.superview?.bounds ?? .zero }

    private func put(_ value: Double) {
        let area = stage
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        panel.frame = NSRect(x: area.width - width * CGFloat(value), y: 0, width: width, height: max(0, area.height - top))
        CATransaction.commit()
        arrange()
    }

    private func arrange() {
        let area = NSRect(x: 0, y: 0, width: panel.bounds.width, height: max(0, panel.bounds.height - Browser.barHeight))
        for tab in tabs where tab.web.superview === panel {
            if tab.web.frame != area { tab.web.frame = area }
            tab.web.isHidden = tab !== active || tab.blank
        }
    }

    private func number(_ value: Any?) -> Double? { (value as? NSNumber)?.doubleValue }

    func take(_ body: [String: Any]) {
        switch body["op"] as? String {
        case "place":
            let zoom = main.pageZoom
            width = max(200, CGFloat(number(body["width"]) ?? 560) * zoom)
            top = CGFloat(number(body["top"]) ?? 44) * zoom
            put(share)
        case "move":
            move(from: number(body["from"]) ?? share, to: number(body["at"]) ?? 0, ms: number(body["ms"]) ?? 0, ease: (body["ease"] as? [NSNumber])?.map { $0.floatValue } ?? [])
        case "theme":
            theme = body
            if let hex = body["bg"] as? String, let colour = NSColor(hex: hex) { panel.layer?.backgroundColor = colour.cgColor }
            say(bar, "bar-theme", body)
        case "focus":
            focus()
        case "call":
            guard let id = body["id"] as? Int, let what = body["what"] as? String else { return }
            answer(what, body["args"] as? [String: Any] ?? [:]) { [weak self] value, problem in
                self?.say(self?.main, "portal-browser-reply", problem.map { ["id": id, "ok": false, "error": $0] } ?? ["id": id, "ok": true, "value": value ?? NSNull()])
            }
        default:
            break
        }
    }

    private func move(from: Double, to: Double, ms: Double, ease: [Float]) {
        warm()
        let was = share
        share = min(1, max(0, to))
        turn += 1
        let mine = turn
        if share > 0 || ms > 0 { settle(active) }
        panel.isHidden = false
        panel.layer?.removeAnimation(forKey: "slide")
        put(share)
        guard ms > 0, let layer = panel.layer else { return rest(was) }
        let slide = CABasicAnimation(keyPath: "position.x")
        slide.isAdditive = true
        slide.fromValue = width * CGFloat(share - from)
        slide.toValue = 0
        slide.duration = ms / 1000
        slide.timingFunction = ease.count == 4 ? CAMediaTimingFunction(controlPoints: ease[0], ease[1], ease[2], ease[3]) : CAMediaTimingFunction(name: .easeOut)
        CATransaction.begin()
        CATransaction.setCompletionBlock { [weak self] in
            guard let self, self.turn == mine else { return }
            self.panel.layer?.removeAnimation(forKey: "slide")
            self.rest(was)
        }
        layer.add(slide, forKey: "slide")
        CATransaction.commit()
    }

    private func rest(_ was: Double) {
        if share == 0 {
            if focusInside { window.makeFirstResponder(main) }
            panel.isHidden = Date() > agentUntil
        }
    }

    private var focusInside: Bool { (window.firstResponder as? NSView)?.isDescendant(of: panel) == true }

    func focus() {
        if tabs.isEmpty { add(nil) }
        if let active, let url = active.waiting { load(active, url) }
        if let active, !active.blank { window.makeFirstResponder(active.web) } else { typeAddress() }
    }

    func typeAddress() {
        guard let bar else { return }
        window.makeFirstResponder(bar)
        say(bar, "bar-focus", [:])
    }

    // MARK: talking to the two portal pages

    private func say(_ view: WKWebView?, _ name: String, _ detail: [String: Any]) {
        guard let view, let data = try? JSONSerialization.data(withJSONObject: detail), let text = String(data: data, encoding: .utf8) else { return }
        view.callAsyncJavaScript("window.dispatchEvent(new CustomEvent(name, {detail: JSON.parse(text)}))", arguments: ["name": name, "text": text], in: nil, in: .page)
    }

    func tellPage(_ detail: [String: Any]) { say(main, "portal-browser", detail) }

    private func describe(_ tab: Tab) -> [String: Any] {
        ["id": tab.id, "title": tab.web.title ?? "", "url": tab.address, "loading": tab.web.isLoading, "active": tab === active, "progress": tab.web.estimatedProgress, "dialog": tab.dialog, "failed": tab.failed != nil]
    }

    private func changed() {
        guard !pushing else { return }
        pushing = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.03) { [weak self] in
            guard let self else { return }
            self.pushing = false
            self.arrange()
            let list = self.tabs.map { tab in self.describe(tab).merging(["icon": tab.icon]) { $1 } }
            self.say(self.bar, "bar-state", ["tabs": list, "back": self.active?.web.canGoBack ?? false, "forward": self.active?.web.canGoForward ?? false, "claude": Date() < self.agentUntil])
            self.tellPage(["what": "tabs", "count": self.tabs.filter { !$0.blank }.count, "claude": Date() < self.agentUntil])
            UserDefaults.standard.set(self.tabs.filter { !$0.blank }.map { $0.address }, forKey: "browserTabs")
        }
    }

    private func press(_ body: [String: Any]) {
        guard body["do"] as? String == "bar" else { return }
        let tab = tabs.first { $0.id == body["id"] as? Int } ?? active
        switch body["op"] as? String {
        case "ready":
            say(bar, "bar-theme", theme)
            changed()
        case "new":
            add(nil)
            typeAddress()
        case "close": if let tab { close(tab) }
        case "select":
            if let tab { select(tab) }
            if let active, !active.blank { window.makeFirstResponder(active.web) }
        case "go":
            guard let text = body["url"] as? String, let url = URL(string: text), ["http", "https"].contains(url.scheme ?? "") else { return }
            let target = active ?? add(nil)
            load(target, url)
            window.makeFirstResponder(target.web)
        case "back": active?.web.goBack()
        case "forward": active?.web.goForward()
        case "reload": reload()
        case "stop": active?.web.stopLoading()
        case "outside": if let active, let url = URL(string: active.address), !active.blank { NSWorkspace.shared.open(url) }
        case "hide": tellPage(["what": "hide"])
        case "clear": clear()
        default: break
        }
    }

    // MARK: tabs

    private func make(_ configuration: WKWebViewConfiguration) -> Tab {
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: width, height: max(200, stage.height - top - Browser.barHeight)), configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsMagnification = true
        web.allowsBackForwardNavigationGestures = false
        next -= 1
        let tab = Tab(id: next, web: web)
        tab.watch = [web.observe(\.title) { [weak self] _, _ in self?.changed() }, web.observe(\.url) { [weak self] _, _ in self?.changed() },
                     web.observe(\.isLoading) { [weak self] _, _ in self?.changed() }, web.observe(\.estimatedProgress) { [weak self] _, _ in self?.changed() },
                     web.observe(\.canGoBack) { [weak self] _, _ in self?.changed() }, web.observe(\.canGoForward) { [weak self] _, _ in self?.changed() }]
        panel.addSubview(web)
        tabs.append(tab)
        return tab
    }

    private func configuration() -> WKWebViewConfiguration {
        let made = WKWebViewConfiguration()
        made.websiteDataStore = store
        let version = ProcessInfo.processInfo.operatingSystemVersion
        made.applicationNameForUserAgent = "Version/\(max(17, version.majorVersion)).\(version.minorVersion) Safari/605.1.15"
        made.preferences.isElementFullscreenEnabled = true
        return made
    }

    @discardableResult
    private func add(_ url: URL?, show: Bool = true) -> Tab {
        warm()
        let tab = make(configuration())
        if let url { load(tab, url) }
        if show || active == nil { select(tab) }
        changed()
        return tab
    }

    private func load(_ tab: Tab, _ url: URL) {
        tab.failed = nil
        tab.waiting = nil
        tab.web.load(URLRequest(url: url))
        changed()
    }

    private func select(_ tab: Tab) {
        active = tab
        if let url = tab.waiting { load(tab, url) }
        settle(tab)
        changed()
    }

    private func close(_ tab: Tab) {
        guard let index = tabs.firstIndex(where: { $0 === tab }) else { return }
        let hadFocus = focusInside
        tab.watch = []
        tab.web.stopLoading()
        tab.web.removeFromSuperview()
        tabs.remove(at: index)
        if active === tab {
            active = nil
            if !tabs.isEmpty { select(tabs[min(index, tabs.count - 1)]) }
        }
        changed()
        if tabs.isEmpty {
            tellPage(["what": "hide"])
        } else if hadFocus, let active {
            window.makeFirstResponder(active.blank ? bar : active.web)
        }
    }

    // Tabs of the last run come back, and each one loads only when it is looked at.
    private func restore() {
        guard tabs.isEmpty else { return }
        for text in (UserDefaults.standard.stringArray(forKey: "browserTabs") ?? []).suffix(12) {
            guard let url = URL(string: text), ["http", "https"].contains(url.scheme ?? "") else { continue }
            make(configuration()).waiting = url
        }
        active = tabs.last
        changed()
    }

    func reload() {
        guard let active else { return }
        if let url = active.waiting ?? active.failed { load(active, url) } else { active.web.reload() }
    }

    func clear() {
        for tab in tabs { close(tab) }
        store.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast) {}
    }

    func zoom(_ step: CGFloat?) {
        guard let web = active?.web else { return }
        web.pageZoom = step.map { min(3, max(0.4, web.pageZoom + $0)) } ?? 1
    }

    // MARK: keys

    func key(_ event: NSEvent) -> Bool {
        let held = event.modifierFlags.intersection([.command, .control, .option, .shift])
        if event.keyCode == 11, held == [.command, .shift] || held == [.control, .shift] {
            tellPage(["what": "toggle"])
            return true
        }
        guard held.contains(.command), !held.contains(.option), !held.contains(.control), focused else { return false }
        switch (event.keyCode, held.contains(.shift)) {
        case (17, false): add(nil); typeAddress()
        case (13, false): if let active { close(active) }
        case (37, false): typeAddress()
        case (15, _): reload()
        case (33, false): active?.web.goBack()
        case (30, false): active?.web.goForward()
        case (24, _): zoom(0.1)
        case (27, false): zoom(-0.1)
        case (29, false): zoom(nil)
        case (33, true), (30, true):
            guard let now = tabs.firstIndex(where: { $0 === active }), tabs.count > 1 else { return true }
            select(tabs[(now + (event.keyCode == 30 ? 1 : tabs.count - 1)) % tabs.count])
        default: return false
        }
        return true
    }

    // MARK: pages

    private func tab(of web: WKWebView) -> Tab? { tabs.first { $0.web === web } }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if ["http", "https", "about", "blob", "data"].contains(url.scheme ?? "") { return decisionHandler(.allow) }
        if action.navigationType == .linkActivated, Date() > agentUntil, ["mailto", "tel", "facetime"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        decisionHandler(disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType ? .download : .allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) { download.delegate = downloads }
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) { download.delegate = downloads }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let tab = tab(of: webView) else { return }
        findIcon(tab)
        changed()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let problem = error as NSError
        guard problem.code != NSURLErrorCancelled, problem.domain != "WebKitErrorDomain", let tab = tab(of: webView) else { return }
        let url = problem.userInfo[NSURLErrorFailingURLErrorKey] as? URL
        tab.failed = url
        let safe = { (text: String) in text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;") }
        webView.loadHTMLString("<!doctype html><meta charset=utf-8><title>\(safe(url?.host ?? "Page"))</title><style>:root{color-scheme:light dark}body{font:15px/1.5 -apple-system;display:grid;place-content:center;height:90vh;margin:0;padding:0 24px;text-align:center}p{max-width:380px;opacity:.65}</style><h2>This page did not open</h2><p>\(safe(problem.localizedDescription))</p>", baseURL: nil)
        changed()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { webView.reload() }

    private func findIcon(_ tab: Tab) {
        guard let page = tab.web.url, let host = page.host, host != tab.iconHost else { return }
        tab.iconHost = host
        tab.icon = ""
        tab.web.evaluateJavaScript("(document.querySelector('link[rel~=\"icon\"]') || {}).href || ''", in: nil, in: world) { [weak self, weak tab] result in
            let found = (try? result.get()) as? String ?? ""
            guard let url = URL(string: found.isEmpty ? "/favicon.ico" : found, relativeTo: page), ["http", "https"].contains(url.scheme ?? "") else { return }
            URLSession(configuration: .ephemeral).dataTask(with: URLRequest(url: url, timeoutInterval: 6)) { data, _, _ in
                guard let data, data.count < 400_000, let picture = NSImage(data: data) else { return }
                DispatchQueue.main.async {
                    guard let tab, tab.iconHost == host, let small = picture.png(32) else { return }
                    tab.icon = "data:image/png;base64," + small.base64EncodedString()
                    self?.changed()
                }
            }.resume()
        }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        let made = make(configuration)
        select(made)
        return made.web
    }

    func webViewDidClose(_ webView: WKWebView) { if let tab = tab(of: webView) { close(tab) } }

    // A dialog of a page Claude works in is answered at once, with a no: nobody may be at the Mac to press a button.
    private func ask(_ web: WKWebView, _ text: String, cancel: Bool, field: NSTextField? = nil, done: @escaping (Bool) -> Void) {
        let tab = tab(of: web)
        tab?.dialog = String(text.prefix(300))
        guard Date() > agentUntil, open, tab === active else { return done(!cancel) }
        let alert = NSAlert()
        alert.messageText = web.url?.host ?? "Page"
        alert.informativeText = String(text.prefix(2000))
        alert.addButton(withTitle: "OK")
        if cancel { alert.addButton(withTitle: "Cancel") }
        alert.accessoryView = field
        alert.beginSheetModal(for: window) { done($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        ask(webView, message, cancel: false) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        ask(webView, message, cancel: true, done: completionHandler)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.stringValue = defaultText ?? ""
        ask(webView, prompt, cancel: true, field: field) { completionHandler($0 ? field.stringValue : nil) }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let tab = tab(of: webView)
        if let files = tab?.files {
            tab?.files = nil
            return completionHandler(parameters.allowsMultipleSelection ? files : Array(files.prefix(1)))
        }
        guard Date() > agentUntil else { return completionHandler(nil) }
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(type == .microphone && Date() > agentUntil ? .prompt : .deny)
    }

    // MARK: Claude's hands

    // A page draws itself only inside a window on the screen, so while the panel is closed Claude works in a window beside the screen.
    private func settle(_ tab: Tab?) {
        guard let tab else { return }
        let here = share > 0 && tab === active && window.isVisible && !window.isMiniaturized
        if here || Date() > agentUntil {
            if tab.web.superview !== panel { panel.addSubview(tab.web) }
            occlusion(tab.web, watched: here)
            arrange()
            return
        }
        let size = NSSize(width: max(1100, width), height: 800)
        if workshop == nil {
            let made = NSWindow(contentRect: NSRect(x: -30000, y: -30000, width: size.width, height: size.height), styleMask: [.borderless], backing: .buffered, defer: false)
            made.isReleasedWhenClosed = false
            made.isExcludedFromWindowsMenu = true
            made.collectionBehavior = [.stationary, .ignoresCycle, .fullScreenAuxiliary]
            made.contentView = NSView(frame: NSRect(origin: .zero, size: size))
            workshop = made
        }
        workshop?.orderBack(nil)
        if tab.web.superview !== workshop?.contentView {
            workshop?.contentView?.addSubview(tab.web)
            tab.web.isHidden = false
            tab.web.frame = NSRect(origin: .zero, size: size)
        }
        occlusion(tab.web, watched: false)
    }

    private func occlusion(_ web: WKWebView, watched: Bool) {
        let name = Selector(("_setWindowOcclusionDetectionEnabled:"))
        guard web.responds(to: name), let method = web.method(for: name) else { return }
        typealias Call = @convention(c) (AnyObject, Selector, Bool) -> Void
        unsafeBitCast(method, to: Call.self)(web, name, watched)
    }

    private func working() {
        let fresh = Date() > agentUntil
        agentUntil = Date().addingTimeInterval(25)
        agentTimer?.invalidate()
        agentTimer = Timer.scheduledTimer(withTimeInterval: 25.5, repeats: false) { [weak self] _ in
            guard let self else { return }
            self.tabs.forEach { self.settle($0) }
            self.workshop?.orderOut(nil)
            if !self.open { self.panel.isHidden = true }
            self.changed()
        }
        if fresh { changed() }
    }

    private func answer(_ what: String, _ args: [String: Any], done: @escaping (Any?, String?) -> Void) {
        if what == "sleep" {
            DispatchQueue.main.asyncAfter(deadline: .now() + (number(args["ms"]) ?? 0) / 1000) { done(nil, nil) }
            return
        }
        working()
        if what == "tabs" { return done(tabs.map(describe), nil) }
        if what == "open" {
            guard let url = URL(string: args["url"] as? String ?? ""), ["http", "https"].contains(url.scheme ?? "") else { return done(nil, "Give a full address starting with http:// or https://.") }
            guard tabs.count < 20 else { return done(nil, "20 tabs are open already. Close some with browser_close.") }
            let tab = add(url, show: args["show"] as? Bool ?? !open)
            settle(tab)
            return done(tab.id, nil)
        }
        guard let tab = tabs.first(where: { $0.id == args["tab"] as? Int }) else { return done(nil, "This tab does not exist any more. Look at browser_tabs.") }
        if tab.waiting != nil, let url = tab.waiting { load(tab, url) }
        settle(tab)
        let web = tab.web
        let x = number(args["x"]) ?? 0, y = number(args["y"]) ?? 0
        switch what {
        case "info":
            done(describe(tab), nil)
            if args["heard"] as? Bool == true { tab.dialog = "" }
        case "go":
            guard let url = URL(string: args["url"] as? String ?? ""), ["http", "https"].contains(url.scheme ?? "") else { return done(nil, "Give a full address starting with http:// or https://.") }
            load(tab, url)
            done(nil, nil)
        case "back":
            web.goBack()
            done(nil, nil)
        case "forward":
            web.goForward()
            done(nil, nil)
        case "reload":
            web.reload()
            done(nil, nil)
        case "close":
            close(tab)
            done(nil, nil)
        case "show":
            select(tab)
            done(nil, nil)
        case "run":
            let code = args["code"] as? String ?? ""
            web.callAsyncJavaScript("const value = await (\(code)\n); return JSON.stringify(value === undefined ? null : value)", arguments: [:], in: nil, in: world) { result in
                switch result {
                case .success(let value): done(value, nil)
                case .failure(let error): done(nil, Browser.reason(error))
                }
            }
        case "eval":
            evaluate(web, args["code"] as? String ?? "", done: done)
        case "shot":
            let setting = WKSnapshotConfiguration()
            setting.afterScreenUpdates = true
            web.takeSnapshot(with: setting) { picture, error in
                guard let picture, let data = picture.jpeg(width: web.bounds.width / web.pageZoom, quality: (self.number(args["quality"]) ?? 60) / 100) else { return done(nil, error?.localizedDescription ?? "The picture of the page was not made.") }
                done(["data": data.base64EncodedString(), "width": Int(web.bounds.width / web.pageZoom), "height": Int(web.bounds.height / web.pageZoom)], nil)
            }
        case "mouse":
            mouse(web, args["type"] as? String ?? "", x, y, args)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.012) { done(nil, nil) }
        case "key":
            key(web, args)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.03) { done(nil, nil) }
        case "files":
            let paths = args["paths"] as? [String] ?? []
            if let missing = paths.first(where: { !FileManager.default.isReadableFile(atPath: ($0 as NSString).expandingTildeInPath) }) { return done(nil, "This file does not exist on this computer: \(missing)") }
            tab.files = paths.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) }
            done(nil, nil)
        case "files-left":
            let left = tab.files != nil
            tab.files = nil
            done(left, nil)
        default:
            done(nil, "The app on this Mac does not know “\(what)”. Update it.")
        }
    }

    private static func reason(_ error: Error) -> String {
        let info = (error as NSError).userInfo
        return "The page script failed: " + (info["WKJavaScriptExceptionMessage"] as? String ?? error.localizedDescription)
    }

    private func evaluate(_ web: WKWebView, _ code: String, done: @escaping (Any?, String?) -> Void) {
        web.callAsyncJavaScript("const value = await (\(code)\n); return JSON.stringify(value === undefined ? null : value)", arguments: [:], in: nil, in: .page) { result in
            switch result {
            case .success(let value): done(value, nil)
            case .failure(let error):
                guard Browser.reason(error).contains("SyntaxError") else { return done(nil, Browser.reason(error)) }
                web.evaluateJavaScript(code, in: nil, in: .page) { second in
                    switch second {
                    case .success(let value):
                        let data = try? JSONSerialization.data(withJSONObject: value, options: [.fragmentsAllowed])
                        done(data.flatMap { String(data: $0, encoding: .utf8) } ?? String(describing: value), nil)
                    case .failure(let error): done(nil, Browser.reason(error))
                    }
                }
            }
        }
    }

    private func flags(_ list: Any?) -> NSEvent.ModifierFlags {
        var made: NSEvent.ModifierFlags = []
        for name in list as? [String] ?? [] {
            switch name.lowercased() {
            case "ctrl", "control": made.insert(.control)
            case "alt": made.insert(.option)
            case "shift": made.insert(.shift)
            case "meta", "cmd", "command": made.insert(.command)
            default: break
            }
        }
        return made
    }

    private func mouse(_ web: WKWebView, _ type: String, _ x: Double, _ y: Double, _ args: [String: Any]) {
        guard let home = web.window else { return }
        let right = args["button"] as? String == "right"
        let middle = args["button"] as? String == "middle"
        let kind: NSEvent.EventType = type == "down" ? (right ? .rightMouseDown : middle ? .otherMouseDown : .leftMouseDown)
            : type == "up" ? (right ? .rightMouseUp : middle ? .otherMouseUp : .leftMouseUp) : type == "drag" ? .leftMouseDragged : .mouseMoved
        let point = web.convert(NSPoint(x: x * web.pageZoom, y: y * web.pageZoom), to: nil)
        guard let event = NSEvent.mouseEvent(with: kind, location: point, modifierFlags: flags(args["modifiers"]), timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: home.windowNumber,
                                             context: nil, eventNumber: 0, clickCount: type == "move" ? 0 : Int(number(args["clicks"]) ?? 1), pressure: type == "down" || type == "drag" ? 1 : 0) else { return }
        switch kind {
        case .leftMouseDown: web.mouseDown(with: event)
        case .leftMouseUp: web.mouseUp(with: event)
        case .rightMouseDown: web.rightMouseDown(with: event)
        case .rightMouseUp: web.rightMouseUp(with: event)
        case .otherMouseDown: web.otherMouseDown(with: event)
        case .otherMouseUp: web.otherMouseUp(with: event)
        case .leftMouseDragged: web.mouseDragged(with: event)
        default: web.mouseMoved(with: event)
        }
    }

    private static let codes: [String: (UInt16, Int)] = [
        "Enter": (36, 13), "Tab": (48, 9), "Escape": (53, 27), "Backspace": (51, 127), "Delete": (117, NSDeleteFunctionKey), "ArrowLeft": (123, NSLeftArrowFunctionKey), "ArrowRight": (124, NSRightArrowFunctionKey),
        "ArrowDown": (125, NSDownArrowFunctionKey), "ArrowUp": (126, NSUpArrowFunctionKey), "Home": (115, NSHomeFunctionKey), "End": (119, NSEndFunctionKey), "PageUp": (116, NSPageUpFunctionKey), "PageDown": (121, NSPageDownFunctionKey),
        "Space": (49, 32), "F1": (122, NSF1FunctionKey), "F2": (120, NSF2FunctionKey), "F3": (99, NSF3FunctionKey), "F4": (118, NSF4FunctionKey), "F5": (96, NSF5FunctionKey), "F6": (97, NSF6FunctionKey),
        "F7": (98, NSF7FunctionKey), "F8": (100, NSF8FunctionKey), "F9": (101, NSF9FunctionKey), "F10": (109, NSF10FunctionKey), "F11": (103, NSF11FunctionKey), "F12": (111, NSF12FunctionKey)]
    private static let letters: [Character: UInt16] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
        "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47]

    private func key(_ web: WKWebView, _ args: [String: Any]) {
        guard let home = web.window, let name = args["key"] as? String, !name.isEmpty else { return }
        var held = flags(args["modifiers"])
        if held.contains(.control) || held.contains(.command), name.count == 1 {
            let command = ["a": "selectAll:", "c": "copy:", "x": "cut:", "z": "undo:"][name.lowercased()]
            if let command { NSApp.sendAction(Selector((command)), to: web, from: nil) }
            if command != nil { return }
        }
        var code: UInt16 = 0
        var text = name
        if let named = Browser.codes[name] {
            code = named.0
            text = String(UnicodeScalar(UInt32(named.1)) ?? " ")
            if named.1 >= 0xF700 { held.insert(.function) }
        } else if let first = name.lowercased().first {
            code = Browser.letters[first] ?? 0
        }
        let shown = held.contains(.shift) ? text.uppercased() : text
        for kind in [NSEvent.EventType.keyDown, .keyUp] {
            guard let event = NSEvent.keyEvent(with: kind, location: .zero, modifierFlags: held, timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: home.windowNumber, context: nil,
                                               characters: shown, charactersIgnoringModifiers: text, isARepeat: false, keyCode: code) else { continue }
            if kind == .keyDown { web.keyDown(with: event) } else { web.keyUp(with: event) }
        }
    }
}

extension NSColor {
    convenience init?(hex: String) {
        guard hex.hasPrefix("#"), hex.count == 7, let value = Int(hex.dropFirst(), radix: 16) else { return nil }
        self.init(srgbRed: CGFloat(value >> 16 & 255) / 255, green: CGFloat(value >> 8 & 255) / 255, blue: CGFloat(value & 255) / 255, alpha: 1)
    }
}

extension NSImage {
    fileprivate func drawn(_ width: Int, _ height: Int) -> NSBitmapImageRep? {
        guard width > 0, height > 0, let made = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: width, pixelsHigh: height, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: made)
        NSGraphicsContext.current?.imageInterpolation = .high
        draw(in: NSRect(x: 0, y: 0, width: width, height: height))
        NSGraphicsContext.restoreGraphicsState()
        return made
    }

    func png(_ side: Int) -> Data? { drawn(side, side)?.representation(using: .png, properties: [:]) }

    func jpeg(width: CGFloat, quality: Double) -> Data? {
        guard size.width > 0 else { return nil }
        return drawn(Int(width), Int(width * size.height / size.width))?.representation(using: .jpeg, properties: [.compressionFactor: min(0.9, max(0.2, quality))])
    }
}
