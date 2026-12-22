package com.saphid.framecontrol;

import java.io.IOException;
import java.net.Inet4Address;
import java.net.Inet6Address;
import java.net.InetAddress;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Supplier;
import java.util.regex.Pattern;

/**
 * Chooses which address to use for the Frame. The order and trust rules are shared with the
 * desktop and iPhone apps: docs/finding-the-frame.md. No Android types, so it runs in JVM tests.
 */
final class FrameFinder {
    static final String DEFAULT_HOST = "frame.local";
    static final int SSH_PORT = 22;
    private static final Pattern LAN_INTERFACE = Pattern.compile("(wlan|swlan|softap|ap|eth|usb|rndis|ncm)\\d.*");
    private static final Pattern DEVKIT_LOGIN = Pattern.compile("\"login\"\\s*:\\s*\"[^\"]+\"");

    /** One headset and the addresses it may answer on. */
    static final class Found {
        final String name;
        final List<String> hosts;
        /** Where SSH answered, once it has. */
        final int port;
        Found(String name, List<String> hosts) { this(name, hosts, SSH_PORT); }
        Found(String name, List<String> hosts, int port) { this.name = name; this.hosts = hosts; this.port = port; }
        /** What to type to reach it. */
        String address() { return new FrameAddress(hosts.get(0), port, "").displayAddress(); }
    }

    /** What the phone can see. Every call blocks for a bounded time. */
    interface Network {
        /**
         * Starts checking every name or IP at once. Each result, in the same order, waits for the IP
         * address that accepted a connection, or gives null. asked: the user gave this address, so it
         * may be of any kind, and gets as long as a connection would.
         */
        List<Supplier<String>> answers(List<String> hosts, int port, boolean asked);
        List<Found> advertised();
        List<Found> scan();
        boolean cancelled();
    }

    interface Session {
        /** Throws {@link Unreachable} or {@link WrongFrame} to move on; anything else ends the search. */
        /** requested: host is the address asked for, not one found instead of it. */
        void open(String host, int port, boolean requested) throws Exception;
        /** One of several unpaired Frames, or null if the user cancelled. */
        Found choose(List<Found> frames);
        void searching();
    }

    static final class Unreachable extends IOException {
        Unreachable(Throwable cause) { super(cause); }
    }

    static final class WrongFrame extends IOException {
        WrongFrame(Throwable cause) { super(cause); }
    }

    static final class NotFound extends IOException {
        /** Where a Frame with a different SSH key answered, or null. */
        final String otherFrame;
        NotFound(String otherFrame) { super("No Frame answered"); this.otherFrame = otherFrame; }
    }

    static final class Cancelled extends IOException {
        Cancelled() { super("Search cancelled"); }
    }

    enum Trust { YES, CHANGED, ASK, ASK_KNOWN }

    /**
     * Whether to trust a host key. saved is the key pinned for the address asked for, or null, and
     * pinned is every key pinned so far. A Frame that's already known needs no question at the
     * address asked for. Found somewhere else it may not be the Frame the user meant, so they're asked.
     */
    static Trust trust(String key, String saved, Collection<?> pinned, boolean requested) {
        if (saved != null) return saved.equals(key) ? Trust.YES : Trust.CHANGED;
        if (!pinned.contains(key)) return Trust.ASK;
        return requested ? Trust.YES : Trust.ASK_KNOWN;
    }

    private FrameFinder() {}

    /**
     * Opens a session at the first address that answers. With a paired Frame, addresses holding a
     * different SSH key are passed over. asked: the user typed or saved the address. The setup
     * screen's own default isn't a choice, so it waits its turn behind the Frames that announce
     * themselves.
     */
    static void connect(FrameAddress requested, boolean asked, String lastIp, boolean paired, Network network,
                        Session session) throws Exception {
        Set<String> tried = new HashSet<>(), refused = new HashSet<>();
        WrongFrame changed = null;
        String other = null;
        for (int source = 0; source < 5; source++) {
            if (network.cancelled()) throw new Cancelled();
            if (source == 0 && !asked) continue;
            if (source == 1) session.searching();
            List<Found> candidates = source(source, requested, lastIp, network);
            // A scan hit is up now, even if it was asleep when it was tried before.
            if (source == 4) tried.retainAll(refused);
            List<Found> frames = reachable(candidates, network, source == 0, ports(requested.port, source),
                    paired, tried);
            if (network.cancelled()) throw new Cancelled();
            if (!paired && frames.size() > 1) {
                Found chosen = session.choose(frames);
                if (chosen == null) throw new Cancelled();
                frames = Collections.singletonList(chosen);
            }
            for (Found frame : frames) {
                String host = frame.hosts.get(0);
                if (network.cancelled()) throw new Cancelled();
                try {
                    session.open(host, frame.port, source == 0);
                    return;
                } catch (WrongFrame e) {
                    refused.add(at(host, frame.port));
                    if (source == 0) changed = e;
                    if (other == null) other = frame.address();
                } catch (Unreachable ignored) {
                    // It answered the probe, then went away. Another address may still work.
                }
            }
        }
        if (changed != null) throw changed;
        throw new NotFound(other);
    }

