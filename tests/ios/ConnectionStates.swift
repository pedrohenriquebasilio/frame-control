// Runs the app's own AppModel.swift through the states its connection can be in, against the
// events that can reach it there. Not covered: a task that is cancelled from outside. Only the network, the Frame, UIKit and
// the saved settings are stand-ins.
// tests/test_ios_contracts.py builds and runs it.
import Citadel
import Foundation

/// The app's saved settings, kept in memory: the real ones would go to this computer's home folder.
final class UserDefaults {
    static let standard = UserDefaults()
    private var values: [String: Any] = [:]
    func object(forKey key: String) -> Any? { values[key] }
    func data(forKey key: String) -> Data? { values[key] as? Data }
    func string(forKey key: String) -> String? { values[key] as? String }
    func set(_ value: Any?, forKey key: String) { values[key] = value }
    func removeObject(forKey key: String) { values[key] = nil }
}

// MARK: the network and the Frame

enum Step: String { case search, scan, login, deploy, start, key, addKey }

/// What happens on the network in one run. A held step waits until it's let go, or until its
/// link is closed; a link that has gone silent says nothing by itself.
@MainActor final class World {
    static var now = World()
    var held: Set<Step> = []
    var waiting: [(step: Step, link: FrameLink?, done: CheckedContinuation<Bool, Never>)] = []
    var frameAt = "192.168.1.60", scanFinds: [String] = [], others: Set<String> = []
    var awake = true, scanCutOff = false
    var links: [FrameLink] = [], attempts = 0, passwords = 0, scans = 0

    func pass(_ step: Step, on link: FrameLink? = nil) async throws {
        while held.contains(step) || link?.silent == true {
            let open = await withCheckedContinuation { waiting.append((step, link, $0)) }
            if !open { throw FrameFailure("The link closed") }
        }
        if link?.closed == true { throw FrameFailure("The link closed") }
    }
    func letGo() {
        held = []
        let ready = waiting.filter { $0.link?.silent != true }
        waiting.removeAll { $0.link?.silent != true }
        ready.forEach { $0.done.resume(returning: true) }
    }
    func end(_ link: FrameLink) {
        let over = waiting.filter { $0.link === link }
        waiting.removeAll { $0.link === link }
        over.forEach { $0.done.resume(returning: false) }
    }
    func isWaiting(at step: Step) -> Bool { waiting.contains { $0.step == step } }
    var live: Int { links.filter { !$0.closed }.count }
}

struct FrameFailure: Error {
    let message: String
    var needsPairing = false
    init(_ message: String, needsPairing: Bool = false) { (self.message, self.needsPairing) = (message, needsPairing) }
}

final class PinnedHostKey {
    struct Changed: Error {}
    let expected: String?
    var seen: String?
    init(expected: String?) { self.expected = expected }
}

@MainActor final class FrameLink {
    var closed = false, silent = false

    static func connect(_ target: FrameSettings, auth: SSHAuthenticationMethod, hostKey: PinnedHostKey) async throws -> FrameLink {
        let world = World.now
        let ours = target.host == world.frameAt && world.awake
        guard ours || world.others.contains(target.host) else { throw FrameFailure("timeout") }
        hostKey.seen = ours ? "ours" : "other"
        guard hostKey.expected == nil || hostKey.expected == hostKey.seen else {
            throw FrameFailure("another key", needsPairing: true)
        }
        if case .password = auth { world.passwords += 1 }
        try await world.pass(.login)
        let link = FrameLink()
        world.links.append(link)
        return link
    }
    static func presentedKey(_ target: FrameSettings) async -> String? {
        try? await World.now.pass(.key)
        return World.now.awake ? "ours" : nil
    }
    nonisolated static func describe(_ error: Error, host: String) -> String { "\(host): \(error)" }
    func answers() async -> Bool {
        if silent { try? await Task.sleep(nanoseconds: 5_000_000) }
        return !silent && !closed
    }
    func close() async { closed = true; World.now.end(self) }
    func check(_ command: String, _ what: String) async throws { try await World.now.pass(.addKey, on: self) }
}

