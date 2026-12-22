import Foundation
import XCTest
#if !NATIVE_CONTRACT_STANDALONE
@testable import Frame_Control
#endif

final class NativeSessionTests: XCTestCase {
    func testSavedAddressesRoundTripWithoutLosingPortOrIPv6() throws {
        for host in ["frame.local", "100.100.100.2", "2001:db8::42", "fe80::1%en0"] {
            for port in [22, 2222, 65535] {
                let target = FrameSettings(host: host, port: port, user: "alex")
                let saved = try JSONDecoder().decode(FrameSettings.self, from: JSONEncoder().encode(target))
                XCTAssertEqual(FrameSettings.parse(host: saved.address, user: saved.user), target)
            }
        }
        XCTAssertEqual(FrameSettings.parse(host: "  [2001:db8::42]:2222\n", user: " steamos "),
                       FrameSettings(host: "2001:db8::42", port: 2222))
        for host in ["", "frame.local:0", "frame.local:65536", "frame.local:no", "[::1]:no", "[::1]junk", "[::1",
                     "frame.local/path", "user@frame.local", "frame.local?x=1", "frame.local#frag",
                     "bad host", "frame.local\nbad", "[[::1]]"] {
            XCTAssertNil(FrameSettings.parse(host: host, user: "steamos"), host)
        }
        for user in ["", "bad user", "root@host", "a:b", "a/b", "a?b", "a#b", "a\nb"] {
            XCTAssertNil(FrameSettings.parse(host: "frame.local", user: user), user)
        }
    }

    func testFoundAddressIsUsedAndSearchCallbacksExpire() {
        // The search tries the typed address first, so a found one means it didn't answer.
        XCTAssertEqual(FrameSearchState.address(found: "192.168.1.237", typed: " 100.100.100.2:2222 "), "192.168.1.237")
        XCTAssertEqual(FrameSearchState.address(found: nil, typed: " 100.100.100.2:2222 "), "100.100.100.2:2222")
        XCTAssertEqual(FrameSearchState.address(found: nil, typed: " \n"), "frame.local")
        var search = FrameSearchState()
        let first = search.start()
        let second = search.start()
        XCTAssertFalse(search.accepts(first))
        XCTAssertTrue(search.accepts(second))
        search.stop()
        XCTAssertFalse(search.accepts(second))
    }

    func testRecoveryIsBoundedUntilAnExplicitRetry() {
        var page = WebDocumentState()
        XCTAssertTrue(page.shouldReloadAfterFailure())
        page.beginDocument()
        page.ready("reloaded", generation: page.generation)
        XCTAssertFalse(page.shouldReloadAfterFailure())
        XCTAssertFalse(page.shouldReloadAfterFailure())
        page.resetSession()
        XCTAssertTrue(page.shouldReloadAfterFailure())
    }

    func testReplacementDocumentsCannotConsumeQueuedLinks() throws {
        var page = WebDocumentState()
        var queue = ["first", "second"]
        XCTAssertNil(page.beginDelivery())
        let oldGeneration = page.generation
        page.ready("first document", generation: oldGeneration)
        let oldDelivery = try XCTUnwrap(page.beginDelivery())
        XCTAssertNil(page.beginDelivery(), "Serialize delivery while an acknowledgement is pending")
        XCTAssertTrue(page.shouldReloadAfterFailure())
        page.ready("stale readiness", generation: oldGeneration)
        XCTAssertNil(page.beginDelivery())
        if page.finishDelivery(oldDelivery, acknowledged: true) { queue.removeFirst() }
        XCTAssertEqual(queue, ["first", "second"])
        page.ready("replacement", generation: page.generation)
        let failedDelivery = try XCTUnwrap(page.beginDelivery())
        if page.finishDelivery(failedDelivery, acknowledged: false) { queue.removeFirst() }
        XCTAssertEqual(queue, ["first", "second"])
        XCTAssertNil(page.beginDelivery(), "An evaluation error needs fresh readiness")
        page.ready("replacement", generation: page.generation)
        let liveDelivery = try XCTUnwrap(page.beginDelivery())
        if page.finishDelivery(liveDelivery, acknowledged: true) { queue.removeFirst() }
        XCTAssertEqual(queue, ["second"])
        XCTAssertNotNil(page.beginDelivery())
        page.beginDocument()
        XCTAssertNil(page.beginDelivery(), "Even healthy main-document navigation resets readiness")
    }

