"""Experimental Miracast receiver companion: protocol, demux, UIBC, Wi-Fi
Direct approval policy, wpa_supplicant control boundary and the agent end
to end against tests/wfd_sim.py."""
import base64
import json
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'ui'))
sys.path.insert(0, str(HERE))
import frame_wfd as wfd  # noqa: E402
import frame_miracast_agent as agent_mod  # noqa: E402
import frame_miracast_p2p as p2p  # noqa: E402
import frame_miracastview  # noqa: E402
import wfd_sim  # noqa: E402

# The companion is Linux-only; these use Unix sockets, ptys and 127.0.0.2.
LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'Miracast companion runs on Linux')


def msg(text):
    out = wfd.Parser().feed(text.replace('\n', '\r\n').encode() if '\r\n' not in text else text.encode())
    assert len(out) == 1, out
    return out[0]


def req(method, cseq, body='', headers=''):
    b = body.encode()
    extra = 'Content-Type: text/parameters\r\nContent-Length: %d\r\n' % len(b) if b else ''
    return wfd.Parser().feed(('%s rtsp://localhost/wfd1.0 RTSP/1.0\r\nCSeq: %d\r\n%s%s\r\n' % (
        method, cseq, headers, extra)).encode() + b)[0]


def resp(cseq, status=200, headers=''):
    return wfd.Parser().feed(('RTSP/1.0 %d OK\r\nCSeq: %d\r\n%s\r\n' % (status, cseq, headers)).encode())[0]


def parse_out(data):
    return wfd.Parser().feed(data)[0]


M4 = ('wfd_video_formats: 00 00 02 04 00000080 00000000 00000000 00 0000 0000 00 none none\r\n'
      'wfd_presentation_URL: rtsp://192.168.49.1/wfd1.0/streamid=0 none\r\n'
      'wfd_client_rtp_ports: RTP/AVP/UDP;unicast 5000 0 mode=play\r\n'
      'wfd_uibc_capability: input_category_list=GENERIC;generic_cap_list=Mouse;hidc_cap_list=none;port=7239\r\n'
      'wfd_uibc_setting: enable\r\n')


def negotiate(session):
    out = session.receive(req('OPTIONS', 1, headers='Require: org.wfa.wfd1.0\r\n'))
    m2 = parse_out(out[1])
    session.receive(resp(m2.cseq))
    session.receive(req('GET_PARAMETER', 2, 'wfd_video_formats\r\n'))
    session.receive(req('SET_PARAMETER', 3, M4))
    out = session.receive(req('SET_PARAMETER', 4, 'wfd_trigger_method: SETUP\r\n'))
    m6 = parse_out(out[1])
    out = session.receive(resp(m6.cseq, headers='Session: abc;timeout=30\r\n'))
    m7 = parse_out(out[0])
    session.receive(resp(m7.cseq))
    return m6, m7


