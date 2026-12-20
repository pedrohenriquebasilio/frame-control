#!/bin/sh
# Inside the container: fresh OBS profile with obs-websocket on 4455, no auth.
set -e
C=$HOME/.config/obs-studio
mkdir -p $C/plugin_config/obs-websocket $C/basic/profiles/Lat $C/basic/scenes
cat > $C/plugin_config/obs-websocket/config.json <<J
{"alerts_enabled":false,"auth_required":false,"first_load":false,"server_enabled":true,"server_password":"","server_port":4455}
J
cat > $C/global.ini <<J
[General]
FirstRun=true
LastVersion=999999999
EnableAutoUpdates=false
[Basic]
Profile=Lat
ProfileDir=Lat
SceneCollection=Lat
SceneCollectionFile=Lat
J
cp $C/global.ini $C/user.ini
cat > $C/basic/profiles/Lat/basic.ini <<J
[General]
Name=Lat
[Video]
BaseCX=1280
BaseCY=720
OutputCX=1280
OutputCY=720
FPSType=1
FPSInt=30
[Audio]
SampleRate=48000
J
Xvfb :99 -screen 0 1600x900x24 >/dev/null 2>&1 &
sleep 1
export DISPLAY=:99 LIBGL_ALWAYS_SOFTWARE=${LIBGL_ALWAYS_SOFTWARE:-1}
exec obs --disable-shutdown-check --multi --disable-updater --collection Lat --profile Lat
