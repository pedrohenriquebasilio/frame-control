"""Wi-Fi Display (Miracast) sink protocol: RTSP negotiation, RTP/MPEG-TS to
H.264 and LPCM, and UIBC input. No sockets here. frame_miracast_agent.py
does the I/O. Section numbers refer to the Miracast Specification v2.3. Its
revision table lists only editorial changes since v2.0 (2017).

A sink is the RTSP *client*: it connects to the source's port 7236, so the
receiver never listens on TCP.
"""
from dataclasses import dataclass, field
import re
import time

MAX_HEADER = 16 * 1024
MAX_BODY = 64 * 1024
WFD = 'org.wfa.wfd1.0'

# Table 34, progressive modes only: index -> (width, height, fps).
CEA = {0: (640, 480, 60), 1: (720, 480, 60), 3: (720, 576, 50), 5: (1280, 720, 30), 6: (1280, 720, 60),
       7: (1920, 1080, 30), 8: (1920, 1080, 60), 10: (1280, 720, 25), 11: (1280, 720, 50),
       12: (1920, 1080, 25), 13: (1920, 1080, 50), 15: (1280, 720, 24), 16: (1920, 1080, 24)}
CEA_MASK = sum(1 << i for i in CEA)
# CBP and CHP (Table 38), each up to level 4.2 (Table 39, bit 4).
VIDEO_FORMATS = ', '.join('%02X 10 %08X 00000000 00000000 00 0000 0000 00 none none' % (profile, CEA_MASK)
                          for profile in (0x01, 0x02))
VIDEO_FORMATS = '00 00 ' + VIDEO_FORMATS
# LPCM 48 kHz 16-bit stereo is mandatory for a primary sink (3.4.1).
AUDIO_CODECS = 'LPCM 00000002 00'
UIBC_CAPABILITY = ('input_category_list=GENERIC, HIDC;generic_cap_list=Mouse, SingleTouch;'
                   'hidc_cap_list=Keyboard/USB;port=none')


def uibc_capabilities(value):
    """Only accept input paths in both our M3 and the sender's M4/M14."""
    fields = {}
    for part in value.lower().split(';'):
        name, _, items = part.partition('=')
        fields[name.strip()] = items.strip()

    def entries(name):
        return {s.strip() for s in fields.get(name, '').split(',')}

    categories = entries('input_category_list')
    devices = set()
    if 'generic' in categories:
        devices.update(entries('generic_cap_list') & {'mouse', 'singletouch'})
    if 'hidc' in categories and 'keyboard/usb' in entries('hidc_cap_list'):
        devices.add('keyboard')
    port = fields.get('port', '')
    if not devices or not re.fullmatch('[0-9]{1,5}', port) or not 0 < int(port) <= 65535:
        return 0, frozenset()
    return int(port), frozenset(devices)


class ProtocolError(Exception):
    pass


@dataclass
class Message:
    start: str
    headers: dict
    body: bytes = b''

    @property
    def is_request(self):
        return not self.start.startswith('RTSP/')

    @property
    def method(self):
        return self.start.split(' ', 1)[0] if self.is_request else ''

    @property
    def status(self):
        if self.is_request:
            return 0
        parts = self.start.split(' ', 2)
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    @property
    def cseq(self):
        value = self.headers.get('cseq', '').strip()
        if not value.isdigit():
            raise ProtocolError('RTSP message without a valid CSeq')
        return int(value)


class Parser:
    """Incremental RTSP parser with fixed size limits."""
    def __init__(self):
        self.buffer = b''

    def feed(self, data):
        self.buffer += data
        out = []
        while True:
            end = self.buffer.find(b'\r\n\r\n')
            if end < 0:
                if len(self.buffer) > MAX_HEADER:
                    raise ProtocolError('RTSP header too long')
                return out
            if end > MAX_HEADER:
                raise ProtocolError('RTSP header too long')
            lines = self.buffer[:end].decode('utf-8', 'replace').split('\r\n')
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(':')
                if not sep:
                    raise ProtocolError('Malformed RTSP header line')
                headers[name.strip().lower()] = value.strip()
            length = headers.get('content-length', '0')
            if not length.isdigit() or int(length) > MAX_BODY:
                raise ProtocolError('Invalid RTSP Content-Length')
            total = end + 4 + int(length)
            if len(self.buffer) < total:
                return out
            out.append(Message(lines[0], headers, self.buffer[end + 4:total]))
            self.buffer = self.buffer[total:]


