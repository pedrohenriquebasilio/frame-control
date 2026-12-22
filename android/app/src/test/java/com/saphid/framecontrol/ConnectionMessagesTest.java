package com.saphid.framecontrol;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.net.ConnectException;
import java.net.SocketTimeoutException;
import java.util.Arrays;
import java.util.Collections;

public final class ConnectionMessagesTest {
    @Test public void classifiesHostKeyChangeAndAuthFailuresAsNeedsPairing() {
        ConnectionMessages.FailureInfo changed = ConnectionMessages.describeFailure(
                new Exception("HostKey has been changed: frame.local"), "frame.local");
        assertTrue(changed.needsPairing);
        assertTrue(changed.detail.contains("Forget this Frame"));

        ConnectionMessages.FailureInfo auth = ConnectionMessages.describeFailure(
                new Exception("Auth fail for methods 'publickey'"), "frame.local");
        assertTrue(auth.needsPairing);
        assertTrue(auth.detail.contains("Developer Mode password"));
    }

    @Test public void givesAndroidSpecificGuidanceForNetworkDnsAndRefusedErrors() {
        ConnectionMessages.FailureInfo missing = ConnectionMessages.describeFailure(
                new FrameFinder.NotFound(null), "frame.local");
        assertFalse(missing.needsPairing);
        assertTrue(missing.detail.contains("frame.local"));
        assertTrue(missing.detail.contains("same Wi-Fi"));

        ConnectionMessages.FailureInfo other = ConnectionMessages.describeFailure(
                new FrameFinder.NotFound("192.168.1.9"), "frame.local");
        assertFalse(other.needsPairing);
        assertTrue(other.detail.contains("192.168.1.9"));
        assertTrue(other.detail.contains("Forget this Frame"));

        ConnectionMessages.FailureInfo timeout = ConnectionMessages.describeFailure(
                new SocketTimeoutException("connect timed out"), "100.64.0.10");
        assertFalse(timeout.needsPairing);
        assertTrue(timeout.detail.contains("Wi-Fi or Tailscale"));
        assertTrue(timeout.detail.contains("Android"));

        ConnectionMessages.FailureInfo refused = ConnectionMessages.describeFailure(
                new ConnectException("ECONNREFUSED"), "192.168.1.20");
        assertFalse(refused.needsPairing);
        assertTrue(refused.detail.contains("Developer Mode"));
    }

    @Test public void promisesAChoiceOnlyWhereThereIsOne() {
        FrameFinder.Found frame = new FrameFinder.Found("frame", Collections.singletonList("192.168.1.9"));
        String fresh = ConnectionMessages.searchResult(Arrays.asList(frame, frame), false, false);
        assertTrue(fresh, fresh.contains("Tap Connect to choose yours"));
        for (boolean accepted : new boolean[]{false, true}) {
            String saved = ConnectionMessages.searchResult(Arrays.asList(frame, frame), true, accepted);
            assertFalse(saved, saved.contains("choose"));
        }
        // The wrong one was picked and its key accepted, but the login failed.
        String accepted = ConnectionMessages.searchResult(Arrays.asList(frame, frame), false, true);
        assertFalse(accepted, accepted.contains("choose"));
        assertTrue(accepted, accepted.contains("Forget this Frame"));
    }

    @Test public void keepsIosAndDesktopOnlyCopyOutOfAndroidMessages() {
        String[] copy = new String[]{
                ConnectionMessages.SETUP_TITLE,
                ConnectionMessages.SETUP_SUBTITLE,
                ConnectionMessages.SETUP_HOST_HINT,
                ConnectionMessages.SETUP_KEY_NOTE,
                ConnectionMessages.WAITING_TITLE,
                ConnectionMessages.WAITING_GUIDANCE,
                ConnectionMessages.WEB_RECONNECT_ERROR,
                ConnectionMessages.WEB_CRASH_RECOVERY,
                ConnectionMessages.NOTIFICATION_DENIED,
                ConnectionMessages.openExternalMissingHint("steamlink"),
                ConnectionMessages.openExternalMissingHint("rdp"),
                ConnectionMessages.openExternalMissingHint("terminal"),
                ConnectionMessages.openExternalMissingHint("sftp"),
        };
        for (String line : copy) {
            assertFalse("Unexpected iPhone wording: " + line, line.contains("iPhone"));
            assertFalse("Unexpected iPad wording: " + line, line.contains("iPad"));
            assertFalse("Unexpected App Store wording: " + line, line.contains("App Store"));
            assertFalse("Unexpected Safari wording: " + line, line.contains("Safari"));
            assertFalse("Unexpected desktop menu wording: " + line, line.contains("Frame → Restart Server"));
        }
        assertTrue(ConnectionMessages.openExternalMissingHint("steamlink").contains("Google Play"));
        assertTrue(ConnectionMessages.openExternalMissingHint("terminal").contains("Termux"));
    }
}
