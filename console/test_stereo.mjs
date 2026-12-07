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
  'stereo-pair': {getContext:()=>({drawImage(){}}),toBlob(callback){callback(new Blob(['png']));},
    toDataURL:()=> 'data:image/png;base64,cG5n'},
  'stereo-state': {}, 'stereo-save': {}, 'stereo-record': {}, 'stereo-record-state': {dataset:{}},
  'navigation-stereo': {checked:true},
};
const exports=[];
const createURL=URL.createObjectURL, revokeURL=URL.revokeObjectURL;
const OriginalReader=globalThis.FileReader;
URL.createObjectURL=blob=>{exports.push(blob);return 'blob:offline';};
URL.revokeObjectURL=()=>{};
globalThis.FileReader=class {
  async readAsDataURL(blob){
    this.result='data:image/png;base64,'+Buffer.from(await blob.arrayBuffer()).toString('base64');
    this.onload();
  }
};
globalThis.document={getElementById:id=>elements[id],createElement:()=>({click(){}})};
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
  const pendingSnapshot=session.snapshot();
  worker.onmessage({data:{rtp:70,timing:stereoSEI(bytes.buffer)}});
  worker.onmessage({data:{rtp:71,timing:{...stereoSEI(bytes.buffer),right_mono_ns:String(t+100_000_000n)}}});
  worker.onmessage({data:{rtp:71,timing:{...stereoSEI(bytes.buffer),left_seq:71}}});
  assert.equal((await pendingSnapshot).left_seq,71);
  elements['stereo-record'].onclick();
  assert.equal(elements['stereo-record'].textContent,'结束并保存序列');
  worker.onmessage({data:{rtp:72,timing:stereoSEI(bytes.buffer)}});
  onPresented(0,{rtpTimestamp:72});
  const tick=()=>new Promise(resolve=>setImmediate(resolve));
  await tick();
  assert.equal(elements['stereo-record-state'].dataset.ready,'false');
  const received_at=Date.now()/1000;
  const status={
    Robot:{received_at,data:{robot_state:3,velocity:0,obstacle_dis:0,gimbal_angle:-7,abnormal_flags:0}},
    Scheduler:{received_at,data:{is_paused:0,obstacle_avoidance_flags:11}},
    Pmu:{received_at,data:{power_bits:1,soc:40}},
  };
  session.recordTelemetry(status);
  session.recordTelemetry(status);
  worker.onmessage({data:{rtp:72,timing:stereoSEI(bytes.buffer)}});
  assert.equal(elements['stereo-record-state'].dataset.ready,'true');
  session.telemetry(Array.from({length:4000},(_,batch_seq)=>({batch_seq,...(batch_seq===0?batches[0]:{})})));
  assert.equal(elements['stereo-record'].textContent,'结束并保存序列');
  await tick();
  worker.onmessage({data:{rtp:73,timing:stereoSEI(bytes.buffer)}});
  await new Promise(resolve=>setTimeout(resolve,60));
  onPresented(0,{rtpTimestamp:73});
  elements['stereo-record'].onclick();
  await tick();
  const data=await Promise.all(exports.map(async blob=>JSON.parse(await blob.text())));
  assert.deepEqual(data.map(chunk=>chunk.frames.map(frame=>frame.rtp)),[[72],[73]]);
  assert.deepEqual(data.map(chunk=>chunk.capture.segment),[0,1]);
  assert.equal(data[0].capture.id,data[1].capture.id);
  assert.deepEqual(data[0].batches[0].body_imu,batches[0].body_imu);
  assert.equal(data[0].body_samples[0].obstacle_dis,0);
  assert.equal(data[0].body_samples[0].gimbal_angle,-7);
  assert.equal(data[0].body_samples[0].abnormal_flags,0);
  assert.deepEqual(data[0].scheduler_samples,[{received_at_ms:received_at*1000,is_paused:0,obstacle_avoidance_flags:11}]);
  assert.deepEqual(data[0].power_samples,[{received_at_ms:received_at*1000,power_bits:1,soc:40}]);
  assert.equal(elements['stereo-record'].textContent,'录制双目序列');
  onPresented(0,{rtpTimestamp:74});
  const interruptedSnapshot=session.snapshot();
  session.close();
  assert.equal(await interruptedSnapshot,null);
} finally {
  delete globalThis.document;
  delete globalThis.RTCRtpScriptTransform;
  delete globalThis.Worker;
  URL.createObjectURL=createURL;
  URL.revokeObjectURL=revokeURL;
  if (OriginalReader) globalThis.FileReader=OriginalReader;
  else delete globalThis.FileReader;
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
const desktopInput={sent_at:1000,sequence:2,axes:{forward:.12}};
const bodySample={received_at_ms:1010,velocity:5,robot_state:3};
recording.desktopInputs.push(desktopInput);
recording.bodySamples.push(bodySample);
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
  assert.ok(data.frames.every(frame=>Number.isFinite(frame.presented_at_ms)));
  assert.deepEqual(data.desktop_inputs,[desktopInput]);
  assert.deepEqual(data.body_samples,[bodySample]);
  assert.equal(data.missing_batches,2);
  assert.equal(data.dropped_frames,2);
} finally {
  if (oldReader) globalThis.FileReader=oldReader;
  else delete globalThis.FileReader;
}
