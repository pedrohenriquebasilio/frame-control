import Foundation

/// The persisted SSH target and its editable, lossless address form.
struct FrameSettings: Codable, Equatable {
    var host: String
    var port: Int = 22
    var user: String = "steamos"

    var address: String {
        let name = host.contains(":") ? "[\(host)]" : host
        return port == 22 ? name : "\(name):\(port)"
    }

    static func parse(host: String, user: String) -> FrameSettings? {
        var host = host.trimmingCharacters(in: .whitespacesAndNewlines)
        let user = user.trimmingCharacters(in: .whitespacesAndNewlines)
        var port = 22
        if host.hasPrefix("[") {
            guard let close = host.firstIndex(of: "]") else { return nil }
            let rest = host[host.index(after: close)...]
            if !rest.isEmpty {
                guard rest.hasPrefix(":"), let value = Int(rest.dropFirst()) else { return nil }
                port = value
            }
            host = String(host[host.index(after: host.startIndex)..<close])
        } else if host.filter({ $0 == ":" }).count == 1, let colon = host.lastIndex(of: ":") {
            guard let value = Int(host[host.index(after: colon)...]) else { return nil }
            port = value
            host = String(host[..<colon])
        }
        let hostInvalid = CharacterSet(charactersIn: "/?#@[]")
        let userInvalid = CharacterSet(charactersIn: "/?#@:")
        let hasBadHost = host.unicodeScalars.contains {
            $0.value <= 0x20 || $0.value == 0x7f || CharacterSet.whitespacesAndNewlines.contains($0) || hostInvalid.contains($0)
        }
        let hasBadUser = user.unicodeScalars.contains {
            $0.value <= 0x20 || $0.value == 0x7f || CharacterSet.whitespacesAndNewlines.contains($0) || userInvalid.contains($0)
        }
        guard !host.isEmpty, !user.isEmpty, !hasBadHost, !hasBadUser, (1...65535).contains(port) else { return nil }
        return FrameSettings(host: host, port: port, user: user)
    }
}

/// Each search owns its callbacks. Cancelling invalidates even probes that cannot
/// be cancelled while Network.framework finishes opening a connection.
struct FrameSearchState {
    private(set) var generation = UUID()

    mutating func start() -> UUID {
        generation = UUID()
        return generation
    }

    mutating func stop() { generation = UUID() }
    func accepts(_ generation: UUID) -> Bool { self.generation == generation }

    /// What to connect to. A found address already gave the typed one its turn first.
    static func address(found: String?, typed: String) -> String {
        if let found { return found }
        let typed = typed.trimmingCharacters(in: .whitespacesAndNewlines)
        return typed.isEmpty ? "frame.local" : typed
    }
}

// MARK: finding the Frame (docs/finding-the-frame.md)

/// Where an address came from, in the order they are tried.
enum FrameSource: Int, CaseIterable {
    case saved, advertised, lastIP, localName, scan
}

struct FrameCandidate: Equatable {
    let target: FrameSettings
    let name: String
    let source: FrameSource
    var address: String { target.address }
    /// Seconds to wait for an answer. The user's own address gets as long as the SSH connection
    /// itself: Tailscale can be slow to start.
    var patience: Double { source == .saved ? 8 : 3 }
}

/// One Frame's Bonjour advertisement, with the addresses it resolved to.
struct FrameAdvert: Equatable {
    let name: String
    let hosts: [String]
}

/// What trying a candidate that answers SSH led to.
enum FrameAttempt: Equatable {
    case accepted
    case otherKey(String)  // not the paired Frame, but the host holding this key
    case failed(String)    // answered, but never showed which host it is
}

/// The paired Frame is whoever holds its SSH host key, at any address.
enum HostKeyVerdict: Equatable {
    case accepted, refused, notShown

    static func of(expected: String?, presented: String?) -> HostKeyVerdict {
        guard let presented else { return .notShown }
        return expected == nil || expected == presented ? .accepted : .refused
    }
}