class RtspTest(unittest.TestCase):
    def test_parser_splits_partial_and_pipelined_messages(self):
        p = wfd.Parser()
        data = b'OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\nGET_PARAMETER x RTSP/1.0\r\nCSeq: 2\r\nContent-Length: 4\r\n\r\nabcd'
        got = []
        for i in range(len(data)):
            got += p.feed(data[i:i + 1])
        self.assertEqual([m.method for m in got], ['OPTIONS', 'GET_PARAMETER'])
        self.assertEqual(got[1].body, b'abcd')

    def test_parser_rejects_oversize_and_bad_length(self):
        with self.assertRaises(wfd.ProtocolError):
            wfd.Parser().feed(b'X' * (wfd.MAX_HEADER + 1))
        with self.assertRaises(wfd.ProtocolError):
            wfd.Parser().feed(b'SET_PARAMETER x RTSP/1.0\r\nCSeq: 1\r\nContent-Length: 999999999\r\n\r\n')
        with self.assertRaises(wfd.ProtocolError):
            wfd.Parser().feed(b'OPTIONS * RTSP/1.0\r\nno colon here\r\n\r\n')
        with self.assertRaises(wfd.ProtocolError):
            wfd.Parser().feed(b'OPTIONS * RTSP/1.0\r\nCSeq: x\r\n\r\n')[0].cseq

    def test_full_negotiation_reaches_playing(self):
        s = wfd.SinkSession(5000)
        m6, m7 = negotiate(s)
        self.assertEqual(m6.method, 'SETUP')
        self.assertEqual(m6.start.split()[1], 'rtsp://192.168.49.1/wfd1.0/streamid=0')
        self.assertIn('client_port=5000', m6.headers['transport'])
        self.assertEqual(m7.headers['session'], 'abc')
        self.assertEqual(s.state, 'playing')
        playing = [e for e in s.events if e[0] == 'playing']
        self.assertEqual((playing[0][1].width, playing[0][1].height, playing[0][1].fps), (1920, 1080, 30))
        self.assertIn(('uibc', 7239), s.events)

    def test_m1_reply_and_m2_request(self):
        s = wfd.SinkSession(5000)
        out = s.receive(req('OPTIONS', 1, headers='Require: org.wfa.wfd1.0\r\n'))
        reply, m2 = parse_out(out[0]), parse_out(out[1])
        self.assertEqual(reply.status, 200)
        self.assertIn('org.wfa.wfd1.0', reply.headers['public'])
        self.assertEqual((m2.method, m2.headers['require']), ('OPTIONS', 'org.wfa.wfd1.0'))
        refused = parse_out(wfd.SinkSession(5000).receive(req('OPTIONS', 1))[0])
        self.assertEqual(refused.status, 551)

    def test_m3_reports_only_known_parameters(self):
        s = wfd.SinkSession(5555)
        s.receive(req('OPTIONS', 1, headers='Require: org.wfa.wfd1.0\r\n'))
        out = parse_out(s.receive(req('GET_PARAMETER', 2, 'wfd_video_formats\r\nwfd_client_rtp_ports\r\n'
                                      'wfd_uibc_capability\r\nmicrosoft_cursor\r\n'))[0])
        params = wfd.parameters(out.body)
        self.assertEqual(params['wfd_client_rtp_ports'], 'RTP/AVP/UDP;unicast 5555 0 mode=play')
        self.assertNotIn('microsoft_cursor', params)
        self.assertIn('port=none', params['wfd_uibc_capability'])
        # The advertised CEA mask holds progressive modes only (Table 34).
        mask = int(params['wfd_video_formats'].split()[4], 16)
        for interlaced in (2, 4, 9, 14):
            self.assertFalse(mask & 1 << interlaced)

    def test_keepalive_and_state_errors(self):
        s = wfd.SinkSession(5000)
        self.assertEqual(parse_out(s.receive(req('GET_PARAMETER', 9))[0]).status, 200)
        self.assertEqual(parse_out(s.receive(req('GET_PARAMETER', 10, 'wfd_video_formats\r\n'))[0]).status, 455)
        self.assertEqual(parse_out(s.receive(req('PAUSE', 11))[0]).status, 501)
        s2 = wfd.SinkSession(5000)
        s2.receive(req('OPTIONS', 1, headers='Require: org.wfa.wfd1.0\r\n'))
        self.assertEqual(parse_out(s2.receive(req('SET_PARAMETER', 5, 'wfd_trigger_method: SETUP\r\n'))[0]).status, 455)

    def test_m4_rejects_unsupported_modes_and_wrong_port(self):
        s = wfd.SinkSession(5000)
        bad = M4.replace('00000080 00000000 00000000', '00000004 00000000 00000000')  # 480i
        self.assertEqual(parse_out(s.receive(req('SET_PARAMETER', 3, bad))[0]).status, 406)
        vesa = M4.replace('00000080 00000000 00000000', '00000000 00000001 00000000')
        self.assertEqual(parse_out(s.receive(req('SET_PARAMETER', 3, vesa))[0]).status, 406)
        port = M4.replace('unicast 5000', 'unicast 6000')
        self.assertEqual(parse_out(s.receive(req('SET_PARAMETER', 3, port))[0]).status, 406)

    def test_refused_setup_and_missing_session_close(self):
        s = wfd.SinkSession(5000)
        s.receive(req('OPTIONS', 1, headers='Require: org.wfa.wfd1.0\r\n'))
        s.receive(req('SET_PARAMETER', 3, M4))
        m6 = parse_out(s.receive(req('SET_PARAMETER', 4, 'wfd_trigger_method: SETUP\r\n'))[1])
        s.receive(resp(m6.cseq, 400))
        self.assertEqual(s.state, 'closed')
        self.assertIn('SETUP', s.events[-1][1])
        s = wfd.SinkSession(5000)
        s.receive(req('SET_PARAMETER', 3, M4))
        m6 = parse_out(s.receive(req('SET_PARAMETER', 4, 'wfd_trigger_method: SETUP\r\n'))[1])
        s.receive(resp(m6.cseq))
        self.assertEqual(s.state, 'closed')

    def test_teardown_trigger_and_idr_request(self):
        s = wfd.SinkSession(5000)
        negotiate(s)
        idr = parse_out(s.request_idr())
        self.assertEqual((idr.method, idr.body), ('SET_PARAMETER', b'wfd_idr_request\r\n'))
        out = s.receive(req('SET_PARAMETER', 20, 'wfd_trigger_method: TEARDOWN\r\n'))
        td = parse_out(out[1])
        self.assertEqual((td.method, td.headers['session']), ('TEARDOWN', 'abc'))
        s.receive(resp(td.cseq))
        self.assertEqual(s.state, 'closed')
        self.assertEqual(s.request_idr(), b'')

    def test_unexpected_responses_are_ignored(self):
        s = wfd.SinkSession(5000)
        self.assertEqual(s.receive(resp(999)), [])