@MainActor final class HeadsetServer {
    struct Bundle { static func fromApp() throws -> Bundle { MainActor.assumeIsolated { World.now.attempts += 1 }; return Bundle() } }
    let port = 1234
    let exited: String? = nil
    private(set) static var stopped: ((String) -> Void)?
    func whenExited(_ callback: @escaping @Sendable (String) -> Void) { Self.stopped = callback }
    static func deploy(_ bundle: Bundle, over link: FrameLink, progress: @escaping @Sendable (String) -> Void) async throws -> String {
        try await World.now.pass(.deploy, on: link)
        return "dir"
    }
    static func start(in dir: String, over link: FrameLink, key: String, device: String, client: String) async throws -> HeadsetServer {
        try await World.now.pass(.start, on: link)
        return HeadsetServer()
    }
}

@MainActor final class PortForwarder {
    let localPort = 4321
    static func start(over link: FrameLink, to port: Int) async throws -> PortForwarder { PortForwarder() }
    func stop() {}
}

@MainActor final class FrameDiscovery {
    private(set) var scanned: String?
    private var scannedOnce = false
    func browse() {}
    func stop() { scannedOnce = false }
    func adverts() async -> [FrameAdvert] { [] }
    /// At most once a minute, as in FrameFinder.swift: here, once until stop().
    func scan(isCurrent: () -> Bool = { true }) async -> [String] {
        guard !scannedOnce else { return [] }
        World.now.scans += 1
        try? await World.now.pass(.scan)
        guard isCurrent() else { return [] }
        scannedOnce = true
        defer { World.now.scanCutOff = false }
        return World.now.scanCutOff ? [] : World.now.scanFinds
    }
}

@MainActor enum FrameFinder {
    static func remoteIP(_ target: FrameSettings) async -> String? { target.host }
    static func sshAnswers(host: String, within seconds: Double) async -> Bool {
        try? await World.now.pass(.search)
        return World.now.others.contains(host) || host == World.now.frameAt && World.now.awake
    }
}

enum DeviceKey {
    static func loadOrCreate() -> String { "key" }
    static func authorizedKeysLine(_ key: String, comment: String) -> String { key }
}
func shellQuote(_ text: String) -> String { text }

// MARK: every state

enum State: String, CaseIterable {
    case nothingSaved, setupWithASavedFrame
    case searching, loggingIn, copying, starting, ready
    case needsTheUser, retryWaiting, retryWaitingToScan
    case retrySearching, retryScanning, retryLoggingIn, retryCopying
    case pairingSignIn, pairingAddsKey, pairingLastLogin, pairingLastCopy, askingForTheKey
    case savedWithoutAKey, keyQuestion

    var isPairing: Bool { [.pairingSignIn, .pairingAddsKey, .pairingLastLogin, .pairingLastCopy, .askingForTheKey, .savedWithoutAKey].contains(self) }
    /// With a login done, so that there's a link that can die.
    var hasLink: Bool { [.copying, .starting, .ready, .retryCopying, .pairingAddsKey, .pairingLastCopy].contains(self) }
    var waitsToRetry: Bool { [.retryWaiting, .retryWaitingToScan].contains(self) }
}

enum Event: String, CaseIterable {
    case none, comesBack, comesBackTwice, linkDies, linkDiesThenBack, linkDiesThenBackTwice, tapsChangeHeadset, tapsTryAgain
    case scanCutOffThenBack, serverStops, serverStopsThenBack
}

@MainActor func settle() async {
    for _ in 0..<12 {
        for _ in 0..<40 { await Task.yield() }
        try? await Task.sleep(nanoseconds: 1_000_000)
    }
}

func fail(_ text: String) { print("FAILED \(text)"); failures += 1 }
nonisolated(unsafe) var failures = 0

