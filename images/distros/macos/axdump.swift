// desk's helper in a macOS guest, built there with the Command Line Tools while the image is built
// (install.sh) and run over SSH as the account desk:
//   axdump [BUNDLE_ID [DEPTH]]  the app's accessibility tree (Finder's by default), after a line that
//                               says whether this process may read it (AXIsProcessTrusted)
//   axdump --prompt             asks macOS for that consent: it lists the client (sshd-keygen-wrapper
//                               for whatever runs over SSH) in Privacy & Security, switched off
//   axdump --windows            the windows on the screen: owner, layer and frame in points, one a line
//   axdump --text PNG           the text Vision reads in a picture: its box in pixels and the text
// Exit 0, or 1 where the consent is missing (the tree, --prompt) or the picture cannot be read.
import AppKit
import ApplicationServices
import Vision

let args = Array(CommandLine.arguments.dropFirst())

func line(_ fields: [Any]) {
    print(fields.map { "\($0)" }.joined(separator: "\t"))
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
