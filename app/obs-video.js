'use strict';

const PACKET_SIZE = 188;
const MAX_PES = 8 * 1024 * 1024;
const START_CODE = Buffer.from([0, 0, 1]);

function createObsVideo(onFrame) {
  let pending = Buffer.alloc(0);
  let pid = null;
  let counter = null;
  let parts = [];
  let size = 0;
  let expected = 0;
  let recovering = true;

  function discard() {
    parts = [];
    size = 0;
    expected = 0;
    recovering = true;
  }

  function finish() {
    if (!size) return;
    const pes = Buffer.concat(parts, size);
    parts = [];
    size = 0;
    expected = 0;
    if (pes.length < 9 || pes[0] !== 0 || pes[1] !== 0 || pes[2] !== 1 || pes[3] !== 0xe0 || (pes[6] & 0xc0) !== 0x80) {
      discard();
      return;
    }
    const declared = pes.readUInt16BE(4);
    const end = declared ? 6 + declared : pes.length;
    const start = 9 + pes[8];
    if (end !== pes.length || start > end) {
      discard();
      return;
    }
    const frame = pes.subarray(start, end);
    let slice = 0;
    let aud = false;
    for (let i = frame.indexOf(START_CODE); i >= 0; i = frame.indexOf(START_CODE, i + 4)) {
      const type = frame[i + 3] & 31;
      if (type === 9) aud = true;
      if (type === 1 || type === 5) {
        slice = type;
        break;
      }
    }
    if (!aud || !slice) { discard(); return; }
    const idr = slice === 5;
    if (recovering && !idr) return;
    recovering = false;
    onFrame(frame, idr);
  }

  function packet(p) {
    const packetPid = ((p[1] & 31) << 8) | p[2];
    const start = !!(p[1] & 0x40);
    const control = (p[3] >> 4) & 3;
    const damaged = !!(p[1] & 0x80) || !!(p[3] & 0xc0) || control === 0;
    let offset = 4;
    let discontinuity = false;
    if (control & 2) {
      const length = p[4];
      if (5 + length > PACKET_SIZE) {
        if (packetPid === pid) { discard(); counter = null; }
        return;
      }
      if (length) discontinuity = !!(p[5] & 0x80);
      offset = 5 + length;
    }
    const hasPayload = !!(control & 1) && offset < PACKET_SIZE;
    const payload = p.subarray(offset);
    const videoStart = start && payload.length >= 4 && payload.readUInt32BE() === 0x000001e0;
    if (pid === null && !damaged && hasPayload && videoStart) pid = packetPid;
    if (packetPid !== pid) return;
    if (damaged || discontinuity) { discard(); counter = null; }
    if (damaged || !hasPayload) return;
    const cc = p[3] & 15;
    if (counter !== null && cc !== ((counter + 1) & 15)) discard();
    counter = cc;
    if (start) {
      finish();
      if (!videoStart) { discard(); return; }
      // FFmpeg leaves the size at zero for a frame too large for a 16-bit
      // PES length. Only those frames have to wait for the next start.
      const declared = payload.length >= 6 ? payload.readUInt16BE(4) : 0;
      expected = declared ? declared + 6 : 0;
    } else if (!size) return;
    if (size + payload.length > MAX_PES) { discard(); return; }
    parts.push(payload);
    size += payload.length;
    if (expected && size >= expected) finish();
  }

  function reset() {
    pending = Buffer.alloc(0);
    pid = null;
    counter = null;
    discard();
  }

  return {
    push(chunk) {
      if (!Buffer.isBuffer(chunk)) throw new TypeError('chunk must be a Buffer');
      const data = pending.length ? Buffer.concat([pending, chunk]) : chunk;
      let pos = 0;
      while (pos + PACKET_SIZE <= data.length) {
        if (data[pos] !== 0x47 || (pos + PACKET_SIZE * 2 <= data.length && data[pos + PACKET_SIZE] !== 0x47)) {
          discard();
          counter = null;
          pos++;
          continue;
        }
        packet(data.subarray(pos, pos + PACKET_SIZE));
        pos += PACKET_SIZE;
      }
      pending = data.subarray(pos);
    },
    reset
  };
}

module.exports = { createObsVideo };
