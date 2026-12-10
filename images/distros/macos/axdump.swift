// desk's helper in a macOS guest, built there with the Command Line Tools while the image is built
// (install.sh) and run over SSH as the account desk:
//   axdump [BUNDLE_ID [DEPTH]]  the app's accessibility tree (Finder's by default), after a line that
//                               says whether this process may read it (AXIsProcessTrusted)
//   axdump --prompt             asks macOS for that consent: it lists the client (sshd-keygen-wrapper
//                               for whatever runs over SSH) in Privacy & Security, switched off
//   axdump --windows            the windows on the screen: owner, layer and frame in points, one a line
//   axdump --text PNG           the text Vision reads in a picture: its box in pixels and the text
//   axdump OP [JSON [EXTRA]]    desk's accessibility tree (desk a11y, find, clicks by name), the protocol of
//                               desk/guest_a11y.py: snapshot, resolve, scroll, action, focus, select, read,
//                               set-text, clipboard; one JSON document out, boxes in points, the screen's size
// Exit 0, or 1 where the consent is missing (the tree, --prompt) or the picture cannot be read; OP always 0.
import AppKit
import ApplicationServices
import Vision

let args = Array(CommandLine.arguments.dropFirst())

func line(_ fields: [Any]) {
    print(fields.map { "\($0)" }.joined(separator: "\t"))
}

// MARK: desk's accessibility tree

// Limits as in guest_a11y.py: a listing cut short by the clock says so, and hit tests share a budget.
let walkSeconds = 20.0
let searchSeconds = 10.0
let hitSeconds = 3.0
let maxVisit = 8000
let maxOffscreen = 300
let maxChildren = 2000
let deepest = 60

// AX's roles in the words desk uses on every guest: AT-SPI's, which uia.ps1 maps UI Automation's to.
let roleNames: [String: String] = [
    "AXWindow": "window", "AXSheet": "dialog", "AXDrawer": "panel", "AXPopover": "panel",
    "AXButton": "button", "AXMenuButton": "button", "AXColorWell": "button", "AXDockItem": "button",
    "AXRadioButton": "radio button", "AXCheckBox": "check box", "AXDisclosureTriangle": "toggle button",
    "AXPopUpButton": "combo box", "AXComboBox": "combo box", "AXTextField": "entry", "AXTextArea": "text",
    "AXDateField": "entry", "AXTimeField": "entry", "AXStaticText": "label", "AXHeading": "heading",
    "AXLink": "link", "AXImage": "image", "AXGroup": "grouping", "AXRadioGroup": "grouping",
    "AXTabGroup": "page tab list", "AXToolbar": "tool bar", "AXScrollArea": "scroll pane",
    "AXScrollBar": "scroll bar", "AXSplitGroup": "split pane", "AXSplitter": "separator", "AXList": "list",
    "AXOutline": "tree", "AXBrowser": "tree", "AXTable": "table", "AXRow": "table row", "AXColumn": "column",
    "AXCell": "table cell", "AXMenuBar": "menu bar", "AXMenuBarItem": "menu", "AXMenu": "menu",
    "AXMenuItem": "menu item", "AXSlider": "slider", "AXIncrementor": "spin button",
    "AXProgressIndicator": "progress bar", "AXBusyIndicator": "progress bar", "AXLevelIndicator": "level bar",
    "AXValueIndicator": "thumb", "AXWebArea": "document web", "AXHelpTag": "tool tip", "AXUnknown": "unknown",
    "AXLayoutArea": "panel", "AXLayoutItem": "panel", "AXMatte": "panel",
]
let subroleNames: [String: String] = [
    "AXSecureTextField": "password text", "AXSwitch": "switch", "AXToggle": "toggle button",
    "AXTabButton": "page tab", "AXOutlineRow": "tree item", "AXDialog": "dialog", "AXSystemDialog": "dialog",
]
// The buttons of a window's title bar, which AX names only by their subrole.
let windowButtons: [String: String] = [
    "AXCloseButton": "close", "AXMinimizeButton": "minimize", "AXZoomButton": "zoom", "AXFullScreenButton": "full screen",
]
// Listed for what they are; containers only with a name of their own, which their parent does not have.
let interactive: Set<String> = [
    "button", "toggle button", "check box", "radio button", "switch", "combo box", "entry", "password text", "text",
    "link", "menu", "menu item", "page tab", "tree item", "list item", "slider", "spin button",
]
let quiet: Set<String> = [
    "grouping", "panel", "scroll pane", "split pane", "unknown", "table row", "table cell", "column", "separator",
    "scroll bar", "thumb",
]
let checkable: Set<String> = ["check box", "radio button", "switch", "toggle button"]
let textual: Set<String> = ["entry", "password text", "text", "combo box"]
let numeric: Set<String> = ["slider", "spin button", "progress bar", "level bar"]
let fetched = [
    kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute,
    kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute, kAXSelectedAttribute,
    kAXExpandedAttribute, kAXMainAttribute, "AXMenuItemMarkChar", "AXPlaceholderValue", kAXTitleUIElementAttribute,
    kAXChildrenAttribute,
]
let systemWide = AXUIElementCreateSystemWide()