/// One pass over every source in order, stopping at the first that has a Frame.
@MainActor
struct FrameSearch {
    var saved: FrameSettings?
    var lastIP: String?
    var advertised: @MainActor () async -> [FrameAdvert]
    var scan: @MainActor () async -> [String]
    var answers: @MainActor (FrameCandidate) async -> Bool
    /// False once a newer search has replaced this one.
    var isCurrent: @MainActor () -> Bool

    struct Outcome: Equatable {
        /// More than one only when `all` was asked for: the user chooses.
        var frames: [FrameCandidate] = []
        var refused: [FrameCandidate] = []
        var problem: String?

        /// Seconds until a search that found no Frame should run again, or nil to wait for the
        /// user. If another host has the saved address, one more search still scans the network.
        /// quiet: this was already a background retry, the only kind that scans.
        func retryAfter(quiet: Bool) -> Double? {
            if refused.contains(where: { $0.source == .saved }) { return quiet ? nil : 3 }
            return refused.isEmpty && problem == nil ? 3 : 10
        }
    }

    func run(all: Bool, attempt: @MainActor (FrameCandidate) async throws -> FrameAttempt) async throws -> Outcome {
        var outcome = Outcome()
        var tried = Set<String>(), refusedAt = Set<String>(), otherKeys = Set<String>()
        for source in FrameSource.allCases {
            // In setup, show a Frame with another key now; the user can pair with it. A
            // reconnect can't use it, so it goes on to the scan.
            if source == .scan, all, !outcome.refused.isEmpty { break }
            let hits = await candidates(from: source)
            // A scan hit is up now, even if it was asleep when it was tried before.
            if source == .scan { tried = refusedAt }
            let candidates = hits.filter { tried.insert($0.address).inserted }
            try check()
            // Ask them all at once, so a stale advert's dead addresses cost one timeout,
            // not one each. They are still used in order.
            let probes = candidates.map { candidate in Task { await answers(candidate) } }
            defer { probes.forEach { $0.cancel() } }
            var names = Set<String>()
            for (candidate, probe) in zip(candidates, probes) where !names.contains(candidate.name) {
                let answered = await withTaskCancellationHandler { await probe.value } onCancel: { probe.cancel() }
                try check()
                guard answered else { continue }
                let result = try await attempt(candidate)
                try check()
                switch result {
                case .accepted:
                    outcome.frames.append(candidate)
                    names.insert(candidate.name)
                    if !all { return outcome }
                case .otherKey(let key):  // one host can answer at its IP and at frame.local
                    refusedAt.insert(candidate.address)
                    if otherKeys.insert(key).inserted { outcome.refused.append(candidate) }
                case .failed(let why):
                    outcome.problem = outcome.problem ?? why
                }
            }
            try check()
            if !outcome.frames.isEmpty { return outcome }
        }
        return outcome
    }

    private func check() throws {
        if Task.isCancelled || !isCurrent() { throw CancellationError() }
    }

    private func candidates(from source: FrameSource) async -> [FrameCandidate] {
        switch source {
        case .saved: return saved.map { [FrameCandidate(target: $0, name: $0.address, source: .saved)] } ?? []
        case .advertised: return await advertised().flatMap { advert in at(FrameNetwork.usable(advert.hosts), advert.name, source) }
        case .lastIP: return at(lastIP.map { [$0] } ?? [], nil, source)
        case .localName: return at(["frame.local"], nil, source)
        case .scan: return await scan().flatMap { at([$0], nil, source) }
        }
    }

    /// A Frame set up on another SSH port keeps it when its address changes.
    private func at(_ hosts: [String], _ name: String?, _ source: FrameSource) -> [FrameCandidate] {
        let user = saved?.user ?? "steamos"
        let ports = [saved?.port ?? 22, 22]
        return hosts.flatMap { host in
            (ports[0] == 22 ? [22] : ports).map {
                FrameCandidate(target: FrameSettings(host: host, port: $0, user: user), name: name ?? host, source: source)
            }
        }
    }

