package com.saphid.framecontrol;

import android.content.Context;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.BooleanSupplier;
import java.util.function.Supplier;

/** Looks for the Frame from this phone: DNS-SD, SSH port checks, and a bounded local scan. */
final class PhoneNetwork implements FrameFinder.Network, AutoCloseable {
    private static final String SERVICE = "_steamos-devkit._tcp";
    private static final int DEVKIT_PORT = 32000;
    private static final long PROBE_MS = 4000;
    /** An address the user gave gets as long as the SSH connection itself: Tailscale can be slow to start. */
    private static final long ASKED_MS = 10000;
    private static final long BROWSE_MS = 6000;
    /** Time for a second Frame to show up after the first. */
    private static final long SETTLE_MS = 800;
    private static final long RETRY_MS = 700;
    /** Head start for each address of a name over the next, so that IPv4 is used where both answer. */
    private static final long STAGGER_MS = 250;
    private static final int SCAN_THREADS = 48;
    private static final int SCAN_CONNECT_MS = 700;

    private final BooleanSupplier cancelled;
    private final ExecutorService probes = Executors.newCachedThreadPool(task -> {
        Thread thread = new Thread(task, "frame-probe");
        thread.setDaemon(true);
        return thread;
    });
    private final Browser browser;

    /** Starts browsing at once, so results are ready by the time the saved address has failed. */
    PhoneNetwork(Context context, BooleanSupplier cancelled) {
        this.cancelled = cancelled;
        browser = new Browser(context.getApplicationContext());
    }

    @Override public boolean cancelled() { return cancelled.getAsBoolean(); }

    @Override public void close() {
        browser.stop();
        probes.shutdownNow();
    }

    @Override public List<Supplier<String>> answers(List<String> hosts, int port, boolean asked) {
        long deadline = now() + (asked ? ASKED_MS : PROBE_MS);
        List<Supplier<String>> out = new ArrayList<>();
        for (String host : hosts) {
            // Some phones never answer a .local lookup. The Frame's announcement carries its IP, so
            // the longer time is for connecting, not for that lookup.
            AtomicLong until = new AtomicLong(
                    host.toLowerCase(Locale.ROOT).endsWith(".local") ? now() + PROBE_MS : deadline);
            // Name lookups have no timeout of their own, so each check runs on its own thread.
            Future<String> result = probes.submit(() -> {
                List<InetAddress> addresses =
                        FrameFinder.toTry(Arrays.asList(InetAddress.getAllByName(host)), asked);
                until.set(deadline);
                if (asked) {
                    // Side by side, so a dead address doesn't use up the time of the others.
                    List<Callable<String>> checks = new ArrayList<>();
                    for (InetAddress address : addresses) {
                        long headStart = STAGGER_MS * checks.size();
                        checks.add(() -> {
                            Thread.sleep(headStart);
                            return open(address, port, Math.max(1, deadline - now()));
                        });
                    }
                    return probes.invokeAny(checks);
                }
                for (InetAddress address : addresses) {
                    try {
                        return open(address, port, 2500);
                    } catch (IOException ignored) { /* Try the next address. */ }
                }
                return null;
            });
            out.add(() -> await(result, until));
        }
        return out;
    }

