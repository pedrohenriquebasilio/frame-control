# Frame Control for Android phones

The public Android beta is distributed as a signed APK on the
[GitHub releases page](https://github.com/saphid/frame-control/releases). It
uses package `com.saphid.framecontrol`. To update a GitHub beta in place,
install a newer APK signed with the same release certificate. Check it with
`apksigner verify --print-certs <apk>`. The certificate SHA-256 is
`fcbb522407ab07bdec84e8ae1d7cf63d7e10360637a0afb509843c7aadf82be2`.

The Android app is a phone shell for the same Frame-hosted web page as the iOS
and desktop apps. Its build packs `ui/` and the headset helpers with
`ios/scripts/make_frame_bundle.py`. After pairing, it copies that archive to
`~/.cache/frame-control/<bundle hash>` on the Frame, starts `ui/server.py` there,
and shows it through an SSH tunnel bound to the phone's 127.0.0.1. Games,
Steam search, filters, details, and trailers therefore use the shared page.

## Build and test

Install JDK 17 and the Android 16 SDK (API 36), then run from the repository
root:

```sh
android/gradlew -p android assembleDebug testDebugUnitTest
```

The build downloads the pinned KDE Connect payloads if they are not cached,
then packs the same Frame bundle as iOS. The debug APK is at
`android/app/build/outputs/apk/debug/app-debug.apk`. The
`android-checks.yml` workflow builds it, runs `testDebugUnitTest`, and retains
the debug and instrumented test APKs as artifacts.

On first use, enter the Frame's address (`frame.local`, IP address, or Tailscale
name, with optional `:port`), `steamos` user, and Developer Mode password.
Confirm its SSH host-key SHA-256 fingerprint against a trusted view of the
Frame. The password is used once to add this Android device's public key to
`~/.ssh/authorized_keys` and is not saved. Future sessions use a per-install
RSA 3072 key; its private bytes are encrypted with Android Keystore AES-GCM.
If a trusted computer already reaches the Frame over SSH, tap **Or add this
device's key yourself**, copy the displayed public key into that same file,
then leave the password blank and tap **Connect**. The private key never leaves
this device.
The app refuses a changed host key until the pairing is explicitly forgotten.
Android backup is disabled for this app. The WebView bridge accepts only
main-frame messages from the current loopback tunnel origin. Cleartext HTTP
is permitted only for 127.0.0.1; SSH protects traffic to the Frame.

The app supports the shared page, single-file, multi-file, and folder uploads
via Android Storage Access Framework (`ACTION_OPEN_DOCUMENT` and
`ACTION_OPEN_DOCUMENT_TREE`), clipboard, image saving to
`Pictures/Frame Control`, non-image downloads (reports, logs, clips, APKs,
backups, and archives) to `Downloads/Frame Control` (with SAF fallback),
Android-specific reconnect and setup guidance, local notifications, and opening
companion apps. It requires Android 10 or later and a System WebView with
document-start scripts and origin-scoped message listeners. The app
finds the Frame's IP address through Android's DNS-SD browser, with a scan of
the local network as the last resort, so `frame.local` doesn't need to resolve;
see [how the apps find the Frame](../docs/finding-the-frame.md). Install links and desktop-only integrations are not exposed by
the Android bridge.

## Google Play internal beta

To keep updates compatible across GitHub and Play, import the existing GitHub
release key into Play App Signing during the first release. Verify the app
signing certificate against the fingerprint above. Choosing a different app
signing key means users must uninstall before switching channels and pair
their phone again. Keep the Play upload key separate.

An existing Play Console app and publisher service account are required.
Configure these GitHub Actions secrets on this repository:

| Secret | Value |
| --- | --- |
| `ANDROID_KEYSTORE_BASE64` | Base64 of the Play upload `.jks` keystore |
| `ANDROID_KEYSTORE_PASSWORD` | Keystore password |
| `ANDROID_KEY_ALIAS` | Upload-key alias |
| `ANDROID_KEY_PASSWORD` | Upload-key password |
| `ANDROID_PLAY_SERVICE_ACCOUNT_JSON` | Service-account JSON with app access to view app information and release to testing tracks |

The upload key (PKCS12, alias `framecontrol-upload`, certificate SHA-256
`D2:FD:09:6B:…:34:AF`) is backed up in 1Password, Agents vault, item
"Frame Control Play upload key". It is not the certificate that signs the
GitHub-release APKs.

Run `Android internal beta` (`android-beta.yml`) manually with the existing
Play package name, a new integer version code, and a version name. It builds
a signed AAB, retains it as a workflow artifact, then uploads that exact AAB
to the app's `internal` track through the Android Publisher API. Set
`play_upload` to false to build only the artifact. Play needs that for an
app's first bundle, which must be uploaded by hand in Play Console before the
service account can publish. Version codes 1 and 2 were used by GitHub APKs,
and 3 by the first Play bundle. No release credentials are stored in this
checkout. This workflow cannot create a new Play Console app listing.
