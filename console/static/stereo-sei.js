// The robot sends HEVC Prefix SEI as Annex-B, with emulation prevention.
const STEREO_UUID = [0x4d,0x44,0x53,0x54,0x45,0x52,0x45,0x4f,0x50,0x41,0x49,0x52,0x56,0x31,0,1];

function readPayload(nal) {
  const rbsp = [];
  let zeros = 0;
  for (const value of nal.subarray(2)) {
    if (zeros >= 2 && value === 3) { zeros = 0; continue; }
    rbsp.push(value);
    zeros = value === 0 ? zeros + 1 : 0;
  }
  let start = 0;
  while (start + 2 <= rbsp.length) {
    let type = 0, size = 0;
    while (rbsp[start] === 255) { type += 255; start++; }
    type += rbsp[start++];
    while (rbsp[start] === 255) { size += 255; start++; }
    size += rbsp[start++];
    if (!Number.isInteger(size) || start + size > rbsp.length) break;
    if (type === 5 && size === 50 && STEREO_UUID.every((byte, i) => rbsp[start+i] === byte)) {
      const data = new DataView(Uint8Array.from(rbsp.slice(start+16,start+50)).buffer);
      if (data.getUint8(0) !== 1 || data.getUint8(1) !== 1) return null;
      const left = data.getBigUint64(10,true), right = data.getBigUint64(18,true);
      if (!left || !right) return null;
      return {left_seq:data.getUint32(2,true), right_seq:data.getUint32(6,true),
        left_mono_ns:String(left), right_mono_ns:String(right), unix_ns:String(data.getBigUint64(26,true))};
    }
    start += size;
  }
  return null;
}

export function stereoSEI(buffer) {
  const bytes = new Uint8Array(buffer);
  let start = null;
  for (let i=0; i+2<bytes.length; i++) {
    if (bytes[i] !== 0 || bytes[i+1] !== 0 || bytes[i+2] !== 1) continue;
    if (start !== null) {
      const found = readPayload(bytes.subarray(start,i));
      if (found) return found;
    }
    i += 2;
    start = (bytes[i+1] >> 1) === 39 ? i+1 : null;
  }
  return start === null ? null : readPayload(bytes.subarray(start));
}