    func testPreferencesPersistAcrossSessionsAndRejectOtherKeysAndValues() throws {
        let suite = "frame-control-contract-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let first = FramePreferences(defaults: defaults)
        XCTAssertEqual(first.read(), [:])
        XCTAssertTrue(first.write(key: "mvSeparate", value: "0"))
        XCTAssertTrue(first.write(key: "padUsed", value: "1"))
        let second = FramePreferences(defaults: try XCTUnwrap(UserDefaults(suiteName: suite)))
        XCTAssertEqual(second.read(), ["mvSeparate": "0", "padUsed": "1"])
        for (key, value) in [("other", "1"), ("mvSeparate", "false"), ("padUsed", ""), ("padUsed", "2")] {
            XCTAssertFalse(second.write(key: key, value: value))
        }
        XCTAssertEqual(first.read(), ["mvSeparate": "0", "padUsed": "1"])
        XCTAssertNil(defaults.object(forKey: "frame.control.preference.other"))
        defaults.set("bad", forKey: "frame.control.preference.mvSeparate")
        defaults.set("1", forKey: "frame.control.preference.unknown")
        XCTAssertEqual(second.read(), ["padUsed": "1"])
        defaults.set(true, forKey: "frame.control.preference.padUsed")
        XCTAssertEqual(second.read(), [:], "Only stored strings are supported")
    }

}

/// A connection attempt as AppModel runs one: a new attempt replaces the one before, and copying
/// the server waits on the link with no time limit.
@MainActor
final class ReconnectWatchTests: XCTestCase {
    private final class Link {
        var alive = true, closed = false
        var probe: CheckedContinuation<Void, Never>?
        /// Like FrameLink.answers: a dead link says so only after a while.
        func answers() async -> Bool {
            if !alive { await withCheckedContinuation { probe = $0 } }
            return alive
        }
    }

    private let watch = ReconnectWatch()
    private var attempts: [Link] = []

    private func connect(pairing: Bool = false) -> Link {
        watch.stop()  // as invalidate() does
        let link = Link()
        attempts.append(link)
        if !pairing { watch.watch(answers: { await link.answers() }, close: { link.closed = true }) }
        return link
    }

    /// The app comes back to the foreground.
    private func resume() -> Task<Void, Never> {
        Task { if await watch.mustRestart() { _ = connect() } }
    }

    private func settle() async { for _ in 0..<20 { await Task.yield() } }

    func testAReconnectWhoseLinkDiedInTheBackgroundStartsAgain() async {
        let first = connect()
        first.alive = false  // the link dies while the app is suspended, without an error
        await settle()
        XCTAssertEqual(attempts.count, 1, "Nothing ends that attempt by itself")
        let back = resume()
        await settle()
        first.probe?.resume()
        await back.value
        await settle()
        XCTAssertEqual(attempts.count, 2)
        XCTAssertTrue(first.closed, "What still waits on the dead link must end")
        XCTAssertFalse(attempts[1].closed)
        // The new one is healthy, so coming back again leaves it alone.
        await resume().value
        XCTAssertEqual(attempts.count, 2)
    }

    func testAReconnectWhoseLinkAnswersIsLeftToFinish() async {
        let first = connect()
        await resume().value
        XCTAssertEqual(attempts.count, 1)
        XCTAssertFalse(first.closed)
        watch.stop()  // the page is ready
        first.alive = false
        await resume().value
        XCTAssertEqual(attempts.count, 1)
    }

    func testComingBackTwiceQuicklyStartsOneAttempt() async {
        let first = connect()
        first.alive = false
        let once = resume()
        await settle()
        let probe = first.probe
        let twice = resume()
        await settle()
        XCTAssertNotNil(probe)
        probe?.resume()
        await once.value
        if let second = first.probe { second.resume() }
        await twice.value
        XCTAssertEqual(attempts.count, 2)
    }

    func testAPairingIsNeverInterrupted() async {
        // Its own link is dead, or it began while an old reconnect's link was being asked.
        let pairing = connect(pairing: true)
        pairing.alive = false
        await resume().value
        XCTAssertEqual(attempts.count, 1)
        XCTAssertFalse(pairing.closed)

        let old = connect()
        old.alive = false
        let back = resume()
        await settle()
        let chosen = connect(pairing: true)
        old.probe?.resume()
        await back.value
        XCTAssertEqual(attempts.count, 3, "The pairing stays the last attempt")
        XCTAssertFalse(chosen.closed)
    }
}