def _wire(start, headers, body=b''):
    if isinstance(body, str):
        body = body.encode()
    lines = [start] + ['%s: %s' % kv for kv in headers]
    if body:
        lines += ['Content-Type: text/parameters', 'Content-Length: %d' % len(body)]
    return ('\r\n'.join(lines) + '\r\n\r\n').encode() + body


def parameters(body):
    """`name: value` lines (SET_PARAMETER) or bare names (GET_PARAMETER)."""
    out = {}
    for line in body.decode('utf-8', 'replace').splitlines():
        name, _, value = line.partition(':')
        if name.strip():
            out[name.strip().lower()] = value.strip()
    return out


def chosen_mode(video_formats):
    """The single CEA mode a source selected in M4 (6.1.3), or None."""
    fields = video_formats.split()
    if len(fields) < 6 or fields[0].lower() == 'none':
        return None
    try:
        cea, vesa, hh = (int(f, 16) for f in fields[4:7])
    except ValueError:
        return None
    if vesa or hh or cea & (cea - 1) or not cea:
        return None
    index = cea.bit_length() - 1
    return CEA.get(index)


@dataclass
class Negotiated:
    width: int = 0
    height: int = 0
    fps: int = 0
    url: str = ''
    session: str = ''
    timeout: int = 60
    lpcm: bool = False
    uibc_port: int = 0
    uibc_enabled: bool = False
    devices: frozenset = frozenset()


