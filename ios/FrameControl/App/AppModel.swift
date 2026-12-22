import Citadel
import CryptoKit
import Foundation
import SwiftUI
import UIKit

/// The app's one piece of state: which headset, and how far along connecting to it is.
@MainActor
final class AppModel: ObservableObject {
    enum Phase: Equatable {
        case setup
        case connecting(String)
        case ready(URL)
        case failed(String)
    }

    @Published private(set) var phase: Phase
    @Published private(set) var settings: FrameSettings?
    /// Install links that arrived before the page was ready for them.
    @Published var pendingInstallLinks: [InstallLink] = []

    /// Native recovery remains reachable even when WebKit cannot draw a page.
    @Published private(set) var webRecoveryMessage: String?
    @Published private(set) var webReloadID = 0

    func webContentFailed(at url: URL, message: String) {
        guard phase == .ready(url) else { return }
        webRecoveryMessage = message
    }

    func retryWebContent() {
        webRecoveryMessage = nil
        webReloadID += 1
    }

    private var link: FrameLink?
    private var server: HeadsetServer?
    private var forwarder: PortForwarder?
    private var attempt = 0
    /// Whether that attempt is still at work. Behind a failure screen, a retry may be waiting or at work.
    private var running = false
    /// The app came back during this attempt's search, so iOS may have cut some of it off.
    private var interrupted = false
    private let reconnect = ReconnectWatch()

    private static let settingsKey = "frame.settings"
    private static let hostKeyKey = "frame.hostKey"
    private static let lastIPKey = "frame.lastIP"

    private let discovery = FrameDiscovery()
    /// Where the Frame answered this time, which can differ from the saved address.
    private(set) var connectedTo: FrameSettings?

    /// The headset the user chose shows a key nobody has agreed to yet: a first pairing,
    /// or not the one already paired. Nothing was sent to it; pairing goes on only if
    /// the user agrees to its key.
    struct NewIdentity {
        let target: FrameSettings
        let password: String?  // nil: connecting with the key
        let key: String
        var first = false  // no Frame was paired before
    }
    @Published var newIdentity: NewIdentity?

    init() {
        let saved = UserDefaults.standard.data(forKey: Self.settingsKey).flatMap { try? JSONDecoder().decode(FrameSettings.self, from: $0) }
        settings = saved
        phase = saved == nil ? .setup : .connecting("Connecting")
    }

    var deviceName: String { UIDevice.current.userInterfaceIdiom == .pad ? "iPad" : "iPhone" }
    /// Stable per install: a hash of this device's SSH key, which is made once and kept in the Keychain.
    var clientID: String {
        let digest = SHA256.hash(data: Data(authorizedKeysLine.utf8))
        return deviceName.lowercased() + "-" + digest.prefix(6).map { String(format: "%02x", $0) }.joined()
    }
    private var hostKey: String? { UserDefaults.standard.string(forKey: Self.hostKeyKey) }
    var lastIP: String? { UserDefaults.standard.string(forKey: Self.lastIPKey) }

    /// Whether the host at `target` is the paired Frame. With none paired, any will do.
    func identify(_ target: FrameSettings) async -> FrameAttempt {
        guard let hostKey else { return .accepted }
        // Ask at the IP that answers: the SSH library takes seconds to look up a .local name.
        var numeric = target
        numeric.host = await FrameFinder.remoteIP(target) ?? target.host
        guard let seen = await FrameLink.presentedKey(numeric) else {
            return .failed("Nothing at \(target.host) answered as an SSH server.")
        }
        return HostKeyVerdict.of(expected: hostKey, presented: seen) == .accepted ? .accepted : .otherKey(seen)
    }

    // MARK: pairing