/// The rules in docs/finding-the-frame.md, with the network replaced.
@MainActor
final class FrameSearchTests: XCTestCase {
    private var asked: [String] = []
    private var scans = 0

    private func search(saved: String? = nil, lastIP: String? = nil, adverts: [FrameAdvert] = [], scan: [String] = [],
                        up: Set<String>, isCurrent: @escaping @MainActor () -> Bool = { true }) -> FrameSearch {
        FrameSearch(saved: saved.flatMap { FrameSettings.parse(host: $0, user: "steamos") }, lastIP: lastIP,
                    advertised: { adverts }, scan: { self.scans += 1; return scan },
                    answers: { self.asked.append($0.address); return up.contains($0.address) }, isCurrent: isCurrent)
    }

    /// Hosts and the keys they present, judged as the app judges them.
    private func holding(_ keys: [String: String], pinned: String) -> @MainActor (FrameCandidate) async throws -> FrameAttempt {
        { candidate in
            guard let key = keys[candidate.target.host] else { return .failed("no key") }
            return HostKeyVerdict.of(expected: pinned, presented: key) == .accepted ? .accepted : .otherKey(key)
        }
    }

    private let frame = FrameAdvert(name: "frame", hosts: ["192.168.1.237"])

    func testSourcesAreTriedInOrderAndScanIsLast() async throws {
        let none = try await search(saved: "gone.local", lastIP: "192.168.1.9", adverts: [frame], scan: ["192.168.1.77"], up: [])
            .run(all: true) { _ in .accepted }
        XCTAssertEqual(none, .init())
        XCTAssertEqual(asked, ["gone.local", "192.168.1.237", "192.168.1.9", "frame.local", "192.168.1.77"])
        for (up, source) in [("gone.local", FrameSource.saved), ("192.168.1.237", .advertised), ("192.168.1.9", .lastIP),
                             ("frame.local", .localName), ("192.168.1.77", .scan)] {
            scans = 0
            let found = try await search(saved: "gone.local", lastIP: "192.168.1.9", adverts: [frame], scan: ["192.168.1.77"],
                                         up: [up, "192.168.1.77"]).run(all: true) { _ in .accepted }
            XCTAssertEqual(found.frames.map(\.source), [source])
            XCTAssertEqual(scans, source == .scan ? 1 : 0, "The scan runs only when nothing else answers")
        }
    }

    func testSavedAddressWinsWhenItAnswers() async throws {
        let found = try await search(saved: "100.100.100.2:2222", adverts: [frame], up: ["100.100.100.2:2222", "192.168.1.237"])
            .run(all: true) { _ in .accepted }
        XCTAssertEqual(found.frames.map(\.address), ["100.100.100.2:2222"])
        XCTAssertEqual(asked, ["100.100.100.2:2222"])
    }

    func testUnreachableAdvertisedAddressIsSkipped() async throws {
        let advert = FrameAdvert(name: "frame", hosts: ["fe80::1%en0", "fe80::2", "fd00::5", "10.0.0.4", "192.168.1.237"])
        let found = try await search(adverts: [advert], up: ["192.168.1.237", "[fd00::5]"]).run(all: true) { _ in .accepted }
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237"])
        XCTAssertEqual(Set(asked), ["10.0.0.4", "192.168.1.237", "[fd00::5]"], "Never link-local")
    }

    func testDeadAdvertisedAddressesAreWaitedForTogether() async throws {
        let stale = FrameAdvert(name: "stale", hosts: (1...8).map { "10.0.2.\($0)" })
        var pass = search(adverts: [stale, frame], up: [])
        pass.answers = { candidate in
            if candidate.target.host == "192.168.1.237" { return true }
            try? await Task.sleep(nanoseconds: 300_000_000)
            return false
        }
        let began = Date()
        let found = try await pass.run(all: true) { _ in .accepted }
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237"])
        XCTAssertLessThan(Date().timeIntervalSince(began), 1.5, "One after another would take 2.4 s")
    }

