# Import existing sideloaded apps

Apps installed on a Steam Frame before Frame Control (through another Android
sideloader, manual Lepton scripts, Steam non-Steam shortcuts, Valve's SteamOS
Devkit Client, or Flatpak) do not have Frame Control metadata, so **Apps →
Installed** does not list them automatically.

**Import existing…** discovers those installs read-only and adds them to Frame
Control **by reference**. Original launchers, saves, files, Steam shortcuts, and
Lepton containers stay untouched.

## Steps

1. Open **Apps → Installed** and choose **Import existing…** (also available
   from **＋ Add / Install → Import existing apps** and **Games → Installed →
   Sideloaded → Import existing…**).
2. Frame Control scans the connected Frame read-only and groups what it finds:
   - **Ready to import**: selectable entries, with external Android/Lepton apps
     and active-account Steam shortcuts pre-selected as recommended.
   - **Already in Frame Control & skipped**: apps already managed by Frame
     Control, already imported references, shortcuts belonging to a different
     Steam account, entries with missing targets, and ambiguous or unsupported
     entries, each with its reason.
3. Choose the apps you want and click **Import selected** (or **Cancel** to
   make no changes).
4. Imported apps appear in **Apps → Installed** with an **Imported** label and
   persist across reloads. Filter by **Imported** or search by name/package.
   Imported non-Steam shortcuts also appear in **Games → Installed →
   Sideloaded**.
5. Open an imported app's **⋯** details view to check its live status, run
   **Refresh status**, or choose **Remove reference…**.

## What is discovered

| Source on the Frame | Kind | Safe Open in Frame Control |
|---|---|---|
| Steam non-Steam shortcuts pointing to Lepton / `.apk` / Android launchers (active Steam account) | Android / Lepton shortcut | Yes, via existing Steam shortcut (`steam://rungameid/<game_id>`) |
| Unmanaged `~/Applications/Android/<folder>/` without Frame Control `meta.json` (linked to a Steam shortcut) | Android / Lepton shortcut | Yes, via existing Steam shortcut |
| Unmanaged `~/Applications/Android/<folder>/` without a Steam shortcut | Android / Lepton folder | No (reference only) |
| Third-party APKs inside Lepton `compatdata/*/data/app` (including Lepton Development `3056000`) | Lepton container | No (reference only; warns about Lepton Development wipe behavior) |
| Other Steam non-Steam shortcuts (native Linux binaries, AppImages, Heroic/Lutris/Proton shortcuts) on the active Steam account | Steam non-Steam shortcut | Yes, via existing Steam shortcut |
| External Devkit games in `~/devkit-game/<id>` (without Frame Control metadata) | External Devkit game | Yes on the owning active Steam account, via existing Devkit `gameid` (`steam-devkit-rpc run-game`); skipped for other accounts or ambiguous multi-account state |
| Installed Flatpak apps (`flatpak list --app`) | Flatpak | Yes if matched to an active-account Steam shortcut; otherwise reference only |
| User desktop entries in `~/.local/share/applications/*.desktop` (not duplicating a Steam shortcut or Flatpak) | Native desktop entry | No (reference only; raw `.desktop` `Exec=` commands are never executed) |

## Safety and data preservation

- **Read-only discovery and import**: scanning and importing never write to,
  move, reinstall, or modify files on the Frame. Reference records are saved
  locally in Frame Control's per-user data directory (`imported-apps.json`),
  scoped per headset target.
- **No takeover or raw command execution**: Frame Control never executes a
  discovered shortcut's `Exe`, `LaunchOptions`, arbitrary shell path, or
  `.desktop` `Exec=` line, and never auto-launches apps or containers during
  discovery or import.
- **Safe open via trusted identity only**: **Open** is enabled only when the
  live Frame confirms an existing trusted launcher identity — an active-account
  Steam shortcut (`steam://rungameid/<game_id>`) or a valid Devkit game ID —
  and its target executable is present.
- **Headset and Steam account scoping**: references are isolated per headset
  target (`/etc/machine-id` one-way hash / device ID). Steam shortcuts record
  their numeric Steam account scope (`userdata/<id>`). If you switch Steam
  accounts on the Frame, imported references stay preserved with status
  **Different Steam account** and **Open** is disabled until that account is
  active again. If multiple Steam accounts exist while Steam is closed, status
  is **Steam account unconfirmed** and **Open** is disabled.
- **Stale, missing, duplicate, ambiguous, and unsupported entries**: missing
  executables are flagged **Target missing**, removed shortcuts/folders are
  flagged **Missing on Frame** (without deleting the reference automatically),
  duplicate shortcut IDs or package/folder mismatches are flagged
  **Ambiguous**, and symlinks escaping `$HOME`, reserved Devkit names, or
  malformed entries are flagged **Unsupported**.
- **Reference-only removal**: **Remove reference…** deletes only the entry from
  Frame Control's local `imported-apps.json`. The app, its original launcher,
  Steam shortcut, and saves remain untouched on the Frame.

## Limits and verification

- Does not migrate external installs into Frame Control's managed
  `~/Applications/Android/<package>/meta.json` format, does not manage custom
  Steam artwork or display overrides for imported references, and does not
  uninstall external apps.
- Apps installed inside **Lepton Development** (`compatdata/3056000`) are still
  wiped by Lepton when Lepton Development exits unless `LEPTON_NO_CLEANUP=1` is
  set in its Steam launch options (see [apks.md](apks.md)).
- Verified offline with unit tests, a synthetic offline Steam Frame filesystem
  (binary `shortcuts.vdf`, synthetic APKs, unmanaged Android folders, Lepton
  compatdata, Devkit, Flatpak, `.desktop`, multi-account/multi-headset
  switching, stale/missing/duplicate/ambiguous/corrupt cases, and SHA-256 tree
  preservation checks), and the real `ui/server.py` driven in headless Chrome
  (`tests/test_frame_existing.py`, `tests/test_existing_import_ui.py`). Not yet
  exercised against a physical Steam Frame headset.