@dataclass
class SinkSession:
    """RTSP sink state machine (6.4). Feed it parsed messages, send what it
    returns, and read `events` for 'playing', 'uibc', 'closed' and 'idr-sent'."""
    rtp_port: int
    state: str = 'm1'
    cseq: int = 0
    pending: dict = field(default_factory=dict)
    negotiated: Negotiated = field(default_factory=Negotiated)
    events: list = field(default_factory=list)

    def _request(self, method, uri, what, headers=(), body=b''):
        self.cseq += 1
        self.pending[self.cseq] = what
        return _wire('%s %s RTSP/1.0' % (method, uri), [('CSeq', self.cseq), *headers], body)

    @staticmethod
    def _reply(msg, status=200, reason='OK', headers=(), body=b''):
        return _wire('RTSP/1.0 %d %s' % (status, reason), [('CSeq', msg.cseq), *headers], body)

    def _fail(self, reason):
        self.state = 'closed'
        self.events.append(('closed', reason))
        return []

    def receive(self, msg):
        if self.state == 'closed':
            return []
        return self._request_in(msg) if msg.is_request else self._response_in(msg)

    def _request_in(self, msg):
        method = msg.method
        if method == 'OPTIONS':
            if WFD not in msg.headers.get('require', ''):
                return [self._reply(msg, 551, 'Option not supported')]
            out = [self._reply(msg, headers=[('Public', WFD + ', GET_PARAMETER, SET_PARAMETER')])]
            if self.state == 'm1':
                self.state = 'm2'
                out.append(self._request('OPTIONS', '*', 'm2', [('Require', WFD)]))
            return out
        if method == 'GET_PARAMETER':
            names = parameters(msg.body)
            if not names:
                return [self._reply(msg)]  # M16 keep-alive
            if self.state == 'm1':
                return [self._reply(msg, 455, 'Method Not Valid in This State')]
            known = {'wfd_video_formats': VIDEO_FORMATS, 'wfd_audio_codecs': AUDIO_CODECS,
                     'wfd_client_rtp_ports': 'RTP/AVP/UDP;unicast %d 0 mode=play' % self.rtp_port,
                     'wfd_content_protection': 'none', 'wfd_display_edid': 'none',
                     'wfd_coupled_sink': 'none', 'wfd_standby_resume_capability': 'none',
                     'wfd_uibc_capability': UIBC_CAPABILITY}
            body = ''.join('%s: %s\r\n' % (n, known[n]) for n in names if n in known)
            return [self._reply(msg, body=body)]
        if method == 'SET_PARAMETER':
            return self._set(msg)
        return [self._reply(msg, 501, 'Not Implemented')]

    def _set(self, msg):
        params = parameters(msg.body)
        n = self.negotiated
        if 'wfd_video_formats' in params:
            mode = chosen_mode(params['wfd_video_formats'])
            if not mode:
                return [self._reply(msg, 406, 'Not Acceptable')]
            n.width, n.height, n.fps = mode
        if 'wfd_client_rtp_ports' in params:
            ports = params['wfd_client_rtp_ports'].split()
            if len(ports) < 2 or ports[1] != str(self.rtp_port):
                return [self._reply(msg, 406, 'Not Acceptable')]
        if 'wfd_presentation_url' in params:
            n.url = params['wfd_presentation_url'].split()[0]
        if 'wfd_audio_codecs' in params:
            # A single selected mode, never a capability mask or a fallback
            # guess based on the PMT. Other formats leave video playable.
            lpcm = bool(re.fullmatch(r'LPCM\s+00000002\s+[0-9a-f]{2}', params['wfd_audio_codecs'], re.I))
            if self.state == 'playing' and lpcm != n.lpcm:
                self.events.append(('lpcm', lpcm))
            n.lpcm = lpcm
        if 'wfd_uibc_capability' in params:
            n.uibc_port, n.devices = uibc_capabilities(params['wfd_uibc_capability'])
        if 'wfd_uibc_setting' in params:
            n.uibc_enabled = params['wfd_uibc_setting'].lower() == 'enable'
        if {'wfd_uibc_capability', 'wfd_uibc_setting'} & params.keys():
            self.events.append(('uibc', n.uibc_port if n.uibc_enabled else 0))
        out = [self._reply(msg)]
        trigger = params.get('wfd_trigger_method', '').upper()
        if trigger == 'SETUP':
            if not (n.url and n.width):
                return [self._reply(msg, 455, 'Method Not Valid in This State')]
            self.state = 'm6'
            out.append(self._request('SETUP', n.url, 'm6',
                                     [('Transport', 'RTP/AVP/UDP;unicast;client_port=%d' % self.rtp_port)]))
        elif trigger == 'TEARDOWN':
            out.append(self.teardown())
        elif trigger in ('PLAY', 'PAUSE') and n.session:
            out.append(self._request(trigger, n.url, trigger.lower(), [('Session', n.session)]))
        return out

    def _response_in(self, msg):
        what = self.pending.pop(msg.cseq, None)
        if what is None:
            return []
        if what == 'idr':
            return []
        if msg.status != 200:
            method = {'m2': 'OPTIONS', 'm6': 'SETUP', 'm7': 'PLAY'}.get(what, what.upper())
            return self._fail('The sender refused %s (RTSP %d)' % (method, msg.status))
        if what == 'm2':
            self.state = 'm3'
            return []
        if what == 'm6':
            session = msg.headers.get('session', '')
            sid, _, rest = session.partition(';')
            if not sid.strip():
                return self._fail('The sender did not return an RTSP session')
            timeout = re.search(r'timeout=(\d+)', rest)
            self.negotiated.session = sid.strip()
            self.negotiated.timeout = int(timeout.group(1)) if timeout else 60
            self.state = 'm7'
            return [self._request('PLAY', self.negotiated.url, 'm7', [('Session', self.negotiated.session)])]
        if what == 'm7':
            self.state = 'playing'
            self.events.append(('playing', self.negotiated))
            return []
        if what == 'teardown':
            return self._fail('The sender ended the session')
        return []

    def request_idr(self):
        """M13 (6.4.13). Only while playing."""
        if self.state != 'playing':
            return b''
        return self._request('SET_PARAMETER', 'rtsp://localhost/wfd1.0', 'idr',
                             [('Session', self.negotiated.session)], body='wfd_idr_request\r\n')

    def teardown(self):
        n = self.negotiated
        if not n.session:
            self._fail('Stopped')
            return b''
        self.state = 'teardown'
        return self._request('TEARDOWN', n.url, 'teardown', [('Session', n.session)])


# ---- RTP / MPEG-TS -> H.264 access units ----

@dataclass
class AccessUnit:
    data: bytes
    key: bool
    pts: int


@dataclass
class AudioBlock:
    data: bytes  # 480 interleaved stereo frames, signed 16-bit big-endian
    pts: int


