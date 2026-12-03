import assert from 'node:assert/strict';
import {stereoSEI} from './static/stereo-sei.js';
import {alignStereo, createStereoSession} from './static/stereo.js';

const uuid=Buffer.from('4d4453544552454f5041495256310001','hex');
const pair=Buffer.alloc(34);
pair[0]=pair[1]=1;
pair.writeUInt32LE(10,2);pair.writeUInt32LE(12,6);
const t=4738295910000000n;
pair.writeBigUInt64LE(t,10);pair.writeBigUInt64LE(t+200000n,18);
pair.writeBigUInt64LE(1795932769000000000n,26);
function escape(rbsp) {
  const out=[];
  let zeros=0;
  for (const byte of rbsp) {
    if (zeros>=2&&byte<=3) {out.push(3);zeros=0;}
    out.push(byte);
    zeros=byte===0?zeros+1:0;
  }
  return out;
}
const bytes=Uint8Array.from([0,0,0,1,78,1,...escape([5,50,...uuid,...pair,128]),0,0,1,2,1,128]);
assert.equal(stereoSEI(bytes.buffer).left_mono_ns,String(t));
assert.equal(stereoSEI(bytes.buffer).right_seq,12);
assert.equal(stereoSEI(bytes.slice(0,23).buffer),null);
assert.equal(stereoSEI(Uint8Array.of(0,0,1,2,1).buffer),null);

const exposure=t+100000n;
const imu=dt=>({sample_ts_ns:String(exposure+BigInt(dt)*1_000_000n),gyro:[0,0,0],accel:[0,0,0],online:1});
const joint=dt=>({sample_ts_ns:imu(dt).sample_ts_ns,position:Array(7).fill(0),velocity:Array(7).fill(0),online_mask:127});
const batches=[{body_imu:[imu(-5),imu(5)],gimbal_imu:[imu(-11),imu(9)],joints:[joint(-12),joint(8)]}];
const aligned=alignStereo(stereoSEI(bytes.buffer),batches);
assert.equal(aligned.eye_offset_ms,.2);
assert.equal(aligned.aligned,true);
assert.equal(aligned.stereo_synced,true);
assert.equal(aligned.sensors_aligned,true);
assert.equal(aligned.samples.joints.after_ms,8);
assert.equal(alignStereo(stereoSEI(bytes.buffer),[{...batches[0],joints:[joint(-31),joint(12)]}]).aligned,false);
assert.equal(alignStereo(stereoSEI(bytes.buffer),[{...batches[0],gimbal_imu:[imu(-2)]}]).aligned,false);
for (const invalid of [null,NaN,Infinity,'0']) {
  const broken={...imu(-2),accel:[invalid,0,0]};
  assert.equal(alignStereo(stereoSEI(bytes.buffer),[{...batches[0],body_imu:[broken,imu(5)]}]).sensors_aligned,false);
}
const invalidWheel={...joint(8),velocity:[0,0,NaN,0,0,0,0]};
assert.equal(alignStereo(stereoSEI(bytes.buffer),[{...batches[0],joints:[joint(-12),invalidWheel]}]).aligned,false);
const slowPair={left_mono_ns:String(exposure-50_000_000n),right_mono_ns:String(exposure+50_000_000n)};
const desynced=alignStereo(slowPair,batches);
assert.equal(desynced.eye_offset_ms,100);
assert.equal(desynced.sensors_aligned,true);
assert.equal(desynced.stereo_synced,false);
assert.equal(desynced.aligned,false);
console.log('Stereo SEI + device clock alignment passed');

// Present a decoded frame first, then deliver its worker SEI without another frame or sensor batch.
let onPresented, worker;
const elements = {
  'stereo-video': {videoWidth:640,videoHeight:960,play:async()=>{},pause(){},
    requestVideoFrameCallback(callback){onPresented=callback;return 1;},cancelVideoFrameCallback(){}},
  'stereo-pair': {getContext:()=>({drawImage(){}})},
  'stereo-state': {}, 'stereo-save': {}, 'stereo-record': {}, 'stereo-record-state': {},
};
globalThis.document={getElementById:id=>elements[id]};
globalThis.RTCRtpScriptTransform=class {};
globalThis.Worker=class { constructor(){worker=this;} terminate(){} };
try {
  const session=createStereoSession();
  session.attach({});
  assert.equal(session.canPreview,false);
  session.negotiated('inactive');
  assert.equal(session.canPreview,false);
  session.negotiated('recvonly');
  assert.equal(session.canPreview,true);
  session.preview(true);
  onPresented(0,{rtpTimestamp:70});
  worker.onmessage({data:{rtp:70,timing:stereoSEI(bytes.buffer)}});
  assert.equal(session.summary().eye_timed_frames,1);
  assert.match(elements['stereo-state'].textContent,/0\.200 ms/);
  onPresented(0,{rtpTimestamp:71});
  assert.doesNotMatch(elements['stereo-state'].textContent,/0\.200 ms/);
  assert.equal(session.summary().latest,null);
  session.close();
} finally {
  delete globalThis.document;
  delete globalThis.RTCRtpScriptTransform;
  delete globalThis.Worker;
}

// Capture can receive PNG callbacks and SEI in a different order than decoded pixels.
const {StereoSequence}=await import('./static/stereo.js');
const captures=[];
const sheet={toBlob(callback){captures.push(callback);}};
const recording=new StereoSequence();
const timing=stereoSEI(bytes.buffer);
recording.frame(100,sheet,null);
recording.frame(101,sheet,{...timing,left_seq:11});
recording.frame(102,sheet,null);
recording.frame(103,sheet,timing); // encoding backpressure
recording.batch({batch_seq:57,...batches[0]});
recording.batch({batch_seq:60,...batches[0]});
recording.batch({batch_seq:60,...batches[0]});
recording.timing(100,timing);
const oldReader=globalThis.FileReader;
globalThis.FileReader=class {
  async readAsDataURL(blob){
    const content=Buffer.from(await blob.arrayBuffer());
    this.result='data:image/png;base64,'+content.toString('base64');
    this.onload();
  }
};
try {
  const done=recording.finish();
  for (const index of [2,1,0]) captures[index](new Blob([String(index)]));
  const result=await done;
  const data=JSON.parse(await result.blob.text());
  assert.equal(data.format,'beni-stereo-sequence-v1');
  assert.deepEqual(data.frames.map(f=>[f.rtp,Buffer.from(f.png,'base64').toString()]),[[100,'0'],[101,'1']]);
  assert.deepEqual(data.frames.map(f=>f.left_seq),[10,11]);
  assert.deepEqual(data.batches,[{batch_seq:57,...batches[0]}, {batch_seq:60,...batches[0]}]);
  assert.equal(data.missing_batches,2);
  assert.equal(data.dropped_frames,2);
} finally {
  if (oldReader) globalThis.FileReader=oldReader;
  else delete globalThis.FileReader;
}
