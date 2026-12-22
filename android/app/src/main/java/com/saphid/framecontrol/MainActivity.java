package com.saphid.framecontrol;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.database.Cursor;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.DocumentsContract;
import android.text.Editable;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.View;
import android.webkit.JsResult;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import androidx.webkit.WebMessageCompat;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/** Android companion shell for the same Frame-hosted page used by the iOS and desktop apps. */
public final class MainActivity extends Activity {
    private static final int BACKGROUND = Color.rgb(14, 20, 27);
    private static final int PANEL = Color.rgb(25, 34, 45);
    private static final int TEXT = Color.rgb(238, 244, 251);
    private static final int MUTED = Color.rgb(159, 176, 195);
    private static final int ERROR = Color.rgb(255, 140, 140);
    private static final int BLUE = Color.rgb(47, 115, 220);
    private static final int SUBTLE_BTN = Color.rgb(42, 54, 68);
    private static final String NOTIFICATIONS = "frame-control-local";
    private static final int PICK_FILE = 71;
    private static final int PICK_FOLDER = 73;
    private static final int CREATE_DOWNLOAD_DOC = 74;

    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final ExecutorService setupSearch = Executors.newSingleThreadExecutor();
    private final ExecutorService saveWorker = Executors.newSingleThreadExecutor();
    private final ExecutorService downloadWorker = Executors.newSingleThreadExecutor();
    private final AtomicBoolean checkingResume = new AtomicBoolean(false);

    private SshFrame frame;
    private WebView web;
    private NativeSaves saves;
    private OriginPolicy originPolicy;
    private ValueCallback<Uri[]> fileCallback;
    private List<String> fileAcceptTokens = Collections.emptyList();
    private int filePickerGeneration;
    private PendingSafDownload pendingSafDownload;
    private EditText hostField;
    private EditText userField;
    private EditText passwordField;
    private volatile int generation;
    private int localPort;
    private boolean pausedOnce;
    private OnBackInvokedCallback backCallback;

    private static final class PendingSafDownload {
        final String url;
        final String fileName;
        final String mimeType;
        final int generation;

