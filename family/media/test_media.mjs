import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {MediaStreamTrack,RtpPacket,RtpHeader} from 'werift';
import {H265Depayloader,annexBNals} from './hevc.mjs';
import {makePeer,JpegDecoder,MediaWorker,createServer} from './worker.mjs';

const packet=(payload,seq=1,marker=true,timestamp=9000)=>({payload:Buffer.from(payload),header:{sequenceNumber:seq,marker,timestamp}});
const deadline=(promise,ms=12000)=>new Promise((resolve,reject)=>{const timeout=setTimeout(()=>reject(Error('offline test timed out')),ms);promise.then(value=>{clearTimeout(timeout);resolve(value);},error=>{clearTimeout(timeout);reject(error);});});

test('single H265 NAL preserves bytes and identifies a keyframe',()=>{
  const frames=[];const depay=new H265Depayloader(frame=>frames.push(frame));
  depay.push(packet([38,1,7,8]));assert.equal(frames.length,1);assert.equal(frames[0].key,true);
  assert.deepEqual(annexBNals(frames[0].data),[Buffer.from([38,1,7,8])]);
});
test('fragment units reconstruct the original two-byte H265 NAL header',()=>{
  const frames=[];const depay=new H265Depayloader(frame=>frames.push(frame));
  depay.push(packet([98,1,128|19,7,8],1,false));depay.push(packet([98,1,64|19,9,10],2,true));
  assert.deepEqual(annexBNals(frames[0].data),[Buffer.from([38,1,7,8,9,10])]);
});
test('aggregation packet preserves multiple parameter NALs',()=>{
  const frames=[];const depay=new H265Depayloader(frame=>frames.push(frame));
  depay.push(packet([96,1,0,3,64,1,3,0,3,66,1,4]));
  assert.equal(annexBNals(frames[0].data).length,2);
});
test('packet loss and malformed fragments cannot become decoded frames',()=>{
  let losses=0;const frames=[];const depay=new H265Depayloader(frame=>frames.push(frame),()=>losses++);
  depay.push(packet([98,1,128|19,7],1,false));depay.push(packet([98,1,64|19,8],3,true));
  assert.equal(frames.length,0);assert.ok(losses>0);
  depay.push(packet([98,1,64|19,8],4,true,12000));assert.equal(frames.length,0);
});
test('parameter sets are cached for later independently decodable keyframes',()=>{
  const frames=[];const depay=new H265Depayloader(frame=>frames.push(frame));
  depay.push(packet([64,1,9],1,true,100));depay.push(packet([66,1,8],2,true,200));
  depay.push(packet([68,1,7],3,true,300));depay.push(packet([38,1,6],4,true,400));
  assert.deepEqual(annexBNals(frames.at(-1).data).map(n=>(n[0]>>1)&63),[32,33,34,19]);
});
test('real FFmpeg H265 stream decodes into JPEG without a browser',async()=>{
  const video=execFileSync('/opt/homebrew/bin/ffmpeg',['-v','error','-f','lavfi','-i','color=c=green:s=320x240:r=8','-frames:v','8','-c:v','libx265','-x265-params','log-level=error:keyint=4:bframes=0','-f','hevc','pipe:1'],{maxBuffer:2*1024*1024,stdio:['ignore','pipe','ignore']});
  let decoder;
  const done=new Promise((resolve,reject)=>{
    decoder=new JpegDecoder(jpeg=>{try{assert.equal(jpeg[0],255);assert.equal(jpeg[1],216);resolve(jpeg.length);}catch(error){reject(error);}},reject);
  });
  try{decoder.push(video);decoder.process.stdin.end();assert.ok(await deadline(done)>100);}finally{decoder.close();}
});
test('original H265 frames are remuxed into a playable clip without re-encoding',async()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'beni-h265-offline-'));
  const worker=new MediaWorker({token:'fixture',root});
  try{
    const encoded=execFileSync('/opt/homebrew/bin/ffmpeg',['-v','error','-f','lavfi','-i','color=c=green:s=320x240:r=8','-frames:v','8','-c:v','libx265','-x265-params','log-level=error:keyint=4:bframes=0:aud=1:repeat-headers=1','-f','hevc','pipe:1'],{stdio:['ignore','pipe','ignore']});
    const groups=[];
    for(const nal of annexBNals(encoded)){if(((nal[0]>>1)&63)===35||!groups.length)groups.push([]);groups.at(-1).push(nal);}
    const origin=Date.now()-1000;
    worker.ring=groups.map((nals,index)=>({data:Buffer.concat(nals.flatMap(n=>[Buffer.from([0,0,0,1]),n])),key:nals.some(n=>{const t=(n[0]>>1)&63;return t>=16&&t<=23;}),timestamp:9000+index*11250,receivedAt:origin+index*125}));
    const id='a'.repeat(32);fs.mkdirSync(path.join(root,'data/moments',id),{recursive:true});
    const result=await worker.clip({id,from_ms:origin,to_ms:origin+1000});
    assert.equal(result.saved,true);assert.equal(result.fps,8);
    const metadata=JSON.parse(execFileSync('/opt/homebrew/bin/ffprobe',['-v','error','-show_streams','-of','json',path.join(root,'data/moments',id,'clip.mp4')]));
    assert.equal(metadata.streams[0].codec_name,'hevc');assert.equal(metadata.streams[0].width,320);assert.equal(worker.ws,null);
  }finally{worker.close();fs.rmSync(root,{recursive:true,force:true});}
});
test('loopback WebRTC negotiates H265 and transports RTP plus binary DataChannel',async()=>{
  const receiver=makePeer(true),sender=makePeer(true);
  try{
    const transceiver=receiver.addTransceiver('video',{direction:'recvonly'});
    const track=new MediaStreamTrack({kind:'video'});sender.addTransceiver(track,{direction:'sendonly'});
    const dc=receiver.createDataChannel('beni',{ordered:true});
    sender.onDataChannel.subscribe(channel=>channel.onMessage.subscribe(value=>channel.send(value)));
    const echoed=new Promise(resolve=>dc.onMessage.subscribe(resolve));
    const received=new Promise(resolve=>receiver.onTrack.subscribe(remote=>remote.onReceiveRtp.subscribe(resolve)));
    const open=new Promise(resolve=>dc.stateChanged.subscribe(state=>{if(state==='open')resolve();}));
    await receiver.setLocalDescription(await receiver.createOffer());
    assert(/H265\/90000/.test(receiver.localDescription.sdp),'loopback offer is missing H.265');
    assert(/127\.0\.0\.1/.test(receiver.localDescription.sdp),'loopback offer is missing a local candidate');
    await sender.setRemoteDescription(receiver.localDescription);
    await sender.setLocalDescription(await sender.createAnswer());
    await receiver.setRemoteDescription(sender.localDescription);await deadline(open);
    const bytes=Buffer.alloc(8192,90);dc.send(bytes);assert.deepEqual(Buffer.from(await deadline(echoed)),bytes);
    const payload=Buffer.from([38,1,7,8]);track.writeRtp(new RtpPacket(new RtpHeader({payloadType:49,sequenceNumber:1,timestamp:9000,ssrc:12345,marker:true}),payload));
    const rtp=await deadline(received);assert.deepEqual(rtp.payload,payload);
    assert.equal(receiver.getConfiguration().iceUseDefaultStunServer,false);
  }finally{await Promise.all([receiver.close(),sender.close()]);}
});
test('media worker remains disconnected until an explicit authenticated connect',()=>{
  const worker=new MediaWorker({token:'offline-fixture'});
  try{assert.equal(worker.ws,null);assert.equal(worker.pc,null);assert.equal(worker.status().robot_connected,false);}finally{worker.close();}
});
test('quarantined receiver rejects robot connection before opening a WebSocket',async()=>{
  const worker=new MediaWorker({token:'offline-fixture'});
  try{
    await assert.rejects(worker.connect('original'),/后台接收器暂时停用/);
    assert.equal(worker.ws,null);assert.equal(worker.pc,null);
    assert.equal(worker.status().connection_enabled,false);
  }finally{worker.close();}
});
