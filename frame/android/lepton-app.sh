#!/bin/bash
# Frame-side: run one Android app in its own persistent Lepton instance.
# Copied into ~/Applications/Android/<package>/launch.sh by the Mac-side
# installer, next to app.apk, instance.id and (for 2D apps) the empty
# lepton-show-flatscreen marker. A non-Steam shortcut points at this file.
#
# Why not Lepton Development: it wipes every app it installed when it exits.
# A "steamlaunch" context (SteamAppId set) keeps app data in
# compatdata/<id>/internal across restarts and APK updates. Pattern from
# frame/t3code/launch.sh; see docs/apks.md.
set -euo pipefail

# Steam's reaper can start shortcuts without an exported PATH. Podman needs
# to find pasta in the child environment too.
export PATH="${PATH:-/bin}:/usr/local/bin:/usr/bin:/bin"

# The installer runs the same read-only check over SSH before copying an APK.
# Never infer an SDK from the tool name or run a path supplied by app metadata.
runtime() {
  python3 - "$@" <<'PY'
import json, os, re, sys
from pathlib import Path

steam = Path.home() / '.local/share/Steam/steamapps'

def inspect(release, sdk, appid):
    tool = {'name': f'Lepton {release}', 'appid': appid, 'api': sdk}
    manifest = steam / f'appmanifest_{appid}.acf'
    if not manifest.is_file():
        return dict(tool, state='missing')
    try:
        fields = dict(re.findall(r'^\s*"(appid|installdir|StateFlags)"\s+"([^"]+)"', manifest.read_text(), re.M))
        folder = fields.get('installdir', '')
        if (fields.get('appid') != str(appid) or fields.get('StateFlags') not in ('4', '6')
                or not re.fullmatch('Lepton' if sdk == 30 else r'Lepton[ _-]?14', folder)):
            return dict(tool, state='unavailable')
        root = steam / 'common' / folder
        exe = root / 'lepton'
        props = dict(line.split('=', 1) for line in (root / 'images/rootfs/system/build.prop').read_text().splitlines()
                     if '=' in line)
        if (not exe.is_file() or not os.access(exe, os.X_OK)
                or props.get('ro.build.version.sdk') != str(sdk)
                or props.get('ro.build.version.release') != str(release)
                or 'arm64-v8a' not in props.get('ro.product.cpu.abilist', '').split(',')):
            return dict(tool, state='unavailable')
        return dict(tool, state='ready', folder=folder, build=props.get('ro.build.id', ''))
    except (OSError, ValueError):
        return dict(tool, state='unavailable')

tools = [inspect(11, 30, 3029110), inspect(14, 34, 5181730)]
if sys.argv[1] == '--runtimes':
    print(json.dumps(tools))
else:
    api = json.loads(Path(sys.argv[1]).read_text()).get('lepton_api', 30)
    tool = next((t for t in tools if t['api'] == api and t['state'] == 'ready'), None)
    if not tool:
        sys.exit('Lepton unavailable. Check the runtime download in Steam.')
    print(steam / 'common' / tool['folder'] / 'lepton')
PY
}
if [[ "${1:-}" == --runtimes ]]; then
  runtime --runtimes
  exit
fi
DIR="$(cd "$(dirname "$0")" && pwd)"
LEPTON="$(runtime "$DIR/meta.json")"
for need in "$DIR/app.apk" "$DIR/instance.id"; do
  [[ -f "$need" ]] || { echo "launch.sh: missing $need" >&2; exit 1; }
done

# A number that isn't a real Steam app; it names this app's Lepton context.
export SteamAppId="$(cat "$DIR/instance.id")"
[[ "$SteamAppId" =~ ^[0-9]+$ ]] || { echo "invalid instance.id" >&2; exit 1; }
# Keep the stable Lepton context, but identify the Android VR client as its
# actual Steam shortcut. Lepton applies LEPTON_ENV_* after its own passthrough.
if [[ -f "$DIR/shortcut.id" ]]; then
  shortcut="$(cat "$DIR/shortcut.id")"
  [[ "$shortcut" =~ ^[0-9]+$ ]] || { echo "invalid shortcut.id" >&2; exit 1; }
  export LEPTON_ENV_SteamAppId="$shortcut"
