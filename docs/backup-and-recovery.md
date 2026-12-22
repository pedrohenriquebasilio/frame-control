# Backup and recovery

**Tools → Backup & recovery** copies supported saves and settings from the
Steam Frame to your computer. You can restore selected parts later or get the
headset out of Desktop Mode. Use Frame Control on a computer, not the iPhone
app or the Frame itself. **Check what was saved before you reset the headset.**

**Partly tested on a headset.** On a Frame running SteamOS 0.5.6 (build
20261015.6141207), a full backup saved 26 parts (40.7 MB): 14 games' Proton
saves, Linux game saves, Steam and desktop settings and 9 Android apps' data,
with no known sign-in filenames or keys found in that check. Restoring one game's saves on top
of identical files wrote nothing and left nothing behind. The session check
reported Game Mode, so **Return to Game Mode** changed nothing. Not tested on a
headset: a restore after a real factory reset, a restore that replaces files,
Android data restore. Unit tests and the fake Frame cover those (see
[Verification](#verification)).
On 2026-10-24, the real-device reproduction in [issue #142](https://github.com/saphid/frame-control/issues/142)
confirmed full Plasma Desktop Mode on the same build: the Plasma session target
was active and the Game Mode target inactive. Desktop Mode also ran gamescope
for `steamvr-plasma.service`, so the old process check incorrectly reported
Game Mode. SteamOS's `steamosctl switch-to-game-mode` restored Game Mode and
reversed the target states; battery stayed at 99%, and the rollback timer and
shared lock were cleaned up. After #143 passed CI, the corrected code was
tested in another full Plasma session under a three-minute rollback timer.
`ui/frame_backup.py session` reported Desktop Mode despite gamescope, and
`ui/frame_backup.py game-mode` invoked the same guarded Return function used by
the button. Game Mode became active and a second call made no switch. Battery
remained at 99%; the timer and lock were removed. That test used the production
CLI rather than clicking the desktop button.

Later on 2026-10-24, the published **v0.4.17 Linux x86_64 AppImage** passed the
literal packaged-button check on the same Frame/build. With the shared lock and
a verified three-minute rollback timer, the headset entered full Plasma Desktop
Mode. In the packaged Electron window, **Tools → Backup & recovery → Check**
reported Desktop Mode despite gamescope. A trusted automated pointer click on
the visible **Return to Game Mode** button, accepting its confirmation, returned
`switched: true` and `steamosctl switch-to-game-mode`. The systemd targets then
confirmed Game Mode. A second confirmed button click returned `switched: false`;
the Game Mode service invocation and SteamVR PID stayed unchanged. **Check**
then reported Game Mode and disabled Return. The test app/server and virtual
display were stopped; the timer and shared lock were removed. Steam and SteamVR remained running
at 99% battery. [Commands, responses, cleanup and limits](evidence/return-game-mode-packaged-2026-10-24.json),
[before](evidence/return-game-mode-packaged-2026-10-24-before.png) and
[after](evidence/return-game-mode-packaged-2026-10-24-after.png).

This used the unchanged extracted AppImage payload with its bundled Python on
Xvfb (`--no-sandbox --disable-gpu`), following the packaged Export test in #156.
FUSE mounting, desktop integration, hardware rendering and the view inside a
worn headset were not checked. Older SteamOS builds remain fixture-tested.

## Back up

**Backups are not encrypted.** Game folders can contain launcher sign-ins.
Private Android data can contain sign-ins and other personal information.
Keep the folder private. Close games and apps before copying.

**Game saves** and **Steam and desktop settings** are selected by default.
Select **Include private Android app data** only if you want it. **Estimate
backup** previews the selection. **Back up now** runs a fresh scan, so files
removed since the estimate may not appear in the receipt. Check the saved list
for each game you need. Backing up only reads the headset. The command line
also needs an explicit opt-in:
`python3 ui/frame_backup.py backup --include-android`.

Each backup is a folder named after the time it started:

```
~/Documents/Frame Control Backups/2026-10-23-142530/
  manifest.json
  saves/saves-1234.tar.gz          one per game
  saves/saves-linux.tar.gz
  settings/settings-steam.tar.gz
  settings/settings-system.tar.gz
  android/org.example.game.tar.gz  one per Android app
```

`manifest.json` records the headset, SteamOS build, selected categories, items
found during the scan, skips and uncertainties. It includes archive checksums,
file sizes and checksums for saves and settings, and file counts for Android
apps. A hidden staging folder
becomes visible only after the receipt is written.

### Check before resetting

1. Expand the dated receipt in **Verify and restore**. **Saved** lists parts
   recorded at copy time, not a guarantee that every game uses those folders.
   **Skipped** explains omissions. **Unknown** means coverage could not be
   established, for example because a folder was unreadable, a selected category
   is missing from the receipt or the copy predates receipts. If a path was
   unreadable, check access on the headset and make a new backup. For names
   containing backslashes or control characters, the receipt identifies the
   parent folder. Copy the affected files or folders separately.
   If an Android app folder has missing, unreadable or conflicting metadata,
   check the installation and back up again before resetting.
   **Nothing saved** is a receipt only, not a restore point.
2. For a partial copy, keep the files you have. Close busy apps, check missing
   files and back up again. If a game is absent, check where it stores progress.
   Do not reset while something you need is missing or uncertain.
3. Choose **Verify** to read the local archives and check their integrity, even
   without a headset. Verify also checks Android file counts and skipped links
   against the archives. Files not listed in the receipt are not restored.
   An intact archive can still be a partial copy.
   This does not prove that the game will load the save.
   Replace a damaged or missing archive from another copy, or back up again.
   Other intact parts remain available. After a restore, open the game to
   confirm your progress.

On the command line, `backup` and `python3 ui/frame_backup.py verify NAME`
exit with status 1 for empty, partial or unknown coverage. Verification also
exits with status 1 if an archive fails its integrity check. The intact count
only covers listed archives. All of them can pass even if a game is missing.

### What's saved

| Part | From the headset (`~` is `/home/steamos`) | Restored? |
|---|---|---|
| Windows game saves | `~/.local/share/Steam/steamapps/compatdata/<appid>/pfx/drive_c/users/steamuser/` → `AppData/Roaming`, `AppData/Local`, `AppData/LocalLow`, `Documents`, `Saved Games`. Wine's own folders in them (`Temp`, `Microsoft`, `D3DSCache`, `CrashDumps`) are left out. Sideloaded Windows games (non-Steam shortcuts) have prefixes here too | Yes |
| Linux game saves | `~/.config/unity3d`, `~/.local/share/godot/app_userdata`: where Unity and Godot games save by default | Yes |
| Steam controller layouts | `userdata/<account>/241100/remote/controller_config`, `steamapps/common/Steam Controller Configs/<account>/config` | Yes |
| Steam library settings | `userdata/<account>/config/localconfig.vdf`, `shortcuts.vdf`, `grid/` (custom artwork) | Kept for reference |
| Desktop settings | `~/.config/kdeglobals`, `kwinrc`, `kxkbrc` (keyboard layout), `konsolerc`, `dolphinrc` | Yes |
| SteamVR settings | `~/.config/openvr/config/steamvr.vrsettings` | Kept for reference |
| Android app data | Each Frame Control Android app's private data, through the existing `backup-data` helper ([sidequest.md](sidequest.md#private-app-data-backups)) | Yes |

"Kept for reference" files are in the backup but not put back automatically:
Steam and SteamVR rewrite them while they run, and an old `shortcuts.vdf` would
point at apps that aren't installed after a reset. Open the backup folder to
copy one by hand if you need it.

### Exclusions and limits

The save and settings filters check names, not file contents. They do not
filter the private data inside an Android backup.

- **Steam sign-in:** `steam.token`, `config/config.vdf`, `loginusers.vdf`,
  `registry.vdf` and `ssfn*` files.
- **Keys and passwords:** `~/.ssh`, `~/.gnupg`, keyrings and KWallet, any
  `*.token`, `*.key` or `*.pem` file, Tailscale state and proxy settings
  (`secrets.env`). These are refused by name wherever they turn up, including
  inside a game's folder, and a restore refuses them too.
- Games, Proton and the Steam runtimes: reinstall them from Steam.
- Steam Cloud's own folders (`userdata/<account>/<appid>`), shader caches and
  screenshots (**Tools → Capture & Live** saves those to Pictures).
- Android apps themselves, their OBB files and shared storage (`/sdcard`).
- Symbolic links, including any ancestor below the home folder of a selected
  save or settings path, and single files over 2 GiB. Discovery checks each
  component, and packing checks it again before opening each file.

Steam backups use the normal `~/.local/share/Steam` directory tree. A separate
`~/.steam/steam` alias does not affect this route. A library, Proton prefix or
Wine save folder redirected by a symlink below the home folder is skipped,
even if its target is inside home; it is not resolved and backed up elsewhere.
The home folder itself is trusted and may use the host's normal path aliases.

These are path checks, not a filesystem snapshot: a concurrent rename or link
replacement between a check and a read can still race it. Close games and
avoid moving or relinking these folders during backup. This fix rejects links
already present when checked, including ones introduced after discovery; it
does not provide atomic protection against concurrent filesystem changes.

Android apps that are open are skipped (the helper needs the app closed); close
them and back up again.

## Restore after a factory reset

1. Set up the headset again: Developer Mode, **Set Up Connection**, sign in to
   Steam with the same account.
2. Reinstall your games, and **start each once** so Proton creates its folders.
3. Reinstall your Android apps from Frame Control.
4. In **Tools → Backup & recovery**, choose **Verify**, then **Review restore…**.
   Frame Control checks each part against the headset and says how many files it
   replaces and how many are new.
5. Tick the parts to restore and **Restore selected**. It asks before replacing
   anything.

Parts that can't go back yet are skipped, not failed, with the reason:

| Reason | What to do |
|---|---|
| Install the game first | Install it from Steam, then restore |
| Start the game once | Proton hasn't made its folders yet; start the game, quit, restore |
| Sign in to Steam first | Controller layouts go under your account's folder |
| Install the app first / close the app first | Android app data needs the app installed and closed |
| Archive or checksum mismatch | Choose an intact copy or back up again |

A restore writes only the files in the parts you chose, and only inside that
part's folders: it never deletes a file, and a save archive can't write outside
its game. Before replacing a file it copies the current one to
`~/.local/share/frame-control/restore-previous/<time>/` on the headset. Files
already identical are left alone. Android app data goes through the existing
`restore-data` helper, which keeps the previous data folder beside it.

## Stuck in Desktop Mode

On your computer, connect to the Frame and open **Tools → Backup & recovery →
Desktop & return to VR → Check**. You can do this even if you can't see the
desktop in the headset.

- **Preview running** — choose **Close preview now**, or wait three minutes
  from launch. If you lose the connection, the headset still closes the
  preview. Reconnect and choose **Check** to find it again or verify it ended.
- **Game Mode (VR)** — you're already in VR. Close an ordinary desktop panel
  from the Steam dashboard. Frame Control only stops previews it launched.
- **Full Desktop Mode** — save your work, choose **Return to Game Mode** and
  confirm. Wait for the session to restart, reconnect and choose **Check**
  again. Look for **Game Mode (VR)** on both lines.

**Next restart** shows the SteamOS login preference separately. If it still
says Desktop Mode, the desktop can come back on restart. Use the same Return
button once Desktop Mode is running. A one-login selection requests the
desktop once. If the preference is unknown, don't count on a restart to
restore VR. A backup restore or app rollback doesn't reset the login choice.

### Try the desktop once

In Game Mode, choose **Preview desktop once · 3 min**. This opens SteamOS's
[nested desktop](how-the-frame-works.md#the-layer-cake) with its stock display
settings. It leaves the login preference and display defaults alone. If the
panel is blank, wait for it to close. Save work before the countdown ends.
Shutdown can take another 15 seconds. The timer covers the preview service
and its processes. It cannot undo settings you change inside the desktop.

Preview requires an unambiguous Game Mode session, no existing desktop panel,
the SteamOS `steamos-nested-desktop` launcher and a user service manager that
can enforce a runtime limit. There is no untimed fallback.

### How Check works

Full Desktop Mode is a different session. **Check** reads the main user's
systemd session targets over SSH: `gamescope-session.target` and
`plasma-workspace-wayland.target`. Game Mode requires the former active and the
latter inactive; Desktop Mode requires the reverse. This takes precedence over
process names: full Desktop Mode can run gamescope for its VR overlay, and
Game Mode can run a nested Plasma panel. Check changes nothing.

Conflicting, transitional, failed or unreadable targets produce **unknown**.
On older images where both targets are explicitly absent, the fallback accepts
only gamescope without Plasma/nested desktop as Game Mode, or Plasma without
gamescope/nested desktop as Desktop Mode. Mixed processes remain unknown.
The SDDM autologin file is still reported as a login preference; it cannot
establish which session is running.

After confirmation, **Return to Game Mode** runs exactly
`steamosctl switch-to-game-mode` when available, or the older
`holo-session-select gamescope` / `steamos-session-select gamescope` command.
It closes the desktop and anything open in it. Frame Control never edits the
SDDM files itself, and runs no switch when the headset is in Game Mode, when
its mode is unknown, or when no supported switch command is installed. A
refused command reports an error; a request being sent does not verify that
the new session has started.

### Manual fallback

If the button can't help, or the headset isn't reachable:

1. **If the headset is unresponsive**, wait for any preview to end first.
   If it remains stuck, hold Power about 10 seconds until the light goes off,
   then power on. Unsaved work can be lost. Restarting does not clear a
   persistent Desktop Mode preference.
2. **Over SSH** (Developer Mode on), run Valve's switch yourself:
   `ssh frame steamosctl switch-to-game-mode` (verified on SteamOS 0.5.6).
   Older images may instead provide `steamos-session-select gamescope` or
   `holo-session-select gamescope`.
3. **Boot menu:** hold Power 10 seconds, then power on while holding the AUX
   button on top of Power. Choose `Current`, or `Previous` to start the other
   SteamOS slot; both keep your data. Details and the further options
   (`Repair Steam Installation`, `Erase User Data`, a full re-image) are in
   [how-the-frame-works.md](how-the-frame-works.md#facts-worth-knowing) and
   [recovery-and-images.md](recovery-and-images.md). Back up first if you can:
   `Erase User Data` is a factory reset.

## Verification

Run `python3 -m unittest discover -s tests -p 'test_desktop_preview*.py'` for
the preview guards, commands and isolated Chrome recovery flow. On Linux with
a user systemd manager, set `FRAME_TEST_USER_SYSTEMD=1` to also run a timed
stand-in process in a disposable service. These tests don't verify panel
visibility, a headset reboot or a change of startup preference.

`tests/test_backup.py` runs the headset-side script (`ui/frame_backup_remote.py`)
for real against a folder laid out like the Frame's home, with only SSH faked:
which paths are picked, that known sign-in filenames are excluded from game
folders, links in save/settings roots and their ancestors refused, the manifest
and its checksums, restore checks
after a reset (game not installed, no Proton folders yet, not signed in), that a
restore replaces only its own files and keeps the old ones, unsafe archives
(`..`, absolute paths, links, other games' folders) writing nothing, backup
names that try to leave the backups folder, and the exact Game Mode command.
Synthetic symlink fixtures cover every component of a Proton save root below
home, including `compatdata/<appid>` and `steamuser/AppData`, plus directory
and file links introduced between discovery and packing. Ordinary Proton and
non-Steam saves, Linux saves, controller layouts, reference settings and home
aliases still pack with their original bytes. These are local fixture checks;
this path fix has not been tested on a headset.
`tests/e2e/test_recovery_kit.py` backs up a Proton save from the fake Frame through
the server, deletes it and restores it. Neither involves a real headset.

Isolated session tests in the same suite reproduce full Plasma plus gamescope,
Game Mode with and without the nested desktop, conflicting/transitional targets,
missing targets on older builds, failed/timed-out systemd reads, selector
compatibility, and the confirmed Return action with SSH mocked. Run them with
`python3 -m unittest discover -s tests -p test_backup.py -v`.