    /// What was tried, for when nothing answered.
    static func tried(saved: String?, lastIP: String?, scanned: String?) -> String {
        var parts: [String] = []
        for host in [saved, lastIP, "frame.local"].compactMap({ $0 }) where !parts.contains(host) { parts.append(host) }
        parts.append("Frames announcing themselves on this network")
        if let scanned { parts.append("every address on \(scanned)") }
        return "Tried " + parts.dropLast().joined(separator: ", ") + " and " + parts.last! + "."
    }
}

extension FrameSettings {
    /// What to save after the paired Frame answered at `target`. A LAN address that
    /// stopped being the Frame's is replaced. A name, or an address that also works
    /// away from home, is kept: it may only be out of reach here.
    func afterConnecting(to target: FrameSettings) -> FrameSettings {
        guard let ip = FrameNetwork.ipv4(host), FrameNetwork.isPrivate(ip) else { return self }
        return target
    }
}

/// The link of a reconnect under way, from the login until the page is ready. A link that dies
/// without an error, as when iOS suspends the app, would leave that reconnect waiting for good:
/// copying and starting the server have no time limit. A pairing is never recorded here, so
/// nothing here can interrupt one.
@MainActor
final class ReconnectWatch {
    private var links = 0
    private var link: (id: Int, answers: () async -> Bool, close: () async -> Void)?

    func watch(answers: @escaping () async -> Bool, close: @escaping () async -> Void) {
        links += 1
        link = (links, answers, close)
    }

    func stop() { link = nil }

    /// Asked when the app comes back. True once if the link is dead and still the one in use:
    /// the reconnect must start again. A reconnect whose link answers is left to finish.
    func mustRestart() async -> Bool {
        guard let watched = link else { return false }
        let answers = await watched.answers()
        guard !answers, link?.id == watched.id else { return false }
        link = nil
        Task { await watched.close() }  // ends whatever still waits on it
        return true
    }
}

/// Address rules, kept free of sockets.
enum FrameNetwork {
    struct Interface: Equatable {
        let name: String
        let address: String
        let netmask: String
    }

    static func ipv4(_ text: String) -> UInt32? {
        var raw = in_addr()
        return inet_pton(AF_INET, text, &raw) == 1 ? UInt32(bigEndian: raw.s_addr) : nil
    }

    static func isIP(_ text: String) -> Bool {
        var raw = in6_addr()
        return ipv4(text) != nil || inet_pton(AF_INET6, text, &raw) == 1
    }

    static func text(_ ip: UInt32) -> String {
        [24, 16, 8, 0].map { String((ip >> UInt32($0)) & 0xff) }.joined(separator: ".")
    }

    /// 10/8, 172.16/12 and 192.168/16. Tailscale's 100.64/10 is not one of them.
    static func isPrivate(_ ip: UInt32) -> Bool {
        ip >> 24 == 10 || ip >> 20 == 0xAC1 || ip >> 16 == 0xC0A8
    }

    /// IPv4 first; loopback and link-local addresses can't be a Frame's.
    static func usable(_ hosts: [String]) -> [String] {
        let v4 = hosts.filter { ipv4($0).map { $0 >> 16 != 0xA9FE && $0 >> 24 != 127 && $0 != 0 } ?? false }
        let v6 = hosts.filter { host in
            var raw = in6_addr()
            guard inet_pton(AF_INET6, host, &raw) == 1 else { return false }  // "%en0" fails too
            let bytes = withUnsafeBytes(of: raw) { Array($0) }
            let linkLocal = bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80
            return !linkLocal && bytes.dropLast().contains { $0 != 0 }
        }
        return v4 + v6
    }

