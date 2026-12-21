import AppKit
import WebKit

struct Screen: Decodable { let id: String; let html: String; let selector: String; let width: Int; let height: Int }
struct Input: Decodable { let screens: [Screen]; let probe: String }
final class Runner: NSObject, WKScriptMessageHandler, WKNavigationDelegate {
    let app = NSApplication.shared
    let input: Input
    let controller = WKUserContentController()
    let world = WKContentWorld.world(name: "pentacle-design-parity")
    var view: WKWebView!
    var window: NSWindow!
    var index = 0
    var results = [String: Any]()
    init(_ input: Input) { self.input = input; super.init() }
    func start() {
        controller.add(self, contentWorld: world, name: "result")
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController = controller
        view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        // An invisible window keeps WebKit animation frames running.
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1, height: 1), styleMask: .borderless, backing: .buffered, defer: false)
        let container = NSView(frame: NSRect(x: 0, y: 0, width: 1, height: 1))
        container.addSubview(view)
        window.contentView = container
        window.alphaValue = 0
        window.ignoresMouseEvents = true
        window.orderFrontRegardless()
        next()
        app.run()
    }
    func next() {
        if index == input.screens.count {
            let data = try! JSONSerialization.data(withJSONObject: results, options: [.sortedKeys])
            print(String(data: data, encoding: .utf8)!)
            fflush(stdout)
            app.terminate(nil)
            return
        }
        let screen = input.screens[index]
        let size = NSSize(width: screen.width, height: screen.height)
        window.setContentSize(size)
        window.contentView?.setFrameSize(size)
        view.setFrameSize(size)
        controller.removeAllUserScripts()
        let selector = String(data: try! JSONEncoder().encode(screen.selector), encoding: .utf8)!
        let source = "if (window !== window.top && window.parent === window.top) { (\(input.probe))(\(selector)).then(r => window.webkit.messageHandlers.result.postMessage({index:\(index),result:r}), e => window.webkit.messageHandlers.result.postMessage({index:\(index),error:String(e)})); }"
        controller.addUserScript(WKUserScript(source: source, injectionTime: .atDocumentEnd, forMainFrameOnly: false, in: world))
        let html = screen.html.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "\"", with: "&quot;").replacingOccurrences(of: "<", with: "&lt;")
        let wrapper = "<!doctype html><style>html,body{margin:0;width:100%;height:100%;overflow:hidden}iframe{width:100%;height:100%;border:0;display:block}</style><iframe sandbox='allow-scripts' referrerpolicy='no-referrer' srcdoc=\"\(html)\"></iframe>"
        view.loadHTMLString(wrapper, baseURL: nil)
        let current = index
        DispatchQueue.main.asyncAfter(deadline: .now() + 25) {
            if self.index == current { fputs("WKWebView timed out: \(screen.id)\n", stderr); exit(1) }
        }
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url?.absoluteString ?? ""
        decisionHandler(url == "about:blank" || url == "about:srcdoc" ? .allow : .cancel)
    }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any], index < input.screens.count, let messageIndex = body["index"] as? Int, messageIndex == index else { return }
        if let error = body["error"] as? String { fputs("WKWebView \(input.screens[index].id): \(error)\n", stderr); exit(1) }
        guard let result = body["result"] else { fputs("WKWebView returned no result\n", stderr); exit(1) }
        results[input.screens[index].id] = result
        index += 1
        next()
    }
}
do {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    let input = try JSONDecoder().decode(Input.self, from: data)
    Runner(input).start()
} catch { fputs("WKWebView bridge: \(error)\n", stderr); exit(1) }