    /// First time: log in with the Developer Mode password, add this phone's key to
    /// ~/.ssh/authorized_keys, record the Frame's host key, then connect with the key.
    /// The password goes only to a host with `accepting`, a key the user agreed to, or the
    /// key already pinned. With neither, no key matches, and the user is asked first.
    func pair(host: String, user: String, password: String, accepting: String? = nil) async {
        guard let target = Self.parse(host: host, user: user) else {
            fail("Enter the headset's address and user name.", retry: false)
            return
        }
        let mine = begin()
        await teardown()
        guard mine == attempt else { return }
        phase = .connecting("Signing in to \(target.host)")
        let pin = PinnedHostKey(expected: accepting ?? hostKey ?? "")
        do {
            let link = try await FrameLink.connect(target, auth: .passwordBased(username: target.user, password: password), hostKey: pin)
            defer { Task { await link.close() } }
            guard mine == attempt else { return }
            phase = .connecting("Adding this \(deviceName)'s key")
            let line = authorizedKeysLine
            // A file whose last line has no newline would otherwise swallow the key.
            let file = "~/.ssh/authorized_keys"
            try await link.check("umask 077; mkdir -p ~/.ssh && touch \(file) && "
                                 + "{ grep -qxF \(shellQuote(line)) \(file) || { "
                                 + "[ -s \(file) ] && [ -n \"$(tail -c 1 \(file))\" ] && printf '\\n' >> \(file); "
                                 + "printf '%s\\n' \(shellQuote(line)) >> \(file); }; }",
                                 "Couldn't add the key on the Frame")
            guard mine == attempt else { return }  // cancelled meanwhile: save nothing
            guard let seen = pin.seen else { throw FrameFailure("The Frame didn't show a host key") }
            UserDefaults.standard.set(seen, forKey: Self.hostKeyKey)
            UserDefaults.standard.removeObject(forKey: Self.lastIPKey)
            save(target)
        } catch {
            guard mine == attempt else { return }
            if let seen = pin.seen, HostKeyVerdict.of(expected: pin.expected, presented: seen) == .refused {
                newIdentity = NewIdentity(target: target, password: password, key: seen, first: hostKey == nil)
                phase = .setup
                return
            }
            let failure = error as? FrameFailure
            fail(failure?.message ?? FrameLink.describe(error, host: target.host), retry: false,
                 needsPairing: failure?.needsPairing ?? false)
            return
        }
        await connect(pairing: true)
    }

    /// For someone who added this phone's key to the Frame themselves: no password.
    /// With no host key pinned, the user is asked about the one shown before it's trusted.
    func useKey(host: String, user: String, accepting: String? = nil, quiet: Bool = false) async {
        guard let target = Self.parse(host: host, user: user) else {
            fail("Enter the headset's address and user name.", retry: false)
            return
        }
        if let accepting {
            UserDefaults.standard.set(accepting, forKey: Self.hostKeyKey)
        } else {
            let waiting = retrying
            let mine = begin()
            retrying = quiet && waiting  // as in connect
            await teardown()
            guard mine == attempt else { return }
            if !quiet { phase = .connecting("Connecting to \(target.host)") }
            let seen = await FrameLink.presentedKey(target)
            guard mine == attempt else { return }
            guard let seen else {
                // Kept so the retries have an address. With no key saved they come back here, and ask.
                if hostKey == nil { save(target) }
                fail("The Frame isn't answering at \(target.host). It may be asleep, switched off, or on another network.",
                     retry: settings == target)
                return
            }
            if HostKeyVerdict.of(expected: hostKey ?? "", presented: seen) == .refused {
                newIdentity = NewIdentity(target: target, password: nil, key: seen, first: hostKey == nil)
                phase = .setup
                return
            }
        }
        UserDefaults.standard.removeObject(forKey: Self.lastIPKey)
        save(target)
        await connect(pairing: true)
    }

    /// The user agreed that the headset with a different key is theirs.
    func accept(_ new: NewIdentity) async {
        let host = new.target.address
        if let password = new.password {
            await pair(host: host, user: new.target.user, password: password, accepting: new.key)
        } else {
            await useKey(host: host, user: new.target.user, accepting: new.key)
        }
    }

    private func save(_ target: FrameSettings) {
        UserDefaults.standard.set(try? JSONEncoder().encode(target), forKey: Self.settingsKey)
        settings = target
    }

    /// "host", "host:port" or "[v6]:port", plus a user name.
    nonisolated static func parse(host: String, user: String) -> FrameSettings? {
        FrameSettings.parse(host: host, user: user)
    }

    /// This phone's line for ~/.ssh/authorized_keys on the Frame.
    var authorizedKeysLine: String {
        DeviceKey.authorizedKeysLine(DeviceKey.loadOrCreate(), comment: "frame-control@\(deviceName)")
    }

    /// Forget the headset: back to the pairing screen. The Frame keeps the key line;
    /// remove it from ~/.ssh/authorized_keys there to revoke this phone.
    func forget() async {
        invalidate()
        await teardown()
        UserDefaults.standard.removeObject(forKey: Self.settingsKey)
        UserDefaults.standard.removeObject(forKey: Self.hostKeyKey)
        UserDefaults.standard.removeObject(forKey: Self.lastIPKey)
        discovery.stop()
        settings = nil
        phase = .setup
    }

    func showSetup() {
        invalidate()
        discovery.stop()
        Task { await teardown() }
        phase = .setup
    }

    /// Whether the failure screen is retrying on its own.
    @Published private(set) var retrying = false

    // MARK: connecting

    /// Every connection attempt has a number; anything that finishes after a newer
    /// attempt started (or the user went back to setup) closes what it made and stops.
    private func invalidate() {
        attempt += 1
        running = false
        reconnect.stop()
        retrying = false
        webRecoveryMessage = nil
    }