/// The app, brought into a state by what would bring it there.
@MainActor func enter(_ state: State) async -> AppModel {
    let world = World()
    World.now = world
    let defaults = UserDefaults.standard
    for key in ["frame.settings", "frame.hostKey", "frame.lastIP"] { defaults.removeObject(forKey: key) }
    func save(_ host: String) {
        defaults.set(try? JSONEncoder().encode(FrameSettings(host: host)), forKey: "frame.settings")
        defaults.set("ours", forKey: "frame.hostKey")
    }
    func start(_ hold: Step?, _ begin: @escaping @MainActor (AppModel) async -> Void) async -> AppModel {
        let app = AppModel()
        if let hold { world.held = [hold] }
        Task { await begin(app) }
        await settle()
        if let hold, !world.isWaiting(at: hold) { fail("\(state): never reached \(hold)") }
        return app
    }
    /// The saved address now belongs to something else. The Frame is only found by the one extra scan.
    func retry(_ hold: Step?) async -> AppModel {
        save("192.168.1.50")
        (world.others, world.scanFinds) = (["192.168.1.50"], [world.frameAt])
        let app = await start(nil) { await $0.connect() }
        guard case .failed = app.phase, app.retrying, app.needsPairing else { fail("\(state): no retry due"); return app }
        guard let hold else { return app }
        world.held = [hold]
        Task { await app.connect(quiet: true) }  // what the waiting retry does when its time comes
        await settle()
        if !world.isWaiting(at: hold) { fail("\(state): never reached \(hold)") }
        return app
    }
    switch state {
    case .nothingSaved: return AppModel()
    case .setupWithASavedFrame: save(world.frameAt); return await start(nil) { $0.showSetup() }
    case .searching: save(world.frameAt); return await start(.search) { await $0.connect() }
    case .loggingIn: save(world.frameAt); return await start(.login) { await $0.connect() }
    case .copying: save(world.frameAt); return await start(.deploy) { await $0.connect() }
    case .starting: save(world.frameAt); return await start(.start) { await $0.connect() }
    case .ready: save(world.frameAt); return await start(nil) { await $0.connect() }
    case .needsTheUser:
        let app = await retry(nil)
        world.scanFinds = []
        await app.connect(quiet: true)  // the scan found nothing either
        return app
    case .retryWaiting:
        save(world.frameAt)
        world.awake = false
        let app = await start(nil) { await $0.connect() }
        world.awake = true
        return app
    case .retryWaitingToScan: return await retry(nil)
    case .retrySearching: return await retry(.search)
    case .retryScanning: return await retry(.scan)
    case .retryLoggingIn: return await retry(.login)
    case .retryCopying: return await retry(.deploy)
    case .pairingSignIn, .pairingAddsKey, .pairingLastCopy, .pairingLastLogin:
        let hold: Step = state == .pairingSignIn ? .login : state == .pairingAddsKey ? .addKey
            : state == .pairingLastLogin ? .search : .deploy
        return await start(hold) { await $0.pair(host: "192.168.1.60", user: "steamos", password: "secret", accepting: "ours") }
    case .savedWithoutAKey:
        save(world.frameAt)
        defaults.removeObject(forKey: "frame.hostKey")
        return await start(.key) { await $0.connect() }
    case .keyQuestion:
        return await start(nil) { await $0.pair(host: "192.168.1.60", user: "steamos", password: "secret") }
    case .askingForTheKey:
        defaults.set("ours", forKey: "frame.hostKey")
        return await start(.key) { await $0.useKey(host: "192.168.1.60", user: "steamos") }
    }
}

