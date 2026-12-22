package com.saphid.framecontrol;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import android.content.Context;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.net.ServerSocket;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/** Runs the real DNS-SD browser and port check against a service this device advertises itself. */
@RunWith(AndroidJUnit4.class)
public final class PhoneNetworkInstrumentedTest {
    @Test public void findsAnAdvertisedDevkitServiceByIp() throws Exception {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        NsdManager nsd = (NsdManager) context.getSystemService(Context.NSD_SERVICE);
        CountDownLatch registered = new CountDownLatch(1);
        String[] name = new String[1];
        NsdManager.RegistrationListener listener = new NsdManager.RegistrationListener() {
            @Override public void onServiceRegistered(NsdServiceInfo info) {
                name[0] = info.getServiceName();
                registered.countDown();
            }
            @Override public void onRegistrationFailed(NsdServiceInfo info, int code) {}
            @Override public void onServiceUnregistered(NsdServiceInfo info) {}
            @Override public void onUnregistrationFailed(NsdServiceInfo info, int code) {}
        };
        NsdServiceInfo service = new NsdServiceInfo();
        service.setServiceName("frame-control-test");
        service.setServiceType("_steamos-devkit._tcp");
        service.setPort(32000);
        try (ServerSocket ssh = new ServerSocket(0)) {
            nsd.registerService(service, NsdManager.PROTOCOL_DNS_SD, listener);
            assertTrue(registered.await(10, TimeUnit.SECONDS));
            try (PhoneNetwork network = new PhoneNetwork(context, () -> false)) {
                FrameFinder.Found mine = null;
                List<FrameFinder.Found> frames = network.advertised();
                for (FrameFinder.Found frame : frames) if (frame.name.equals(name[0])) mine = frame;
                assertNotNull("not found among " + frames.size(), mine);
                String ip = mine.hosts.get(0);
                assertEquals(ip, network.answers(Collections.singletonList(ip), ssh.getLocalPort(), false).get(0).get());
                assertNull(network.answers(Collections.singletonList(ip), 1, false).get(0).get());
                assertNull(network.answers(Collections.singletonList("no-such-frame.invalid"), 22, false).get(0).get());
                // An SSH tunnel on this phone counts only as an address the user gave.
                List<String> tunnel = Collections.singletonList("127.0.0.1");
                assertEquals("127.0.0.1", network.answers(tunnel, ssh.getLocalPort(), true).get(0).get());
                assertNull(network.answers(tunnel, ssh.getLocalPort(), false).get(0).get());
                assertNull(network.answers(tunnel, 1, true).get(0).get());
            } finally {
                nsd.unregisterService(listener);
            }
        }
    }
}
