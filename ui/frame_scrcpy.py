"""scrcpy-server 5.1. See upstream Streamer and ControlMessageReader."""
from contextlib import ExitStack, contextmanager
import math
import secrets
import struct
import threading
import time

from frame_phone_adb import VERSION, exact


@contextmanager
def mirror(adb, server, control):
    """Forward directly through the selected ADB transport. No listening TCP
    port for the phone or scrcpy, no installed app, audio or clipboard sync.
    """
    scid = '%08x' % secrets.randbits(31)
    path = f'/data/local/tmp/frame-scrcpy-{scid}.jar'
    service = 'localabstract:scrcpy_' + scid
    launch = (f'shell:CLASSPATH={path} app_process / com.genymobile.scrcpy.Server {VERSION} scid={scid} '
              'tunnel_forward=true send_device_meta=false log_level=error audio=false power_on=false '
              'clipboard_autosync=false video_codec=h264 max_size=1600 max_fps=30 video_bit_rate=5000000 '
              'control=' + ('true' if control else 'false'))
    with ExitStack() as stack:
        stack.callback(adb.remove, path)
        adb.push(path, server)
        if adb.stopped.is_set():
            raise InterruptedError
        stack.enter_context(adb.channel(launch))
        # The server accepts video first and sends a dummy byte before waiting
        # for control. ADB can report a successful open before app_process binds.
        deadline = time.monotonic() + 10
        while True:
            if adb.stopped.is_set():
                raise InterruptedError
            attempt = ExitStack()
            try:
                video = attempt.enter_context(adb.channel(service))
                if exact(video, 1) != b'\0':
                    raise ConnectionError
                stack.enter_context(attempt)
                break
            except OSError:
                attempt.close()
                if adb.stopped.wait(.1) or time.monotonic() >= deadline:
                    raise
        commands = stack.enter_context(adb.channel(service, timeout=2)) if control else None
        if exact(video, 4) != b'h264':
            raise ConnectionError
        screen = Screen(video, commands)
        try:
            yield screen
        finally:
            screen.release()


class Screen:
    def __init__(self, video, commands):
        self.video, self.commands = video, commands
        self.lock = threading.Lock()
        self.size = self.touch = None
        self.last_reset = 0

    def frames(self):
        # Session packets also arrive after rotation. Codec configuration
        # (SPS/PPS) must accompany the next Annex B IDR for WebCodecs.
        config = b''
        need_key = True
        while True:
            header = exact(self.video, 12)
            flags, length = struct.unpack('>QI', header)
            if flags >> 63:
                width, height = struct.unpack_from('>II', header, 4)
                if not (0 < width <= 4096 and 0 < height <= 4096):
                    raise ValueError('Invalid screen size')
                self.release()
                with self.lock:
                    self.size = width, height
                config, need_key = b'', True
                continue
            if not self.size or not 0 < length <= 4 << 20:
                raise ValueError('Invalid video packet')
            data = exact(self.video, length)
            if flags & (1 << 62):
                config = data
                continue
            key = bool(flags & (1 << 61))
            if key or not need_key:
                yield key, (config + data if key else data)
                need_key = False

    def release(self):
        try:
            self.input({'t': 'release'})
        except OSError:
            pass

    def input(self, m):
        if self.commands is None:
            return
        with self.lock:
            kind = m.get('t')
            if kind == 'key-frame' and time.monotonic() - self.last_reset >= 2:
                self.last_reset = time.monotonic()
                self.commands.sendall(b'\x11')
            elif kind == 'release' and self.touch:
                self._touch(1, self.touch)
            elif self.size and kind in ('m', 'wheel'):
                x, y = m.get('x'), m.get('y')
                if not all(type(v) in (float, int) and math.isfinite(v) for v in (x, y)):
                    return
                w, h = self.size
                if not self.touch and not (0 <= x <= 1 and 0 <= y <= 1):
                    return
                pos = struct.pack('>IIHH', int(min(1, max(x, 0)) * (w-1)), int(min(1, max(y, 0)) * (h-1)), w, h)
                if kind == 'wheel':
                    delta = [m.get(axis, 0) for axis in ('dx', 'dy')]
                    if all(type(v) is int and abs(v) <= 10000 for v in delta):
                        dx, dy = [max(-32768, min(32767, -v * 20)) for v in delta]
                        self.commands.sendall(b'\x03' + pos + struct.pack('>hhI', dx, dy, 0))
                elif m.get('b', 0) == 0:
                    if m.get('e') == 'down' and not self.touch:
                        self._touch(0, pos)
                    elif self.touch and m.get('e') in ('move', 'up'):
                        self._touch(1 if m['e'] == 'up' else 2, pos)

    def _touch(self, action, pos):
        self.touch = None if action == 1 else pos
        pressure = 0 if action == 1 else 65535
        self.commands.sendall(struct.pack('>BBq', 2, action, -2) + pos + struct.pack('>HII', pressure, 0, 0))
