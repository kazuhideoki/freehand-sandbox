import AppKit
import WebKit

private enum Service {
    private struct Address: Decodable {
        let url: URL
    }

    enum Failure: LocalizedError {
        case missingRuntime, workspace, startup, invalidAddress

        var errorDescription: String? {
            switch self {
            case .missingRuntime:
                return "FreeHand 0.1.4 が見つかりません。uv tool install 'freehand-ai==0.1.4' を実行してください。"
            case .workspace:
                return "FreeHandSandbox の作業フォルダを開けません。Library/Application Support のアクセス権を確認してください。"
            case .startup:
                return "ローカルサービスを起動できません。fhs --version と ~/.local/state/fhs/web/ 内の daemon.log を確認してください。"
            case .invalidAddress:
                return "ローカルサービスのアドレスを取得できませんでした。"
            }
        }
    }

    static func start() throws -> URL {
        let files = FileManager.default
        let home = files.homeDirectoryForCurrentUser
        let python = home.appendingPathComponent(".local/share/uv/tools/freehand-ai/bin/python")
        guard files.isExecutableFile(atPath: python.path) else { throw Failure.missingRuntime }
        let workspace = home.appendingPathComponent("Library/Application Support/FreeHandSandbox/workspace")
        do {
            try files.createDirectory(at: workspace, withIntermediateDirectories: true,
                                      attributes: [.posixPermissions: 0o700])
        } catch {
            throw Failure.workspace
        }
        guard let entry = Bundle.main.resourceURL?.appendingPathComponent("bin/fhs") else { throw Failure.startup }

        let task = Process()
        task.executableURL = entry
        task.arguments = ["web", "--background"]
        task.currentDirectoryURL = workspace
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = home.appendingPathComponent(".local/bin").path
            + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        task.environment = environment
        let output = Pipe()
        task.standardOutput = output
        task.standardError = FileHandle.nullDevice
        task.standardInput = FileHandle.nullDevice
        do {
            try task.run()
        } catch {
            throw Failure.startup
        }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        task.waitUntilExit()
        guard task.terminationStatus == 0 else { throw Failure.startup }

        // The bootstrap URL carries the daemon token. Keep it in memory.
        guard let address = try? JSONDecoder().decode(Address.self, from: data),
              let url = URLComponents(url: address.url, resolvingAgainstBaseURL: false),
              url.scheme == "http", url.host == "127.0.0.1",
              let port = url.port, (1...65535).contains(port),
              url.user == nil, url.password == nil, url.path == "/",
              url.queryItems?.contains(where: { $0.name == "token" && !($0.value ?? "").isEmpty }) == true else {
            throw Failure.invalidAddress
        }
        return address.url
    }
}