// What the reply says; `unread`: desk could not look, which says nothing about the application.
struct Failure: Error {
    let message: String
    var unread = false
    var code = AXError.success
}

struct Node {
    let element: AXUIElement
    let axRole: String
    let role: String
    let name: String
    let value: String?
    let frame: CGRect?
    let states: [String]
    let selected: Bool
    let titleElement: AXUIElement?
    let children: [AXUIElement]
}

func reply(_ answer: [String: Any]) -> Never {
    var out = answer
    let screen = CGDisplayBounds(CGMainDisplayID())
    out["screen"] = [Int(screen.width), Int(screen.height)]
    let data = (try? JSONSerialization.data(withJSONObject: out)) ?? Data("{\"error\": \"no JSON for the reply\"}".utf8)
    FileHandle.standardOutput.write(data)
    exit(0)
}

func isAXError(_ v: AnyObject) -> Bool {
    CFGetTypeID(v) == AXValueGetTypeID() && AXValueGetType(v as! AXValue) == .axError
}

func fetch(_ e: AXUIElement, _ names: [String]) -> (AXError, [String: AnyObject]) {
    var values: CFArray?
    let err = AXUIElementCopyMultipleAttributeValues(e, names as CFArray, AXCopyMultipleAttributeOptions(rawValue: 0),
                                                     &values)
    var found: [String: AnyObject] = [:]
    if err == .success, let list = values as? [AnyObject] {
        for (name, v) in zip(names, list) where !(v is NSNull) && !isAXError(v) {
            found[name] = v
        }
    }
    return (err, found)
}

func copy(_ e: AXUIElement, _ name: String) -> AnyObject? {
    var v: AnyObject?
    return AXUIElementCopyAttributeValue(e, name as CFString, &v) == .success ? v : nil
}

func element(_ v: AnyObject?) -> AXUIElement? {
    guard let v = v, CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
    return (v as! AXUIElement)
}