    func testUnresolvableSavedNameFallsBackToTheLastIP() async throws {
        let found = try await search(saved: "frame.local", lastIP: "192.168.1.237", up: ["192.168.1.237"])
            .run(all: false, attempt: holding(["192.168.1.237": "ours"], pinned: "ours"))
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237"])
    }

    func testChangedIPWithThePinnedKeyIsAccepted() async throws {
        // The old address now belongs to something else that also runs SSH.
        let found = try await search(saved: "192.168.1.50", adverts: [frame], up: ["192.168.1.50", "192.168.1.237"])
            .run(all: false, attempt: holding(["192.168.1.50": "nas", "192.168.1.237": "ours"], pinned: "ours"))
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237"])
        XCTAssertEqual(found.refused.map(\.address), ["192.168.1.50"])
    }

    func testChangedIPWithAnotherKeyIsRefused() async throws {
        let found = try await search(saved: "192.168.1.50", adverts: [frame], up: ["192.168.1.237"])
            .run(all: false, attempt: holding(["192.168.1.237": "neighbour"], pinned: "ours"))
        XCTAssertEqual(found.frames, [])
        XCTAssertEqual(found.refused.map(\.address), ["192.168.1.237"])
        XCTAssertEqual(scans, 1, "A reconnect still looks for the paired Frame")
        let setup = try await search(saved: "192.168.1.50", adverts: [frame], up: ["192.168.1.237", "frame.local"])
            .run(all: true, attempt: holding(["192.168.1.237": "neighbour", "frame.local": "neighbour"], pinned: "ours"))
        XCTAssertEqual(setup.refused, found.refused)
        XCTAssertEqual(scans, 1, "Setup offers it without waiting for a scan")
        XCTAssertEqual(HostKeyVerdict.of(expected: "ours", presented: nil), .notShown)
        XCTAssertEqual(HostKeyVerdict.of(expected: "", presented: "first"), .refused, "With none pinned, the user is asked")
    }

    func testAnotherHostAtTheOldIPLeadsToOneScan() async throws {
        // As AppModel does: the first search leaves the scan to a quiet retry.
        func pass(quiet: Bool, frameAwake: Bool) async throws -> FrameSearch.Outcome {
            var one = search(saved: "192.168.1.50", lastIP: "192.168.1.50", scan: ["192.168.1.77"],
                             up: frameAwake ? ["192.168.1.50", "192.168.1.77"] : ["192.168.1.50"])
            let scan = one.scan
            one.scan = { quiet ? await scan() : [] }
            return try await one.run(all: false, attempt: holding(["192.168.1.50": "other", "192.168.1.77": "ours"], pinned: "ours"))
        }
        scans = 0
        let first = try await pass(quiet: false, frameAwake: true)
        XCTAssertEqual(first.frames, [])
        XCTAssertEqual(scans, 0)
        XCTAssertEqual(first.retryAfter(quiet: false), 3)
        let found = try await pass(quiet: true, frameAwake: true)
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.77"])
        XCTAssertEqual(scans, 1)
        let missed = try await pass(quiet: true, frameAwake: false)
        XCTAssertEqual(missed.frames, [])
        XCTAssertNil(missed.retryAfter(quiet: true), "One scan, then the user decides")
    }

    func testAFrameThatWakesDuringTheScanIsUsed() async throws {
        // Asleep when its announcement was tried, and awake once the scan gets to it.
        for saved in ["192.168.1.50", "192.168.1.237"] {
            var up: Set<String> = ["192.168.1.50"], probed: [String] = []
            var one = search(saved: saved, adverts: [frame], up: [])
            one.scan = { up.insert("192.168.1.237"); return ["192.168.1.50", "192.168.1.237"] }
            one.answers = { probed.append($0.address); return up.contains($0.address) }
            let found = try await one.run(all: false, attempt: holding(["192.168.1.50": "other", "192.168.1.237": "ours"], pinned: "ours"))
            XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237"], saved)
            XCTAssertEqual(probed.filter { $0 == "192.168.1.50" }.count, 1, "One that showed another key isn't asked twice")
        }
    }

    func testTheUsersOwnAddressGetsAsLongAsAConnection() async throws {
        var waits: [String: Double] = [:]
        var one = search(saved: "100.100.100.2", lastIP: "192.168.1.9", adverts: [frame], scan: ["192.168.1.77"], up: [])
        one.answers = { waits[$0.address] = $0.patience; return false }
        _ = try await one.run(all: false) { _ in .accepted }
        XCTAssertEqual(waits.removeValue(forKey: "100.100.100.2"), 8)
        XCTAssertEqual(waits, ["192.168.1.237": 3, "192.168.1.9": 3, "frame.local": 3, "192.168.1.77": 3])
    }

