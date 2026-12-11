import AppKit
import ApplicationServices

guard AXIsProcessTrusted() else {
    FileHandle.standardError.write(Data("Accessibility is not allowed".utf8))
    exit(2)
}
guard let front = NSWorkspace.shared.frontmostApplication else { exit(1) }

func value(_ element: AXUIElement, _ name: String) -> AnyObject? {
    var result: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success ? result : nil
}

func text(_ element: AXUIElement, _ name: String) -> String {
    (value(element, name) as? String) ?? ""
}

func frame(_ element: AXUIElement) -> CGRect? {
    guard let p = value(element, kAXPositionAttribute), let s = value(element, kAXSizeAttribute) else { return nil }
    var point = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &point), AXValueGetValue(s as! AXValue, .cgSize, &size) else { return nil }
    return CGRect(origin: point, size: size)
}

let controls: Set<String> = ["AXButton", "AXTextField", "AXTextArea", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXLink",
                             "AXTabGroup", "AXSlider", "AXComboBox", "AXMenuItem", "AXMenuBarItem", "AXDisclosureTriangle", "AXRow", "AXCell"]
let app = AXUIElementCreateApplication(front.processIdentifier)
AXUIElementSetMessagingTimeout(app, 1)
let screen = CGDisplayBounds(CGMainDisplayID())
var queue: [AXUIElement] = []
var title = ""
if let window = value(app, kAXFocusedWindowAttribute) {
    queue.append(window as! AXUIElement)
    title = text(window as! AXUIElement, kAXTitleAttribute)
}
if let menu = value(app, kAXMenuBarAttribute) { queue.append(menu as! AXUIElement) }
var found: [[String: Any]] = []
var seen = 0
let deadline = Date().addingTimeInterval(5)
var index = 0
while index < queue.count, seen < 4000, found.count < 250, Date() < deadline {
    let element = queue[index]
    index += 1
    seen += 1
    let role = text(element, kAXRoleAttribute)
    let secure = text(element, kAXSubroleAttribute) == "AXSecureTextField"
    var label = text(element, kAXTitleAttribute)
    if label.isEmpty { label = text(element, kAXDescriptionAttribute) }
    if label.isEmpty && !secure { label = text(element, kAXValueAttribute) }
    if label.isEmpty { label = text(element, kAXPlaceholderValueAttribute) }
    if controls.contains(role) || (role == "AXStaticText" && !label.isEmpty), let box = frame(element), box.width > 2, box.height > 2, screen.intersects(box) {
        let name = String(label.split(whereSeparator: \.isNewline).joined(separator: " ").prefix(80))
        found.append(["role": role.replacingOccurrences(of: "AX", with: ""), "label": secure ? "password field" : name,
                      "x": Double(box.midX), "y": Double(box.midY), "w": Double(box.width), "h": Double(box.height)])
    }
    if role != "AXMenuBarItem", let children = value(element, kAXChildrenAttribute) as? [AXUIElement] {
        queue.append(contentsOf: children)
    }
}
let output: [String: Any] = ["app": front.localizedName ?? "", "window": title, "elements": found]
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: output))
