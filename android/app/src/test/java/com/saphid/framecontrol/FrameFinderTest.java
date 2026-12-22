package com.saphid.framecontrol;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.net.InetAddress;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Supplier;

public final class FrameFinderTest {
    private static final FrameAddress NAME = FrameAddress.parse("frame.local", "steamos");

    private static FrameFinder.Found found(String name, String... hosts) {
        return new FrameFinder.Found(name, Arrays.asList(hosts));
    }

    private static final class FakeNetwork implements FrameFinder.Network {
        final Map<String, String> up = new HashMap<>();
        List<FrameFinder.Found> advertised = Collections.emptyList(), scanned = Collections.emptyList();
        int scans;
        boolean cancelled;
        FakeNetwork up(String... ips) { for (String ip : ips) up.put(ip, ip); return this; }
        final List<List<String>> asked = new ArrayList<>();
        @Override public List<Supplier<String>> answers(List<String> hosts, int port) {
            asked.add(hosts);
            List<Supplier<String>> out = new ArrayList<>();
            for (String host : hosts) out.add(() -> up.get(host));
            return out;
        }
        @Override public List<FrameFinder.Found> advertised() { return advertised; }
        @Override public List<FrameFinder.Found> scan() { scans++; return scanned; }
        @Override public boolean cancelled() { return cancelled; }
    }

    private static final class FakeSession implements FrameFinder.Session {
        final List<String> opened = new ArrayList<>();
        final Set<String> wrongKey = new HashSet<>(), gone = new HashSet<>();
        final List<String> requested = new ArrayList<>();
        Exception fatal;
        int choices;
        int choice;
        @Override public void open(String host, int port, boolean requested) throws Exception {
            if (requested) this.requested.add(host);
            opened.add(host + ":" + port);
            if (wrongKey.contains(host)) throw new FrameFinder.WrongFrame(new Exception("HostKey has been changed"));
            if (gone.contains(host)) throw new FrameFinder.Unreachable(new Exception("timeout"));
            if (fatal != null) throw fatal;
        }
        @Override public FrameFinder.Found choose(List<FrameFinder.Found> frames) {
            choices++;
            return choice < 0 ? null : frames.get(choice);
        }
        @Override public void searching() {}
    }

