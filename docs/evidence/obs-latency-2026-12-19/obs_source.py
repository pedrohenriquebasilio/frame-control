"""(Re)create the OBS Media Source "Frame" through obs-websocket 5.

  obs_source.py [--hw] [--buffering MB] [--options 'fflags=nobuffer'] [--port 15099]

A fresh source each run matches the guide: start Frame Control first, then
add or show the Media Source. Prints OBS's version once.
"""
import argparse
import asyncio
import json

import websockets


async def call(ws, n, kind, data=None):
    await ws.send(json.dumps({'op': 6, 'd': {'requestType': kind, 'requestId': str(n), 'requestData': data or {}}}))
    while True:
        reply = json.loads(await ws.recv())
        if reply['op'] == 7 and reply['d']['requestId'] == str(n):
            return reply['d']


async def main(args):
    async with websockets.connect(args.url, max_size=None) as ws:
        await ws.recv()
        await ws.send(json.dumps({'op': 1, 'd': {'rpcVersion': 1}}))
        await ws.recv()
        version = await call(ws, 1, 'GetVersion')
        await call(ws, 2, 'RemoveInput', {'inputName': 'Frame'})
        await asyncio.sleep(0.5)
        settings = {'is_local_file': False, 'input': f'udp://127.0.0.1:{args.port}', 'input_format': 'mpegts',
                    'hw_decode': args.hw, 'buffering_mb': args.buffering, 'ffmpeg_options': args.options,
                    'close_when_inactive': False, 'restart_on_activate': True}
        made = await call(ws, 3, 'CreateInput', {'sceneName': 'Scene', 'inputName': 'Frame',
                                                 'inputKind': 'ffmpeg_source', 'inputSettings': settings})
        if not made['requestStatus']['result']:
            raise SystemExit(made['requestStatus'])
        scene_item = made['responseData']['sceneItemId']
        await call(ws, 4, 'SetSceneItemTransform', {'sceneName': 'Scene', 'sceneItemId': scene_item,
                                                    'sceneItemTransform': {'boundsType': 'OBS_BOUNDS_SCALE_INNER',
                                                                           'boundsWidth': 1280, 'boundsHeight': 720}})
        print(json.dumps({'obs': version['responseData']['obsVersion'], 'settings': settings}))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='ws://127.0.0.1:4455')
    ap.add_argument('--port', type=int, default=15099)
    ap.add_argument('--hw', action='store_true')
    ap.add_argument('--buffering', type=int, default=2)
    ap.add_argument('--options', default='')
    asyncio.run(main(ap.parse_args()))