class DemuxTest(unittest.TestCase):
    def feed(self, aus, faults=(), drop=()):
        mux, d, got, seq = wfd_sim.Muxer(), wfd.Demuxer(), [], 0
        for i, (au, key) in enumerate(aus):
            if 'idr-without-sps' in faults and key and i:
                au = au[au.index(b'\x00\x00\x00\x01\x65'):]
            packets = (mux.tables() if i % 10 == 0 else []) + mux.pes(au, 90000 + 3000 * i)
            packets += mux.pes(b'\x00' * 40, 0, wfd_sim.AUDIO_PID)
            for j in range(0, len(packets), 7):
                seq += 1
                if seq in drop:
                    continue
                head = bytes([0x80, 33]) + seq.to_bytes(2, 'big') + b'\x00' * 8
                got += d.push(head + b''.join(packets[j:j + 7]))
        self.last_seq = seq
        return d, got

    def test_access_units_round_trip_with_key_flags(self):
        aus = wfd_sim.synthetic_aus(25)
        d, got = self.feed(aus)
        self.assertEqual([(a.data, a.key) for a in got], aus[:-1])  # the last waits for the next PES
        self.assertEqual(got[1].pts, 93000)
        self.assertFalse(d.lost)

    def test_idr_without_sps_gets_cached_parameter_sets(self):
        aus = wfd_sim.synthetic_aus(21)
        d, got = self.feed(aus, faults=('idr-without-sps',))
        self.assertTrue(got[10].key)
        self.assertTrue(got[10].data.startswith(aus[0][0][:19]))

    def test_loss_marks_lost_until_next_keyframe(self):
        aus = wfd_sim.synthetic_aus(25)
        self.feed(aus[:19])
        late = self.last_seq - 2  # after the IDR at index 10
        d, got = self.feed(aus[:19], drop={late})
        self.assertTrue(d.lost)
        self.assertGreaterEqual(d.gaps, 1)
        d, got = self.feed(aus, drop={late})
        self.assertFalse(d.lost)  # the IDR at index 20 arrived

    def test_garbage_is_ignored(self):
        rng = random.Random(7)
        d = wfd.Demuxer()
        for _ in range(2000):
            d.push(bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 1400))))
        self.assertEqual(d.push(b'\x80\x21' + b'\x00' * 10), [])
        self.assertEqual(d.push(b'\x80\x60' + b'\x00' * 200), [])  # not MP2T

    def test_short_program_map_does_not_stop_video(self):
        d, mux = wfd.Demuxer(), wfd_sim.Muxer()
        pat = mux.tables()[0]
        broken = mux._packets(wfd_sim.PMT_PID, b'\x00\x02\xb0\x00', True)[0]
        self.assertEqual(d.push(b'\x80\x21' + bytes(10) + pat + broken), [])
        self.assertIsNone(d.video_pid)
        d.push(b'\x80\x21\x00\x01' + bytes(8) + b''.join(mux.tables()))
        self.assertEqual(d.video_pid, wfd_sim.VIDEO_PID)


class UibcTest(unittest.TestCase):
    def test_pointer_packet_layout(self):
        p = wfd.uibc_pointer(wfd.DOWN, 960, 540)
        # header: version 0, no timestamp, generic; length 14 (4 + 9 + pad)
        self.assertEqual(p, bytes.fromhex('0000000e') + bytes([0, 0, 6, 1, 0]) + (960).to_bytes(2, 'big') +
                         (540).to_bytes(2, 'big') + b'\x00')

    def test_scroll_units_and_direction(self):
        down = wfd.uibc_scroll(wfd.VSCROLL, 2)
        up = wfd.uibc_scroll(wfd.VSCROLL, -3)
        self.assertEqual(down[7:9], (0x4000 | 2).to_bytes(2, 'big'))
        self.assertEqual(up[7:9], (0x4000 | 0x2000 | 3).to_bytes(2, 'big'))

    def test_mapper_sends_drags_only_while_pressed(self):
        m = wfd.InputMapper(1920, 1080)
        self.assertEqual(m.handle({'t': 'm', 'e': 'move', 'x': .5, 'y': .5}), [])
        down = m.handle({'t': 'm', 'e': 'down', 'b': 0, 'x': 0, 'y': 1})
        self.assertEqual(down, [wfd.uibc_pointer(wfd.DOWN, 0, 1079)])
        self.assertEqual(m.handle({'t': 'm', 'e': 'move', 'x': 1, 'y': 0}), [wfd.uibc_pointer(wfd.MOVE, 1919, 0)])
        self.assertEqual(m.handle({'t': 'release'}), [wfd.uibc_pointer(wfd.UP, 1919, 0)])
        self.assertEqual(m.handle({'t': 'm', 'e': 'up', 'x': 0, 'y': 0}), [])
        self.assertEqual(m.handle({'t': 'm', 'e': 'down', 'b': 2, 'x': .1, 'y': .1}), [])  # right button
        self.assertEqual(m.handle({'t': 'm', 'e': 'down', 'b': 0, 'x': 1.5, 'y': .1}), [])  # outside
        self.assertEqual(m.handle({'t': 'wheel', 'dx': 0, 'dy': 40}), [])
        self.assertEqual(m.handle({'t': 'wheel', 'dx': 0, 'dy': 10}), [wfd.uibc_scroll(wfd.VSCROLL, 1)])
        with self.assertRaises((ValueError, TypeError, KeyError)):
            m.handle({'t': 'm', 'e': 'down', 'b': 0, 'x': 'nan?'})