    @Test public void usesAdvertisedIpWhenTheNameDoesNotResolve() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
        assertEquals(0, network.scans);
    }

    @Test public void aKnownFrameFoundInsteadOfTheAddressAskedForIsAQuestion() throws Exception {
        // Paired with a Frame at frame.local; now setting up another one, which is asleep.
        FakeNetwork network = new FakeNetwork().up("192.168.1.10");
        network.advertised = Collections.singletonList(found("known", "192.168.1.10"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("192.168.1.20", "steamos"), null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.10:22"), session.opened);
        assertEquals(Collections.emptyList(), session.requested);

        List<String> pinned = Collections.singletonList("known");
        assertEquals(FrameFinder.Trust.ASK_KNOWN, FrameFinder.trust("known", null, pinned, false));
        assertEquals(FrameFinder.Trust.YES, FrameFinder.trust("known", null, pinned, true));
        assertEquals(FrameFinder.Trust.ASK, FrameFinder.trust("new", null, pinned, true));
        assertEquals(FrameFinder.Trust.ASK, FrameFinder.trust("new", null, pinned, false));
        assertEquals(FrameFinder.Trust.YES, FrameFinder.trust("known", "known", pinned, false));
        assertEquals(FrameFinder.Trust.CHANGED, FrameFinder.trust("new", "known", pinned, true));

        network.up("192.168.1.20");
        session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("192.168.1.20", "steamos"), null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.20"), session.requested);
    }

    @Test public void checksEveryAdvertisedAddressTogether() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Arrays.asList(found("stale", "10.0.2.17", "fec0::1"),
                found("frame", "192.168.1.236", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
        assertEquals(Arrays.asList("10.0.2.17", "fec0::1", "192.168.1.236", "192.168.1.237"), network.asked.get(1));
        assertEquals(0, session.choices);
    }

    @Test public void typedAddressWinsAndKeepsItsPort() throws Exception {
        FakeNetwork network = new FakeNetwork().up("10.0.0.5", "192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("10.0.0.5:2222", "steamos"), null, false, network, session);
        assertEquals(Collections.singletonList("10.0.0.5:2222"), session.opened);
    }

    @Test public void skipsAdvertisedAddressesThatDoNotAnswer() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "172.16.0.2", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
    }

    @Test public void fallsBackToLastIpThenDefaultNameThenScan() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.10");
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, "192.168.1.10", true, network, session);
        assertEquals(Collections.singletonList("192.168.1.10:22"), session.opened);

        network = new FakeNetwork();
        network.up.put("frame.local", "192.168.1.11");
        session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("192.168.1.10", "steamos"), null, true, network, session);
        assertEquals(Collections.singletonList("192.168.1.11:22"), session.opened);
        assertEquals(0, network.scans);

        network = new FakeNetwork().up("192.168.1.12");
        network.scanned = Collections.singletonList(found("Steam Frame", "192.168.1.12"));
        session = new FakeSession();
        FrameFinder.connect(NAME, null, true, network, session);
        assertEquals(Collections.singletonList("192.168.1.12:22"), session.opened);
        assertEquals(1, network.scans);
    }

    @Test public void pairedFramePassesOverOtherKeysToFindItsOwn() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.10", "192.168.1.20", "192.168.1.30");
        network.advertised = Arrays.asList(found("theirs", "192.168.1.20"), found("mine", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.wrongKey.addAll(Arrays.asList("192.168.1.10", "192.168.1.20"));
        FrameFinder.connect(FrameAddress.parse("192.168.1.10", "steamos"), null, true, network, session);
        assertEquals("192.168.1.30:22", session.opened.get(2));
        assertEquals(0, session.choices);
    }

    @Test public void reportsAChangedKeyOnlyForTheTypedAddress() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20");
        network.advertised = Collections.singletonList(found("theirs", "192.168.1.20"));
        FakeSession session = new FakeSession();
        session.wrongKey.add("192.168.1.20");
        FrameFinder.NotFound other = assertThrows(FrameFinder.NotFound.class,
                () -> FrameFinder.connect(NAME, null, true, network, session));
        assertEquals("192.168.1.20", other.otherFrame);
        assertThrows(FrameFinder.WrongFrame.class, () -> FrameFinder.connect(
                FrameAddress.parse("192.168.1.20", "steamos"), null, true, network, session));
    }

    @Test public void unpairedPhoneAsksWhichOfSeveralFrames() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.advertised = Arrays.asList(found("a", "192.168.1.20"), found("b", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.choice = 1;
        FrameFinder.connect(NAME, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.30:22"), session.opened);

        FakeSession declined = new FakeSession();
        declined.choice = -1;
        assertThrows(FrameFinder.Cancelled.class, () -> FrameFinder.connect(NAME, null, false, network, declined));
        assertTrue(declined.opened.isEmpty());
    }

    @Test public void stopsOnLoginFailureButNotOnADroppedAddress() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.up.put("frame.local", "192.168.1.20");
        network.advertised = Collections.singletonList(found("b", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.gone.add("192.168.1.20");
        session.fatal = new Exception("Auth fail");
        Exception error = assertThrows(Exception.class, () -> FrameFinder.connect(NAME, null, false, network, session));
        assertEquals("Auth fail", error.getMessage());
        assertEquals(Arrays.asList("192.168.1.20:22", "192.168.1.30:22"), session.opened);
    }

    @Test public void nothingFoundAndCancelledAreDifferent() {
        FakeNetwork network = new FakeNetwork();
        FrameFinder.NotFound none = assertThrows(FrameFinder.NotFound.class,
                () -> FrameFinder.connect(NAME, null, false, network, new FakeSession()));
        assertNull(none.otherFrame);
        network.cancelled = true;
        assertThrows(FrameFinder.Cancelled.class,
                () -> FrameFinder.connect(NAME, null, false, network, new FakeSession()));
        assertEquals(1, network.scans);
    }

    @Test public void setupSearchReportsTheIpAndScansLast() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "192.168.1.237"));
        assertEquals("192.168.1.237", FrameFinder.locate(network).get(0).hosts.get(0));
        assertEquals(0, network.scans);
        network.advertised = Collections.emptyList();
        assertTrue(FrameFinder.locate(network).isEmpty());
        assertEquals(1, network.scans);
    }

    @Test public void ordersIpv4FirstAndDropsUnusableAddresses() throws Exception {
        InetAddress v4 = InetAddress.getByName("192.168.1.237");
        InetAddress v6 = InetAddress.getByName("fd00::5");
        assertEquals(Arrays.asList(v4, v6), FrameFinder.usable(Arrays.asList(
                InetAddress.getByName("fe80::1"), v6, InetAddress.getByName("127.0.0.1"), v4, v4)));
    }

    @Test public void scansOnlyAPrivateLan() throws Exception {
        List<String> targets = FrameFinder.scanTargets(InetAddress.getByName("192.168.1.42"));
        assertEquals(253, targets.size());
        assertFalse(targets.contains("192.168.1.42"));
        assertTrue(FrameFinder.scanTargets(InetAddress.getByName("100.64.0.10")).isEmpty());
        assertTrue(FrameFinder.scanTargets(InetAddress.getByName("8.8.8.8")).isEmpty());
        assertTrue(FrameFinder.scanTargets(InetAddress.getByName("fd00::5")).isEmpty());
        for (String lan : new String[]{"wlan0", "swlan0", "ap0", "eth0"}) assertTrue(FrameFinder.isLanInterface(lan));
        for (String wan : new String[]{"rmnet_data0", "ccmni1", "tun0", "lo", "tailscale0"}) {
            assertFalse(FrameFinder.isLanInterface(wan));
        }
    }

    @Test public void devkitNeedsALogin() {
        assertTrue(FrameFinder.isDevkit("HTTP/1.0 200 OK\r\n\r\n{\"login\": \"steamos\"}"));
        assertFalse(FrameFinder.isDevkit("HTTP/1.0 200 OK\r\n\r\n{\"name\": \"x\"}"));
        assertFalse(FrameFinder.isDevkit("HTTP/1.0 404 Not Found\r\n\r\n{\"login\": \"steamos\"}"));
        assertFalse(FrameFinder.isDevkit("SSH-2.0-OpenSSH_9.7"));
    }
}