private final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate,
                                 WKDownloadDelegate {
    private struct SaveDestination {
        let temporaryDirectory: URL
        let file: URL
        let replaceExisting: Bool

        var temporaryFile: URL { temporaryDirectory.appendingPathComponent("download") }
    }

    private lazy var window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1180, height: 780),
                                       styleMask: [.titled, .closable, .miniaturizable, .resizable],
                                       backing: .buffered, defer: false)
    private lazy var webView: WKWebView = {
        let configuration = WKWebViewConfiguration()
        // The Workbench can obtain a browser sign-in URL asynchronously.
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = true
        let view = WKWebView(frame: .zero, configuration: configuration)
        view.navigationDelegate = self
        view.uiDelegate = self
        return view
    }()
    private var serviceURL: URL?
    private var navigation: WKNavigation?
    private var starting = false
    private var saves: [ObjectIdentifier: SaveDestination] = [:]

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMenu()
        window.title = "FreeHandSandbox"
        window.isReleasedWhenClosed = false
        window.minSize = NSSize(width: 420, height: 360)
        window.center()
        window.setFrameAutosaveName("FreeHandSandbox")
        showWindow()
        reload()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        showWindow()
        return false
    }

    func applicationWillTerminate(_ notification: Notification) {
        for destination in saves.values {
            try? FileManager.default.removeItem(at: destination.temporaryDirectory)
        }
    }

    private func showWindow() {
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
    }

    private func installMenu() {
        let bar = NSMenu()
        let appMenu = NSMenu(title: "FreeHandSandbox")
        appMenu.addItem(withTitle: "Hide FreeHandSandbox", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit FreeHandSandbox", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let file = NSMenu(title: "File")
        file.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")

        let edit = NSMenu(title: "Edit")
        for (title, action, key) in [("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("Cut", "cut:", "x"),
                                     ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }

        let view = NSMenu(title: "View")
        let reload = view.addItem(withTitle: "Reload", action: #selector(self.reload), keyEquivalent: "r")
        reload.target = self

        let windows = NSMenu(title: "Window")
        windows.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        for menu in [appMenu, file, edit, view, windows] {
            let item = NSMenuItem(title: menu.title, action: nil, keyEquivalent: "")
            item.submenu = menu
            bar.addItem(item)
        }
        NSApp.mainMenu = bar
        NSApp.windowsMenu = windows
    }

    @objc private func reload() {
        guard !starting else { return }
        starting = true
        navigation = nil
        webView.stopLoading()
        showStatus("FreeHandSandbox を開いています…", loading: true)
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = Result { try Service.start() }
            DispatchQueue.main.async { [weak self] in self?.loadService(result) }
        }
    }

    private func loadService(_ result: Result<URL, Error>) {
        starting = false
        switch result {
        case .success(let url):
            serviceURL = url
            window.contentView = webView
            navigation = webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        case .failure(let error):
            showStatus(error.localizedDescription, loading: false)
        }
    }

    private func showStatus(_ message: String, loading: Bool) {
        let content = NSView()
        let label = NSTextField(wrappingLabelWithString: message)
        label.alignment = .center
        let stack = NSStackView(views: [label])
        stack.orientation = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        if loading {
            let progress = NSProgressIndicator()
            progress.style = .spinning
            progress.startAnimation(nil)
            stack.insertArrangedSubview(progress, at: 0)
        } else {
            stack.addArrangedSubview(NSButton(title: "再試行", target: self, action: #selector(reload)))
        }
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: content.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: content.centerYAnchor),
            stack.widthAnchor.constraint(lessThanOrEqualToConstant: 460),
            stack.leadingAnchor.constraint(greaterThanOrEqualTo: content.leadingAnchor, constant: 24),
        ])
        window.contentView = content
    }

    func webView(_ webView: WKWebView, didFinish loaded: WKNavigation!) {
        guard navigation === loaded else { return }
        navigation = nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation failed: WKNavigation!, withError error: Error) {
        navigationFailed(failed)
    }

    func webView(_ webView: WKWebView, didFail failed: WKNavigation!, withError error: Error) {
        navigationFailed(failed)
    }

    private func navigationFailed(_ failed: WKNavigation?) {
        guard let navigation, navigation === failed else { return }
        self.navigation = nil
        showStatus("ローカルサービスに接続できませんでした。", loading: false)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        navigation = nil
        showStatus("Web UI が終了しました。再試行して接続し直してください。", loading: false)
    }

    private func isServiceOrigin(_ url: URL?) -> Bool {
        guard let url, let serviceURL else { return false }
        return url.scheme == serviceURL.scheme && url.host == serviceURL.host && url.port == serviceURL.port
            && url.user == nil && url.password == nil
    }

    private func canDownload(_ url: URL?) -> Bool {
        guard let url else { return false }
        if url.scheme == "blob" { return isServiceOrigin(URL(string: String(url.absoluteString.dropFirst(5)))) }
        return isServiceOrigin(url)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if action.shouldPerformDownload && canDownload(action.request.url) {
            decisionHandler(.download)
            return
        }
        if let frame = action.targetFrame, !frame.isMainFrame || isServiceOrigin(action.request.url) {
            // The Workbench uses its own CSP to allow isolated local previews in subframes.
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        guard action.sourceFrame.isMainFrame, isServiceOrigin(action.sourceFrame.request.url),
              let url = action.request.url else { return }
        if action.targetFrame == nil && isServiceOrigin(url) {
            webView.load(action.request)
        } else if action.targetFrame == nil || action.navigationType == .linkActivated {
            if ["http", "https"].contains(url.scheme ?? ""), url.user == nil, url.password == nil {
                NSWorkspace.shared.open(url)
            }
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if !navigationResponse.isForMainFrame {
            decisionHandler(.allow)
        } else if !canDownload(navigationResponse.response.url) {
            decisionHandler(.cancel)
        } else {
            let response = navigationResponse.response as? HTTPURLResponse
            let disposition = response?.value(forHTTPHeaderField: "Content-Disposition")?.lowercased()
            let attachment = disposition?.hasPrefix("attachment") == true
            decisionHandler(attachment || !navigationResponse.canShowMIMEType ? .download : .allow)
        }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        guard frame.isMainFrame, isServiceOrigin(frame.request.url) else { completionHandler(nil); return }
        let panel = NSOpenPanel()
        panel.canChooseFiles = !parameters.allowsDirectories
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        guard canDownload(response.url) else { completionHandler(nil); return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.beginSheetModal(for: window) { result in
            guard result == .OK, let file = panel.url else { completionHandler(nil); return }
            let directory = file.deletingLastPathComponent().appendingPathComponent(".fhs-download-\(UUID().uuidString)")
            let files = FileManager.default
            do {
                try files.createDirectory(at: directory, withIntermediateDirectories: false,
                                          attributes: [.posixPermissions: 0o700])
                let destination = SaveDestination(temporaryDirectory: directory, file: file,
                                                  replaceExisting: files.fileExists(atPath: file.path))
                self.saves[ObjectIdentifier(download)] = destination
                completionHandler(destination.temporaryFile)
            } catch {
                completionHandler(nil)
                self.showSaveError()
            }
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let destination = saves.removeValue(forKey: ObjectIdentifier(download)) else { return }
        let files = FileManager.default
        defer { try? files.removeItem(at: destination.temporaryDirectory) }
        do {
            if destination.replaceExisting {
                _ = try files.replaceItemAt(destination.file, withItemAt: destination.temporaryFile)
            } else {
                try files.moveItem(at: destination.temporaryFile, to: destination.file)
            }
        } catch {
            showSaveError()
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard let destination = saves.removeValue(forKey: ObjectIdentifier(download)) else { return }
        try? FileManager.default.removeItem(at: destination.temporaryDirectory)
        showSaveError()
    }

    private func showSaveError() {
        let alert = NSAlert()
        alert.messageText = "ファイルを保存できませんでした。"
        alert.beginSheetModal(for: window)
    }
}

umask(0o077)
let app = NSApplication.shared
private let delegate = AppDelegate()
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