fi
exec 9>"$DIR/launch.lock"
flock -n 9 || { echo "Android app is already running" >&2; exit 1; }
CONTAINER="lepton-steamlaunch-$SteamAppId"
# Holding the lock means no launcher owns a running container: it was orphaned
# (this script SIGKILLed), so stop it rather than refuse every later Play. The
# name is this app's alone. A Lepton host process whose launcher was killed
# before it made the container may linger briefly; nothing else is killed.
if [[ "$(podman inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" == true ]]; then
  echo "Stopping orphaned $CONTAINER" >&2
  podman stop -t 5 "$CONTAINER" >/dev/null 2>&1 || true
fi
# Must be under ~/.local/share/Steam: only that tree is mounted in the container.
export STEAM_COMPAT_DATA_PATH="$HOME/.local/share/Steam/steamapps/compatdata/$SteamAppId"
export STEAM_COMPAT_SHADER_PATH="$HOME/.local/share/Steam/steamapps/shadercache/$SteamAppId"
export STEAM_FOSSILIZE_DUMP_PATH="$STEAM_COMPAT_SHADER_PATH/fozpipelinesv6/steamapp_pipeline_cache"
mkdir -p "$STEAM_COMPAT_DATA_PATH" "$STEAM_FOSSILIZE_DUMP_PATH"
# Preserve the OS identity if the user later removes the app with --keep-data.
pin="$STEAM_COMPAT_DATA_PATH/.frame-lepton14"
if [[ "$LEPTON" != */Lepton/lepton ]]; then
  if [[ ! -f "$pin" ]]; then
    [[ ! -e "$STEAM_COMPAT_DATA_PATH/internal" ]] || { echo "Existing Lepton 11 data" >&2; exit 1; }
    (set -C; : > "$pin")
  fi
elif [[ -e "$pin" ]]; then
  echo "Existing Lepton 14 data" >&2
  exit 1
fi

# Lepton's setpgid --foreground re-exec needs a terminal that Steam shortcuts
# and SSH don't have; give it its own session instead.
export IS_PARENT=true
# Keep this shell in Steam's process tree; setsid alone has no container cleanup.
stage=""
child=""
cleanup() {
  trap '' TERM INT HUP
  if [[ -n "$child" ]]; then
    kill -TERM -- "-$child" 2>/dev/null || true
    kill -TERM "$child" 2>/dev/null || true
  fi
  podman stop -t 5 "$CONTAINER" >/dev/null 2>&1 || true
  if [[ -n "$child" ]]; then
    kill -KILL -- "-$child" 2>/dev/null || true
    kill -KILL "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
  fi
  if [[ -n "$stage" ]]; then
    rm -f "$stage/app.apk" "$stage/lepton-show-flatscreen"
    rmdir "$stage" || true
  fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
# Recent Lepton passes the host path straight to Android's package manager.
# Only Steam's tree is mounted there. Link the current inode on every launch
# so updates and rollbacks need no second persistent copy.
stage="$(mktemp -d "$STEAM_COMPAT_DATA_PATH/frame-apk.XXXXXXXX")"
ln "$DIR/app.apk" "$stage/app.apk" || cp "$DIR/app.apk" "$stage/app.apk"
if [[ -f "$DIR/lepton-show-flatscreen" ]]; then
  touch "$stage/lepton-show-flatscreen"
fi
export STEAM_COMPAT_INSTALL_PATH="$stage"
# 9>&-: the lock is this launcher's alone; Lepton's tree mustn't keep it held.
setsid --wait "$LEPTON" waitforexitandrun -- "$stage/app.apk" 9>&- &
child=$!
rc=0
wait "$child" || rc=$?
child=""
exit "$rc"