class DiscoveryTest(unittest.TestCase):
    PHONE = 'aa:bb:cc:dd:ee:ff'

    def test_setup_advertises_a_primary_sink(self):
        cmds = p2p.Discovery.setup('Frame')
        self.assertIn('WFD_SUBELEM_SET 0 000600111c440032', cmds)
        self.assertIn('SET p2p_go_intent 0', cmds)
        self.assertEqual(cmds[-1], 'P2P_LISTEN')
        # Never set what can't be read back and restored.
        self.assertFalse(any(c.startswith(('SET device_type', 'SET config_methods')) for c in cmds))
        self.assertEqual(set(p2p.Discovery.SETTINGS), {'device_name', 'p2p_go_intent', 'wifi_display'})

    def test_teardown_touches_only_this_runs_groups_and_restores(self):
        cmds = p2p.Discovery.teardown({'p2p-wlan1-0'}, {'device_name': 'lab radio', 'wifi_display': '0', 'wfd': ''})
        self.assertIn('P2P_GROUP_REMOVE p2p-wlan1-0', cmds)
        self.assertFalse(any(c.endswith('*') for c in cmds))
        self.assertIn('SET device_name lab radio', cmds)
        # Exact bytes: no value at all is refused by wpa_supplicant 2.10.
        self.assertIn('WFD_SUBELEM_SET 0 ', cmds)
        self.assertNotIn('WFD_SUBELEM_SET 0', cmds)
        self.assertIn('SET wifi_display 0', cmds)
        self.assertIn('WFD_SUBELEM_SET 0 00000600101c440032',
                      p2p.Discovery.teardown(set(), {'wfd': '00000600101c440032'}))
        self.assertIn('SET device_name ', p2p.Discovery.teardown(set(), {'device_name': ''}))
        self.assertEqual([c for c in p2p.Discovery.teardown(set(), {}) if 'GROUP' in c], [])

    def test_unknown_sender_is_asked_never_auto_accepted(self):
        d = p2p.Discovery()
        acts = d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4 go_intent=15' % self.PHONE)
        self.assertEqual(acts[0][0], 'ask')
        self.assertEqual(d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4' % self.PHONE), [])  # one question
        self.assertEqual(d.answer(self.PHONE, False), [('cmd', 'P2P_REJECT %s' % self.PHONE), ('log', 'Refused %s' % self.PHONE)])
        self.assertEqual(d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4' % self.PHONE)[0][0], 'ask')

    def test_approval_connects_as_client_and_dedupes(self):
        d = p2p.Discovery()
        d.on_event('<3>P2P-PROV-DISC-PBC-REQ %s p2p_dev_addr=%s name="Galaxy"' % (self.PHONE, self.PHONE))
        self.assertEqual(d.answer(self.PHONE, True), [])  # prov-disc: approve, then wait for GO negotiation
        acts = d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4 go_intent=7' % self.PHONE)
        self.assertEqual(acts, [('cmd', 'P2P_CONNECT %s pbc go_intent=0' % self.PHONE)])
        self.assertEqual(d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4' % self.PHONE), [])

    def test_invitation_joins_the_senders_group(self):
        d = p2p.Discovery(allow=[self.PHONE.upper()])
        acts = d.on_event('<3>P2P-INVITATION-RECEIVED sa=11:22:33:44:55:66 go_dev_addr=%s bssid=12:00:00:00:00:01 '
                          'unknown-network' % self.PHONE)
        self.assertEqual(acts, [('cmd', 'P2P_CONNECT %s pbc join' % self.PHONE)])

    def test_pin_requests_are_ignored(self):
        d = p2p.Discovery(allow=[self.PHONE])
        acts = d.on_event('<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=1 go_intent=7' % self.PHONE)
        self.assertEqual(acts[0][0], 'log')

    def test_group_events(self):
        d = p2p.Discovery()
        acts = d.on_event('<3>P2P-GROUP-STARTED p2p-wlan1-0 client ssid="DIRECT-xy" freq=2437 '
                          'go_dev_addr=%s ip_addr=192.168.49.10 ip_mask=255.255.255.0 go_ip_addr=192.168.49.1' % self.PHONE.upper())
        g = acts[0][1]
        self.assertEqual((g.ifname, g.role, g.peer, g.go_ip, g.ip), ('p2p-wlan1-0', 'client', self.PHONE,
                                                                     '192.168.49.1', '192.168.49.10'))
        self.assertEqual(d.on_event('<3>P2P-GROUP-REMOVED p2p-wlan1-0 client reason=REQUESTED'),
                         [('removed', 'p2p-wlan1-0')])

    def test_wfd_subelements(self):
        self.assertEqual(p2p.wfd_rtsp_port('00000600101c440032'), 7236)
        self.assertTrue(p2p.is_source('00000600101c440032'))
        self.assertFalse(p2p.is_source('00000600111c440032'))
        self.assertEqual(p2p.wfd_rtsp_port(''), 0)

    def test_group_owner_role_is_refused(self):
        with self.assertRaises(RuntimeError):
            p2p.address(p2p.Group('p2p-wlan1-0', 'GO', self.PHONE))


class FakeWpa:
    """A Unix datagram server speaking wpa_supplicant's control protocol."""
    def __init__(self, events=(), peer='', interfaces='p2p-dev-wlan1\nwlan1', status='wpa_state=DISCONNECTED',
                 directory=None, name='p2p-dev-wlan1', fail=()):
        self.dir = directory or tempfile.mkdtemp()
        self.path = os.path.join(self.dir, name)
        self.interfaces, self.status, self.fail = interfaces, status, set(fail)
        self.wfd = ''  # WFD subelement 0, as WFD_SUBELEM_GET 0 reports it
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(self.path)
        self.commands, self.events, self.peer = [], list(events), peer
        self.attached = None
        self.stop = False
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        with self.sock:
            self._serve()

    def _serve(self):
        self.sock.settimeout(0.1)
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                if self.attached and self.events:
                    self.sock.sendto(self.events.pop(0).encode(), self.attached)
                continue
            except OSError:
                return
            cmd = data.decode()
            self.commands.append(cmd)
            if cmd in self.fail:
                reply = 'FAIL'
            elif cmd == 'ATTACH':
                self.attached = addr
                reply = 'OK'
            elif cmd.startswith('P2P_PEER'):
                reply = self.peer
            elif cmd == 'INTERFACES':
                reply = self.interfaces
            elif cmd == 'STATUS':
                reply = self.status
            elif cmd.startswith('GET '):
                reply = 'old-' + cmd[4:]
            elif cmd == 'WFD_SUBELEM_GET 0':
                reply = self.wfd
            elif cmd == 'WFD_SUBELEM_SET 0':
                reply = 'FAIL'  # wpa_supplicant 2.10: no value is refused
            elif cmd.startswith('WFD_SUBELEM_SET 0 '):
                self.wfd = cmd[len('WFD_SUBELEM_SET 0 '):]
                reply = 'OK'
            elif cmd == 'SET bad value':
                reply = 'FAIL'
            else:
                reply = 'OK'
            if self.attached and self.attached != addr:
                self.sock.sendto(b'<3>CTRL-EVENT-SCAN-STARTED', addr)  # unsolicited noise on the command socket
            self.sock.sendto(reply.encode(), addr)


@LINUX
class WpaBoundaryTest(unittest.TestCase):
    PHONE = 'aa:bb:cc:dd:ee:ff'

    def run_helper(self, fake, answer, seconds=2, handoff=None, address=None):
        args = mock.Mock(name='args', allow=[], seconds=seconds, handoff=handoff)
        args.name = 'Frame Test'
        ctrl, mon = p2p.WpaCtrl(fake.path), p2p.WpaCtrl(fake.path)
        logs = []
        try:
            with mock.patch.object(p2p, 'address', address or (lambda g: '192.168.49.1')):
                p2p.run(args, ctrl, mon, ask=lambda req, name: answer(req, name), log=logs.append,
                        ctrl_path=fake.path)
        finally:
            ctrl.close()
            mon.close()
            fake.stop = True
        return logs

    def test_approved_sender_is_handed_off_and_cleaned_up(self):
        fake = FakeWpa([
            '<3>P2P-PROV-DISC-PBC-REQ %s p2p_dev_addr=%s' % (self.PHONE, self.PHONE),
            '<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4 go_intent=7' % self.PHONE,
            '<3>P2P-GROUP-STARTED p2p-wlan1-0 client ssid="DIRECT-ab" freq=2437 go_dev_addr=%s' % self.PHONE,
        ], peer='%s\ndevice_name=Galaxy S25\nwfd_subelems=00000600101c440032\n' % self.PHONE)
        asked = []
        with tempfile.TemporaryDirectory() as d:
            handoff = os.path.join(d, 'h.json')
            logs = self.run_helper(fake, lambda r, n: asked.append((r.addr, n)) or True, handoff=handoff)
            self.assertEqual(json.loads(Path(handoff).read_text()), {'source': None})  # cleared on exit
            self.assertEqual(oct(os.stat(handoff).st_mode & 0o777), '0o600')
        self.assertEqual(asked, [(self.PHONE, 'Galaxy S25')])
        self.assertIn('P2P_CONNECT %s pbc go_intent=0' % self.PHONE, fake.commands)
        self.assertIn('Connected: sender RTSP at 192.168.49.1:7236', logs)
        setup = p2p.Discovery.setup('Frame Test')
        self.assertEqual([c for c in fake.commands if c in setup], setup)
        saved = {k: 'old-' + k for k in p2p.Discovery.SETTINGS}
        cleanup = p2p.Discovery.teardown({'p2p-wlan1-0'}, saved)
        self.assertEqual(fake.commands[-len(cleanup):], cleanup)
        self.assertNotIn('P2P_GROUP_REMOVE *', fake.commands)
        self.assertEqual(fake.wfd, '')  # the sink IE is really gone, not just asked to go
        self.assertIn('WFD_SUBELEM_SET 0 000600111c440032', fake.commands)
        self.assertIn('SET device_name old-device_name', cleanup)

    def test_refused_sender_never_connects(self):
        fake = FakeWpa(['<3>P2P-GO-NEG-REQUEST %s dev_passwd_id=4 go_intent=7' % self.PHONE],
                       peer='device_name=Stranger')
        self.run_helper(fake, lambda r, n: False, seconds=1)
        self.assertIn('P2P_REJECT %s' % self.PHONE, fake.commands)
        self.assertFalse(any(c.startswith('P2P_CONNECT') for c in fake.commands))

    def test_failed_addressing_removes_the_group(self):
        fake = FakeWpa(['<3>P2P-GROUP-STARTED p2p-wlan1-0 client ssid="x" go_dev_addr=%s' % self.PHONE])

        def no_address(group):
            raise RuntimeError('no lease')
        logs = self.run_helper(fake, lambda r, n: False, seconds=1, address=no_address)
        self.assertIn('P2P_GROUP_REMOVE p2p-wlan1-0', fake.commands)
        self.assertIn('Group failed: no lease', logs)

    def test_busy_radios_are_refused_before_any_change(self):
        fake = FakeWpa(interfaces='p2p-dev-wlan1\np2p-wlan1-3\nwlan1')
        with self.assertRaisesRegex(RuntimeError, 'already has a Wi-Fi Direct group'):
            self.run_helper(fake, lambda r, n: True, seconds=1)
        self.assertFalse(any(c.startswith(('SET', 'P2P_', 'WFD_')) for c in fake.commands))
        d = tempfile.mkdtemp()
        station = FakeWpa(directory=d, name='wlan1', status='wpa_state=COMPLETED\nssid=HomeWifi')
        fake = FakeWpa(directory=d)
        with self.assertRaisesRegex(RuntimeError, 'connected to "HomeWifi"'):
            self.run_helper(fake, lambda r, n: True, seconds=1)
        station.stop = True
        self.assertFalse(any(c.startswith(('SET', 'P2P_', 'WFD_')) for c in fake.commands))

    def assert_restored(self, fake):
        saved = {k: 'old-' + k for k in p2p.Discovery.SETTINGS}
        cleanup = p2p.Discovery.teardown(set(), saved)
        self.assertEqual(fake.commands[-len(cleanup):], cleanup)

    def test_existing_wfd_value_is_put_back(self):
        fake = FakeWpa()
        fake.wfd = '00000600101c440032'
        self.run_helper(fake, lambda r, n: False, seconds=1)
        self.assertEqual(fake.wfd, '00000600101c440032')

    def test_partial_setup_is_undone(self):
        fake = FakeWpa(fail={'SET p2p_go_intent 0'})
        with self.assertRaisesRegex(RuntimeError, 'refused "SET p2p_go_intent'):
            self.run_helper(fake, lambda r, n: True, seconds=1)
        self.assertIn('SET device_name Frame Test', fake.commands)
        self.assert_restored(fake)
        self.assertIn('SET device_name old-device_name', fake.commands)
        self.assertEqual(fake.wfd, '')

    def test_failed_attach_is_undone(self):
        fake = FakeWpa(fail={'ATTACH'})
        with self.assertRaisesRegex(RuntimeError, 'watch wpa_supplicant'):
            self.run_helper(fake, lambda r, n: True, seconds=1)
        self.assert_restored(fake)

    def test_unwritable_handoff_still_restores(self):
        fake = FakeWpa()
        with self.assertRaises(OSError):
            self.run_helper(fake, lambda r, n: True, seconds=1, handoff='/nonexistent/dir/h.json')
        self.assert_restored(fake)

    def test_refused_setup_command_stops(self):
        fake = FakeWpa()
        ctrl, mon = p2p.WpaCtrl(fake.path), p2p.WpaCtrl(fake.path)
        args = mock.Mock(allow=[], seconds=1, handoff=None)
        args.name = 'bad value'
        with mock.patch.object(p2p.Discovery, 'setup', staticmethod(lambda name: ['SET ' + name])):
            with self.assertRaises(RuntimeError):
                p2p.run(args, ctrl, mon, log=lambda m: None, ctrl_path=fake.path)
        ctrl.close()
        mon.close()
        fake.stop = True


@LINUX
class TerminalPromptTest(unittest.TestCase):
    def ask_on_pty(self, reply, name='Galaxy S25'):
        import pty
        import select
        master, slave = pty.openpty()
        try:
            os.write(master, reply)
            ok = p2p.ask_tty(p2p.Request('aa:bb:cc:dd:ee:ff', 'connect'), name, tty=os.ttyname(slave))
            out = b''
            while b'[y/N]' not in out:
                self.assertTrue(select.select([master], [], [], 2)[0], 'Missing terminal prompt')
                out += os.read(master, 1024)
            return (0 if ok else 3), out
        finally:
            os.close(master)
            os.close(slave)

    def test_yes_and_no_on_a_real_terminal(self):
        self.assertEqual(self.ask_on_pty(b'y\n')[0], 0)
        self.assertEqual(self.ask_on_pty(b'yes\n')[0], 0)
        self.assertEqual(self.ask_on_pty(b'n\n')[0], 3)
        self.assertEqual(self.ask_on_pty(b'\n')[0], 3)

    def test_sender_names_cannot_drive_the_terminal(self):
        code, out = self.ask_on_pty(b'n\n', name='Evil\x1b[2J\x07\rname' + 'x' * 200)
        prompt = out[:out.index(b'[y/N]')]
        self.assertNotIn(b'\x1b', prompt)
        self.assertNotIn(b'\x07', prompt)
        self.assertIn(b'"Evil[2Jname', prompt)
        self.assertLess(len(prompt), 140)

    def test_no_terminal_means_no(self):
        self.assertFalse(p2p.ask_tty(p2p.Request('aa:bb:cc:dd:ee:ff', 'connect'), 'x', tty='/nonexistent/tty'))


class SourceValidationTest(unittest.TestCase):
    def test_local_ipv4_only(self):
        self.assertEqual(agent_mod.parse_source('192.168.49.1:7236'), ('192.168.49.1', 7236))
        self.assertEqual(agent_mod.parse_source('127.0.0.1:1'), ('127.0.0.1', 1))
        for bad in ('8.8.8.8:7236', 'phone.local:7236', '192.168.49.1', '192.168.49.1:0', '192.168.49.1:70000', '', None):
            with self.assertRaises(ValueError):
                agent_mod.parse_source(bad)

    def test_handoff_reader_rejects_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'h.json')
            self.assertIsNone(frame_miracastview.read_handoff(path))
            for content, want in (('{"source": "192.168.49.1:7236"}', '192.168.49.1:7236'),
                                  ('{"source": "1.1.1.1:7236"}', None), ('not json', None), ('[]', None),
                                  ('{"source": null}', None)):
                Path(path).write_text(content)
                self.assertEqual(frame_miracastview.read_handoff(path), want)


class WsClient:
    def __init__(self, port, path):
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(('GET %s HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                           'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n' % (path, key)).encode())
        head = b''
        while b'\r\n\r\n' not in head:
            head += self.sock.recv(1)
        self.status = int(head.split()[1])

    def recv(self):
        h = self._exact(2)
        n = h[1] & 0x7f
        if n == 126:
            n = struct.unpack('!H', self._exact(2))[0]
        elif n == 127:
            n = struct.unpack('!Q', self._exact(8))[0]
        data = self._exact(n)
        return (json.loads(data) if h[0] & 0x0f == 1 else data) if h[0] & 0x0f != 8 else None

    def _exact(self, n):
        b = b''
        while len(b) < n:
            chunk = self.sock.recv(n - len(b))
            if not chunk:
                raise ConnectionError
            b += chunk
        return b

    def send(self, obj):
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        head = bytes([0x81, 0x80 | len(data)]) if len(data) < 126 else bytes([0x81, 0xfe]) + struct.pack('!H', len(data))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


@LINUX
class AgentEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.stdin.close()
            p.wait(10)
            p.stdout.close()

    def start_agent(self, source):
        env = dict(os.environ, FRAME_MAC_VIEW_TOKEN='tok', FRAME_MIRACAST_SOURCE=source or '')
        if not source:
            env.pop('FRAME_MIRACAST_SOURCE')
        p = subprocess.Popen([sys.executable, str(HERE.parent / 'ui' / 'frame_miracast_agent.py'), 'serve',
                              '--page', str(HERE.parent / 'ui' / 'mac-view.html'), '--exit-on-eof'],
                             env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        port = int(p.stdout.readline().rsplit(':', 1)[1])
        return port

    def call(self, port, path, method='GET', **q):
        q.setdefault('k', 'tok')
        url = 'http://127.0.0.1:%d%s?%s' % (port, path, '&'.join('%s=%s' % kv for kv in q.items()))
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method=method, data=b'' if method == 'POST' else None)) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def wait_state(self, port, state, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.call(port, '/status')[1]['miracast']
            if st['state'] == state:
                return st
            time.sleep(0.1)
        self.fail('never reached %s: %s' % (state, st))

    def test_cast_reaches_the_viewer_with_input_and_teardown(self):
        sim = wfd_sim.SimSource().start()
        port = self.start_agent('127.0.0.1:%d' % sim.port)
        self.assertEqual(self.call(port, '/status', k='wrong')[0], 403)
        st = self.wait_state(port, 'playing')
        self.assertEqual(st['mode'], '1920x1080@30')
        self.assertEqual(self.call(port, '/displays')[1]['displays'][0]['src'], 'display:miracast')
        self.assertEqual(sim.m3_reply.keys(), {'wfd_video_formats', 'wfd_audio_codecs', 'wfd_client_rtp_ports',
                                               'wfd_uibc_capability'})
        self.assertEqual(self.call(port, '/ticket', 'POST', src='display:other')[0], 400)
        ticket = self.call(port, '/ticket', 'POST', src='display:miracast')[1]['ticket']
        bogus = WsClient(port, '/stream?src=display:miracast&t=bogus')
        self.addCleanup(bogus.sock.close)
        self.assertEqual(bogus.status, 403)
        ws = WsClient(port, '/stream?src=display:miracast&t=%s' % ticket)
        self.addCleanup(ws.sock.close)
        self.assertEqual(ws.status, 101)
        hello, info = ws.recv(), ws.recv()
        self.assertEqual(hello['t'], 'hello')
        self.assertEqual((info['t'], info['input']), ('info', True))
        ws.send({'t': 'ack'})
        # The first binary frame is a keyframe with SPS; header is !BQII.
        frames = [ws.recv() for _ in range(30)]
        frames = [f for f in frames if isinstance(f, bytes)]
        self.assertTrue(frames[0][0] & 1)
        self.assertEqual(frames[0][17:22], b'\x00\x00\x00\x01\x67')
        sent = {au for au, _ in sim.sent_aus}
        self.assertTrue(all(f[17:] in sent for f in frames))
        seqs = [struct.unpack('!I', f[9:13])[0] for f in frames]
        self.assertEqual(seqs, sorted(seqs))
        # Viewer input becomes UIBC at the sender.
        ws.send({'t': 'm', 'e': 'down', 'b': 0, 'x': 0.5, 'y': 0.5, 'i': 1})
        ws.send({'t': 'm', 'e': 'up', 'b': 0, 'x': 0.5, 'y': 0.5})
        ws.send({'t': 'key-frame'})
        deadline = time.monotonic() + 5
        while len(sim.uibc_packets) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(sim.uibc_packets[:2], [wfd.uibc_pointer(wfd.DOWN, 960, 540), wfd.uibc_pointer(wfd.UP, 960, 540)])
        self.assertGreaterEqual(sim.idr_requests, 1)
        # A datagram from anyone but the sender is dropped.
        before = self.call(port, '/status')[1]['miracast']
        rtp_port = int(sim.m3_reply['wfd_client_rtp_ports'].split()[1])
        rogue = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(rogue.close)
        rogue.bind(('127.0.0.2', 0))
        rogue.sendto(b'\x80\x21' + b'\x00' * 200, ('127.0.0.1', rtp_port))
        time.sleep(0.3)
        self.assertEqual(self.call(port, '/status')[1]['miracast']['foreign'], before['foreign'] + 1)
        # The sender ends the cast: the viewer is told and the receiver waits again.
        sim.teardown_event.set()
        msgs = []
        while True:
            m = ws.recv()
            if m is None or (isinstance(m, dict) and m.get('t') == 'close'):
                msgs.append(m)
                break
        self.assertEqual(msgs[-1], {'t': 'close', 'reason': 'the sender stopped casting'})
        sim.done.wait(5)
        self.assertIn('teardown-from-trigger', sim.log)
        self.wait_state(port, 'waiting')
        self.assertEqual(self.call(port, '/displays')[1]['displays'], [])
        sim.stop()

    def test_failures_leave_the_receiver_waiting(self):
        for fault, expect in (('refuse-setup', 'refused SETUP'), ('bad-mode', 'closed the connection'),
                              ('close-after-m3', 'closed the connection')):
            with self.subTest(fault=fault):
                sim = wfd_sim.SimSource(faults=[fault]).start()
                with mock.patch.object(agent_mod, 'NEGOTIATE_SECONDS', 2):
                    agent = agent_mod.Agent('tok', HERE.parent / 'ui' / 'mac-view.html', ('127.0.0.1', sim.port))
                    agent_mod.NEGOTIATE_SECONDS = 2
                    try:
                        agent.link._session(('127.0.0.1', sim.port))
                    except (OSError, wfd.ProtocolError) as e:
                        agent.set_state('waiting', str(e))
                    agent.link._close()
                st = agent.status()['miracast']
                if fault == 'bad-mode':
                    self.assertIn('m4:406', sim.log)  # the sink refused an interlaced, unadvertised mode
                self.assertEqual(st['state'], 'waiting')
                self.assertIn(expect, st['message'])
                sim.stop()

    def test_unreachable_sender_and_source_switch(self):
        port = self.start_agent(None)
        st = self.wait_state(port, 'waiting')
        self.assertIn('approved sender', st['message'])
        self.assertEqual(self.call(port, '/source', 'POST', addr='8.8.8.8:7236')[0], 400)
        closed = socket.create_server(('127.0.0.1', 0))
        dead = closed.getsockname()[1]
        closed.close()
        self.assertEqual(self.call(port, '/source', 'POST', addr='127.0.0.1:%d' % dead)[1],
                         {'source': '127.0.0.1:%d' % dead})
        time.sleep(1)
        self.assertIn('Waiting for the sender at 127.0.0.1', self.call(port, '/status')[1]['miracast']['message'])
        sim = wfd_sim.SimSource().start()
        self.call(port, '/source', 'POST', addr='127.0.0.1:%d' % sim.port)
        self.wait_state(port, 'playing')
        self.call(port, '/source', 'POST')  # cleared: the session ends with a teardown from the sink
        self.wait_state(port, 'waiting')
        sim.done.wait(5)
        self.assertIn('teardown-from-sink', sim.log)
        sim.stop()


if __name__ == '__main__':
    unittest.main()
