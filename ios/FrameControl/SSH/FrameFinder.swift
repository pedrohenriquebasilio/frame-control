import Combine
import Foundation
import Network

/// Finds the Frame for the setup screen, so nobody has to type its address.
/// Repeats the search in docs/finding-the-frame.md until something answers.
@MainActor
final class FrameFinder: ObservableObject {
    struct Found: Equatable {
        let host: String   // what to connect to
        let name: String   // what to call it
        var source = FrameSource.saved
    }

    @Published private(set) var found: Found?
    /// More than one Frame answered: the user picks one with `choose`.
    @Published private(set) var choices: [Found] = []
    /// What the last pass tried, once it found nothing.
    @Published private(set) var tried: String?
    /// When the search began, to tell "still looking" from "can't find it".
    @Published private(set) var since = Date()
    /// The typed address, when a different one answered instead.
    var unanswered: String? { found?.source == .saved ? nil : typed }

    private var task: Task<Void, Never>?
    private var search = FrameSearchState()
    private var typed: String?
    private var chosen = false
    private let discovery = FrameDiscovery()
    private let probe: @Sendable (String, Double) async -> Bool
    private let discoveryEnabled: Bool

    /// probe: whether SSH answers at an address within some seconds.
    init(probe: @escaping @Sendable (String, Double) async -> Bool = { await FrameFinder.sshAnswers(host: $0, within: $1) },
         discoveryEnabled: Bool = true) {
        self.probe = probe
        self.discoveryEnabled = discoveryEnabled
    }

    /// `fallback` is tried first, then everything else. `manual`: the user asked for
    /// that address, so say so when it doesn't answer. `identify` tells an already
    /// paired Frame from others.
    func start(fallback: String?, manual: Bool = false, lastIP: String? = nil, after delay: Double = 0,
               identify: @escaping @MainActor (FrameSettings) async -> FrameAttempt = { _ in .accepted }) {
        stop()
        let mine = search.start()
        let address = fallback?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        typed = manual && !address.isEmpty ? address : nil
        found = nil
        choices = []
        tried = nil
        chosen = false
        since = Date()
        let (discovery, probe, on) = (discovery, probe, discoveryEnabled)
        if on { discovery.browse() }  // listen while the first address is being tried
        let pass = FrameSearch(
            saved: FrameSettings.parse(host: address, user: "steamos"), lastIP: lastIP,
            advertised: { on ? await discovery.adverts() : [] },
            scan: { on ? await discovery.scan() : [] },
            answers: { await probe($0.address, $0.patience) },
            isCurrent: { [weak self] in self?.search.accepts(mine) ?? false })
        task = Task { [weak self] in
            if delay > 0 { try? await Task.sleep(nanoseconds: UInt64(delay * 1e9)) }
            var advertised = 0
            while !Task.isCancelled {
                // Once found, look again only if another Frame announces itself.
                let done = self.map { $0.found != nil || !$0.choices.isEmpty } ?? true
                if !done || (self?.found?.source != .saved && self?.chosen == false && discovery.count > advertised) {
                    advertised = discovery.count
                    // A typed address is the user's choice. Elsewhere, only the paired Frame's key will do.
                    let outcome = try? await pass.run(all: true) { $0.source == .saved ? .accepted : await identify($0.target) }
                    guard let self, let outcome, !Task.isCancelled, self.search.accepts(mine) else { return }
                    advertised = max(advertised, outcome.frames.filter { $0.source == .advertised }.count)
                    self.publish(outcome.frames.isEmpty ? outcome.refused : outcome.frames)
                    if self.found == nil, self.choices.isEmpty {
                        self.tried = FrameSearch.tried(saved: address.isEmpty ? nil : address, lastIP: lastIP,
                                                       scanned: discovery.scanned)
                    }
                }
                try? await Task.sleep(nanoseconds: 3_000_000_000)
            }
        }
    }

    func stop() {
        search.stop()
        task?.cancel()
        task = nil
        discovery.stop()
    }

    func choose(_ frame: Found) {
        guard choices.contains(frame) else { return }
        chosen = true
        found = frame
    }

    private func publish(_ frames: [FrameCandidate]) {
        guard !frames.isEmpty, !chosen else { return }
        let all = frames.map { Found(host: $0.address, name: $0.name, source: $0.source) }
        choices = all.count > 1 ? all : []
        found = all.count > 1 ? nil : all[0]
    }

    /// Whether something answers on the SSH port of "host" or "host:port" in time.
    nonisolated static func sshAnswers(host address: String, within seconds: Double) async -> Bool {
        guard let target = FrameSettings.parse(host: address, user: "steamos") else { return false }
        return await remoteIP(target, within: seconds) != nil
    }