    /// Starts an attempt in place of any other.
    private func begin() -> Int {
        invalidate()
        running = true
        interrupted = false
        return attempt
    }

    /// quiet: a background retry, which leaves the failure screen up until it works.
    /// pairing: the last step of a pairing, which nothing but the user may start again.
    func connect(quiet: Bool = false, pairing: Bool = false) async {
        guard let settings else {
            phase = .setup
            return
        }
        guard let expected = hostKey else {
            // An address saved without a key, by an earlier version: ask about the key first.
            await useKey(host: settings.address, user: settings.user, quiet: quiet)
            return
        }
        let waiting = retrying
        let mine = begin()
        retrying = quiet && waiting  // keep the waiting screen up during a background retry
        await teardown()
        func current() -> Bool { mine == attempt }
        func step(_ s: String) { if current() && !quiet { phase = .connecting(s) } }
        step("Looking for your Frame")
        var unfound: FrameSearch.Outcome?
        var link: FrameLink?
        var forwarder: PortForwarder?
        do {
            let bundle = try HeadsetServer.Bundle.fromApp()
            let auth = SSHAuthenticationMethod.ed25519(username: settings.user, privateKey: DeviceKey.loadOrCreate())
            let search = FrameSearch(
                saved: settings, lastIP: lastIP,
                advertised: { [discovery] in await discovery.adverts() },
                // The scan is slow: leave it to the retries, behind the waiting screen.
                scan: { [discovery] in quiet ? await discovery.scan(isCurrent: current) : [] },
                answers: { await FrameFinder.sshAnswers(host: $0.address, within: $0.patience) },
                isCurrent: current)
            discovery.browse()  // listen while the saved address is being tried
            let outcome = try await search.run(all: false) { candidate in
                step("Connecting to \(candidate.target.host)")
                let pin = PinnedHostKey(expected: expected)
                do {
                    link = try await FrameLink.connect(candidate.target, auth: auth, hostKey: pin)
                } catch {
                    switch HostKeyVerdict.of(expected: expected, presented: pin.seen) {
                    case .refused: return .otherKey(pin.seen ?? "")
                    case .notShown: return .failed(error.localizedDescription)
                    case .accepted: throw error  // the right Frame, so its answer is final
                    }
                }
                guard current() else { throw CancellationError() }
                return .accepted
            }
            guard let l = link, let target = outcome.frames.first?.target else {
                unfound = outcome
                throw notFound(outcome, settings: settings)
            }
            discovery.stop()
            if !pairing { reconnect.watch(answers: { await l.answers() }, close: { await l.close() }) }
            remember(target, for: settings)
            let dir = try await HeadsetServer.deploy(bundle, over: l) { s in Task { @MainActor in step(s) } }
            guard current() else { throw CancellationError() }
            step("Starting Frame Control on the headset")
            let key = Self.randomKey()
            let server = try await HeadsetServer.start(in: dir, over: l, key: key, device: deviceName, client: clientID)
            guard current() else { throw CancellationError() }
            let f = try await PortForwarder.start(over: l, to: server.port)
            forwarder = f
            guard current() else { throw CancellationError() }
            if let tail = server.exited {  // stopped while the tunnel was opening
                throw FrameFailure("Frame Control on the headset stopped. \(tail.suffix(200))")
            }
            // Only now does this attempt's connection become the app's.
            reconnect.stop()
            running = false
            self.link = l
            self.server = server
            self.forwarder = f
            readySince = Date()
            var page = "http://127.0.0.1:\(f.localPort)/?key=\(key)"
            #if DEBUG
            // Test hooks for the Simulator: open on a given tab, and leave the URL where
            // a test can drive the same tunnel (`simctl get_app_container … data`).
            if let tab = ProcessInfo.processInfo.environment["FRAME_TEST_PAGE"] { page += "#\(tab)" }
            if let dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first {
                try? page.write(to: dir.appendingPathComponent("frame-test-url.txt"), atomically: true, encoding: .utf8)
            }
            #endif
            phase = .ready(URL(string: page)!)
            // Runs at once if it stopped in the moment since the check above.
            server.whenExited { [weak self] tail in
                Task { @MainActor in self?.lost(mine, "Frame Control on the headset stopped. \(tail.suffix(200))") }
            }
            watchHealth(mine)
        } catch {
            forwarder?.stop()
            if let link { await link.close() }  // ends its server too
            guard current() else { return }
            running = false
            reconnect.stop()
            guard !(error is CancellationError) else { return }
            let failure = error as? FrameFailure
            let needsPairing = failure?.needsPairing ?? false
            let delay: Double?
            if let unfound {
                // Finding nothing isn't the last word then: search once more, with a scan of its own.
                if interrupted { discovery.stop() }
                delay = interrupted ? 3 : unfound.retryAfter(quiet: quiet)
            } else {
                delay = needsPairing ? nil : 10
            }
            fail(failure?.message ?? FrameLink.describe(error, host: settings.host), retry: delay != nil,
                 needsPairing: needsPairing, after: delay ?? 10)
        }
    }