def _pts(b):
    return (b[0] >> 1 & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def nal_types(au):
    i, out = 0, []
    while True:
        i = au.find(b'\x00\x00\x01', i)
        if i < 0 or i + 3 >= len(au):
            return out
        out.append((au[i + 3] & 0x1f, i))
        i += 3


class Demuxer:
    """RTP (payload type 33, RFC 3551) carrying H.264 and WFD LPCM.
    Reorder briefly only at a hole. TS continuity tells us which stream
    was damaged, so e.g. a missed audio packet doesn't stall the picture."""
    REORDER_PACKETS = 8
    REORDER_SECONDS = .012

    def __init__(self):
        self.rtp_seq = None
        self.pending = {}
        self.pmt_pid = self.video_pid = self.audio_pid = None
        self.cc = {}
        self.pes = bytearray()
        self.audio = bytearray()
        self.pts = 0
        self.lost = False
        self.sps = self.pps = b''
        self.gaps = self.missing = self.reordered = self.late = 0
        self.video_gaps = self.audio_gaps = self.discarded = 0

    def push(self, datagram, now=None):
        if len(datagram) < 12 or datagram[0] >> 6 != 2 or datagram[1] & 0x7f != 33:
            return []
        seq = int.from_bytes(datagram[2:4], 'big')
        start = 12 + 4 * (datagram[0] & 0x0f)
        if datagram[0] & 0x10:
            if len(datagram) < start + 4:
                return []
            start += 4 + 4 * int.from_bytes(datagram[start + 2:start + 4], 'big')
        end = len(datagram) - (datagram[-1] if datagram[0] & 0x20 else 0)
        if end <= start or (end - start) % 188:
            return []
        if self.rtp_seq is None:
            self.rtp_seq = (seq - 1) & 0xffff
        distance = (seq - self.rtp_seq) & 0xffff
        if distance == 1 and not self.pending:
            self.rtp_seq = seq
            return self._payload(datagram[start:end])
        if not 0 < distance < 0x8000 or seq in self.pending:
            self.late += 1
            return []
        if now is None:
            now = time.monotonic()
        self.pending[seq] = (now, datagram[start:end])
        return self.drain(now)

    def drain(self, now=None):
        """Expire a hole even when the sender goes quiet after a burst."""
        if now is None:
            now = time.monotonic()
        out = []
        while self.pending:
            seq = (self.rtp_seq + 1) & 0xffff
            if seq not in self.pending:
                if (len(self.pending) < self.REORDER_PACKETS and
                        now - min(t for t, _ in self.pending.values()) < self.REORDER_SECONDS):
                    break
                nearest = min(self.pending, key=lambda n: (n - seq) & 0xffff)
                self.missing += (nearest - seq) & 0xffff
                self.gaps += 1
                seq = nearest
            elif len(self.pending) > 1 and seq != next(iter(self.pending)):
                self.reordered += 1
            self.rtp_seq = seq
            out += self._payload(self.pending.pop(seq)[1])
        return out

    def _payload(self, data):
        out = []
        for i in range(0, len(data), 188):
            out += self._ts(data[i:i + 188])
        return out

    def _video_gap(self):
        self.video_gaps += 1
        self.pes.clear()
        self.lost = True

    def _ts(self, p):
        if p[0] != 0x47:
            return []
        pid = (p[1] & 0x1f) << 8 | p[2]
        pusi = bool(p[1] & 0x40)
        afc = p[3] >> 4 & 3
        if pid == 0x1fff or not afc & 1 or pid not in (0, self.pmt_pid, self.video_pid, self.audio_pid):
            return []
        cc = p[3] & 0x0f
        i = 4 + (1 + p[4] if afc & 2 else 0)
        damaged = i >= 188 or p[1] & 0x80 or p[3] & 0xc0
        prev = self.cc.get(pid)
        if prev == p:
            return []  # exact duplicate TS packet
        self.cc[pid] = p
        if damaged or (prev and cc != (prev[3] + 1) & 0x0f):
            if pid == self.video_pid:
                self._video_gap()
            elif pid == self.audio_pid:
                self.audio.clear()
                self.audio_gaps += 1
        if damaged:
            return []
        payload = p[i:]
        if pid == 0:
            self._pat(payload, pusi)
        elif pid == self.pmt_pid:
            self._pmt(payload, pusi)
        elif pid == self.video_pid:
            return self._video(payload, pusi)
        elif pid == self.audio_pid:
            return self._audio(payload, pusi)
        return []

    @staticmethod
    def _section(payload, pusi):
        if not pusi or not payload:
            return None
        s = payload[1 + payload[0]:]
        if len(s) < 3:
            return None
        length = (s[1] & 0x0f) << 8 | s[2]
        return s[:3 + length] if len(s) >= 3 + length else None

    def _pat(self, payload, pusi):
        s = self._section(payload, pusi)
        if s is None or s[0] != 0:
            return
        for i in range(8, len(s) - 4, 4):
            program = int.from_bytes(s[i:i + 2], 'big')
            if program:
                self.pmt_pid = (s[i + 2] & 0x1f) << 8 | s[i + 3]
                return

    def _pmt(self, payload, pusi):
        s = self._section(payload, pusi)
        # A PMT needs the 12-byte header and the four CRC bytes even
        # when no streams are present. Wait for the next table on damage.
        if s is None or len(s) < 16 or s[0] != 2:
            return
        i = 12 + ((s[10] & 0x0f) << 8 | s[11])
        video = audio = None
        while i + 5 <= len(s) - 4:
            stream_type, pid = s[i], (s[i + 1] & 0x1f) << 8 | s[i + 2]
            if stream_type == 0x1b and video is None:
                video = pid
            elif stream_type == 0x83 and audio is None:
                audio = pid
            i += 5 + ((s[i + 3] & 0x0f) << 8 | s[i + 4])
        if i != len(s) - 4:
            return
        if video != self.video_pid:
            self.pes.clear()
            self.sps = self.pps = b''
            self.video_pid = video
        if audio != self.audio_pid:
            self.audio.clear()
            self.audio_pid = audio

    def _audio(self, payload, pusi):
        # Table 106. A complete private_stream_1 PES carries six 80-sample
        # AUs. Use its declared length so no following packet is needed.
        if pusi:
            self.audio.clear()
        elif not self.audio:
            return []
        self.audio += payload
        b = self.audio
        if len(b) < 9:
            return []
        header = 9 + b[8]
        size = 6 + int.from_bytes(b[4:6], 'big')
        if (b[:4] != b'\x00\x00\x01\xbd' or b[6] & 0xf0 != 0x80 or b[7] != 0x80 or
                header < 14 or size != header + 4 + 1920 or len(b) > size):
            b.clear()
            return []
        if len(b) < size:
            return []
        self.audio = bytearray()
        if b[header:header + 4] != b'\xa0\x06\x00\x11':
            return []
        return [AudioBlock(bytes(b[header + 4:]), _pts(b[9:14]))]

    def _video(self, payload, pusi):
        out = []
        if pusi:
            out = self.flush()
            if len(payload) < 9 or payload[:3] != b'\x00\x00\x01' or 9 + payload[8] > len(payload):
                self._video_gap()
                return out
            flags, header = payload[7], payload[8]
            if flags & 0x80 and len(payload) >= 14:
                self.pts = _pts(payload[9:14])
            payload = payload[9 + header:]
        elif not self.pes:
            return out  # joined mid-PES
        self.pes += payload
        if len(self.pes) > 8 * 1024 * 1024:
            self._video_gap()
        return out

    def flush(self):
        if not self.pes:
            return []
        au, self.pes = bytes(self.pes), bytearray()
        types = nal_types(au)
        for t, i in types:
            if t in (7, 8):
                nxt = au.find(b'\x00\x00\x01', i + 3)
                unit = au[i:nxt if nxt >= 0 else len(au)].rstrip(b'\x00')
                if t == 7:
                    self.sps = b'\x00' + unit
                else:
                    self.pps = b'\x00' + unit
        key = any(t == 5 for t, _ in types)
        if key:
            if not {7, 8}.issubset(t for t, _ in types):
                if not (self.sps and self.pps):
                    self.lost = True
                    return []
                au = self.sps + self.pps + au
            self.lost = False
        elif self.lost:
            self.discarded += 1
            return []
        return [AccessUnit(au, key, self.pts)]


# ---- UIBC (4.11) ----

DOWN, UP, MOVE, VSCROLL, HSCROLL = 0, 1, 2, 6, 7


def uibc_generic(type_id, describe):
    body = bytes([type_id]) + len(describe).to_bytes(2, 'big') + describe
    if len(body) % 2:
        body += b'\x00'
    # Version 0, no timestamp, category 0 (generic); length covers the header.
    return b'\x00\x00' + (4 + len(body)).to_bytes(2, 'big') + body


def uibc_pointer(type_id, x, y):
    return uibc_generic(type_id, bytes([1, 0]) + int(x).to_bytes(2, 'big') + int(y).to_bytes(2, 'big'))


def uibc_scroll(type_id, notches):
    """Mouse-notch units (B15:B14 = 0b01). Positive scrolls down or right;
    negative sets B13 (up or left)."""
    count = min(abs(int(notches)), 0x1fff)
    value = 0x4000 | (0x2000 if notches < 0 else 0) | count
    return uibc_generic(type_id, value.to_bytes(2, 'big'))


# USB HID Usage Tables, page 0x07. Only physical key positions, never text,
# clipboard contents, system keys or shortcuts involving Ctrl/Alt/Meta.
KEYS = {
    **{'Key' + chr(65 + i): 4 + i for i in range(26)},
    **{'Digit' + digit: 30 + i for i, digit in enumerate('1234567890')},
    'Enter': 40, 'Backspace': 42, 'Tab': 43, 'Space': 44, 'Minus': 45, 'Equal': 46,
    'BracketLeft': 47, 'BracketRight': 48, 'Backslash': 49, 'Semicolon': 51, 'Quote': 52,
    'Backquote': 53, 'Comma': 54, 'Period': 55, 'Slash': 56, 'Home': 74, 'PageUp': 75,
    'Delete': 76, 'End': 77, 'PageDown': 78, 'ArrowRight': 79, 'ArrowLeft': 80,
    'ArrowDown': 81, 'ArrowUp': 82,
}
SHIFT = {'ShiftLeft': 2, 'ShiftRight': 32}


def uibc_keyboard(held):
    # Tables 22–24: HIDC, USB keyboard, input report, 8-byte default
    # descriptor (modifiers, reserved, six usages), one byte of padding.
    modifiers = sum(SHIFT.get(code, 0) for code in held)
    keys = bytes(sorted(KEYS[code] for code in held if code in KEYS))
    return (b'\x00\x01\x00\x12\x01\x00\x00\x00\x08' + bytes([modifiers, 0]) +
            keys.ljust(6, b'\x00') + b'\x00')


class InputMapper:
    """Viewer events (ui/mac-view.html) to UIBC packets. x and y arrive as
    0..1 of the picture and leave as pixels of the negotiated mode."""
    WHEEL_PIXELS = 48

    def __init__(self, width, height, devices=('mouse',)):
        self.width, self.height = width, height
        self.devices = devices
        self.held = set()
        self.pressed = None
        self.carry = [0.0, 0.0]

    def _point(self, m):
        x, y = float(m['x']), float(m['y'])
        if not (0 <= x <= 1 and 0 <= y <= 1):
            return None
        return round(x * (self.width - 1)), round(y * (self.height - 1))

    def handle(self, m):
        t = m.get('t')
        if t == 'release':
            return self.release()
        if t == 'k' and 'keyboard' in self.devices:
            if m.keys() - {'t', 'e', 'code'}:
                return []
            code = m.get('code')
            if code not in KEYS and code not in SHIFT:
                return []
            if m.get('e') == 'down' and code not in self.held:
                if code in KEYS and len(self.held.intersection(KEYS)) >= 6:
                    return []
                self.held.add(code)
            elif m.get('e') == 'up' and code in self.held:
                self.held.remove(code)
            else:
                return []
            return [uibc_keyboard(self.held)]
        if t == 'm' and ('mouse' in self.devices or 'singletouch' in self.devices):
            point = self._point(m)
            if m.get('e') == 'down' and m.get('b', 0) == 0 and point:
                self.pressed = point
                return [uibc_pointer(DOWN, *point)]
            if m.get('e') == 'move' and self.pressed and point:
                self.pressed = point
                return [uibc_pointer(MOVE, *point)]
            if m.get('e') == 'up' and self.pressed:
                return self._pointer_up(point)
            return []
        if t == 'wheel' and 'mouse' in self.devices:
            out = []
            for axis, key, type_id in ((0, 'dx', HSCROLL), (1, 'dy', VSCROLL)):
                self.carry[axis] += float(m.get(key, 0))
                notches = int(self.carry[axis] / self.WHEEL_PIXELS)
                if notches:
                    self.carry[axis] -= notches * self.WHEEL_PIXELS
                    out.append(uibc_scroll(type_id, notches))
            return out
        return []

    def _pointer_up(self, point=None):
        if not self.pressed:
            return []
        point, self.pressed = point or self.pressed, None
        return [uibc_pointer(UP, *point)]

    def release(self):
        out = self._pointer_up()
        self.carry = [0.0, 0.0]
        if self.held:
            self.held.clear()
            out.append(uibc_keyboard(self.held))
        return out