func children(_ e: AXUIElement) -> [AXUIElement] {
    (copy(e, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

// Marks of the direction of text, which Calculator puts around every character it shows: unseen, and in
// the way of a name matched as written.
let bidiMarks = CharacterSet(charactersIn: "\u{061C}\u{200E}\u{200F}\u{202A}\u{202B}\u{202C}\u{202D}\u{202E}"
                                          + "\u{2066}\u{2067}\u{2068}\u{2069}")

func collapsed(_ s: String) -> String {
    String(String.UnicodeScalarView(s.unicodeScalars.filter { !bidiMarks.contains($0) }))
        .replacingOccurrences(of: "\u{fffc}", with: " ").split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
}

func text(_ v: AnyObject?) -> String {
    collapsed((v as? String) ?? "")
}

func flag(_ v: AnyObject?) -> Bool {
    (v as? NSNumber)?.boolValue ?? false
}

// "AXFooBar" as "foo bar", for the roles the tables leave out.
func words(_ axRole: String) -> String {
    var out = ""
    for c in axRole.hasPrefix("AX") ? axRole.dropFirst(2) : Substring(axRole) {
        if c.isUppercase, !out.isEmpty { out += " " }
        out += c.lowercased()
    }
    return out.isEmpty ? "unknown" : out
}

func frame(_ a: [String: AnyObject]) -> CGRect? {
    guard let p = a[kAXPositionAttribute], let s = a[kAXSizeAttribute],
          CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
    var origin = CGPoint.zero, size = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &origin), AXValueGetValue(s as! AXValue, .cgSize, &size),
          origin.x.isFinite, origin.y.isFinite, size.width.isFinite, size.height.isFinite,
          size.width >= 1, size.height >= 1 else { return nil }
    return CGRect(origin: origin, size: size)
}

func describe(_ e: AXUIElement) throws -> Node {
    let (err, a) = fetch(e, fetched)
    guard err == .success else { throw Failure(message: "AXError \(err.rawValue)", code: err) }
    let axRole = text(a[kAXRoleAttribute])
    let subrole = text(a[kAXSubroleAttribute])
    let role = subroleNames[subrole] ?? roleNames[axRole] ?? words(axRole)
    let titleElement = element(a[kAXTitleUIElementAttribute])
    // A label's text is its value; a field is named by its label, else by what it shows while empty.
    var name = text(a[kAXTitleAttribute])
    if name.isEmpty { name = text(a[kAXDescriptionAttribute]) }
    if name.isEmpty, axRole == kAXStaticTextRole { name = text(a[kAXValueAttribute]) }
    if name.isEmpty, let t = titleElement { name = text(copy(t, kAXValueAttribute) ?? copy(t, kAXTitleAttribute)) }
    if name.isEmpty { name = text(a["AXPlaceholderValue"]) }
    if name.isEmpty { name = windowButtons[subrole] ?? "" }
    name = String(name.prefix(400))
    let enabled = a[kAXEnabledAttribute].map { flag($0) } ?? true
    let number = (a[kAXValueAttribute] as? NSNumber)?.intValue
    // Not "focused": AX says it of every cell of a list that has the focus (Listing.walk asks the application).
    var states = Set<String>()
    if axRole == "AXDisclosureTriangle" {
        if number == 1 { states.insert("expanded") }
    } else if role == "page tab" {
        if number == 1 { states.insert("selected") }
    } else if checkable.contains(role), number == 1 {
        states.insert("checked")
    }
    if !text(a["AXMenuItemMarkChar"]).isEmpty { states.insert("checked") }
    if flag(a[kAXSelectedAttribute]) { states.insert("selected") }
    if flag(a[kAXExpandedAttribute]) { states.insert("expanded") }
    if flag(a[kAXMainAttribute]) { states.insert("active") }
    var editable = false
    if textual.contains(role), enabled {
        var settable: DarwinBoolean = false
        editable = AXUIElementIsAttributeSettable(e, kAXValueAttribute as CFString, &settable) == .success
            && settable.boolValue
        if editable { states.insert("editable") }
    }
    var value: String?
    if let s = a[kAXValueAttribute] as? String, axRole != kAXStaticTextRole {
        let shown = String(collapsed(s).prefix(120))
        if editable || (!shown.isEmpty && shown != name) { value = shown }
    } else if numeric.contains(role), let n = a[kAXValueAttribute] as? NSNumber {
        value = n.stringValue
    }
    return Node(element: e, axRole: axRole, role: role, name: name, value: value, frame: frame(a),
                states: states.sorted() + (enabled ? [] : ["disabled"]), selected: flag(a[kAXSelectedAttribute]),
                titleElement: titleElement,
                children: Array(((a[kAXChildrenAttribute] as? [AXUIElement]) ?? []).prefix(maxChildren)))
}

// An application that does not answer within the messaging timeout has no element missing: desk did not look.
func busy(_ e: AXUIElement, _ code: AXError) -> Failure {
    var pid: pid_t = 0
    AXUIElementGetPid(e, &pid)
    let name = NSRunningApplication(processIdentifier: pid)?.localizedName ?? "process \(pid)"
    return Failure(message: "\(name) does not answer accessibility requests (AXError \(code.rawValue)); it may be busy: "
                   + "look at a screenshot, then again", unread: true)
}

func silent(_ code: AXError) -> Bool {
    code == .cannotComplete || code == .apiDisabled
}

// An element as AX describes it, nil where it is gone (a menu closing).
func look(_ e: AXUIElement) throws -> Node? {
    do {
        return try describe(e)
    } catch let f as Failure where silent(f.code) {
        throw busy(e, f.code)
    } catch {
        return nil
    }
}

func wanted(_ n: Node, parentName: String) -> Bool {
    if n.frame == nil { return false }
    if n.role == "window" || n.role == "dialog" { return true }
    // An outline's row holds its cells, which have the name.
    if interactive.contains(n.role) && !(n.role == "tree item" && n.name.isEmpty) { return true }
    if n.name.isEmpty { return false }
    return !(n.name == parentName && (n.role == "label" || quiet.contains(n.role)))
}

func center(_ r: CGRect) -> CGPoint {
    CGPoint(x: (r.minX + r.width / 2).rounded(.down), y: (r.minY + r.height / 2).rounded(.down))
}

// Points of a box to click, the middle first (guest_a11y.grid).
func grid(_ r: CGRect) -> [CGPoint] {
    [(2, 2), (1, 2), (3, 2), (2, 1), (2, 3), (1, 1), (3, 1), (1, 3), (3, 3)].map { fx, fy in
        CGPoint(x: (r.minX + r.width * CGFloat(fx) / 4).rounded(.down),
                y: (r.minY + r.height * CGFloat(fy) / 4).rounded(.down))
    }
}

func inside(_ clip: CGRect?, _ p: CGPoint) -> Bool {
    clip.map { $0.contains(p) } ?? true
}

func box(_ r: CGRect) -> [Int] {
    [Int(r.minX.rounded()), Int(r.minY.rounded()), Int(r.width.rounded()), Int(r.height.rounded())]
}

func pair(_ p: CGPoint) -> [Int] {
    [Int(p.x), Int(p.y)]
}

func json(_ v: Any?) -> Any {
    v ?? NSNull()
}

// What a scrolling area shows of its content: an element outside it is scrolled away, even where its
// box lies on the screen (over the window's other parts).
func clipped(_ clip: CGRect?, by n: Node) -> CGRect? {
    guard n.axRole == kAXScrollAreaRole, let f = n.frame else { return clip }
    return clip.map { $0.intersection(f) } ?? f
}

func hit(_ p: CGPoint) -> AXUIElement? {
    var found: AXUIElement?
    return AXUIElementCopyElementAtPosition(systemWide, Float(p.x), Float(p.y), &found) == .success ? found : nil
}

func listed(_ list: [AXUIElement], _ e: AXUIElement) -> Bool {
    list.contains { CFEqual($0, e) }
}

// Where `h`, what a click at `p` reaches, lies relative to the node (guest_a11y.placement): "self", "inside"
// (the text of a button), "around" (an ancestor holding the point: the node itself is not hit-testable),
// "label" (its label), "other" (something else covers it there), or nil (macOS could not tell).
func placement(_ n: Node, _ h: AXUIElement?, _ ancestors: [AXUIElement], _ clip: CGRect?, _ p: CGPoint) -> String? {
    guard let h = h else { return nil }
    if CFEqual(h, n.element) { return "self" }
    if listed(ancestors, h) { return inside(clip, p) ? "around" : "other" }
    var a = h
    for _ in 0..<deepest {
        guard let up = element(copy(a, kAXParentAttribute)) else { break }
        if CFEqual(up, n.element) { return "inside" }
        if listed(ancestors, up) { break }
        a = up
    }
    if let t = n.titleElement, CFEqual(t, h) || element(copy(h, kAXParentAttribute)).map({ CFEqual($0, t) }) == true {
        return "label"
    }
    return "other"
}

func label(_ e: AXUIElement) -> String {
    guard let n = try? describe(e) else { return "another element" }
    if !n.name.isEmpty { return "\(n.role) \"\(n.name.prefix(60))\"" }
    let title = element(copy(e, kAXWindowAttribute)).map { text(copy($0, kAXTitleAttribute)) } ?? ""
    return title.isEmpty ? n.role : "\(n.role) in the window \"\(title.prefix(60))\""
}

// The applications with windows on the screen, the frontmost first.
func onScreen() -> [pid_t] {
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
        as? [[String: Any]] ?? []
    var pids: [pid_t] = []
    for w in list {
        if let pid = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value, !pids.contains(pid) { pids.append(pid) }
    }
    return pids
}

// The application's child that holds `e`: a sheet, which is its focused window, lies in a window.
func topOf(_ e: AXUIElement, in app: AXUIElement) -> AXUIElement {
    var at = e
    for _ in 0..<deepest {
        guard let up = element(copy(at, kAXParentAttribute)), !CFEqual(up, app) else { break }
        at = up
    }
    return at
}

func focusedApp() -> (AXUIElement, pid_t)? {
    // Not the system-wide element's AXFocusedApplication, which a process of an SSH session does not get
    // (AXError -25204).
    guard let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier else { return nil }
    return (AXUIElementCreateApplication(pid), pid)
}

final class Listing {
    var nodes: [[String: Any]] = []
    var tops: [[String: Any]] = []
    var visited = 0
    var offscreen = 0
    var truncated: Any = false
    var hitSpent = 0.0
    // The application's element with the keyboard focus, of the application walked.
    var focused: AXUIElement?
    let start = Date()
    let limit: Int

    init(limit: Int) { self.limit = limit }

    func walk(_ e: AXUIElement, pid: pid_t, path: [Int], depth: Int, parentName: String, clip: CGRect?,
              ancestors: [AXUIElement]) throws {
        if Date().timeIntervalSince(start) > walkSeconds {
            truncated = "time"
            return
        }
        if visited >= maxVisit || nodes.count - offscreen >= limit || path.count > deepest {
            if (truncated as? Bool) == false, path.count <= deepest { truncated = "count" }
            return
        }
        visited += 1
        guard let n = try look(e) else { return }
        var emit = wanted(n, parentName: parentName)
        if emit, let f = n.frame {
            let states = focused.map { CFEqual($0, e) } == true ? (n.states + ["focused"]).sorted() : n.states
            var node: [String: Any] = ["pid": Int(pid), "path": path, "role": n.role, "name": n.name, "depth": depth,
                                       "bbox": box(f), "states": states]
            if let v = n.value { node["value"] = v }
            // Where a click reaches it: its middle, unless a scrolling area cuts that off.
            var at: CGPoint? = center(f)
            if !inside(clip, center(f)) {
                at = grid(f).first { inside(clip, $0) }
                if let p = at { node["point"] = pair(p) } else { node["offscreen"] = true }
            }
            if let p = at, hitSpent < hitSeconds {
                let t = Date()
                let h = hit(p)
                if placement(n, h, ancestors, clip, p) == "other", let h = h { node["covered"] = label(h) }
                hitSpent += Date().timeIntervalSince(t)
            }
            if node["offscreen"] != nil {
                emit = offscreen < maxOffscreen
                offscreen += emit ? 1 : 0
            }
            if emit { nodes.append(node) }
        } else {
            emit = false
        }
        // A menu of the menu bar holds its items also while it is closed, off the screen; a scroll bar's
        // parts are its arrows and pages.
        if (n.axRole == kAXMenuBarItemRole && !n.selected) || n.axRole == kAXScrollBarRole { return }
        for (i, child) in n.children.enumerated() {
            try walk(child, pid: pid, path: path + [i], depth: emit ? depth + 1 : depth,
                     parentName: emit ? n.name : parentName, clip: clipped(clip, by: n), ancestors: ancestors + [e])
        }
    }
}

// The focused window of the focused application, with its menu bar and what else it shows (an open menu,
// the desktop's icons); `app`: the windows of the applications whose name holds it; `all`: every window
// on the screen, the Dock's too.
func snapshot(_ opts: [String: Any]) throws -> [String: Any] {
    let query = (opts["app"] as? String)?.lowercased()
    let wide = query != nil || opts["all"] as? Bool == true
    let listing = Listing(limit: opts["max"] as? Int ?? 300)
    let focused = focusedApp()
    let focusedWindow = focused.flatMap { app in
        element(copy(app.0, kAXFocusedWindowAttribute)).map { topOf($0, in: app.0) }
    }
    guard wide || focused != nil else {
        throw Failure(message: "macOS names no application with the focus (desk wait --ready, then look again)",
                      unread: true)
    }
    var pids = focused.map { [$0.1] } ?? []
    if wide { pids += onScreen().filter { !pids.contains($0) } }
    for pid in pids {
        guard let running = NSRunningApplication(processIdentifier: pid) else { continue }
        let name = running.localizedName ?? running.bundleIdentifier ?? "process \(pid)"
        if let q = query, !name.lowercased().contains(q) { continue }
        let app = AXUIElementCreateApplication(pid)
        // Every application has an element with its keyboard focus; only the frontmost one's takes the keys.
        listing.focused = pid == focused?.1 ? element(copy(app, kAXFocusedUIElementAttribute)) : nil
        var v: AnyObject?
        let err = AXUIElementCopyAttributeValue(app, kAXChildrenAttribute as CFString, &v)
        // What an application that does not answer shows is not known: no listing rather than one without it.
        // Among the others, one with nothing for AX (another error) is left out.
        if err != .success && err != .noValue {
            if silent(err) || !wide { throw busy(app, err) }
            continue
        }
        for (i, top) in ((v as? [AXUIElement]) ?? []).enumerated() {
            let (topErr, a) = fetch(top, [kAXRoleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
                                          kAXMinimizedAttribute, kAXPositionAttribute, kAXSizeAttribute])
            if silent(topErr) { throw busy(top, topErr) }
            let role = text(a[kAXRoleAttribute])
            let isFocus = focusedWindow.map { CFEqual($0, top) } ?? false
            // Only the frontmost application's menu bar is on the screen; a tooltip not shown has no place.
            if (role == kAXMenuBarRole && pid != focused?.1) || frame(a) == nil { continue }
            if role == kAXWindowRole && (flag(a[kAXMinimizedAttribute]) || (!wide && focusedWindow != nil && !isFocus)) {
                continue
            }
            var title = text(a[kAXTitleAttribute])
            if title.isEmpty { title = role == kAXMenuBarRole ? "menu bar" : text(a[kAXDescriptionAttribute]) }
            if title.isEmpty { title = roleNames[role] ?? words(role) }  // the Dock's list
            let start = listing.nodes.count
            listing.tops.append(["app": name, "pid": Int(pid), "title": title, "focus": isFocus, "start": start])
            try listing.walk(top, pid: pid, path: [i], depth: 0, parentName: "", clip: nil, ancestors: [app])
            // A tooltip's tag and the like, with nothing to list.
            if listing.nodes.count == start && role != kAXWindowRole { listing.tops.removeLast() }
        }
    }
    return ["tops": listing.tops, "nodes": listing.nodes, "truncated": listing.truncated]
}

func called(_ spec: [String: Any]) -> String {
    let what = (spec["name"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (spec["value"] as? String) ?? ""
    return "\(spec["role"] as? String ?? "element") '\(what.prefix(60))'"
}

func same(_ n: Node, _ spec: [String: Any]) -> Bool {
    guard n.role == spec["role"] as? String, n.name == spec["name"] as? String else { return false }
    if let v = spec["value"] as? String { return n.value == v }
    return true
}

// A node of a listing again: at its path if it is still there, else the only one of its application like it
// (of two "Delete" buttons the first is not necessarily the one meant). With its ancestors, the application first.
func find(_ spec: [String: Any]) throws -> (Node, [AXUIElement]) {
    guard let pid = (spec["pid"] as? NSNumber)?.int32Value, let path = spec["path"] as? [Int], !path.isEmpty else {
        throw Failure(message: "not a node of a listing")
    }
    guard NSRunningApplication(processIdentifier: pid) != nil else { throw Failure(message: "application is gone") }
    let app = AXUIElementCreateApplication(pid)
    var at: AXUIElement? = app
    var chain: [AXUIElement] = []
    for i in path {
        guard let e = at else { break }
        chain.append(e)
        let kids = children(e)
        at = i < kids.count ? kids[i] : nil
    }
    if let e = at, let n = try look(e), same(n, spec) { return (n, chain) }
    let deadline = Date().addingTimeInterval(searchSeconds)
    var hits: [(Node, [AXUIElement])] = []
    func search(_ e: AXUIElement, _ above: [AXUIElement]) throws {
        if hits.count > 1 || above.count > deepest || Date() > deadline { return }
        guard let n = try look(e) else { return }
        if same(n, spec) {
            hits.append((n, above))
            return
        }
        if n.axRole == kAXMenuBarItemRole && !n.selected { return }
        for c in n.children { try search(c, above + [e]) }
    }
    for top in children(app) { try search(top, [app]) }
    if hits.count > 1 {
        throw Failure(message: "\(called(spec)) moved, and its application has more than one; look again (desk a11y) "
                      + "for the @ref of the one meant")
    }
    guard let found = hits.first else {
        throw Failure(message: Date() > deadline
                      ? "\(called(spec)) not found again within \(Int(searchSeconds))s (the window changed); look again"
                      : "\(called(spec)) no longer exists")
    }
    return found
}

func clipOf(_ ancestors: [AXUIElement]) -> CGRect? {
    var clip: CGRect?
    for a in ancestors {
        let (_, f) = fetch(a, [kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute])
        if text(f[kAXRoleAttribute]) == kAXScrollAreaRole, let r = frame(f) { clip = clip.map { $0.intersection(r) } ?? r }
    }
    return clip
}

// Where the element is now and a point where a click reaches it, by what macOS says is at the points of its
// box that its scroll areas show; none while it is scrolled away, or something covers it there, and what.
func resolve(_ spec: [String: Any]) throws -> [String: Any] {
    let (n, ancestors) = try find(spec)
    let verify = spec["verify"] as? Bool ?? false
    guard let f = n.frame else {
        if verify { return ["bbox": NSNull(), "showing": false, "point": NSNull(), "covered": NSNull(), "clipped": false] }
        throw Failure(message: "element has no on-screen extents")
    }
    let clip = clipOf(ancestors)
    let points = grid(f).filter { inside(clip, $0) }
    var cover: String?
    var untold = false
    for p in points {
        let h = hit(p)
        guard let at = placement(n, h, ancestors, clip, p) else {
            untold = true
            continue
        }
        if at != "other" {
            return ["bbox": box(f), "showing": true, "point": pair(p), "covered": NSNull(), "clipped": false]
        }
        if cover == nil, let h = h { cover = label(h) }
    }
    if cover == nil && untold {
        if verify { throw Failure(message: "macOS could not tell what is at the points of \(called(spec))") }
        return ["bbox": box(f), "showing": true, "point": pair(points[0]), "covered": NSNull(), "clipped": false]
    }
    return ["bbox": box(f), "showing": !points.isEmpty, "point": NSNull(), "covered": json(cover), "clipped": false]
}

// Into view as the application itself would (AXScrollToVisible), else by each scroll area around it, the
// innermost first (AXMakeScreenRectVisible): Finder's sidebar has only the latter.
func scrollTo(_ n: Node, _ ancestors: [AXUIElement]) -> Bool {
    if AXUIElementPerformAction(n.element, "AXScrollToVisible" as CFString) == .success { return true }
    var done = false
    for a in ancestors.reversed() where text(copy(a, kAXRoleAttribute)) == kAXScrollAreaRole {
        guard var r = (try? describe(n.element))?.frame, let rect = AXValueCreate(.cgRect, &r) else { break }
        done = AXUIElementSetAttributeValue(a, "AXMakeScreenRectVisible" as CFString, rect) == .success || done
    }
    return done
}

// The frontmost window whose application or title holds `query`, brought to the front as a click on it would.
func focus(_ query: String) -> [String: Any] {
    let q = query.lowercased()
    var byTitle: (pid_t, AXUIElement, NSRunningApplication)?
    for pid in onScreen() {
        guard let running = NSRunningApplication(processIdentifier: pid), running.activationPolicy != .prohibited else {
            continue
        }
        let app = AXUIElementCreateApplication(pid)
        let windows = ((copy(app, kAXWindowsAttribute) as? [AXUIElement]) ?? [])
            .filter { !flag(copy($0, kAXMinimizedAttribute)) }
        if (running.localizedName ?? "").lowercased().contains(q), let w = windows.first {
            return bringToFront(app, w, running)
        }
        if byTitle == nil, let w = windows.first(where: { text(copy($0, kAXTitleAttribute)).lowercased().contains(q) }) {
            byTitle = (pid, w, running)
        }
    }
    guard let found = byTitle else { return ["title": ""] }
    return bringToFront(AXUIElementCreateApplication(found.0), found.1, found.2)
}

func bringToFront(_ app: AXUIElement, _ window: AXUIElement, _ running: NSRunningApplication) -> [String: Any] {
    AXUIElementSetAttributeValue(app, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    AXUIElementPerformAction(window, kAXRaiseAction as CFString)
    AXUIElementSetAttributeValue(window, kAXMainAttribute as CFString, kCFBooleanTrue)
    let deadline = Date().addingTimeInterval(2)
    var front = false
    while !front && Date() < deadline {
        front = flag(copy(app, kAXFrontmostAttribute))
        if !front { usleep(100_000) }
    }
    let title = text(copy(window, kAXTitleAttribute))
    return ["title": title.isEmpty ? running.localizedName ?? "" : title, "focused": front]
}

func act(_ spec: [String: Any], _ name: String?) throws -> [String: Any] {
    let (n, _) = try find(spec)
    var list: CFArray?
    AXUIElementCopyActionNames(n.element, &list)
    let names = (list as? [String]) ?? []
    guard !names.isEmpty else { throw Failure(message: "element has no actions") }
    if let want = name, !names.contains(want) {
        throw Failure(message: "no action \(want); available: \(names.joined(separator: ", "))")
    }
    let chosen = name ?? (names.contains(kAXPressAction) ? kAXPressAction : names[0])
    let err = AXUIElementPerformAction(n.element, chosen as CFString)
    guard err == .success else {
        throw Failure(message: "the application answered that action \(chosen) failed (AXError \(err.rawValue), available: "
                      + "\(names.joined(separator: ", "))); look at the screen before trying again")
    }
    return ["done": chosen, "actions": names]
}

func serve(_ op: String, _ rest: [String]) -> Never {
    AXUIElementSetMessagingTimeout(systemWide, 2)
    guard AXIsProcessTrusted() else {
        reply(["error": "this process may not use the accessibility features (AXIsProcessTrusted)", "consent": false])
    }
    let arg = rest.first.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8), options: [.fragmentsAllowed]) }
    let spec = arg as? [String: Any] ?? [:]
    let extra = rest.count > 1 ? rest[1] : nil
    do {
        switch op {
        case "snapshot":
            reply(try snapshot(spec))
        case "resolve":
            reply(try resolve(spec))
        case "scroll":
            // Only to wherever the application puts it: AX has no "to the top edge".
            let (n, ancestors) = try find(spec)
            reply(["done": (extra ?? "anywhere") == "anywhere" && scrollTo(n, ancestors)])
        case "action":
            reply(try act(spec, extra))
        case "focus":
            reply(focus(arg as? String ?? ""))
        case "select":
            // All of a field's text, as Command-A does where it reaches the field: a sheet's remote fields
            // (the Save panel's) take no Command keys.
            let (n, _) = try find(spec)
            // A length AX does not say (a password field's) selects nothing: Command-A then.
            guard let length = (copy(n.element, kAXNumberOfCharactersAttribute) as? NSNumber)?.intValue
                    ?? (copy(n.element, kAXValueAttribute) as? String)?.utf16.count else { reply(["done": false]) }
            var range = CFRange(location: 0, length: length)
            let done = AXValueCreate(.cfRange, &range).map {
                AXUIElementSetAttributeValue(n.element, kAXSelectedTextRangeAttribute as CFString, $0) == .success
            } ?? false
            reply(["done": done])
        case "read":
            let (n, _) = try find(spec)
            reply(["text": String(text(copy(n.element, kAXValueAttribute)).prefix(400))])
        case "set-text":
            let (n, _) = try find(spec)
            let err = AXUIElementSetAttributeValue(n.element, kAXValueAttribute as CFString, (extra ?? "") as CFString)
            if err != .success {
                throw Failure(message: "the field did not take the text through AX (AXError \(err.rawValue))", unread: true)
            }
            reply([:])
        case "clipboard":
            NSPasteboard.general.clearContents()
            if !NSPasteboard.general.setString(arg as? String ?? "", forType: .string) {
                throw Failure(message: "the pasteboard did not take the text", unread: true)
            }
            reply([:])
        default:
            reply(["error": "unknown command \(op)"])
        }
    } catch let f as Failure {
        reply(f.unread ? ["error": f.message, "unread": true] : ["error": f.message])
    } catch {
        reply(["error": "\(error)"])
    }
}

// An operation of desk's, not a bundle identifier, which has dots.
if let op = args.first, !op.hasPrefix("-"), !op.contains(".") {
    serve(op, Array(args.dropFirst()))
}

if args.first == "--prompt" {
    let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
    let trusted = AXIsProcessTrustedWithOptions(options)
    print("AXIsProcessTrusted: \(trusted)")
    exit(trusted ? 0 : 1)
}

if args.first == "--windows" {
    let frame = NSScreen.main?.frame ?? .zero
    line(["screen", Int(frame.width), Int(frame.height)])
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
        as? [[String: Any]] ?? []
    for w in list {
        let b = w[kCGWindowBounds as String] as? [String: Double] ?? [:]
        line(["window", w[kCGWindowOwnerName as String] as? String ?? "?", w[kCGWindowLayer as String] as? Int ?? 0,
              Int(b["X"] ?? 0), Int(b["Y"] ?? 0), Int(b["Width"] ?? 0), Int(b["Height"] ?? 0)])
    }
    exit(0)
}

if args.first == "--text" {
    guard args.count > 1, let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[1]) as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        FileHandle.standardError.write("cannot read the picture\n".data(using: .utf8)!)
        exit(1)
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    do {
        try VNImageRequestHandler(cgImage: image).perform([request])
    } catch {
        FileHandle.standardError.write("Vision: \(error)\n".data(using: .utf8)!)
        exit(1)
    }
    let w = Double(image.width), h = Double(image.height)
    for o in request.results ?? [] {
        guard let text = o.topCandidates(1).first?.string else { continue }
        let b = o.boundingBox  // normalised, from the bottom left
        line([Int(b.minX * w), Int((1 - b.maxY) * h), Int(b.width * w), Int(b.height * h), text])
    }
    exit(0)
}

let bundle = args.first ?? "com.apple.finder"
let maxDepth = args.count > 1 ? Int(args[1]) ?? 4 : 4
let trusted = AXIsProcessTrusted()
print("AXIsProcessTrusted: \(trusted)")
guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundle).first else {
    print("\(bundle) is not running")
    exit(1)
}
let root = AXUIElementCreateApplication(app.processIdentifier)

func attr(_ e: AXUIElement, _ name: String) -> (AXError, AnyObject?) {
    var v: AnyObject?
    let err = AXUIElementCopyAttributeValue(e, name as CFString, &v)
    return (err, v)
}

func dump(_ e: AXUIElement, _ depth: Int) {
    let (err, role) = attr(e, kAXRoleAttribute)
    if err != .success {
        print(String(repeating: "  ", count: depth) + "error \(err.rawValue)")
        return
    }
    let title = (attr(e, kAXTitleAttribute).1 as? String) ?? (attr(e, kAXDescriptionAttribute).1 as? String) ?? ""
    print(String(repeating: "  ", count: depth) + "\(role as? String ?? "?")" + (title.isEmpty ? "" : " \"\(title)\""))
    guard depth < maxDepth, let kids = attr(e, kAXChildrenAttribute).1 as? [AXUIElement] else { return }
    for k in kids.prefix(12) { dump(k, depth + 1) }
}
dump(root, 0)
exit(trusted ? 0 : 1)
