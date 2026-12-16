'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createObsVideo } = require('../obs-video');

function ts(pid, cc, start, data, flags = 0) {
  assert.ok(data.length <= 182);
  const p = Buffer.alloc(188, 0xff);
  p[0] = 0x47; p[1] = (pid >> 8) | (start ? 0x40 : 0); p[2] = pid & 255;
  p[3] = 0x30 | cc; p[4] = 183 - data.length; p[5] = flags;
  data.copy(p, 188 - data.length);
  return p;
}
function pes(type, marker) {
  return Buffer.from([0, 0, 1, 0xe0, 0, 0, 0x80, 0, 0, 0, 0, 0, 1, 9, 0xf0, 0, 0, 1, type, marker]);
}
function frame(type, marker) { return pes(type, marker).subarray(9); }

test('a sized video PES is ready on its last packet without a subsequent frame', () => {
  const frames = [];
  const video = createObsVideo((data, key) => frames.push({ data, key }));
  const first = pes(0x65, 7);
  first.writeUInt16BE(first.length - 6, 4);
  video.push(ts(256, 15, true, first.subarray(0, 12)));
  assert.equal(frames.length, 0);
  video.push(ts(256, 0, false, first.subarray(12)));
  assert.deepEqual(frames, [{ data: frame(0x65, 7), key: true }]);
});

test('fragmented transport emits complete video PES only and ignores other streams', () => {
  const frames = [];
  const video = createObsVideo(f => frames.push(f));
  const first = pes(0x65, 1);
  const stream = Buffer.concat([
    ts(44, 0, true, Buffer.from([0, 0, 1, 0xc0, 8])),
    ts(256, 0, true, first.subarray(0, 12)),
    ts(44, 1, true, Buffer.from([0, 0, 1, 0xe0, 99])),
    ts(256, 1, false, first.subarray(12)),
    ts(256, 2, true, pes(0x41, 2)),
    ts(256, 3, true, pes(0x41, 3))
  ]);
  for (let i = 0; i < stream.length; i += 7) video.push(stream.subarray(i, i + 7));
  assert.deepEqual(frames, [frame(0x65, 1), frame(0x41, 2)]);
});

test('loss, discontinuity and reset discard partial frames and wait for an IDR', () => {
  const frames = [];
  const v = createObsVideo(f => frames.push(f));
  const send = (...packets) => v.push(Buffer.concat(packets));
  send(ts(256, 0, true, pes(0x65, 1)), ts(256, 1, true, pes(0x41, 2)));
  send(ts(256, 3, true, pes(0x41, 3)), ts(256, 4, true, pes(0x65, 4)), ts(256, 5, true, pes(0x41, 5)));
  send(ts(256, 6, true, pes(0x41, 6), 0x80), ts(256, 7, true, pes(0x65, 7)), ts(256, 8, true, pes(0x41, 8)));
  v.reset();
  send(ts(256, 0, true, pes(0x41, 9)), ts(256, 1, true, pes(0x65, 10)), ts(256, 2, true, pes(0x41, 11)));
  assert.deepEqual(frames, [frame(0x65, 1), frame(0x65, 4), frame(0x65, 7), frame(0x65, 10)]);
});

test('corrupt packets and broken PES do not emit partial data', () => {
  const frames = [];
  const v = createObsVideo(f => frames.push(f));
  const corrupt = ts(100, 1, false, Buffer.from([1, 2])); corrupt[1] |= 0x80;
  const invalid = pes(0x65, 2); invalid.writeUInt16BE(100, 4);
  v.push(Buffer.concat([ts(100, 0, true, pes(0x65, 1)), corrupt, ts(100, 2, true, invalid), ts(100, 3, true, pes(0x65, 3)), ts(100, 4, true, pes(0x41, 4))]));
  assert.deepEqual(frames, [frame(0x65, 3)]);
});
