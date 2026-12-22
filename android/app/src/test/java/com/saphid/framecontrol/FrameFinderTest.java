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
        /** Name or IP, or either with a port, to the IP that answers. */
        final Map<String, String> up = new HashMap<>();
        /** What wakes while the scan runs. */
        String wakes;
        List<FrameFinder.Found> advertised = Collections.emptyList(), scanned = Collections.emptyList();
        int scans;
        boolean cancelled;
        FakeNetwork up(String... ips) { for (String ip : ips) up.put(ip, ip); return this; }
        final List<List<String>> asked = new ArrayList<>();
        @Override public List<Supplier<String>> answers(List<String> hosts, int port, boolean asked) {
            this.asked.add(hosts);
            List<Supplier<String>> out = new ArrayList<>();
            for (String host : hosts) out.add(() -> port == 22 ? up.get(host) : up.get(host + ":" + port));
            return out;
        }
        @Override public List<FrameFinder.Found> advertised() { return advertised; }
        @Override public List<FrameFinder.Found> scan() {
            scans++;
            if (wakes != null) up(wakes);
            return scanned;
        }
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
            if (wrongKey.contains(host) || wrongKey.contains(host + ":" + port)) throw new FrameFinder.WrongFrame(new Exception("HostKey has been changed"));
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
        FrameFinder.connect(NAME, true, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
        assertEquals(0, network.scans);
    }

    @Test public void aKnownFrameFoundInsteadOfTheAddressAskedForIsAQuestion() throws Exception {
        // Paired with a Frame at frame.local; now setting up another one, which is asleep.
        FakeNetwork network = new FakeNetwork().up("192.168.1.10");
        network.advertised = Collections.singletonList(found("known", "192.168.1.10"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("192.168.1.20", "steamos"), true, null, false, network, session);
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
        FrameFinder.connect(FrameAddress.parse("192.168.1.20", "steamos"), true, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.20"), session.requested);
    }

    @Test public void checksEveryAdvertisedAddressTogether() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Arrays.asList(found("stale", "10.0.2.17", "fec0::1"),
                found("frame", "192.168.1.236", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, true, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
        assertEquals(Arrays.asList("10.0.2.17", "fec0::1", "192.168.1.236", "192.168.1.237"), network.asked.get(1));
        assertEquals(0, session.choices);
    }

    @Test public void typedAddressWinsAndKeepsItsPort() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.up.put("10.0.0.5:2222", "10.0.0.5");
        network.advertised = Collections.singletonList(found("frame", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("10.0.0.5:2222", "steamos"), true, null, false, network, session);
        assertEquals(Collections.singletonList("10.0.0.5:2222"), session.opened);
    }

    @Test public void skipsAdvertisedAddressesThatDoNotAnswer() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "172.16.0.2", "192.168.1.237"));
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, true, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.237:22"), session.opened);
    }

    @Test public void fallsBackToLastIpThenDefaultNameThenScan() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.10");
        FakeSession session = new FakeSession();
        FrameFinder.connect(NAME, true, "192.168.1.10", true, network, session);
        assertEquals(Collections.singletonList("192.168.1.10:22"), session.opened);

        network = new FakeNetwork();
        network.up.put("frame.local", "192.168.1.11");
        session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse("192.168.1.10", "steamos"), true, null, true, network, session);
        assertEquals(Collections.singletonList("192.168.1.11:22"), session.opened);
        assertEquals(0, network.scans);

        network = new FakeNetwork().up("192.168.1.12");
        network.scanned = Collections.singletonList(found("Steam Frame", "192.168.1.12"));
        session = new FakeSession();
        FrameFinder.connect(NAME, true, null, true, network, session);
        assertEquals(Collections.singletonList("192.168.1.12:22"), session.opened);
        assertEquals(1, network.scans);
    }

    @Test public void pairedFramePassesOverOtherKeysToFindItsOwn() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.10", "192.168.1.20", "192.168.1.30");
        network.advertised = Arrays.asList(found("theirs", "192.168.1.20"), found("mine", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.wrongKey.addAll(Arrays.asList("192.168.1.10", "192.168.1.20"));
        FrameFinder.connect(FrameAddress.parse("192.168.1.10", "steamos"), true, null, true, network, session);
        assertEquals("192.168.1.30:22", session.opened.get(2));
        assertEquals(0, session.choices);
    }

    @Test public void reportsAChangedKeyOnlyForTheTypedAddress() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20");
        network.advertised = Collections.singletonList(found("theirs", "192.168.1.20"));
        FakeSession session = new FakeSession();
        session.wrongKey.add("192.168.1.20");
        FrameFinder.NotFound other = assertThrows(FrameFinder.NotFound.class,
                () -> FrameFinder.connect(NAME, true, null, true, network, session));
        assertEquals("192.168.1.20", other.otherFrame);
        assertThrows(FrameFinder.WrongFrame.class, () -> FrameFinder.connect(
                FrameAddress.parse("192.168.1.20", "steamos"), true, null, true, network, session));
    }

    @Test public void unpairedPhoneAsksWhichOfSeveralFrames() throws Exception {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.advertised = Arrays.asList(found("a", "192.168.1.20"), found("b", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.choice = 1;
        FrameFinder.connect(NAME, true, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.30:22"), session.opened);

        FakeSession declined = new FakeSession();
        declined.choice = -1;
        assertThrows(FrameFinder.Cancelled.class, () -> FrameFinder.connect(NAME, true, null, false, network, declined));
        assertTrue(declined.opened.isEmpty());
    }

    @Test public void theUntouchedDefaultNameDoesNotSkipTheChoice() throws Exception {
        // A new install: nobody typed frame.local, and it leads to one of two Frames.
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.up.put("frame.local", "192.168.1.20");
        network.advertised = Arrays.asList(found("a", "192.168.1.20"), found("b", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.choice = 1;
        FrameFinder.connect(NAME, false, null, false, network, session);
        assertEquals(1, session.choices);
        assertEquals(Collections.singletonList("192.168.1.30:22"), session.opened);
        assertTrue("Nothing here was asked for", session.requested.isEmpty());

        // Typed or saved, it's the user's choice.
        session = new FakeSession();
        FrameFinder.connect(NAME, true, null, false, network, session);
        assertEquals(0, session.choices);
        assertEquals(Collections.singletonList("192.168.1.20"), session.requested);

        // With no Frame announcing itself, the default name is still tried.
        network.advertised = Collections.emptyList();
        session = new FakeSession();
        FrameFinder.connect(NAME, false, null, false, network, session);
        assertEquals(Collections.singletonList("192.168.1.20:22"), session.opened);
        assertEquals(0, network.scans);
    }

    /** The setup screen in every state it can be in: what it says must be what Connect then does. */
    @Test public void theSetupScreenSaysWhatConnectDoes() throws Exception {
        String mine = "192.168.1.20", other = "192.168.1.30", typed = "192.168.1.30";
        int states = 0;
        // Which Frames answer; whether each announces itself or is only found by the scan.
        for (String[] up : new String[][]{{}, {mine}, {other}, {mine, other}}) {
            List<String> awake = Arrays.asList(up);
            for (int how = 0; how < 6; how++) {
                boolean scanned = how % 2 == 1;
                // Where this phone's lookup of frame.local leads.
                String name = new String[]{null, mine, other}[how / 2];
                if (name != null && !awake.contains(name)) continue;
                // saved: this phone has connected before, at an address that may no longer answer.
                // away: it answers only at the saved address, such as a Tailscale name, not on this network.
                // paired: my Frame's key was accepted, by that connection or before a login that failed.
                // (Accepting another Frame's key for another address changes none of this.)
                for (String saved : new String[]{null, mine, "192.168.1.99", "away"}) {
                    for (boolean paired : new boolean[]{false, true}) {
                        for (String field : new String[]{"left alone", "typed"}) {
                            String state = awake + " scanned=" + scanned + " frame.local=" + name + " saved=" + saved
                                    + " paired=" + paired + " address " + field;
                            FakeNetwork network = new FakeNetwork().up(up);
                            if (name != null) network.up.put("frame.local", name);
                            network.up.put("away", "100.64.0.9");
                            List<FrameFinder.Found> found = new ArrayList<>();
                            for (String ip : up) found.add(found("frame", ip));
                            if (scanned) network.scanned = found; else network.advertised = found;
                            List<FrameFinder.Found> shown = FrameFinder.locate(network, 22);
                            String says = ConnectionMessages.searchResult(shown, saved != null, paired);

                            boolean isTyped = field.equals("typed");
                            // A key is accepted for one address, so a newly typed one has none.
                            boolean held = paired && !isTyped;
                            String address = isTyped ? typed : saved == null ? "frame.local" : saved;
                            FakeSession session = new FakeSession();
                            if (held) session.wrongKey.add(other);
                            Exception failed = null;
                            try {
                                FrameFinder.connect(FrameAddress.parse(address, "steamos"),
                                        isTyped || saved != null || held, null, held, network, session);
                            } catch (FrameFinder.NotFound | FrameFinder.WrongFrame e) {
                                failed = e;
                            }
                            String reached = failed != null ? null : session.opened.get(session.opened.size() - 1);
                            states++;

                            // The user never has to know which key: it's the one for the address on the screen.
                            assertFalse(state, says.contains("the one whose key"));
                            if (isTyped) {
                                // The way out the message offers: that address wins whenever it answers.
                                if (awake.contains(typed)) {
                                    assertEquals(state, typed + ":22", reached);
                                    assertEquals(state, 0, session.choices);
                                }
                                continue;
                            }
                            assertEquals(state, shown.isEmpty(), says.startsWith("No Frame found"));
                            assertEquals(state, awake.isEmpty(), shown.isEmpty());
                            if (shown.isEmpty()) {
                                assertEquals(state, saved != null, says.contains("Connect still tries the address below"));
                                assertEquals(state, !"away".equals(saved), failed != null);
                                continue;
                            }
                            // It offers a choice exactly when Connect gives one, unless the saved address may win.
                            if (saved == null) assertEquals(state, session.choices > 0, says.contains("choose yours"));
                            else assertFalse(state, says.contains("choose yours"));
                            // It says Connect may refuse a Frame exactly when it holds out for one key.
                            assertEquals(state, held, says.contains("only uses the Frame whose key you accepted for the address below"));
                            assertEquals(state, held, says.contains("Forget this Frame"));
                            assertEquals(state, held && !awake.contains(mine) && !"away".equals(saved), failed != null);
                            if (held && failed == null) {
                                assertEquals(state, ("away".equals(saved) ? "100.64.0.9" : mine) + ":22", reached);
                            }
                            if (held) assertEquals(state, 0, session.choices);
                            // One Frame with nothing saved or accepted is simply the one Connect opens.
                            if (saved == null && !held && shown.size() == 1) {
                                String ip = shown.get(0).hosts.get(0);
                                assertTrue(state, says.contains(ip) && says.contains("password and tap Connect"));
                                assertEquals(state, ip + ":22", reached);
                            }
                            if (saved != null && !held) {
                                assertTrue(state, says.contains("tries the address below first"));
                                if (awake.contains(saved)) assertEquals(state, saved + ":22", reached);
                            }
                        }
                    }
                }
            }
        }
        assertEquals(256, states);
    }

    @Test public void cancellingTheChoiceConnectsToNothing() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.advertised = Arrays.asList(found("a", "192.168.1.20"), found("b", "192.168.1.30"));
        for (boolean asked : new boolean[]{false, true}) {
            FakeSession session = new FakeSession();
            session.choice = -1;  // Cancel, Back and the time limit all give no answer
            assertThrows(FrameFinder.Cancelled.class,
                    () -> FrameFinder.connect(NAME, asked, null, false, network, session));
            assertEquals(Collections.emptyList(), session.opened);
        }
    }

    @Test public void aFrameThatWakesDuringTheScanIsUsed() throws Exception {
        String ip = "192.168.1.50";
        FakeNetwork network = new FakeNetwork();
        network.scanned = Collections.singletonList(found("Steam Frame", ip));
        network.wakes = ip;
        FakeSession session = new FakeSession();
        FrameFinder.connect(FrameAddress.parse(ip, "steamos"), true, null, true, network, session);
        assertEquals(Collections.singletonList(ip + ":22"), session.opened);

        network = new FakeNetwork();
        network.advertised = network.scanned = Collections.singletonList(found("Steam Frame", ip));
        network.wakes = ip;
        assertEquals(ip, FrameFinder.locate(network, 22).get(0).hosts.get(0));

        // One that already showed another key isn't asked twice.
        FakeNetwork other = new FakeNetwork().up(ip);
        other.scanned = Collections.singletonList(found("Steam Frame", ip));
        FakeSession refused = new FakeSession();
        refused.wrongKey.add(ip);
        assertThrows(FrameFinder.WrongFrame.class, () -> FrameFinder.connect(
                FrameAddress.parse(ip, "steamos"), true, null, true, other, refused));
        assertEquals(1, other.scans);
        assertEquals(Collections.singletonList(ip + ":22"), refused.opened);
    }

    @Test public void aCustomPortSurvivesAnAddressChange() throws Exception {
        FrameAddress saved = FrameAddress.parse("192.168.1.50:2222", "steamos");
        String now = "192.168.1.60";
        for (int source = 1; source <= 4; source++) {
            FakeNetwork network = new FakeNetwork();
            network.up.put(now + ":2222", now);
            if (source == 1) network.advertised = Collections.singletonList(found("frame", now));
            if (source == 3) network.up.put("frame.local:2222", now);
            if (source == 4) network.scanned = Collections.singletonList(found("Steam Frame", now));
            FakeSession session = new FakeSession();
            FrameFinder.connect(saved, true, source == 2 ? now : null, true, network, session);
            assertEquals("source " + source, Collections.singletonList(now + ":2222"), session.opened);
        }

        // Port 22 is still tried, also when something else has the custom port.
        FakeNetwork network = new FakeNetwork().up(now);
        network.up.put(now + ":2222", now);
        network.advertised = Collections.singletonList(found("frame", now));
        FakeSession session = new FakeSession();
        session.wrongKey.add(now + ":2222");
        FrameFinder.connect(saved, true, null, true, network, session);
        assertEquals(Arrays.asList(now + ":2222", now + ":22"), session.opened);

        // To someone choosing, one Frame with two ports open is one Frame.
        session = new FakeSession();
        FrameFinder.connect(saved, true, null, false, network, session);
        assertEquals(0, session.choices);
        assertEquals(1, FrameFinder.locate(network, 2222).size());
        assertEquals(2222, FrameFinder.locate(network, 2222).get(0).port);
        // What the user is told to type includes the port.
        FakeNetwork custom = new FakeNetwork();
        custom.up.put(now + ":2222", now);
        custom.advertised = Collections.singletonList(found("frame", now));
        List<FrameFinder.Found> shown = FrameFinder.locate(custom, 2222);
        assertTrue(ConnectionMessages.searchResult(shown, true, true).contains(now + ":2222"));
        assertEquals("frame (" + now + ":2222)", ConnectionMessages.frameLabel(shown.get(0)));
        FakeSession theirs = new FakeSession();
        theirs.wrongKey.add(now);
        assertEquals(now + ":2222", assertThrows(FrameFinder.NotFound.class,
                () -> FrameFinder.connect(saved, true, null, true, custom, theirs)).otherFrame);
    }

    /** The same table as the iPhone's testEveryKindOfAddressIsFoundSavedAndReadBack. */
    @Test public void everyKindOfAddressIsFoundSavedAndReadBack() throws Exception {
        String v4 = "192.168.1.60", v6 = "fd00::60";
        int cases = 0;
        for (int port : new int[]{22, 2222}) {
            for (String[] ssh : new String[][]{{}, {v4}, {v6}, {v4, v6}}) {
                for (String saved : new String[]{"192.168.1.50", "fd00::50"}) {
                    for (String source : new String[]{"advertised", "last IP", "saved"}) {
                        String at = Arrays.asList(ssh) + " port " + port + " saved " + saved + ", " + source;
                        FakeNetwork network = new FakeNetwork();
                        for (String ip : ssh) network.up.put(port == 22 ? ip : ip + ":" + port, ip);
                        if (source.equals("advertised")) network.advertised = Collections.singletonList(found("frame", v4, v6));
                        String host = !source.equals("saved") ? saved : ssh.length > 0 ? ssh[0] : v4;
                        // Saved as text, and read back.
                        FrameAddress address = FrameAddress.parse(
                                new FrameAddress(host, port, "steamos").displayAddress(), "steamos");
                        assertEquals(at, host + " " + port, address.host + " " + address.port);
                        FakeSession session = new FakeSession();
                        String last = source.equals("last IP") && ssh.length > 0 ? ssh[0] : null;
                        try {
                            FrameFinder.connect(address, true, last, true, network, session);
                        } catch (FrameFinder.NotFound e) { /* Checked below. */ }
                        // Where SSH answers, on the port it was set up on, IPv4 first.
                        assertEquals(at, ssh.length == 0 ? Collections.emptyList()
                                : Collections.singletonList(ssh[0] + ":" + port), session.opened);
                        cases++;
                    }
                }
            }
        }
        assertEquals(48, cases);
    }

    @Test public void onlyAnAddressTheUserGaveMayBeThisPhoneOrLinkLocal() throws Exception {
        InetAddress tunnel = InetAddress.getByName("127.0.0.1"), linkLocal = InetAddress.getByName("fe80::1");
        InetAddress lan = InetAddress.getByName("192.168.1.237");
        List<InetAddress> all = Arrays.asList(InetAddress.getByName("0.0.0.0"), linkLocal, tunnel, lan);
        assertEquals(Arrays.asList(linkLocal, tunnel), FrameFinder.toTry(all.subList(0, 3), true));
        assertEquals(Collections.emptyList(), FrameFinder.toTry(all.subList(0, 3), false));
        // A name that also has a usable address uses only that.
        for (boolean asked : new boolean[]{true, false}) {
            assertEquals(Collections.singletonList(lan), FrameFinder.toTry(all, asked));
        }
    }

    @Test public void stopsOnLoginFailureButNotOnADroppedAddress() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.20", "192.168.1.30");
        network.up.put("frame.local", "192.168.1.20");
        network.advertised = Collections.singletonList(found("b", "192.168.1.30"));
        FakeSession session = new FakeSession();
        session.gone.add("192.168.1.20");
        session.fatal = new Exception("Auth fail");
        Exception error = assertThrows(Exception.class, () -> FrameFinder.connect(NAME, true, null, false, network, session));
        assertEquals("Auth fail", error.getMessage());
        assertEquals(Arrays.asList("192.168.1.20:22", "192.168.1.30:22"), session.opened);
    }

    @Test public void nothingFoundAndCancelledAreDifferent() {
        FakeNetwork network = new FakeNetwork();
        FrameFinder.NotFound none = assertThrows(FrameFinder.NotFound.class,
                () -> FrameFinder.connect(NAME, true, null, false, network, new FakeSession()));
        assertNull(none.otherFrame);
        network.cancelled = true;
        assertThrows(FrameFinder.Cancelled.class,
                () -> FrameFinder.connect(NAME, true, null, false, network, new FakeSession()));
        assertEquals(1, network.scans);
    }

    @Test public void setupSearchReportsTheIpAndScansLast() {
        FakeNetwork network = new FakeNetwork().up("192.168.1.237");
        network.advertised = Collections.singletonList(found("frame", "192.168.1.237"));
        assertEquals("192.168.1.237", FrameFinder.locate(network, 22).get(0).hosts.get(0));
        assertEquals(0, network.scans);
        network.advertised = Collections.emptyList();
        assertTrue(FrameFinder.locate(network, 22).isEmpty());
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