    /// The IP that answers on the target's SSH port, or nil.
    nonisolated static func remoteIP(_ target: FrameSettings, within seconds: Double = 3) async -> String? {
        await LANConnection.open(host: target.host, port: UInt16(target.port), timeout: seconds)?.remote
    }
}

/// The two ways to find a Frame with no address to go on: its Bonjour
/// advertisement, and a scan of this device's own network.
@MainActor
final class FrameDiscovery {
    private var browser: NWBrowser?
    private var services: [(name: String, type: String, domain: String)] = []
    private var began = Date()
    private var firstSeen: Date?
    private var nextScan = Date.distantPast
    /// The network the last scan covered, such as "192.168.1.x".
    private(set) var scanned: String?

    var count: Int { services.count }

    /// Frames announcing themselves, resolved to addresses. Waits up to 5 s for the
    /// first, and a second more for any others. Browsing continues until `stop`.
    func adverts() async -> [FrameAdvert] {
        browse()
        while !Task.isCancelled, browser != nil,
              Date().timeIntervalSince(firstSeen ?? began) < (firstSeen == nil ? 5 : 1) {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        guard !Task.isCancelled else { return [] }
        let resolving = services.map { service in Task { await ServiceResolver.hosts(of: service) } }
        var adverts: [FrameAdvert] = []
        for (service, hosts) in zip(services, resolving) {
            adverts.append(FrameAdvert(name: service.name, hosts: await hosts.value))
        }
        return adverts
    }

    func stop() {
        browser?.cancel()
        browser = nil
        services = []
        firstSeen = nil
        nextScan = .distantPast
        scanned = nil
    }

    func browse() {
        guard browser == nil else { return }
        let browser = NWBrowser(for: .bonjour(type: "_steamos-devkit._tcp", domain: nil), using: .tcp)
        began = Date()
        firstSeen = nil
        browser.browseResultsChangedHandler = { [weak self, weak browser] results, _ in
            let services = results.compactMap { result -> (name: String, type: String, domain: String)? in
                guard case let .service(name, type, domain, _) = result.endpoint else { return nil }
                return (name, type, domain)
            }.sorted { $0.name < $1.name }
            MainActor.assumeIsolated {
                guard let self, let browser, self.browser === browser else { return }
                self.services = services
                if !services.isEmpty, self.firstSeen == nil { self.firstSeen = Date() }
            }
        }
        browser.stateUpdateHandler = { [weak self, weak browser] state in
            MainActor.assumeIsolated {
                // Suspending the app ends browsing; the next pass starts it again.
                guard let self, let browser, self.browser === browser, case .failed = state else { return }
                browser.cancel()
                self.browser = nil
                self.services = []
            }
        }
        self.browser = browser
        browser.start(queue: .main)
    }

    /// Addresses on this device's own /24 that serve Valve's devkit properties.
    /// At most once a minute, 32 at a time. A scan whose attempt was replaced meanwhile
    /// doesn't count, so the attempt that replaced it can still run its own.
    func scan(hosts: [String]? = nil, isCurrent: () -> Bool = { true },
              isFrame: @escaping @Sendable (String) async -> Bool = { await LANConnection.isFrame($0) }) async -> [String] {
        guard Date() >= nextScan else { return [] }
        let hosts = hosts ?? FrameNetwork.scanHosts(Self.interfaces())
        var found: [String] = []
        await withTaskGroup(of: String?.self) { group in
            var waiting = hosts.makeIterator()
            func next() {
                guard !Task.isCancelled, let host = waiting.next() else { return }
                group.addTask { await isFrame(host) ? host : nil }
            }
            for _ in 0..<32 { next() }
            for await host in group {
                if let host { found.append(host) }
                next()
            }
        }
        guard !Task.isCancelled, isCurrent() else { return [] }
        scanned = FrameNetwork.label(hosts)
        nextScan = Date().addingTimeInterval(60)
        return found.sorted { (FrameNetwork.ipv4($0) ?? 0) < (FrameNetwork.ipv4($1) ?? 0) }
    }

    private static func interfaces() -> [FrameNetwork.Interface] {
        var list: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&list) == 0 else { return [] }
        defer { freeifaddrs(list) }
        return sequence(first: list, next: { $0?.pointee.ifa_next }).compactMap { item in
            guard let i = item?.pointee, i.ifa_flags & UInt32(IFF_UP) != 0, let address = i.ifa_addr, let mask = i.ifa_netmask,
                  address.pointee.sa_family == UInt8(AF_INET) else { return nil }
            func text(_ raw: UnsafeMutablePointer<sockaddr>) -> String {
                raw.withMemoryRebound(to: sockaddr_in.self, capacity: 1) {
                    FrameNetwork.text(UInt32(bigEndian: $0.pointee.sin_addr.s_addr))
                }
            }
            return FrameNetwork.Interface(name: String(cString: i.ifa_name), address: text(address), netmask: text(mask))
        }
    }
}

