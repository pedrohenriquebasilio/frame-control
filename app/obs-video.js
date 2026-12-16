'use strict';

const PACKET_SIZE = 188;
const MAX_PES = 8 * 1024 * 1024;

function createObsVideo(onFrame) {
  let pending = Buffer.alloc(0);
  let pid = null;
  let counter = null;
  let parts = [];
  let size = 0;
  let recovering = true;

  function discard() {
    parts = [];
    size = 0;
    recovering = true;
  }

  function finish() {
    if (!size) return;
    const pes = Buffer.concat(parts, size);
    parts = [];
    size = 0;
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
    let idr = false;
    let aud = false;
    for (let i = 0; i + 3 < frame.length; i++) {
      if (frame[i] === 0 && frame[i + 1] === 0 && frame[i + 2] === 1) {
        const type = frame[i + 3] & 31;
        if (type === 5) idr = true;
        if (type === 9) aud = true;
      }
    }
    if (!aud) { discard(); return; }
    if (recovering && !idr) return;
    recovering = false;
    onFrame(frame);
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
      if (length > 183 || 5 + length > PACKET_SIZE) {
        if (packetPid === pid) { discard(); counter = null; }
        return;
      }
      if (length) discontinuity = !!(p[5] & 0x80);
      offset = 5 + length;
    }
    const hasPayload = !!(control & 1) && offset < PACKET_SIZE;
    const payload = p.subarray(offset);
    if (pid === null && !damaged && hasPayload && start && payload.length >= 4 && payload[0] === 0 && payload[1] === 0 && payload[2] === 1 && payload[3] === 0xe0) {
      pid = packetPid;
    }
    if (packetPid !== pid) return;
    if (damaged || discontinuity) { discard(); counter = null; }
    if (damaged || !hasPayload) return;
    const cc = p[3] & 15;
    if (counter !== null && cc !== ((counter + 1) & 15)) discard();
    counter = cc;
    if (start) {
      finish();
      if (payload.length < 4 || payload[0] !== 0 || payload[1] !== 0 || payload[2] !== 1 || payload[3] !== 0xe0) { discard(); return; }
    } else if (!size) return;
    if (size + payload.length > MAX_PES) { discard(); return; }
    parts.push(payload);
    size += payload.length;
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
      // Limit retained input even when callers supply a large chunk.
      let pos = 0;
      while (pos < chunk.length) {
        const take = Math.min(chunk.length - pos, PACKET_SIZE * 2 - pending.length);
        pending = Buffer.concat([pending, chunk.subarray(pos, pos + take)]);
        pos += take;
        while (pending.length >= PACKET_SIZE) {
          if (pending[0] !== 0x47 || (pending.length >= PACKET_SIZE * 2 && pending[PACKET_SIZE] !== 0x47)) {
            discard();
            counter = null;
            pending = pending.subarray(1);
            continue;
          }
          packet(pending.subarray(0, PACKET_SIZE));
          pending = pending.subarray(PACKET_SIZE);
        }
      }
    },
    reset
  };
}

module.exports = { createObsVideo };
