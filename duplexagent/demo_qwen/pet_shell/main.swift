import AVFoundation
import Cocoa
import WebKit

/// Frameless, transparent, always-on-top window. The page talks to this process
/// with {op: nudge|save|quit} so the companion lives in a native floating window
/// rather than a browser tab.
final class Bridge: NSObject, WKScriptMessageHandler, WKUIDelegate {
    weak var window: NSWindow?
    let stateURL: URL

    init(stateURL: URL) { self.stateURL = stateURL }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any], let op = body["op"] as? String else { return }
        switch op {
        case "quit":
            NSApp.terminate(nil)
        case "nudge":
            guard let window else { return }
            let dx = CGFloat(body["dx"] as? Double ?? 0)
            let dy = CGFloat(body["dy"] as? Double ?? 0)
            var frame = window.frame
            frame.origin.x += dx
            frame.origin.y -= dy
            window.setFrame(frame, display: false)
        case "save":
            save()
        default:
            break
        }
    }

    func webView(
        _ webView: WKWebView,
        requestMediaCapturePermissionFor origin: WKSecurityOrigin,
        initiatedByFrame frame: WKFrameInfo,
        type: WKMediaCaptureType,
        decisionHandler: @escaping (WKPermissionDecision) -> Void
    ) {
        decisionHandler(.grant)
    }

    func save() {
        guard let window else { return }
        let f = window.frame
        let obj: [String: Double] = ["x": f.origin.x, "y": f.origin.y, "w": f.size.width, "h": f.size.height]
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted]) else { return }
        try? FileManager.default.createDirectory(at: stateURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: stateURL)
    }
}

final class App: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let url: URL
    let stateURL: URL
    let bridge: Bridge
    var window: NSWindow?

    init(url: URL, stateURL: URL) {
        self.url = url
        self.stateURL = stateURL
        self.bridge = Bridge(stateURL: stateURL)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let size = NSSize(width: 300, height: 420)
        var origin = defaultOrigin(size)
        if let saved = load() {
            origin = NSPoint(x: saved.x, y: saved.y)
            if !onAScreen(NSRect(origin: origin, size: saved.size)) {
                origin = defaultOrigin(size)
            }
        }
        let frame = NSRect(origin: origin, size: load()?.size ?? size)
        let window = NSWindow(
            contentRect: frame,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = false
        window.level = .floating
        window.hidesOnDeactivate = false
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        window.isMovableByWindowBackground = false
        window.title = "DuplexAgent"

        let config = WKWebViewConfiguration()
        config.mediaTypesRequiringUserActionForPlayback = []
        config.userContentController.add(bridge, name: "pet")
        let bounds = NSRect(origin: .zero, size: window.contentRect(forFrameRect: window.frame).size)
        let web = WKWebView(frame: bounds, configuration: config)
        web.uiDelegate = bridge
        web.navigationDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        if #available(macOS 12.0, *) {
            web.underPageBackgroundColor = .clear
        }
        web.autoresizingMask = [.width, .height]
        window.contentView = web
        web.frame = window.contentView?.bounds ?? bounds
        web.load(URLRequest(url: url))

        bridge.window = window
        self.window = window
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
        askForMicrophone(web)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        fputs("pet navigation failed \(error)\n", stderr)
    }

    /// The system dialog only appears for this app. A binary started from the
    /// editor inherits the editor's permission and never asks.
    private func askForMicrophone(_ web: WKWebView) {
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            DispatchQueue.main.async {
                fputs(granted ? "microphone allowed\n" : "microphone denied\n", stderr)
                guard !granted else { return }
                web.evaluateJavaScript(
                    "document.getElementById('pet-line').textContent = 'Microphone access denied. Enable DuplexAgent in System Settings -> Privacy & Security -> Microphone.'"
                ) { _, _ in }
            }
        }
    }

    private func defaultOrigin(_ size: NSSize) -> NSPoint {
        let vis = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 800, height: 600)
        return NSPoint(x: vis.maxX - size.width - 28, y: vis.minY + 28)
    }

    private func onAScreen(_ rect: NSRect) -> Bool {
        NSScreen.screens.contains { $0.visibleFrame.intersects(rect) }
    }

    private func load() -> (x: CGFloat, y: CGFloat, size: NSSize)? {
        guard let data = try? Data(contentsOf: stateURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Double],
              let x = obj["x"], let y = obj["y"] else { return nil }
        let w = obj["w"] ?? 300
        let h = obj["h"] ?? 420
        return (CGFloat(x), CGFloat(y), NSSize(width: w, height: h))
    }
}

let args = CommandLine.arguments
guard args.count >= 3, let url = URL(string: args[1]) else {
    fputs("usage: DuplexPet <url> <state.json>\n", stderr)
    exit(2)
}

let app = NSApplication.shared
let delegate = App(url: url, stateURL: URL(fileURLWithPath: args[2]))
app.setActivationPolicy(.regular)
let menu = NSMenu()
let appItem = NSMenuItem()
menu.addItem(appItem)
let appMenu = NSMenu()
appMenu.addItem(NSMenuItem(title: "Quit DuplexAgent", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
appItem.submenu = appMenu
app.mainMenu = menu
app.delegate = delegate
app.run()