    private func notFound(_ outcome: FrameSearch.Outcome, settings: FrameSettings) -> FrameFailure {
        if outcome.refused.contains(where: { $0.source == .saved }) {
            return FrameFailure(FrameLink.describe(PinnedHostKey.Changed(), host: settings.host), needsPairing: true)
        }
        if let other = outcome.refused.first {
            return FrameFailure("A device answered at \(other.target.host), but it isn't the Frame you paired with. "
                                + "If you reinstalled SteamOS, choose Connect to a different Frame and pair again.")
        }
        if let problem = outcome.problem { return FrameFailure(problem) }
        return FrameFailure("Your Frame isn't answering. "
                            + FrameSearch.tried(saved: settings.address, lastIP: lastIP, scanned: discovery.scanned))
    }

    /// The Frame proved its identity at `target`: keep what will find it next time.
    private func remember(_ target: FrameSettings, for settings: FrameSettings) {
        connectedTo = target
        let updated = settings.afterConnecting(to: target)
        if updated != settings { save(updated) }
        let mine = attempt
        Task {
            let ip = FrameNetwork.isIP(target.host) ? target.host : await FrameFinder.remoteIP(target)
            guard mine == attempt, let ip = FrameNetwork.usable([ip].compactMap { $0 }).first else { return }
            UserDefaults.standard.set(ip, forKey: Self.lastIPKey)
        }
    }

    /// Whether the last failure needs the user to pair again rather than wait.
    @Published private(set) var needsPairing = false

    private func fail(_ message: String, retry: Bool, needsPairing: Bool = false, after delay: Double = 10) {
        self.needsPairing = needsPairing
        running = false
        phase = .failed(message)
        retrying = retry && settings != nil
        guard retrying else { return }
        // Keep trying quietly while the app is open: the Frame may just be asleep.
        // A new task each time, so retrying for hours doesn't nest awaits.
        let mine = attempt
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(delay * 1e9))
            guard let self, mine == self.attempt, case .failed = self.phase,
                  UIApplication.shared.applicationState == .active else { return }
            await self.connect(quiet: true)
        }
    }

    /// While connected, check every 20 s that the SSH session still answers: a
    /// network change can leave it looking open while nothing gets through.
    private func watchHealth(_ mine: Int) {
        Task { [weak self] in
            while true {
                try? await Task.sleep(nanoseconds: 20_000_000_000)
                guard let self, mine == self.attempt, case .ready = self.phase else { return }
                if UIApplication.shared.applicationState != .active { continue }
                if await !(self.link?.answers() ?? false) {
                    guard mine == self.attempt else { return }
                    await self.connect()  // not quietly: the page no longer works, and a search takes a while
                    return
                }
            }
        }
    }

    /// Called when the app comes back to the foreground: iOS may have dropped the
    /// connection, or left it looking open, while it was in the background.
    func resume() {
        switch phase {
        case .ready:
            let mine = attempt
            Task {
                let ok = await link?.answers() ?? false
                if (!ok || server?.exited != nil), mine == attempt { await connect() }
            }
        case .connecting, .failed:
            Task { await continueAttempt() }
        case .setup:
            break
        }
    }

    /// Back in the foreground without a page. An attempt at work is left to finish, since it may
    /// already have found the Frame, unless its link has died. Otherwise a waiting retry starts now.
    private func continueAttempt() async {
        if running {
            interrupted = true
            guard await reconnect.mustRestart() else { return }
        } else {
            guard case .failed = phase else { return }
        }
        guard case .failed = phase else { return await connect() }
        // A changed identity or a refused login needs the user, not another try.
        // The one scan that may still be due (retrying) stays behind the failure screen.
        if settings != nil, !needsPairing || retrying { await connect(quiet: needsPairing) }
    }

    private var readySince = Date.distantPast

    private func lost(_ which: Int, _ why: String) {
        guard which == attempt, case .ready = phase else { return }
        // Restart it once; if it dies again straight away, say so instead of looping.
        if Date().timeIntervalSince(readySince) < 20 {
            invalidate()
            Task { await teardown() }
            fail(why, retry: false)
        } else {
            Task { await connect() }
        }
    }

    private func teardown() async {
        forwarder?.stop()
        forwarder = nil
        server = nil
        if let link {
            self.link = nil
            await link.close()  // ends the server too: its stdin closes
        }
    }

    private static func randomKey() -> String {
        SymmetricKey(size: .bits192).withUnsafeBytes { bytes in
            bytes.map { String(format: "%02x", $0) }.joined()
        }
    }
}