    func testAFrameThatIsOnlyAsleepIsRetriedForever() {
        XCTAssertEqual(FrameSearch.Outcome().retryAfter(quiet: true), 3)
        XCTAssertEqual(FrameSearch.Outcome(problem: "no key").retryAfter(quiet: true), 10)
    }

    func testSeveralFramesAreAllOffered() async throws {
        let two = [frame, FrameAdvert(name: "frame #2", hosts: ["192.168.1.40"])]
        let found = try await search(adverts: two, up: ["192.168.1.237", "192.168.1.40"]).run(all: true) { _ in .accepted }
        XCTAssertEqual(found.frames.map(\.name), ["frame", "frame #2"])
        // The paired one is picked out by its key.
        let ours = try await search(adverts: two, up: ["192.168.1.237", "192.168.1.40"])
            .run(all: true, attempt: holding(["192.168.1.237": "neighbour", "192.168.1.40": "ours"], pinned: "ours"))
        XCTAssertEqual(ours.frames.map(\.name), ["frame #2"])
    }

    #if !NATIVE_CONTRACT_STANDALONE  // that build leaves out FrameFinder.swift
    /// Leaving and reopening the app replaces the attempt whose one scan is still running.
    @MainActor
    func testAReplacedAttemptsScanLeavesTheNextOneItsOwn() async {
        let discovery = FrameDiscovery()
        func scan(current: Bool) async -> [String] {
            await discovery.scan(hosts: ["192.168.1.9", "192.168.1.10"], isCurrent: { current },
                                 isFrame: { $0 == "192.168.1.9" })
        }
        let replaced = await scan(current: false)
        XCTAssertEqual(replaced, [])
        let scanned = discovery.scanned
        XCTAssertNil(scanned)
        let next = await scan(current: true)
        XCTAssertEqual(next, ["192.168.1.9"])
        let soonAfter = await scan(current: true)
        XCTAssertEqual(soonAfter, [], "At most once a minute")
    }
    #endif

    func testReplacedSearchStopsBeforeUsingItsAnswer() async {
        var state = FrameSearchState()
        let mine = state.start()
        var attempts = 0
        var stale = search(saved: "192.168.1.50", up: [], isCurrent: { state.accepts(mine) })
        stale.answers = { _ in state.stop(); return true }  // replaced while the probe was out
        do {
            _ = try await stale.run(all: false) { _ in attempts += 1; return .accepted }
            XCTFail("A stale search returned a result")
        } catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(attempts, 0)
    }

    func testCustomPortSurvivesAnAddressChange() async throws {
        let found = try await search(saved: "192.168.1.50:2222", adverts: [frame], up: ["192.168.1.237:2222"]).run(all: false) { _ in .accepted }
        XCTAssertEqual(found.frames.map(\.address), ["192.168.1.237:2222"])
        let scanned = try await search(saved: "192.168.1.50:2222", scan: ["192.168.1.77"], up: ["192.168.1.77:2222"]).run(all: false) { _ in .accepted }
        XCTAssertEqual(scanned.frames.map(\.address), ["192.168.1.77:2222"])
    }

    /// The same table as Android's everyKindOfAddressIsFoundSavedAndReadBack.
    func testEveryKindOfAddressIsFoundSavedAndReadBack() async throws {
        let v4 = "192.168.1.60", v6 = "fd00::60"
        var cases = 0
        for port in [22, 2222] {
            for ssh in [[], [v4], [v6], [v4, v6]] {
                for old in ["192.168.1.50", "fd00::50"] {
                    for source in ["advertised", "last IP", "saved"] {
                        let at = "\(ssh) port \(port) saved \(old), \(source)"
                        let up = Set(ssh.map { FrameSettings(host: $0, port: port).address })
                        // Saved as text, and read back.
                        let target = FrameSettings(host: source == "saved" ? ssh.first ?? v4 : old, port: port)
                        XCTAssertEqual(FrameSettings.parse(host: target.address, user: target.user), target, at)
                        let found = try await search(saved: target.address, lastIP: source == "last IP" ? ssh.first : nil,
                                                     adverts: source == "advertised" ? [FrameAdvert(name: "frame", hosts: [v4, v6])] : [],
                                                     up: up).run(all: false) { _ in .accepted }
                        // Where SSH answers, on the port it was set up on, IPv4 first.
                        XCTAssertEqual(found.frames.map(\.target), ssh.first.map { [FrameSettings(host: $0, port: port)] } ?? [], at)
                        cases += 1
                    }
                }
            }
        }
        XCTAssertEqual(cases, 48)
    }