    /// The other addresses of this device's own Wi-Fi network (or the hotspot it
    /// runs), never more than a /24. VPN and mobile interfaces are left out.
    static func scanHosts(_ interfaces: [Interface]) -> [String] {
        func rank(_ name: String) -> Int? {
            name == "en0" ? 0 : name.hasPrefix("en") ? 1 : name.hasPrefix("bridge") ? 2 : nil
        }
        let local = interfaces.compactMap { i -> (rank: Int, ip: UInt32, mask: UInt32)? in
            guard let rank = rank(i.name), let ip = ipv4(i.address), isPrivate(ip), let mask = ipv4(i.netmask) else { return nil }
            return (rank, ip, mask | 0xffffff00)
        }.min { $0.rank < $1.rank }
        guard let local else { return [] }
        let first = local.ip & local.mask, last = first | ~local.mask
        guard last - first >= 3 else { return [] }
        return (first + 1..<last).filter { $0 != local.ip }.map(text)
    }

    /// "192.168.1.x", for telling the user what was scanned.
    static func label(_ hosts: [String]) -> String? {
        hosts.first.map { $0.split(separator: ".").dropLast().joined(separator: ".") + ".x" }
    }

    /// Whether an HTTP reply is Valve's properties.json naming a login. An open port isn't enough.
    static func isFrameProperties(_ reply: Data) -> Bool {
        guard let split = reply.range(of: Data("\r\n\r\n".utf8)),
              let status = String(decoding: reply[..<split.lowerBound], as: UTF8.self).components(separatedBy: "\r\n").first,
              status.hasPrefix("HTTP/1."), status.split(separator: " ").dropFirst().first == "200",
              let json = try? JSONSerialization.jsonObject(with: reply[split.upperBound...]) as? [String: Any],
              let login = json["login"] as? String else { return false }
        return !login.isEmpty
    }
}

/// One automatic recovery per session; only a deliberate retry or a new session
/// replenishes it. A successful load alone must not create a process-crash loop.
struct WebDocumentState {
    struct Delivery: Equatable {
        let generation: UUID
        let documentID: String
    }

    private(set) var generation = UUID()
    private(set) var documentID: String?
    private(set) var delivering = false
    private var reloads = 0

    mutating func beginDocument() {
        generation = UUID()
        documentID = nil
        delivering = false
    }

    mutating func resetSession() {
        reloads = 0
        beginDocument()
    }

    mutating func shouldReloadAfterFailure() -> Bool {
        beginDocument()
        guard reloads < 1 else { return false }
        reloads += 1
        return true
    }

    mutating func ready(_ id: String, generation: UUID) {
        guard self.generation == generation else { return }
        documentID = id
    }

    mutating func beginDelivery() -> Delivery? {
        guard !delivering, let documentID else { return nil }
        delivering = true
        return Delivery(generation: generation, documentID: documentID)
    }

    /// Only acknowledgement from the same live document may consume a link.
    mutating func finishDelivery(_ delivery: Delivery, acknowledged: Bool) -> Bool {
        guard delivery.generation == generation, delivering, delivery.documentID == documentID else { return false }
        delivering = false
        if !acknowledged { documentID = nil }
        return acknowledged
    }
}

/// Small app-scoped preferences survive the tunnel's intentionally ephemeral port.
struct FramePreferences {
    private let defaults: UserDefaults
    private static let keys = ["mvSeparate", "padUsed"]
    private static let prefix = "frame.control.preference."

    init(defaults: UserDefaults = .standard) { self.defaults = defaults }

    func read() -> [String: String] {
        var result: [String: String] = [:]
        for key in Self.keys {
            if let value = defaults.object(forKey: Self.prefix + key) as? String, ["0", "1"].contains(value) {
                result[key] = value
            }
        }
        return result
    }

    @discardableResult
    func write(key: String, value: String) -> Bool {
        guard Self.keys.contains(key), ["0", "1"].contains(value) else { return false }
        defaults.set(value, forKey: Self.prefix + key)
        return true
    }
}

/// True for the first caller only.
final class Once: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func claim() -> Bool { lock.withLock { defer { done = true }; return !done } }
}