/// Reads a service's addresses from Bonjour without connecting to it, so an
/// advertised address is judged only by whether SSH answers there.
private final class ServiceResolver: NSObject, NetServiceDelegate {
    private let service: NetService
    private var done: ((ServiceResolver) -> Void)?

    private init(_ service: NetService) { self.service = service }

    @MainActor
    static func hosts(of service: (name: String, type: String, domain: String)) async -> [String] {
        let resolver = ServiceResolver(NetService(domain: service.domain, type: service.type, name: service.name))
        return await withCheckedContinuation { (c: CheckedContinuation<[String], Never>) in
            resolver.done = { c.resume(returning: $0.hosts) }
            resolver.service.delegate = resolver
            resolver.service.resolve(withTimeout: 3)
        }
    }

    private var hosts: [String] {
        (service.addresses ?? []).compactMap { data in
            var name = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            let ok = data.withUnsafeBytes { raw in
                getnameinfo(raw.bindMemory(to: sockaddr.self).baseAddress, socklen_t(raw.count),
                            &name, socklen_t(name.count), nil, 0, NI_NUMERICHOST) == 0
            }
            return ok ? String(cString: name) : nil
        }
    }

    private func finish() {
        let done = done
        self.done = nil
        done?(self)
        service.delegate = nil
        service.stop()
    }

    func netServiceDidResolveAddress(_ sender: NetService) {
        // IPv6 can arrive first; the timeout ends the wait for an IPv4 that never comes.
        if hosts.contains(where: { FrameNetwork.ipv4($0) != nil }) { finish() }
    }
    func netService(_ sender: NetService, didNotResolve errorDict: [String: NSNumber]) { finish() }
    func netServiceDidStop(_ sender: NetService) { finish() }
}

/// One short TCP connection: does a port answer, and what does it say?
enum LANConnection {
    private final class Reply: @unchecked Sendable { var data = Data() }

    /// A plain HTTP request over TCP, so the scan doesn't depend on App Transport
    /// Security's rules for bare IP addresses.
    static func isFrame(_ host: String) async -> Bool {
        let request = Data("GET /properties.json HTTP/1.0\r\nHost: \(host):32000\r\n\r\n".utf8)
        let reply = await open(host: host, port: 32000, timeout: 1.5, request: request)?.reply
        return reply.map(FrameNetwork.isFrameProperties) ?? false
    }

    /// Nil if the port didn't answer. With a request, waits up to 3 s more for the reply.
    static func open(host: String, port: UInt16, timeout: Double, request: Data? = nil) async -> (remote: String, reply: Data)? {
        let connection = NWConnection(host: NWEndpoint.Host(host), port: NWEndpoint.Port(rawValue: port) ?? 22, using: .tcp)
        // Every callback runs on this queue, which also guards `reply`.
        let queue = DispatchQueue(label: "frame.lan")
        let (once, connected) = (Once(), Once())
        return await withTaskCancellationHandler {
            await withCheckedContinuation { (c: CheckedContinuation<(remote: String, reply: Data)?, Never>) in
                let reply = Reply()
                @Sendable func finish(_ answered: Bool) {
                    guard once.claim() else { return }
                    var remote = host
                    if case let .hostPort(h, _)? = connection.currentPath?.remoteEndpoint {
                        remote = "\(h)".components(separatedBy: "%").first ?? host  // drop an IPv6 interface suffix
                    }
                    connection.cancel()
                    c.resume(returning: answered ? (remote, reply.data) : nil)
                }
                @Sendable func read() {
                    connection.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { data, _, complete, error in
                        reply.data.append(data ?? Data())
                        let done = complete || error != nil || reply.data.count >= 16_384
                        if done || FrameNetwork.isFrameProperties(reply.data) { finish(true) } else { read() }
                    }
                }
                connection.stateUpdateHandler = { state in
                    switch state {
                    case .ready:
                        guard connected.claim() else { return }
                        guard let request else { return finish(true) }
                        connection.send(content: request, completion: .contentProcessed { _ in })
                        read()
                        queue.asyncAfter(deadline: .now() + 3) { finish(true) }
                    case .failed, .waiting, .cancelled:
                        finish(false)
                    default:
                        break
                    }
                }
                connection.start(queue: queue)
                queue.asyncAfter(deadline: .now() + timeout) { if connected.claim() { finish(false) } }
            }
        } onCancel: {
            connection.cancel()
        }
    }
}