    func testOnlyStaleLANAddressesAreReplaced() {
        let now = FrameSettings(host: "192.168.1.237")
        XCTAssertEqual(FrameSettings(host: "192.168.1.50").afterConnecting(to: now), now)
        for kept in ["frame.local", "frame.tail1234.ts.net", "100.100.100.2"] {
            XCTAssertEqual(FrameSettings(host: kept).afterConnecting(to: now).host, kept)
        }
    }

    func testScanStaysOnThisDevicesOwnPrivateNetwork() {
        func hosts(_ name: String, _ ip: String, _ mask: String) -> [String] {
            FrameNetwork.scanHosts([.init(name: name, address: ip, netmask: mask)])
        }
        let lan = hosts("en0", "192.168.1.211", "255.255.255.0")
        XCTAssertEqual(lan.count, 253)
        XCTAssertEqual(lan.first, "192.168.1.1")
        XCTAssertEqual(lan.last, "192.168.1.254")
        XCTAssertFalse(lan.contains("192.168.1.211"))
        XCTAssertEqual(FrameNetwork.label(lan), "192.168.1.x")
        let wide = hosts("en0", "10.4.7.9", "255.0.0.0")
        XCTAssertEqual(wide.count, 253)
        XCTAssertTrue(wide.allSatisfy { $0.hasPrefix("10.4.7.") }, "A bigger network is still scanned as a /24")
        XCTAssertEqual(hosts("bridge100", "172.20.10.1", "255.255.255.240").last, "172.20.10.14", "Personal Hotspot")
        for (name, ip) in [("en0", "8.8.8.8"), ("en0", "100.100.1.2"), ("en0", "169.254.3.4"), ("en0", "172.32.0.1"),
                           ("utun4", "10.0.0.2"), ("utun4", "100.100.1.2"), ("pdp_ip0", "10.9.9.9"), ("lo0", "127.0.0.1")] {
            XCTAssertEqual(hosts(name, ip, "255.255.255.0"), [], "\(name) \(ip)")
        }
        XCTAssertEqual(hosts("en0", "192.168.1.2", "255.255.255.255"), [])
        XCTAssertEqual(FrameNetwork.scanHosts([.init(name: "en2", address: "10.0.0.2", netmask: "255.255.255.0"),
                                               .init(name: "en0", address: "192.168.1.2", netmask: "255.255.255.0")]).first, "192.168.1.1")
    }

    func testOnlyValvesPropertiesWithALoginIdentifyAFrame() {
        func reply(_ text: String) -> Bool { FrameNetwork.isFrameProperties(Data(text.utf8)) }
        XCTAssertTrue(reply("HTTP/1.0 200 OK\r\nContent-type: application/json\r\n\r\n{\"txtvers\": 1, \"login\": \"steamos\"}"))
        for bad in ["", "HTTP/1.0 200 OK\r\n\r\n", "HTTP/1.0 200 OK\r\n\r\n{\"login\": \"\"}", "HTTP/1.0 200 OK\r\n\r\n{\"txtvers\": 1}",
                    "HTTP/1.0 404 Not Found\r\n\r\n{\"login\": \"steamos\"}", "SSH-2.0-OpenSSH_9.7\r\n\r\n{\"login\": \"steamos\"}"] {
            XCTAssertFalse(reply(bad), bad)
        }
    }

    func testSaysWhatWasTried() {
        XCTAssertEqual(FrameSearch.tried(saved: "gone.local", lastIP: "192.168.1.9", scanned: "192.168.1.x"),
                       "Tried gone.local, 192.168.1.9, frame.local, Frames announcing themselves on this network and every address on 192.168.1.x.")
        XCTAssertEqual(FrameSearch.tried(saved: "frame.local", lastIP: nil, scanned: nil),
                       "Tried frame.local and Frames announcing themselves on this network.")
    }
}