    private static String open(InetAddress address, int port, long timeout) throws IOException {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(address, port), (int) timeout);
            return address.getHostAddress();
        }
    }

    private String await(Future<String> result, AtomicLong until) {
        while (!cancelled()) {
            try {
                return result.get(Math.max(0, Math.min(100, until.get() - now())), TimeUnit.MILLISECONDS);
            } catch (TimeoutException waiting) {
                if (now() >= until.get()) break;
            } catch (ExecutionException e) {
                return null;
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                break;
            }
        }
        result.cancel(true);
        return null;
    }

    @Override public List<FrameFinder.Found> advertised() { return browser.await(); }

    @Override public List<FrameFinder.Found> scan() {
        Set<String> targets = new LinkedHashSet<>();
        try {
            for (NetworkInterface nic : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!nic.isUp() || !FrameFinder.isLanInterface(nic.getName())) continue;
                for (InetAddress local : Collections.list(nic.getInetAddresses())) {
                    // One /24: this phone's own network, not every one it can reach.
                    if (targets.isEmpty()) targets.addAll(FrameFinder.scanTargets(local));
                }
            }
        } catch (Exception e) {
            return Collections.emptyList();
        }
        ExecutorService pool = Executors.newFixedThreadPool(SCAN_THREADS);
        try {
            List<Future<Boolean>> checks = new ArrayList<>();
            List<String> hosts = new ArrayList<>(targets);
            for (String host : hosts) checks.add(pool.submit(() -> !cancelled() && isDevkit(host)));
            List<FrameFinder.Found> found = new ArrayList<>();
            for (int i = 0; i < hosts.size() && !cancelled(); i++) {
                try {
                    if (checks.get(i).get()) {
                        found.add(new FrameFinder.Found("Steam Frame", Collections.singletonList(hosts.get(i))));
                    }
                } catch (ExecutionException ignored) { /* Not a Frame. */ }
            }
            return found;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return Collections.emptyList();
        } finally {
            pool.shutdownNow();
        }
    }

    /** A plain socket: the app's network policy allows cleartext HTTP to 127.0.0.1 only. */
    private static boolean isDevkit(String host) {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(host, DEVKIT_PORT), SCAN_CONNECT_MS);
            socket.setSoTimeout(1500);
            socket.getOutputStream().write(("GET /properties.json HTTP/1.0\r\nHost: " + host + "\r\n\r\n")
                    .getBytes(StandardCharsets.US_ASCII));
            InputStream in = socket.getInputStream();
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[2048];
            long deadline = now() + 3000;
            int n;
            while (out.size() < 16384 && now() < deadline && (n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
                if (FrameFinder.isDevkit(new String(out.toByteArray(), StandardCharsets.UTF_8))) return true;
            }
        } catch (Exception ignored) { /* Closed, filtered or not HTTP. */ }
        return false;
    }

    private static long now() { return TimeUnit.NANOSECONDS.toMillis(System.nanoTime()); }

    /** Android's own mDNS browser. It resolves one service at a time. */
    private final class Browser implements NsdManager.DiscoveryListener {
        private final NsdManager nsd;
        private WifiManager.MulticastLock multicast;
        private final long started = now();
        private final Map<String, List<String>> found = new LinkedHashMap<>();
        private final ArrayDeque<NsdServiceInfo> queue = new ArrayDeque<>();
        private final Map<String, Integer> attempts = new LinkedHashMap<>();
        private long firstFound;
        private boolean resolving, failed, stopped;

        @SuppressWarnings("deprecation")
        Browser(Context context) {
            nsd = (NsdManager) context.getSystemService(Context.NSD_SERVICE);
            try {
                WifiManager wifi = (WifiManager) context.getSystemService(Context.WIFI_SERVICE);
                if (wifi != null) {
                    // Some phones drop multicast replies without this.
                    multicast = wifi.createMulticastLock("frame-control-discovery");
                    multicast.setReferenceCounted(false);
                    multicast.acquire();
                }
            } catch (RuntimeException ignored) { /* Browse without the lock. */ }
            try {
                if (nsd == null) failed = true;
                else nsd.discoverServices(SERVICE, NsdManager.PROTOCOL_DNS_SD, this);
            } catch (RuntimeException e) {
                failed = true;
            }
        }

        synchronized List<FrameFinder.Found> await() {
            while (!failed && !stopped && !cancelled()) {
                long t = now();
                if (t - started >= BROWSE_MS || (!found.isEmpty() && t - firstFound >= SETTLE_MS)) break;
                try {
                    wait(100);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                }
            }
            List<FrameFinder.Found> out = new ArrayList<>();
            for (Map.Entry<String, List<String>> entry : found.entrySet()) {
                out.add(new FrameFinder.Found(entry.getKey(), entry.getValue()));
            }
            return out;
        }

        synchronized void stop() {
            if (stopped) return;
            stopped = true;
            notifyAll();
            try { if (nsd != null) nsd.stopServiceDiscovery(this); }
            catch (IllegalArgumentException ignored) { /* It never started. */ }
            try { if (multicast != null && multicast.isHeld()) multicast.release(); }
            catch (RuntimeException ignored) { /* Already released. */ }
        }

        @Override public synchronized void onServiceFound(NsdServiceInfo service) {
            queue.add(service);
            resolveNext();
        }

        @SuppressWarnings("deprecation")
        private synchronized void resolveNext() {
            if (resolving || stopped) return;
            NsdServiceInfo service = queue.poll();
            if (service == null) return;
            resolving = true;
            try {
                nsd.resolveService(service, new NsdManager.ResolveListener() {
                    @Override public void onServiceResolved(NsdServiceInfo info) { resolved(service, info); }
                    @Override public void onResolveFailed(NsdServiceInfo info, int code) { resolved(service, null); }
                });
            } catch (RuntimeException e) {
                resolving = false;
            }
        }

        private synchronized void resolved(NsdServiceInfo service, NsdServiceInfo info) {
            resolving = false;
            List<String> hosts = new ArrayList<>();
            if (info != null) {
                for (InetAddress address : FrameFinder.usable(addresses(info))) hosts.add(address.getHostAddress());
            }
            String name = service.getServiceName();
            if (!hosts.isEmpty()) {
                if (found.isEmpty()) firstFound = now();
                found.put(name, hosts);
                notifyAll();
            } else if (attempts.merge(name, 1, Integer::sum) < 4) {
                // Busy, or only a link-local address so far. At once, it would only be busy again.
                new Handler(Looper.getMainLooper()).postDelayed(() -> retry(service), RETRY_MS);
            }
            resolveNext();
        }

        private synchronized void retry(NsdServiceInfo service) {
            queue.add(service);
            resolveNext();
        }

        @SuppressWarnings("deprecation")
        private List<InetAddress> addresses(NsdServiceInfo info) {
            if (Build.VERSION.SDK_INT >= 34) return info.getHostAddresses();
            return info.getHost() == null ? Collections.emptyList() : Collections.singletonList(info.getHost());
        }

        @Override public synchronized void onStartDiscoveryFailed(String type, int code) { failed = true; notifyAll(); }
        @Override public void onStopDiscoveryFailed(String type, int code) {}
        @Override public void onDiscoveryStarted(String type) {}
        @Override public void onDiscoveryStopped(String type) {}
        @Override public void onServiceLost(NsdServiceInfo service) {}
    }
}