        PendingSafDownload(String url, String fileName, String mimeType, int generation) {
            this.url = url;
            this.fileName = fileName;
            this.mimeType = mimeType;
            this.generation = generation;
        }
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(BACKGROUND);
        getWindow().setNavigationBarColor(BACKGROUND);
        if (Build.VERSION.SDK_INT >= 33) {
            backCallback = this::handleBackNavigation;
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, backCallback);
        }
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)
                && WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            String host = getPreferences(MODE_PRIVATE).getString("host", "");
            if (!host.isEmpty()) {
                String user = getPreferences(MODE_PRIVATE).getString("user", "steamos");
                showConnecting("Connecting to " + host + "…");
                connect(host, true, user, null, true);
            } else {
                showSetup(null);
            }
        } else {
            showMessage("Frame Control",
                    "Android System WebView needs an update before Frame Control can open securely.", false);
        }
    }

    @Override protected void onPause() {
        super.onPause();
        pausedOnce = true;
    }

    @Override protected void onResume() {
        super.onResume();
        if (!pausedOnce || frame == null || web == null) return;
        final SshFrame activeFrame = frame;
        final int mine = generation;
        if (!checkingResume.compareAndSet(false, true)) return;
        worker.execute(() -> {
            try {
                boolean alive = activeFrame.isAlive();
                if (!alive && mine == generation) {
                    String host = getPreferences(MODE_PRIVATE).getString("host", "");
                    String user = getPreferences(MODE_PRIVATE).getString("user", "steamos");
                    runOnUiThread(() -> {
                        if (mine != generation || host.isEmpty()) return;
                        showConnecting("Reconnecting to " + host + "…");
                        connect(host, true, user, null, true);
                    });
                }
            } finally {
                checkingResume.set(false);
            }
        });
    }

    private int dp(int n) { return Math.round(n * getResources().getDisplayMetrics().density); }

    private TextView label(String text, int size, int color) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(size);
        view.setTextColor(color);
        return view;
    }

    private EditText field(String hint, String value, boolean secret) {
        EditText view = new EditText(this);
        view.setHint(hint);
        view.setText(value);
        view.setSingleLine(true);
        view.setTextColor(TEXT);
        view.setHintTextColor(MUTED);
        view.setInputType(secret ? InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD
                : InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        view.setPadding(dp(12), dp(12), dp(12), dp(12));
        view.setBackgroundColor(PANEL);
        return view;
    }

    private LinearLayout stack() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(20), dp(28), dp(20), dp(20));
        root.setBackgroundColor(BACKGROUND);
        return root;
    }

    private void add(LinearLayout root, View view, int marginTop) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.topMargin = dp(marginTop);
        root.addView(view, params);
    }

    private Button button(String text, int color, Runnable action) {
        Button view = new Button(this);
        view.setText(text);
        view.setTextColor(TEXT);
        view.setBackgroundTintList(ColorStateList.valueOf(color));
        view.setOnClickListener(v -> action.run());
        return view;
    }

    private Button button(String text, Runnable action) {
        return button(text, BLUE, action);
    }

    private void showScrollable(LinearLayout root) {
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.addView(root);
        setContentView(scroll);
    }

    private void showMessage(String title, String message, boolean showSetupButton) {
        LinearLayout root = stack();
        add(root, label(title, 25, TEXT), 0);
        add(root, label(message, 16, MUTED), 20);
        if (showSetupButton) {
            add(root, button("Connection setup", SUBTLE_BTN, () -> showSetup(null)), 24);
        }
        showScrollable(root);
    }

    private void showConnecting(String message) {
        showMessage("Frame Control", message, true);
    }

    private void showReconnect(String headline, String detail, String host, String user) {
        ++generation;
        closeFrame();
        LinearLayout root = stack();
        add(root, label(headline, 25, TEXT), 0);
        add(root, label(detail, 15, ERROR), 16);
        add(root, label(ConnectionMessages.WAITING_GUIDANCE, 14, MUTED), 16);
        add(root, button("Try again", () -> {
            showConnecting("Connecting to " + host + "…");
            connect(host, true, user, null, true);
        }), 24);
        add(root, button("Connection setup", SUBTLE_BTN, () -> showSetup(null)), 12);
        showScrollable(root);
    }

    private void showSetup(String error) {
        ++generation;
        closeFrame();
        LinearLayout root = stack();
        add(root, label(ConnectionMessages.SETUP_TITLE, 25, TEXT), 0);
        add(root, label(ConnectionMessages.SETUP_SUBTITLE, 15, MUTED), 12);
        if (error != null) add(root, label(error, 15, ERROR), 18);
        String savedHost = getPreferences(MODE_PRIVATE).getString("host", FrameFinder.DEFAULT_HOST);
        String savedUser = getPreferences(MODE_PRIVATE).getString("user", "steamos");
        TextView searchStatus = label(ConnectionMessages.SETUP_SEARCHING, 15, MUTED);
        add(root, searchStatus, 18);
        hostField = field(ConnectionMessages.SETUP_HOST_HINT, savedHost, false);
        // The default filled in on a new install isn't the user's choice until they edit it.
        AtomicBoolean asked = new AtomicBoolean(getPreferences(MODE_PRIVATE).contains("host"));
        hostField.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
            @Override public void afterTextChanged(Editable s) { asked.set(true); }
        });
        userField = field("Frame user", savedUser, false);
        passwordField = field("Developer Mode password", "", true);
        add(root, hostField, 24);
        add(root, userField, 10);
        add(root, passwordField, 10);
        add(root, label(ConnectionMessages.SETUP_KEY_NOTE, 13, MUTED), 16);
        add(root, button("Connect", () -> {
            String host = hostField.getText().toString().trim();
            String user = userField.getText().toString().trim();
            String password = passwordField.getText().toString();
            passwordField.setText("");
            FrameAddress parsed = FrameAddress.parse(host, user);
            if (parsed == null) {
                showSetup("Enter a valid Frame address (for example frame.local, an IP, or a Tailscale name) and user.");
                return;
            }
            showConnecting(asked.get() ? "Connecting to " + parsed.displayAddress() + "…"
                    : ConnectionMessages.SEARCHING);
            connect(parsed.displayAddress(), asked.get(), parsed.user, password.isEmpty() ? null : password, false);
        }), 24);
        add(root, button("Or add this device's key yourself", SUBTLE_BTN, this::showPublicKey), 12);
        // A key can be saved without an address, when the login after it failed.
        if (getPreferences(MODE_PRIVATE).contains("host") || SshFrame.hasPins(this)) {
            add(root, button("Forget this Frame", SUBTLE_BTN, () -> {
                getPreferences(MODE_PRIVATE).edit().clear().apply();
                getSharedPreferences("frame-hosts", MODE_PRIVATE).edit().clear().apply();
                showSetup(null);
            }), 12);
        }
        showScrollable(root);
        lookForFrame(searchStatus);
    }

    /** Tells the setup screen whether Connect will find the Frame. */
    private void lookForFrame(TextView status) {
        final int mine = generation;
        setupSearch.execute(() -> {
            if (mine != generation) return;
            String savedHost = getPreferences(MODE_PRIVATE).getString("host", null);
            FrameAddress saved = savedHost == null ? null : FrameAddress.parse(savedHost, "steamos");
            boolean paired = SshFrame.isPinned(this, saved == null ? FrameFinder.DEFAULT_HOST : saved.hostKeyId());
            List<FrameFinder.Found> frames;
            try (PhoneNetwork network = new PhoneNetwork(this, () -> mine != generation)) {
                frames = FrameFinder.locate(network, saved == null ? FrameFinder.SSH_PORT : saved.port);
            }
            runOnUiThread(() -> {
                if (mine != generation) return;
                status.setText(ConnectionMessages.searchResult(frames, saved != null, paired));
                if (!frames.isEmpty()) status.setTextColor(TEXT);
            });
        });
    }

    private void showPublicKey() {
        worker.execute(() -> {
            try {
                String line = new SecureIdentity(this).publicLine();
                runOnUiThread(() -> {
                    TextView instructions = label(
                            "Add this exact line to ~/.ssh/authorized_keys on the Frame from a trusted computer. "
                                    + "Then leave the Developer Mode password blank and tap Connect.\n\n" + line,
                            14, TEXT);
                    instructions.setTextIsSelectable(true);
                    instructions.setPadding(dp(16), dp(12), dp(16), dp(12));
                    ScrollView scroll = new ScrollView(this);
                    scroll.addView(instructions);
                    new AlertDialog.Builder(this).setTitle("This device's public SSH key")
                            .setView(scroll)
                            .setPositiveButton("Copy key", (dialog, which) -> {
                                ClipboardManager clipboard = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                                clipboard.setPrimaryClip(ClipData.newPlainText("Frame Control public key", line));
                                showToast("Copied public SSH key");
                            })
                            .setNegativeButton("Done", null).show();
                });
            } catch (Exception error) {
                runOnUiThread(() -> new AlertDialog.Builder(this).setTitle("Couldn't create this device's key")
                        .setMessage(error.getMessage()).setPositiveButton("OK", null).show());
            }
        });
    }

    /** asked: the user typed or saved this address, rather than leaving the setup screen's default. */
    private void connect(String rawHost, boolean asked, String rawUser, String password, boolean autoReconnect) {
        FrameAddress address = FrameAddress.parse(rawHost, rawUser);
        if (address == null) {
            showSetup("Enter a valid Frame address and user.");
            return;
        }
        final int mine = ++generation;
        final String lastIp = getPreferences(MODE_PRIVATE).getString("lastIp", null);
        worker.execute(() -> {
            final SshFrame[] opened = new SshFrame[1];
            try {
                final String[] openedHost = new String[1];
                try (PhoneNetwork network = new PhoneNetwork(this, () -> mine != generation)) {
                    boolean paired = SshFrame.isPinned(this, address.hostKeyId());
                    FrameFinder.connect(address, asked || paired, lastIp, paired, network,
                            new FrameFinder.Session() {
                                @Override public void open(String host, int port, boolean requested) throws Exception {
                                    opened[0] = openAt(new FrameAddress(host, port, address.user),
                                            address, requested, asked, password);
                                    openedHost[0] = host;
                                }
                                @Override public FrameFinder.Found choose(List<FrameFinder.Found> frames) {
                                    return chooseFrame(frames, mine);
                                }
                                @Override public void searching() {
                                    runOnUiThread(() -> {
                                        if (mine == generation) showConnecting(ConnectionMessages.SEARCHING);
                                    });
                                }
                            });
                }
                final SshFrame next = opened[0];
                int port = next.start();
                runOnUiThread(() -> {
                    if (mine != generation) {
                        next.close();
                        return;
                    }
                    closeFrame();
                    frame = next;
                    localPort = port;
                    originPolicy = new OriginPolicy(port);
                    saves = new NativeSaves(this);
                    getPreferences(MODE_PRIVATE).edit()
                            .putString("host", address.displayAddress())
                            .putString("user", address.user)
                            .putString("lastIp", openedHost[0])
                            .apply();
                    showWeb(next.pageUrl(), mine);
                });
            } catch (Exception error) {
                if (opened[0] != null) opened[0].close();
                if (error instanceof FrameFinder.Cancelled) {
                    runOnUiThread(() -> { if (mine == generation) showSetup(null); });
                    return;
                }
                ConnectionMessages.FailureInfo info = ConnectionMessages.describeFailure(error, address.displayAddress());
                runOnUiThread(() -> {
                    if (mine != generation) return;
                    if (autoReconnect && !info.needsPairing) {
                        showReconnect(info.headline, info.detail, address.displayAddress(), address.user);
                    } else {
                        showSetup(info.detail);
                    }
                });
            }
        });
    }

    private SshFrame openAt(FrameAddress at, FrameAddress wanted, boolean requested, boolean asked, String password)
            throws Exception {
        // Only an address the user gave can be said not to have answered.
        SshFrame next = new SshFrame(this, at, wanted.hostKeyId(), requested, (host, fingerprint, otherAddress) ->
                approveHostKey(ConnectionMessages.approval(host, fingerprint,
                        otherAddress && asked ? wanted.displayAddress() : null)));
        try {
            if (password == null) next.connect(null);
            else next.pair(password);
            return next;
        } catch (Exception error) {
            next.close();
            if (next.hostChanged()) throw new FrameFinder.WrongFrame(error);
            if (!next.hostChecked()) throw new FrameFinder.Unreachable(error);
            throw error;
        }
    }

    private FrameFinder.Found chooseFrame(List<FrameFinder.Found> frames, int mine) {
        CountDownLatch decision = new CountDownLatch(1);
        AtomicInteger chosen = new AtomicInteger(-1);
        String[] names = new String[frames.size()];
        for (int i = 0; i < names.length; i++) names[i] = ConnectionMessages.frameLabel(frames.get(i));
        runOnUiThread(() -> {
            if (mine != generation) { decision.countDown(); return; }
            new AlertDialog.Builder(this).setTitle("Which Frame is yours?")
                    .setItems(names, (dialog, which) -> { chosen.set(which); decision.countDown(); })
                    .setNegativeButton("Cancel", (dialog, which) -> decision.countDown())
                    .setOnCancelListener(dialog -> decision.countDown()).show();
        });
        try {
            return decision.await(120, TimeUnit.SECONDS) && chosen.get() >= 0 ? frames.get(chosen.get()) : null;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return null;
        }
    }

    private boolean approveHostKey(String message) {
        CountDownLatch decision = new CountDownLatch(1);
        AtomicBoolean accepted = new AtomicBoolean(false);
        runOnUiThread(() -> new AlertDialog.Builder(this).setTitle("Confirm your Frame")
                .setMessage(message)
                .setPositiveButton("Trust this key", (dialog, which) -> { accepted.set(true); decision.countDown(); })
                .setNegativeButton("Cancel", (dialog, which) -> decision.countDown())
                .setOnCancelListener(dialog -> decision.countDown()).show());
        try {
            return decision.await(120, TimeUnit.SECONDS) && accepted.get();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void showWeb(String url, int sessionGeneration) {
        OriginPolicy policy = originPolicy;
        web = new WebView(this);
        web.setBackgroundColor(BACKGROUND);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setMediaPlaybackRequiresUserGesture(false);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(true);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                OriginPolicy.Decision decision = policy.decideNavigation(uri.toString());
                if (decision == OriginPolicy.Decision.STAY || decision == OriginPolicy.Decision.LOCAL_BLOB) {
                    return false;
                }
                if (decision == OriginPolicy.Decision.EXTERNAL) {
                    openBrowserUri(uri);
                }
                return true;
            }

            @Override public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request == null || !request.isForMainFrame() || sessionGeneration != generation) return;
                String host = getPreferences(MODE_PRIVATE).getString("host", "frame.local");
                String user = getPreferences(MODE_PRIVATE).getString("user", "steamos");
                showReconnect(ConnectionMessages.WAITING_TITLE, ConnectionMessages.WEB_RECONNECT_ERROR, host, user);
            }

            @Override public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                if (sessionGeneration != generation) return true;
                String host = getPreferences(MODE_PRIVATE).getString("host", "frame.local");
                String user = getPreferences(MODE_PRIVATE).getString("user", "steamos");
                showReconnect("Reload Frame Control", ConnectionMessages.WEB_CRASH_RECOVERY, host, user);
                return true;
            }
        });
        web.setDownloadListener((downloadUrl, userAgent, contentDisposition, mimeType, contentLength) -> {
            if (sessionGeneration != generation || originPolicy == null) return;
            OriginPolicy.Decision decision = originPolicy.decideDownload(downloadUrl);
            if (decision == OriginPolicy.Decision.LOCAL_BLOB) {
                String guessed = URLUtil.guessFileName(downloadUrl, contentDisposition, mimeType);
                String safeMime = mimeType == null ? "" : mimeType;
                if (web != null) {
                    web.evaluateJavascript(
                            "window.__frameDownloadBlob && window.__frameDownloadBlob("
                                    + JSONObject.quote(downloadUrl) + ","
                                    + JSONObject.quote(guessed) + ","
                                    + JSONObject.quote(safeMime) + ").catch(e => {"
                                    + "if (window.toast) window.toast('Download failed: ' + e.message, true); "
                                    + "else alert('Download failed: ' + e.message);})",
                            null);
                }
            } else if (decision == OriginPolicy.Decision.STAY) {
                String dispName = DownloadPolicy.parseContentDispositionFileName(contentDisposition);
                String suggested = dispName != null ? dispName : URLUtil.guessFileName(downloadUrl, contentDisposition, mimeType);
                startTunnelDownload(downloadUrl, suggested, mimeType, sessionGeneration, null);
            } else if (decision == OriginPolicy.Decision.EXTERNAL) {
                openBrowserUri(Uri.parse(downloadUrl));
            } else {
                showToast("Blocked unsafe download origin");
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                cancelPendingFileChooser();
                fileCallback = callback;
                filePickerGeneration = sessionGeneration;
                fileAcceptTokens = FilePickerPolicy.normalizeAcceptTokens(params == null ? null : params.getAcceptTypes());
                boolean allowMultiple = params != null && params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE;
                if (allowMultiple) {
                    showMultiOrFolderChooser(sessionGeneration);
                } else {
                    launchDocumentPicker(false);
                }
                return true;
            }

            @Override public boolean onJsAlert(WebView view, String url, String message, JsResult result) {
                new AlertDialog.Builder(MainActivity.this).setMessage(message)
                        .setPositiveButton("OK", (d, w) -> result.confirm())
                        .setOnCancelListener(d -> result.confirm()).show();
                return true;
            }

            @Override public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
                new AlertDialog.Builder(MainActivity.this).setMessage(message)
                        .setPositiveButton("OK", (d, w) -> result.confirm())
                        .setNegativeButton("Cancel", (d, w) -> result.cancel())
                        .setOnCancelListener(d -> result.cancel()).show();
                return true;
            }
        });
        String allowed = policy.origin();
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)
                || !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            showMessage("Frame Control",
                    "Android System WebView needs an update before Frame Control can open securely.", false);
            return;
        }
        WebViewCompat.addWebMessageListener(web, "FrameNative", Collections.singleton(allowed),
                (view, message, sourceOrigin, isMainFrame, replyProxy) -> {
                    if (sessionGeneration != generation) return;
                    if (!policy.isBridgeOriginAllowed(isMainFrame, sourceOrigin.getScheme(),
                            sourceOrigin.getHost(), sourceOrigin.getPort())) {
                        return;
                    }
                    handleBridge(message, sessionGeneration);
                });
        WebViewCompat.addDocumentStartJavaScript(web, loadBridgeScript(), Collections.singleton(allowed));
        setContentView(web);
        web.loadUrl(url);
    }

    private void showMultiOrFolderChooser(int sessionGeneration) {
        AtomicBoolean picked = new AtomicBoolean(false);
        new AlertDialog.Builder(this)
                .setTitle("Send to your Frame")
                .setItems(new CharSequence[]{"Choose files", "Choose folder"}, (dialog, which) -> {
                    picked.set(true);
                    if (sessionGeneration != generation) {
                        cancelPendingFileChooser();
                        return;
                    }
                    if (which == 0) {
                        launchDocumentPicker(true);
                    } else {
                        launchFolderPicker();
                    }
                })
                .setNegativeButton("Cancel", (dialog, which) -> cancelPendingFileChooser())
                .setOnCancelListener(dialog -> {
                    if (!picked.get()) cancelPendingFileChooser();
                })
                .show();
    }

    private void launchDocumentPicker(boolean allowMultiple) {
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("*/*");
        String[] mimes = FilePickerPolicy.resolveSafMimeTypes(fileAcceptTokens);
        if (mimes.length == 1) {
            intent.setType(mimes[0]);
        } else if (mimes.length > 1) {
            intent.putExtra(Intent.EXTRA_MIME_TYPES, mimes);
        }
        if (allowMultiple) {
            intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        }
        try {
            startActivityForResult(intent, PICK_FILE);
        } catch (Exception e) {
            cancelPendingFileChooser();
            showToast("Couldn't open Android file picker");
        }
    }

    private void launchFolderPicker() {
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE);
        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        try {
            startActivityForResult(intent, PICK_FOLDER);
        } catch (Exception e) {
            cancelPendingFileChooser();
            showToast("Couldn't open Android folder picker");
        }
    }

    private void cancelPendingFileChooser() {
        if (fileCallback != null) {
            ValueCallback<Uri[]> cb = fileCallback;
            fileCallback = null;
            fileAcceptTokens = Collections.emptyList();
            cb.onReceiveValue(null);
        }
    }

    private void startTunnelDownload(
            String downloadUrl,
            String suggestedName,
            String mimeType,
            int sessionGeneration,
            Uri safDestinationUri) {
        SshFrame activeFrame = frame;
        OriginPolicy policy = originPolicy;
        NativeSaves activeSaves = saves;
        if (activeFrame == null || policy == null || activeSaves == null) return;
        String key = activeFrame.sessionKey();
        showToast("Downloading " + DownloadPolicy.safeFileName(suggestedName, mimeType) + "…");
        downloadWorker.execute(() -> {
            try {
                TunnelDownloader.Result result = TunnelDownloader.download(
                        downloadUrl,
                        suggestedName,
                        mimeType,
                        policy,
                        key,
                        () -> sessionGeneration == generation,
                        (safeName, resolvedMime, contentLength) -> {
                            if (safDestinationUri != null) {
                                return activeSaves.openDocumentTransfer(safDestinationUri, contentLength);
                            }
                            return activeSaves.openDownloadTransfer(safeName, resolvedMime, contentLength);
                        });
                runOnUiThread(() -> {
                    String where = safDestinationUri != null ? "selected folder" : NativeSaves.DOWNLOADS_LOCATION;
                    showToast("Saved " + result.fileName + " to " + where);
                });
            } catch (Exception error) {
                if (safDestinationUri == null && sessionGeneration == generation
                        && error.getMessage() != null && error.getMessage().contains("Downloads/Frame Control")) {
                    // Fall back to SAF ACTION_CREATE_DOCUMENT if MediaStore Downloads was unavailable.
                    runOnUiThread(() -> launchSafDownloadFallback(downloadUrl, suggestedName, mimeType, sessionGeneration));
                } else {
                    runOnUiThread(() -> showToast("Download failed: " + error.getMessage()));
                }
            }
        });
    }

    private void launchSafDownloadFallback(String url, String suggestedName, String mimeType, int sessionGeneration) {
        if (sessionGeneration != generation) return;
        String mime = DownloadPolicy.inferMimeType(suggestedName, mimeType);
        String safeName = DownloadPolicy.safeFileName(suggestedName, mime);
        pendingSafDownload = new PendingSafDownload(url, safeName, mime, sessionGeneration);
        Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType(mime);
        intent.putExtra(Intent.EXTRA_TITLE, safeName);
        try {
            startActivityForResult(intent, CREATE_DOWNLOAD_DOC);
        } catch (Exception e) {
            pendingSafDownload = null;
            showToast("Download failed: couldn't choose save location");
        }
    }

    private String loadBridgeScript() {
        try (InputStream in = getResources().openRawResource(R.raw.android_bridge);
             ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception e) {
            throw new IllegalStateException("Missing Android bridge script", e);
        }
    }

    private void handleBridge(WebMessageCompat message, int sessionGeneration) {
        int id = -1;
        try {
            JSONObject request = new JSONObject(message.getData());
            id = request.getInt("id");
            String name = request.getString("name");
            Object arg = request.opt("arg");
            switch (name) {
                case "preferencesRead": {
                    JSONObject values = new JSONObject();
                    for (String key : new String[]{"mvSeparate", "padUsed"}) {
                        String value = getPreferences(MODE_PRIVATE).getString("pref." + key, null);
                        if ("0".equals(value) || "1".equals(value)) values.put(key, value);
                    }
                    reply(id, sessionGeneration, true, values);
                    break;
                }
                case "preferencesWrite": {
                    JSONObject values = (JSONObject) arg;
                    String key = values.getString("key"), value = values.getString("value");
                    if (!("mvSeparate".equals(key) || "padUsed".equals(key)) || !("0".equals(value) || "1".equals(value)))
                        throw new IllegalArgumentException("Invalid preference");
                    getPreferences(MODE_PRIVATE).edit().putString("pref." + key, value).apply();
                    reply(id, sessionGeneration, true, true);
                    break;
                }
                case "readClipboard": {
                    ClipboardManager clipboard = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                    ClipData clip = clipboard.getPrimaryClip();
                    reply(id, sessionGeneration, true,
                            clip == null || clip.getItemCount() == 0 ? "" : String.valueOf(clip.getItemAt(0).coerceToText(this)));
                    break;
                }
                case "writeClipboard": {
                    ClipboardManager clipboard = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                    clipboard.setPrimaryClip(ClipData.newPlainText("Frame Control", String.valueOf(arg)));
                    reply(id, sessionGeneration, true, true);
                    break;
                }
                case "setUpConnection": {
                    reply(id, sessionGeneration, true, JSONObject.NULL);
                    showSetup(null);
                    break;
                }
                case "open": {
                    reply(id, sessionGeneration, true, openExternal(String.valueOf(arg)));
                    break;
                }
                case "saveImages": {
                    final int callId = id;
                    final JSONArray images = (JSONArray) arg;
                    final NativeSaves activeSaves = saves;
                    saveWorker.execute(() -> {
                        try {
                            if (activeSaves == null || sessionGeneration != generation) {
                                throw new IllegalStateException("Session closed");
                            }
                            reply(callId, sessionGeneration, true, activeSaves.saveImagesBatch(images));
                        } catch (Exception err) {
                            reply(callId, sessionGeneration, false, err.getMessage());
                        }
                    });
                    break;
                }
                case "startSave": {
                    final int callId = id;
                    final JSONObject params = (JSONObject) arg;
                    final NativeSaves activeSaves = saves;
                    saveWorker.execute(() -> {
                        try {
                            if (activeSaves == null || sessionGeneration != generation) {
                                throw new IllegalStateException("Session closed");
                            }
                            NativeSaves.StartedSave started = activeSaves.beginBridgeSave(
                                    params.optString("name", ""),
                                    params.optString("mime", "application/octet-stream"),
                                    params.optBoolean("image", false),
                                    params.optLong("size", -1L),
                                    params.optString("head", ""));
                            reply(callId, sessionGeneration, true, new JSONObject()
                                    .put("token", started.token)
                                    .put("fileName", started.fileName)
                                    .put("location", started.location));
                        } catch (Exception err) {
                            reply(callId, sessionGeneration, false, err.getMessage());
                        }
                    });
                    break;
                }
                case "saveChunk": {
                    final int callId = id;
                    final JSONObject params = (JSONObject) arg;
                    final NativeSaves activeSaves = saves;
                    saveWorker.execute(() -> {
                        try {
                            if (activeSaves == null || sessionGeneration != generation) {
                                throw new IllegalStateException("Session closed");
                            }
                            activeSaves.appendChunk(
                                    params.getString("token"),
                                    params.getLong("offset"),
                                    params.getString("data"));
                            reply(callId, sessionGeneration, true, true);
                        } catch (Exception err) {
                            reply(callId, sessionGeneration, false, err.getMessage());
                        }
                    });
                    break;
                }
                case "finishSave": {
                    final int callId = id;
                    final JSONObject params = (JSONObject) arg;
                    final NativeSaves activeSaves = saves;
                    saveWorker.execute(() -> {
                        try {
                            if (activeSaves == null || sessionGeneration != generation) {
                                throw new IllegalStateException("Session closed");
                            }
                            NativeSaves.FinishedSave finished = activeSaves.finishSave(params.getString("token"));
                            reply(callId, sessionGeneration, true, new JSONObject()
                                    .put("fileName", finished.fileName)
                                    .put("location", finished.location));
                        } catch (Exception err) {
                            reply(callId, sessionGeneration, false, err.getMessage());
                        }
                    });
                    break;
                }
                case "abortSave": {
                    final int callId = id;
                    final JSONObject params = (JSONObject) arg;
                    final NativeSaves activeSaves = saves;
                    saveWorker.execute(() -> {
                        if (activeSaves != null) activeSaves.abortSave(params.optString("token", ""));
                        reply(callId, sessionGeneration, true, true);
                    });
                    break;
                }
                case "notify": {
                    reply(id, sessionGeneration, true, notifyLocal((JSONObject) arg));
                    break;
                }
                default:
                    throw new IllegalArgumentException("Unknown Android bridge action");
            }
        } catch (Exception error) {
            if (id > 0) reply(id, sessionGeneration, false, error.getMessage());
        }
    }

    private void reply(int id, int sessionGeneration, boolean ok, Object value) {
        String json;
        if (value == null || value == JSONObject.NULL) json = "null";
        else if (value instanceof JSONObject || value instanceof JSONArray || value instanceof Number || value instanceof Boolean)
            json = value.toString();
        else json = JSONObject.quote(String.valueOf(value));
        String js = "window.__frameReply(" + id + "," + ok + "," + JSONObject.quote(json) + ")";
        runOnUiThread(() -> {
            if (sessionGeneration == generation && web != null) {
                web.evaluateJavascript(js, null);
            }
        });
    }

    private JSONObject openExternal(String what) throws Exception {
        String savedHost = getPreferences(MODE_PRIVATE).getString("host", "frame.local");
        String savedUser = getPreferences(MODE_PRIVATE).getString("user", "steamos");
        // Other apps may not be able to look up the name either, so hand them the address in use.
        FrameAddress addr = frame != null ? frame.address() : FrameAddress.parse(savedHost, savedUser);
        String target;
        switch (what) {
            case "steamlink":
                target = "steamlink://";
                break;
            case "rdp":
                target = "rdp://";
                break;
            case "terminal":
                if (addr == null) throw new IllegalStateException("Not paired with a Frame");
                target = "ssh://" + addr.uriAuthority();
                break;
            case "sftp":
                if (addr == null) throw new IllegalStateException("Not paired with a Frame");
                target = "sftp://" + addr.uriAuthority();
                break;
            default:
                throw new IllegalArgumentException("Frame Control cannot open " + what + " on Android");
        }
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(target)));
        } catch (ActivityNotFoundException e) {
            throw new IllegalStateException(ConnectionMessages.openExternalMissingHint(what));
        }
        return new JSONObject().put("message", "Opening " + what);
    }

    private void openBrowserUri(Uri uri) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (Exception ignored) {
            new AlertDialog.Builder(MainActivity.this)
                    .setMessage("No app on this Android device can open " + uri)
                    .setPositiveButton("OK", null).show();
        }
    }

    private boolean notifyLocal(JSONObject arg) throws Exception {
        String text = arg.getString("message");
        if (text.isEmpty() || text.length() > 500) throw new IllegalArgumentException("Invalid notification");
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            if (arg.optBoolean("request")) {
                requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 72);
                throw new IllegalStateException("Allow notifications, then tap Enable / test notifications again.");
            }
            throw new IllegalStateException(ConnectionMessages.NOTIFICATION_DENIED);
        }
        NotificationManager manager = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        manager.createNotificationChannel(new NotificationChannel(NOTIFICATIONS, "Frame Control reminders", NotificationManager.IMPORTANCE_DEFAULT));
        android.app.Notification notification = new android.app.Notification.Builder(this, NOTIFICATIONS)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle("Frame Control")
                .setContentText(text)
                .setAutoCancel(true).build();
        manager.notify((int) System.currentTimeMillis(), notification);
        return true;
    }

    @Override protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == PICK_FILE && fileCallback != null) {
            ValueCallback<Uri[]> callback = fileCallback;
            int pickerGen = filePickerGeneration;
            fileCallback = null;
            fileAcceptTokens = Collections.emptyList();
            if (resultCode != RESULT_OK || data == null || pickerGen != generation) {
                callback.onReceiveValue(null);
                return;
            }
            List<Uri> picked = new ArrayList<>();
            ClipData clip = data.getClipData();
            if (clip != null) {
                for (int i = 0; i < clip.getItemCount(); i++) {
                    Uri item = clip.getItemAt(i).getUri();
                    if (item != null) picked.add(item);
                }
            }
            if (data.getData() != null) {
                picked.add(data.getData());
            }
            List<Uri> unique = FilePickerPolicy.deduplicate(picked);
            callback.onReceiveValue(unique.isEmpty() ? null : unique.toArray(new Uri[0]));
        } else if (requestCode == PICK_FOLDER && fileCallback != null) {
            ValueCallback<Uri[]> callback = fileCallback;
            List<String> accept = fileAcceptTokens;
            int pickerGen = filePickerGeneration;
            fileCallback = null;
            fileAcceptTokens = Collections.emptyList();
            Uri treeUri = (resultCode == RESULT_OK && data != null) ? data.getData() : null;
            if (treeUri == null || pickerGen != generation) {
                callback.onReceiveValue(null);
                return;
            }
            worker.execute(() -> {
                FilePickerPolicy.TreeResult result;
                try {
                    String rootDocId = DocumentsContract.getTreeDocumentId(treeUri);
                    result = FilePickerPolicy.collectTreeEntries(rootDocId, accept, docId -> listTreeChildren(treeUri, docId));
                } catch (Exception e) {
                    runOnUiThread(() -> {
                        callback.onReceiveValue(null);
                        showToast("Couldn't read the selected folder");
                    });
                    return;
                }
                List<Uri> uris = new ArrayList<>(result.documentIds.size());
                for (String docId : result.documentIds) {
                    uris.add(DocumentsContract.buildDocumentUriUsingTree(treeUri, docId));
                }
                runOnUiThread(() -> {
                    if (pickerGen != generation) {
                        callback.onReceiveValue(null);
                        return;
                    }
                    if (uris.isEmpty()) {
                        callback.onReceiveValue(null);
                        showToast("No matching files found in the selected folder");
                        return;
                    }
                    if (result.truncated) {
                        showToast("Selected the first " + uris.size() + " files from the folder");
                    }
                    callback.onReceiveValue(uris.toArray(new Uri[0]));
                });
            });
        } else if (requestCode == CREATE_DOWNLOAD_DOC) {
            PendingSafDownload pending = pendingSafDownload;
            pendingSafDownload = null;
            Uri dest = (resultCode == RESULT_OK && data != null) ? data.getData() : null;
            if (pending == null || dest == null || pending.generation != generation) {
                if (pending != null) showToast("Download cancelled");
                return;
            }
            startTunnelDownload(pending.url, pending.fileName, pending.mimeType, pending.generation, dest);
        }
    }

    private List<FilePickerPolicy.TreeNode> listTreeChildren(Uri treeUri, String parentDocId) {
        Uri childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, parentDocId);
        String[] projection = new String[]{
                DocumentsContract.Document.COLUMN_DOCUMENT_ID,
                DocumentsContract.Document.COLUMN_DISPLAY_NAME,
                DocumentsContract.Document.COLUMN_MIME_TYPE,
                DocumentsContract.Document.COLUMN_SIZE
        };
        List<FilePickerPolicy.TreeNode> nodes = new ArrayList<>();
        try (Cursor cursor = getContentResolver().query(childrenUri, projection, null, null, null)) {
            if (cursor == null) return nodes;
            while (cursor.moveToNext()) {
                String id = cursor.getString(0);
                String name = cursor.getString(1);
                String mime = cursor.getString(2);
                long size = cursor.isNull(3) ? -1L : cursor.getLong(3);
                boolean isDir = DocumentsContract.Document.MIME_TYPE_DIR.equals(mime);
                nodes.add(new FilePickerPolicy.TreeNode(id, name, mime, isDir, size));
            }
        } catch (Exception ignored) {
            // Skip unreadable subtrees and continue collecting accessible files.
        }
        return nodes;
    }

    private void showToast(String message) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
    }

    private void handleBackNavigation() {
        if (web != null && web.canGoBack()) web.goBack();
        else if (web != null) showSetup(null);
        else finish();
    }

    @SuppressLint("GestureBackNavigation")
    @Override public void onBackPressed() {
        handleBackNavigation();
    }

    private void closeFrame() {
        cancelPendingFileChooser();
        pendingSafDownload = null;
        if (saves != null) {
            saves.close();
            saves = null;
        }
        if (web != null) {
            web.destroy();
            web = null;
        }
        if (frame != null) {
            SshFrame old = frame;
            frame = null;
            old.close();
        }
        originPolicy = null;
        localPort = 0;
    }

    @Override protected void onDestroy() {
        if (Build.VERSION.SDK_INT >= 33 && backCallback != null) {
            getOnBackInvokedDispatcher().unregisterOnBackInvokedCallback(backCallback);
            backCallback = null;
        }
        ++generation;
        closeFrame();
        worker.shutdownNow();
        setupSearch.shutdownNow();
        saveWorker.shutdownNow();
        downloadWorker.shutdownNow();
        super.onDestroy();
    }
}
