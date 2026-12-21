# Flat-to-VR mods and Beat Saber songs

Open **Games → Owned**, choose a game and open **VR mod** or, for an
installed copy of Beat Saber, **Custom songs**. The build shown belongs to
the Frame. A streaming PC can have a different build.

- **UEVR** has installed, launched and uninstalled on a real Frame with
  Gravitas ([September test](evidence/mods-2026-09-29.md)). Head tracking,
  image quality and controls remain unverified.
- **Beat Saber** build **27062452** passed local song import and removal on
  Frame. [Playback still needs a test](#beat-saber-songs-first).
- **Portal 2** has a [PC streaming reference](#portal-2-on-a-streaming-pc).
  Frame Control makes no local mod changes for it.

[Issue #26](https://github.com/saphid/frame-control/issues/26) remains open.

The mod manager must be Frame Control's own implementation. Mods and songs
are permitted third-party content; BSManager, ModsBeforeFriday, MO2 and other
managers must not be dependencies. Steam, Proton and SteamVR remain platform
dependencies. No game purchases, entitlement bypasses, withdrawn builds or
unofficial mod mirrors are part of this work.

## Per-game support

The original checks ran on 2026-09-28 and 2026-09-29 on SteamOS **0.4.1**, BUILD_ID
**20260925.6191901**, aarch64, with **Proton 11.0-2c ARM64** and SteamVR **2.18.1**. “Verified” describes only
the observation stated, not a promise that the game is playable. “Documented”
means an upstream source describes it; “inferred” means it still needs a test.

| Game / build | Mod or content | Evidence and support status | Next check |
|---|---|---|---|
| Half-Life 2: VR Mod – Episode One, Steam 2177750, build 25413453 | Official Steam community mod, shared base depot 658920 build 25413418 | **Verified: startup only.** Already installed; launched through Proton ARM64. The stereo headset capture showed its first-time setup, and SteamVR loaded `bindings_frame.json`. Gameplay, controller interaction, fresh installation and removal are unverified. | Complete first-time setup and play a level before offering a tested install shortcut. |
| Gravitas, Steam 1067310, Windows, Unreal Engine 4. Build 4226881 observed 2026-12-21 | UEVR 1.05, from Frame Control | **Verified 2026-09-29: installs, injects, SteamVR receives frames, removes cleanly.** Twelve cold **Play in VR** runs (33–35 s each), and the full cycle from the app's UI, all loaded `UEVRBackend.dll` into the game, with UEVR logging `Hooked DirectX 11` and `Requested runtime: openvr_api.dll`. SteamVR's compositor counted frame submits for `steam.app.1067310`. Remove restored the prefix to its pre-install file listing. **Not seen:** the stereo image, head tracking and controls (headset unworn). | Wear the headset: check the image, tracking, UEVR's in-headset menu and controller input. |
| Beat Saber, Steam 620980, Windows x64 build 27062452 | One local Standard map | **Verified 2026-12-21** on SteamOS build 20261103.6153824. Import, duplicate refusal and removal passed. | Check discovery and playback in the headset. |
| Portal 2, Steam 620 | BurntToast33 v0.2.1-preview | **Documented** for Windows on a PC. No verified numeric build match or local Frame support. | Check the exact PC build, startup, aiming and controls before recommending it. |
| Beat Saber, claimed native ARM64 build | Custom songs / native mods | **Inferred: unverified.** The research mentions this build but supplies no verified official distributable or tested layout. CPU architecture alone does not identify Android versus Linux, the game version or the mod ABI. | Establish official provenance, ownership, binary type and version before touching files. Do not apply Quest patches to an unidentified build. |
| Beat Saber, Alex's Quest 2 copy | Custom songs / Android mods | **Documented: owner-reported copy on Quest 2.** Not reachable on 2026-09-29 (no device on `adb` from the Mac). No APK, version or installed mods inspected; no Frame playback verified. A Quest copy is a Meta store purchase; copying it to another headset would need its entitlement check to pass there, which this work won't work around. This does not establish ownership of the Steam build. | When the Quest is available, inspect the owned copy's version and supported transfer path, then test Lepton/OpenXR compatibility without bypassing entitlement checks. |
| Hogwarts Legacy, Steam 990080 | R.E.A.L. | **Verified: listed in this Frame's owned library, not installed.** Official release access and redistribution permission were not established; the referenced author Patreon page returned HTTP 403. No archive downloaded or game tested. | Obtain a current free release from the author and confirm its terms before any test. A news report saying “free” is not a redistribution grant. |
| Horizon Zero Dawn, Steam 1151640; Horizon Forbidden West, Steam 2420110 | R.E.A.L. | **Verified: both listed as owned, neither installed.** Same source/permission blocker as above; runtime support is unverified. | Check each game's supported version against an accessible official release. |
| Half-Life 2 VR / other OpenVR games | OpenComposite, per-game replacement | **Documented:** forwards OpenVR calls to OpenXR. **Inferred: Frame compatibility unknown.** Not installed or tested. HL2 VR reached setup with the shipped OpenVR path already. | Test a specific game and replacement DLL only if needed; preserve its original DLL. Never switch the shared headset's runtime globally. |
| Doom / Quake / Half-Life Team Beef ports | Author's VR ports plus separately owned or free game data | **Inferred: untested.** Android ARM64 support does not establish OpenXR extension or controller compatibility on Lepton. | Choose an official release and legally usable data set, then test that exact port. |
| Skyrim VR, Steam 611670 | SKSEVR / HIGGS / PLANCK stack | **Verified: Skyrim VR is absent from this library.** Owning flat Skyrim or Special Edition is not the VR game's entitlement. Runtime and mod support are unverified. | An already-owned VR copy and version-matched official mod releases are required. |

The test records ([2026-09-28](evidence/mods-2026-09-28.md),
[2026-09-29](evidence/mods-2026-09-29.md)) distinguish process startup,
visible output, injection and failures.

## UEVR from Frame Control

![The VR mod dialog while UEVR runs in Gravitas](img/uevr-dialog.png)

**Games → Owned → an installed game → VR mod.** The dialog says whether the game
can take UEVR, then offers **Install UEVR**, **▶ Play in VR** and **Remove
UEVR**. The server sends [the helper](../ui/frame_mods.py) over SSH.
Use `POST /api/mods` with `action` and `appid`. Read `status` first and pass
its exact `build` string back for `install`, `start`, `import-song` and
`remove-song`. UEVR `uninstall` uses its receipt so a game update cannot
strand the installation.

- **Which games.** Unreal Engine games, recognised by their
  `…/Binaries/Win64/*-Win64-Shipping.exe` (inferred as the general rule; checked
  with Gravitas, and HL2 VR is correctly refused). The game needs a Proton
  prefix, so it must have been played once.
- **Install.** Downloads praydog's [UEVR 1.05 release](https://github.com/praydog/UEVR/releases/tag/1.05)
  and python.org's [Windows x64 embeddable Python 3.14.7](https://www.python.org/downloads/release/python-3147/).
  Each is checked against a pinned SHA-256; Python's comes from python.org's
  release-file API. Archives are unpacked into a staging folder, rejecting
  entries that escape it, symlinks and oversized contents, then moved into
  `<prefix>/drive_c/frame-control/` (about 47 MB). Nothing goes into the
  game's own folder. Frame Control checks Steam ownership and the Windows
  x64 executable. A receipt in `~/.local/share/frame-control/mods/` records
  the game build, executable, prefix, source URLs, licence links, versions,
  download digests and hashes of installed files. Only one mod action runs
  at a time. Quit before installing or removing.
- **Play in VR.** Requires the original installed build, executable, prefix,
  pinned UEVR version and matching managed files. Matching a receipt only
  confirms that this is the installation you selected. Other Unreal games
  remain experimental. After an update, remove and reassess before
  reinstalling. Frame Control launches the game through Steam if needed and
  waits for its window. It then runs a short script under that Python, with
  the game's Proton, prefix and Wine settings read from the game process, so
  both share one Wine session. The script repeats what UEVR's own injector does
  when you press Inject with OpenVR chosen: load `UEVRPluginNullifier.dll` and
  call its `nullify`, load `openvr_api.dll`, set `Frontend_RequestedRuntime` in
  UEVR's per-game `config.txt`, then load `UEVRBackend.dll`. Each load is a
  `LoadLibraryW` remote thread, as in the frontend's `Injector.cs`. `start`
  then checks that `UEVRBackend.dll` is mapped into the game and reads
  SteamVR's frame count for the app (`vrcmd --stats`).
- **Remove.** Leaves user settings and logs in place. Move edits out of the
  two managed directories first. For older receipts without hashes, removal
  moves the directories intact to `drive_c/frame-control/previous-uevr-…`
  so you can recover any edits. The cached downloads go when no game uses them.

Why not UEVR's own injector (verified 2026-09-29):

- It's a .NET 6 WPF app, so it needs Microsoft's .NET runtimes (about 70 MB
  of downloads) in the prefix.
- Under gamescope, the full-screen game keeps the pointer and focus. XTest
  clicks, raising or refocusing the injector window don't change that, so in
  the headset you can't click it. Sending X `ButtonPress`/`ButtonRelease`
  events straight to its window does work.
- `--attach=<process>` didn't inject under Wine, and it didn't restore its
  saved OpenVR choice.
- Driven that way, it injected in 6 of 8 cold starts. In a bad session every
  new injector ignored input or never showed its window, even after
  relaunching. Its process list reads each process's main window title, a
  cross-process window message; a window that isn't answering would block its
  UI thread (inferred from the frontend's source, not proven). Without a
  `HOME` it also died in .NET at startup.
- Frame Control's own script injected in 12 of 12 cold starts through the API, in 33–35 s, and again from the UI.
- UEVR's DirectX 12 probing logs errors before it settles on DirectX 11 for
  Gravitas, and some of its Unreal engine scans fail on this older UE4 game.
  Neither stopped the injection.

## Portal 2 on a streaming PC

The card is available even when an owned Portal 2 is only on the PC.
[BurntToast33 v0.2.1-preview](https://github.com/BurntToast33/portal2vr_dxvk2.7.1/releases/tag/v0.2.1-preview)
targets the Windows build current on **July 7, 2026**. Its release notes
give no numeric Steam build ID. Check `buildid` in the PC library’s
`steamapps/appmanifest_620.acf`. Treat the match as unknown until the author
or an exact-build test confirms it. An update can break startup.

The [tagged documentation](https://github.com/BurntToast33/portal2vr_dxvk2.7.1/blob/v0.2.1-preview/README.md)
lists VR and video options `-vr -window -novid -width 1280 -height 720`
and describes motion aiming, grabbing and left-stick recentering. These
are reference details only. Frame Control applies no flags or security
changes. No Frame controller, crosshair or local launch test has passed
here. To roll back on PC, quit, restore the previous launch options, remove
only files added by that mod, restore backups and verify game files in Steam.

## Beat Saber: songs first

1. In Steam on the Frame, use the account that owns the Windows edition.
   Steam handles sign-in, installation and launch. Import and removal check
   the existing Steam session. Frame Control asks for no password, additional
   account, map service or separate mod manager.
2. Quit the game. Open **Custom songs**. The helper checks Steam ownership,
   idle state, a complete manifest, the x64 executable and an existing
   `Beat Saber_Data/CustomLevels` directory. The file operation needs no
   Proton prefix. Only build **27062452** has a checked import layout.
3. Choose **one local ZIP** you have rights to use, then **Import song**.
   Put v2 `Info.dat`, Standard v2 or v3 charts, Ogg audio (`.ogg` or `.egg`)
   and a PNG or JPEG cover at the root. No extra folder, plugins or maps
   declaring required mods. Limits are 12 MiB compressed, 24 MiB expanded,
   16 entries and 4 MiB per JSON file. Use trusted content. File signatures
   and metadata checks cannot verify that a song will play.
4. Launch through Steam to check Custom Levels. Quit before choosing
   **Remove song**. The song list shows only Frame Control imports, their
   original builds and a short ZIP hash. Removal also works after a build
   change if the layout is intact. Restore edited files or move additions
   aside first. The original ZIP stays on your computer.

[The song helper](../ui/frame_songs.py) receives the selected ZIP as base64
in `archive` over the existing connection. It stages validated files and
publishes a new `FC-<ZIP SHA-256>` directory. It never writes stock files.
Removal takes the full digest in `id` and checks the directory against a
separate receipt, including every filename and digest. The
[BSMG PC guide](https://bsmg.wiki/pc-modding.html) describes the PC layout.
Quest and unidentified native builds remain unsupported.

**Device check, 2026-12-21.** On SteamOS build 20261103.6153824 under the
shared test lock, Steam confirmed ownership and installation of build
27062452. An original 12-second test map with eight notes imported successfully.
All four files matched the ZIP byte for byte. Repeating the import was
refused. Removal cleared the map and receipt. The 590 pre-existing files
had identical paths, sizes, modification times and inode numbers before
and after. A headless Chromium run exercised the same steps through the
dialog and HTTP route with a fixture game listing and the real Frame
helper. The game was never launched. Discovery and playback remain open.

**Documented:** [ModsBeforeFriday](https://github.com/Lauriethefish/ModsBeforeFriday)
targets Quest Beat Saber over WebUSB/ADB. It is not a generic native ARM64
modding protocol. [BSManager](https://github.com/Zagrios/bs-manager/releases/tag/v1.6.0)
publishes an aarch64 Flatpak, but its architecture says nothing about Beat
Saber or its plugins running on Frame. Neither app is an installation step
or dependency for Frame Control.

## Offline checks

Run `python3 -m unittest discover -s tests -p 'test_mods*.py'` and
`node --test tests/steam_store.cjs` from the repository root. The temporary
libraries cover build changes, invalid archives, failed writes, edits and
recovery. Test VR rendering and controls separately in a worn headset.

## Sources

- [UEVR 1.05 official release](https://github.com/praydog/UEVR/releases/tag/1.05)
  and [author's usage instructions](https://github.com/praydog/UEVR#getting-started).
- [Microsoft .NET 6 release metadata](https://builds.dotnet.microsoft.com/dotnet/release-metadata/6.0/releases.json),
  including the SHA-512 hashes used for the injector tests.
- [UEVR frontend source](https://github.com/praydog/UEVR-Frontend): `UEVR/MainWindow.xaml.cs`
  (`Inject_Clicked`) and `UEVR/Injector.cs`, the steps `frame_inject.py` follows.
- [python.org release-file API](https://www.python.org/api/v2/downloads/release_file/) for the
  embeddable Python's `sha256_sum`.
- [OpenComposite's OpenXR branch](https://gitlab.com/znixian/OpenOVR/-/tree/openxr),
  including per-game installation and the need to preserve original DLLs.
- [R.E.A.L. author post referenced by the research](https://www.patreon.com/realvr/posts/but-wheres-link-165840151)
  (HTTP 403 from this environment; contents not verified).
- [Half-Life 2 VR official site](https://halflife2vr.com/) and
  [Episode One on Steam](https://store.steampowered.com/app/2177750/).
- [Beat Saber store metadata](https://store.steampowered.com/api/appdetails?appids=620980).
