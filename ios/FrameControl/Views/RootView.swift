import SwiftUI

struct RootView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        ZStack {
            Color.frameBackground.ignoresSafeArea()
            switch model.phase {
            case .setup:
                SetupView(model: model)
            case .connecting(let step):
                ConnectingView(step: step, host: model.settings?.address) { model.showSetup() }
            case .failed(let message) where model.retrying && !model.needsPairing:
                WaitingView(detail: message, deviceName: model.deviceName, change: { model.showSetup() })
            case .failed(let message):
                FailedView(message: message, canRetry: model.settings != nil, retrying: model.retrying, needsPairing: model.needsPairing,
                           retry: { Task { await model.connect() } }, change: { model.showSetup() })
            case .ready(let url):
                WebShell(url: url, model: model).ignoresSafeArea()
                    .accessibilityHidden(model.webRecoveryMessage != nil)
                    .allowsHitTesting(model.webRecoveryMessage == nil)
                if let message = model.webRecoveryMessage {
                    RecoveryLayout {
                        VStack(spacing: 16) {
                            Image(systemName: "arrow.clockwise.circle").font(.system(size: 44)).foregroundStyle(.orange)
                            Text("Reload Frame Control").font(.title3.bold())
                            Text(message).multilineTextAlignment(.center).foregroundStyle(Color.frameMuted)
                            Button("Try again") { model.retryWebContent() }
                                .buttonStyle(.borderedProminent).controlSize(.large)
                            Button("Change headset") { model.showSetup() }
                        }
                        .padding(32).frame(maxWidth: 480)
                    }
                    .background(Color.frameBackground.ignoresSafeArea())
                }
            }
        }
        .alert(model.newIdentity?.first == true ? "Is this your Frame?" : "This isn't the Frame you paired with",
               isPresented: Binding(get: { model.newIdentity != nil }, set: { if !$0 { model.newIdentity = nil } }),
               presenting: model.newIdentity) { new in
            Button("Pair with it") { Task { await model.accept(new) } }
            Button("Cancel", role: .cancel) {}
        } message: { new in
            let key = PinnedHostKey.fingerprint(new.key)
            if new.first {
                Text("The Frame at \(new.target.host) presented this SSH key:\n\n\(key)\n\nPair only if this is your headset. \(new.password == nil ? "Nothing has been sent to it yet." : "Your password hasn't been sent yet.")")
            } else {
                Text("\(new.target.host) has a different SSH identity:\n\n\(key)\n\nThat's expected with a new Frame or after reinstalling SteamOS. Otherwise, cancel. Nothing has been sent to it.")
            }
        }
        .preferredColorScheme(.dark)
        .tint(.frameBlue)
    }
}

extension Color {
    static let frameBackground = Color(red: 0.055, green: 0.078, blue: 0.106)
    static let framePanel = Color(red: 0.118, green: 0.137, blue: 0.161)
    static let frameBlue = Color(red: 0.102, green: 0.624, blue: 1.0)
    static let frameMuted = Color(red: 0.561, green: 0.596, blue: 0.627)
}

/// Recovery controls remain reachable on short screens and with large text.
private struct RecoveryLayout<Content: View>: View {
    @ViewBuilder let content: Content

    var body: some View {
        GeometryReader { geometry in
            ScrollView {
                content
                    .frame(maxWidth: .infinity)
                    .frame(minHeight: geometry.size.height)
            }
        }
    }
}

struct ConnectingView: View {
    let step: String
    let host: String?
    let cancel: () -> Void

    var body: some View {
        RecoveryLayout {
            VStack(spacing: 18) {
                Image("AppIconImage").resizable().frame(width: 76, height: 76).clipShape(RoundedRectangle(cornerRadius: 17))
                ProgressView().controlSize(.large)
                Text(step).font(.headline).multilineTextAlignment(.center)
                if let host { Text(host).font(.subheadline).foregroundStyle(Color.frameMuted) }
                Button("Change headset", action: cancel).padding(.top, 8)
            }
            .padding(32)
        }
    }
}

struct FailedView: View {
    let message: String
    let canRetry: Bool
    let retrying: Bool
    let needsPairing: Bool
    let retry: () -> Void
    let change: () -> Void

    var body: some View {
        RecoveryLayout {
            VStack(spacing: 16) {
                Image(systemName: needsPairing ? "lock.trianglebadge.exclamationmark" : "wifi.exclamationmark")
                    .font(.system(size: 44)).foregroundStyle(.orange)
                Text(needsPairing ? "Pair with the Frame again" : "Can't reach the Frame").font(.title3.bold())
                Text(message).multilineTextAlignment(.center).foregroundStyle(Color.frameMuted)
                if retrying { Text(needsPairing ? "Still looking for it on this network." : "Trying again every few seconds.").font(.footnote).foregroundStyle(Color.frameMuted) }
                if needsPairing {
                    Button("Pair again", action: change).buttonStyle(.borderedProminent).controlSize(.large)
                } else if canRetry {
                    Button("Try again", action: retry).buttonStyle(.borderedProminent).controlSize(.large)
                }
                if !needsPairing { Button(canRetry ? "Change headset" : "Back", action: change) }
            }
            .padding(32)
            .frame(maxWidth: 480)
        }
    }
}

/// A paired Frame that isn't answering is almost always asleep: say how to wake
/// it. AppModel looks for it again every few seconds, wherever its address is now.
struct WaitingView: View {
    let detail: String
    let deviceName: String
    let change: () -> Void
    @State private var pulse = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        RecoveryLayout {
            VStack(spacing: 18) {
                Image("AppIconImage").resizable().frame(width: 76, height: 76)
                    .clipShape(RoundedRectangle(cornerRadius: 17))
                    .opacity(reduceMotion || pulse ? 1 : 0.55)
                    .animation(reduceMotion ? nil : .easeInOut(duration: 1.2).repeatForever(autoreverses: true), value: pulse)
                Text("Waiting for your Frame").font(.title3.bold())
                Text("Put the headset on, or press its power button, to wake it. Frame Control connects by itself as soon as it's awake.")
                    .multilineTextAlignment(.center)
                VStack(alignment: .leading, spacing: 10) {
                    Tip(icon: "wifi", text: "Same Wi-Fi as this \(deviceName), or both on Tailscale.")
                    Tip(icon: "bolt.horizontal", text: "Asleep, the Frame drops off the network entirely; nothing can wake it remotely.")
                }
                .padding(14)
                .background(Color.framePanel, in: RoundedRectangle(cornerRadius: 12))
                Text(detail).font(.footnote).foregroundStyle(Color.frameMuted).multilineTextAlignment(.center)
                Button("Connect to a different Frame", action: change).font(.footnote)
            }
            .padding(28)
            .frame(maxWidth: 480)
            .onAppear { pulse = true }
        }
    }
}