    /** Frames that answer now, for the setup screen. port: the saved address's. */
    static List<Found> locate(Network network, int port) {
        FrameAddress standard = new FrameAddress(DEFAULT_HOST, port, "steamos");
        Set<String> tried = new HashSet<>();
        for (int source : new int[]{1, 3, 4}) {
            if (network.cancelled()) break;
            List<Found> candidates = source(source, standard, null, network);
            if (source == 4) tried.clear();
            List<Found> frames = reachable(candidates, network, false, ports(port, source), false, tried);
            if (!frames.isEmpty()) return frames;
        }
        return Collections.emptyList();
    }

    private static List<Found> source(int source, FrameAddress requested, String lastIp, Network network) {
        switch (source) {
            case 0: return named(requested.host);
            case 1: return network.advertised();
            case 2: return lastIp == null || lastIp.isEmpty() ? Collections.emptyList() : named(lastIp);
            case 3: return named(DEFAULT_HOST);
            default: return network.scan();
        }
    }

    private static List<Found> named(String host) {
        return Collections.singletonList(new Found(host, Collections.singletonList(host)));
    }

    private static String at(String host, int port) { return host + " " + port; }

    /** A Frame set up on another SSH port keeps it when its address changes. */
    private static int[] ports(int port, int source) {
        return source == 0 || port == SSH_PORT ? new int[]{port} : new int[]{port, SSH_PORT};
    }

    /**
     * Each frame narrowed to the first of its addresses that answers, the rest dropped. everyPort:
     * list each port that answers there, since only one may be the paired Frame's.
     */
    private static List<Found> reachable(List<Found> frames, Network network, boolean asked, int[] ports,
                                         boolean everyPort, Set<String> tried) {
        // Checked together, so a stale advertisement doesn't hold up a Frame that answers.
        Map<String, Supplier<String>> answers = new HashMap<>();
        for (int port : ports) {
            Set<String> hosts = new LinkedHashSet<>();
            for (Found frame : frames) for (String host : frame.hosts) if (tried.add(at(host, port))) hosts.add(host);
            List<String> fresh = new ArrayList<>(hosts);
            List<Supplier<String>> checks = network.answers(fresh, port, asked);
            for (int i = 0; i < fresh.size(); i++) answers.put(at(fresh.get(i), port), checks.get(i));
        }
        List<Found> out = new ArrayList<>();
        for (Found frame : frames) {
            String answered = null;
            for (String host : frame.hosts) {
                for (int port : ports) {
                    Supplier<String> answer = answers.remove(at(host, port));
                    if (answer == null || network.cancelled()) continue;
                    if (answered != null && !(everyPort && answered.equals(host))) continue;
                    String ip = answer.get();
                    // A name and its IP are the same place: don't try it twice.
                    if (ip == null || !ip.equals(host) && !tried.add(at(ip, port))) continue;
                    answered = host;
                    out.add(new Found(frame.name, Collections.singletonList(ip), port));
                }
            }
        }
        return out;
    }

    /** IPv4 first. Link-local IPv6 needs an interface to be usable, so it's left out. */
    static List<InetAddress> usable(Iterable<InetAddress> addresses) {
        List<InetAddress> v4 = new ArrayList<>(), v6 = new ArrayList<>();
        for (InetAddress address : addresses) {
            if (address == null || address.isAnyLocalAddress() || address.isLoopbackAddress()
                    || address.isMulticastAddress()) continue;
            if (address instanceof Inet4Address) { if (!v4.contains(address)) v4.add(address); }
            else if (address instanceof Inet6Address && !address.isLinkLocalAddress() && !v6.contains(address)) {
                v6.add(address);
            }
        }
        v4.addAll(v6);
        return v4;
    }

    /**
     * What to connect to for a name or IP. If that leaves nothing, one the user gave can also be
     * this phone itself (an SSH tunnel) or a link-local address.
     */
    static List<InetAddress> toTry(Iterable<InetAddress> addresses, boolean asked) {
        List<InetAddress> out = usable(addresses);
        if (!asked || !out.isEmpty()) return out;
        for (InetAddress address : addresses) {
            if (address != null && !address.isAnyLocalAddress() && !address.isMulticastAddress()
                    && !out.contains(address)) out.add(address);
        }
        return out;
    }

    /** Wi-Fi, hotspot and wired interfaces; not mobile data, VPNs or Tailscale. */
    static boolean isLanInterface(String name) {
        return name != null && LAN_INTERFACE.matcher(name).matches();
    }

    /** The other addresses in this phone's private /24, or none for any other kind of address. */
    static List<String> scanTargets(InetAddress local) {
        if (!(local instanceof Inet4Address) || !local.isSiteLocalAddress()) return Collections.emptyList();
        String self = local.getHostAddress();
        String prefix = self.substring(0, self.lastIndexOf('.') + 1);
        List<String> out = new ArrayList<>();
        for (int i = 1; i < 255; i++) if (!self.equals(prefix + i)) out.add(prefix + i);
        return out;
    }

    /** Whether an HTTP response from :32000/properties.json is Valve's devkit service. */
    static boolean isDevkit(String response) {
        return response != null && response.matches("(?s)HTTP/1\\.[01] 200[ \\r\\n].*")
                && DEVKIT_LOGIN.matcher(response).find();
    }
}