@MainActor func check(_ state: State, _ event: Event) async {
    let app = await enter(state)
    let world = World.now
    let attempts = world.attempts, scans = world.scans, passwords = world.passwords
    let name = "\(state) + \(event)"
    let dies = [.linkDies, .linkDiesThenBack, .linkDiesThenBackTwice].contains(event)
    if dies { world.links.last { !$0.closed }?.silent = true }
    if event == .scanCutOffThenBack { world.scanCutOff = true }
    if [.serverStops, .serverStopsThenBack].contains(event) { HeadsetServer.stopped?("stopped"); await settle() }
    let back = [.comesBack, .linkDiesThenBack, .scanCutOffThenBack, .serverStopsThenBack].contains(event) ? 1 : [.comesBackTwice, .linkDiesThenBackTwice].contains(event) ? 2 : 0
    for _ in 0..<back { app.resume() }
    if event == .tapsChangeHeadset { app.showSetup() }
    if event == .tapsTryAgain { Task { await app.connect() } }
    await settle()

    // A new attempt starts only where nothing is at work any more, and only once.
    let restarts = back > 0 && (state.waitsToRetry || dies && !state.isPairing) || [.tapsTryAgain, .serverStopsThenBack].contains(event)
    let begun = world.attempts - attempts
    if begun != (restarts ? 1 : 0) { fail("\(name): \(begun) new attempts, not \(restarts ? 1 : 0)") }

    world.letGo()
    await settle()
    world.letGo()
    await settle()
    if event == .scanCutOffThenBack {
        guard case .failed = app.phase, app.retrying else { return fail("\(name): no other search is due") }
        try? await Task.sleep(nanoseconds: 3_200_000_000)
        await settle()
    }
    if world.live > 1 { fail("\(name): \(world.live) links open at once") }
    if world.passwords > max(passwords, state.isPairing && ![.askingForTheKey, .savedWithoutAKey].contains(state) ? 1 : 0) { fail("\(name): the password was sent again") }
    if state == .retryLoggingIn || state == .retryCopying, event != .tapsTryAgain, world.scans != scans {
        fail("\(name): scanned again although the scan had found the Frame")
    }

    let ends: String
    switch app.phase {
    case .setup: ends = "setup"
    case .connecting: ends = "connecting"
    case .ready: ends = "ready"
    case .failed: ends = "failed"
    }
    let expected: String
    switch (state, event) {
    case (_, .tapsChangeHeadset), (.nothingSaved, _), (.setupWithASavedFrame, _): expected = "setup"
    case (.savedWithoutAKey, _), (.keyQuestion, _):
        expected = "setup"  // where the question about the key is shown
        if app.newIdentity == nil { fail("\(name): the question about the key is gone") }
        if world.passwords > 0 || world.live > 0 { fail("\(name): signed in without an answer") }
    case (_, .serverStops): expected = "failed"  // it had only just started
    case (.needsTheUser, _): expected = "failed"
    case (_, .tapsTryAgain): expected = "ready"
    case (.ready, .linkDies): expected = "ready"  // the 20 s check finds it
    // A silent link ends nothing by itself, and a pairing is the user's to start again.
    case (.retryCopying, .linkDies): expected = "failed"
    case _ where dies && (back == 0 || state.isPairing): expected = "connecting"
    case _ where state.waitsToRetry && back == 0: expected = "failed"
    default: expected = "ready"
    }
    if ends != expected { fail("\(name): ended \(ends), not \(expected)") }
    if ends == "ready", world.live != 1 { fail("\(name): ready with \(world.live) links") }
    if ends == "setup", world.live != 0 { fail("\(name): left \(world.live) links open") }
    app.showSetup()  // nothing of this run may reach the next
    world.links.forEach { $0.silent = false }
    world.letGo()
    await settle()
}

@main struct ConnectionStates {
    @MainActor static func main() async {
        var checked = 0
        for state in State.allCases {
            for event in Event.allCases {
                if event.rawValue.hasPrefix("linkDies"), !state.hasLink { continue }
                if event == .scanCutOffThenBack, state != .retryScanning { continue }
                if event.rawValue.hasPrefix("serverStops"), state != .ready { continue }
                // The other failure screens offer Pair again, or nothing but another Frame.
                if event == .tapsTryAgain, state != .retryWaiting { continue }
                await check(state, event)
                checked += 1
            }
        }
        print("Connection states: \(checked) combinations of \(State.allCases.count) states and \(Event.allCases.count) events, \(failures) failed")
        exit(failures == 0 ? 0 : 1)
    }
}
