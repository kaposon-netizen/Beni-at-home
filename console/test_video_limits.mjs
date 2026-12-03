import assert from 'node:assert/strict';
import {test} from 'node:test';
import {applyVideoLimits,receiveRate} from './static/video-limits.js';
import {harness} from './test_browser_harness.mjs';
import {SDP} from './test_fixture_sdp.mjs';

function section(sdp,kind) {
  return sdp.split(/(?=^m=)/m).find(part=>part.startsWith(`m=${kind} `));
}
test('original mode is byte-for-byte unchanged, including line endings',()=>{
  for(const sdp of [SDP,SDP.replaceAll('\r\n','\n'),SDP.slice(0,-2)]) {
    const result=applyVideoLimits(sdp,'original');
    assert.equal(result.sdp,sdp);assert.equal(result.modified,false);
  }
});
test('bitrate-only sets video TIAS in bits/s without adding frame limits',()=>{
  const result=applyVideoLimits(SDP,'bitrate').sdp;
  assert.match(section(result,'video'),/\r\nb=TIAS:1000000\r\n/);
  assert.doesNotMatch(result,/max-fps/);
  assert.equal(section(result,'audio'),section(SDP,'audio'));
  assert.equal(section(result,'application'),section(SDP,'application'));
});
test('frame-only uses pictures per 100 seconds for every H265 payload',()=>{
  const result=applyVideoLimits(SDP,'framerate').sdp;
  assert.match(result,/a=fmtp:104 profile-id=1;tier-flag=0;level-id=93;max-fps=1500/);
  assert.match(result,/a=fmtp:105 profile-id=2;level-id=93;max-fps=1500/);
  assert.match(result,/a=fmtp:106 apt=104\r\n/);
  assert.doesNotMatch(section(result,'video'),/b=TIAS/);
});
test('combined mode leaves ICE, fingerprints, RTX and SCTP unchanged',()=>{
  const result=applyVideoLimits(SDP,'both').sdp;
  assert.match(result,/b=TIAS:1000000/);assert.match(result,/max-fps=1500/);
  const protectedLines=s=>s.split('\r\n').filter(l=>/^a=(ice-|fingerprint|candidate|sctp-|max-message-size|group|setup|rtcp-fb)/.test(l));
  assert.deepEqual(protectedLines(result),protectedLines(SDP));
  assert.equal(section(result,'application'),section(SDP,'application'));
});
test('rewriting is idempotent and keeps stricter existing constraints',()=>{
  const source=SDP.replace('a=mid:video','b=TIAS:500000\r\na=mid:video')
    .replace('profile-id=1;','max-fps=750;profile-id=1;');
  const result=applyVideoLimits(source,'both').sdp;
  assert.match(result,/b=TIAS:500000/);assert.match(result,/max-fps=750/);
  assert.equal(applyVideoLimits(result,'both').sdp,result);
  assert.equal((section(result,'video').match(/b=TIAS:/g)||[]).length,1);
});
test('adding an H265 fmtp works when the generated offer has none',()=>{
  const source=SDP.replace('a=fmtp:104 profile-id=1;tier-flag=0;level-id=93\r\n','');
  assert.match(applyVideoLimits(source,'framerate').sdp,/a=fmtp:104 max-fps=1500/);
});
test('existing session bandwidth is not relaxed by the video limit',()=>{
  const source=SDP.replace('t=0 0','t=0 0\r\nb=TIAS:400000');
  assert.match(section(applyVideoLimits(source,'bitrate').sdp,'video'),/b=TIAS:400000/);
});
test('inactive and rejected video cannot be reported as restricted',()=>{
  for(const source of [SDP.replace('m=video 9','m=video 0'),SDP.replace('a=mid:video\r\na=recvonly','a=mid:video\r\na=inactive')]) {
    assert.throws(()=>applyVideoLimits(source,'both'),/没有可接收/);
  }
});
test('missing H265 fails frame restriction instead of adding a VP8 parameter',()=>{
  const source=SDP.replaceAll('H265/90000','VP8/90000');
  assert.throws(()=>applyVideoLimits(source,'framerate'),/未提供 H.265/);
  assert.match(applyVideoLimits(source,'bitrate').sdp,/b=TIAS:1000000/);
});
test('invalid options, malformed existing limits, and duplicate fmtp fail closed',()=>{
  assert.throws(()=>applyVideoLimits(SDP,'bad'),/未知/);
  assert.throws(()=>applyVideoLimits('v=0evil','both'),/无效/);
  assert.throws(()=>applyVideoLimits(SDP.replace('a=mid:video','b=TIAS:nope\r\na=mid:video'),'both'),/无效/);
  assert.throws(()=>applyVideoLimits(SDP.replace('profile-id=1;','max-fps=nope;profile-id=1;'),'both'),/无效/);
  assert.throws(()=>applyVideoLimits(SDP.replace('a=mid:video','a=fmtp:104 max-fps=1500\r\na=mid:video'),'both'),/重复/);
});
test('actual receive rates use received frames, not decoded frame counts',()=>{
  const previous={id:'video',timestamp:1000,bytesReceived:0,framesReceived:0,frames:0};
  const report={id:'video',timestamp:3000,bytesReceived:250000,framesReceived:30,framesDecoded:4};
  assert.deepEqual(receiveRate(report,previous),{mbps:1,fps:15});
  assert.deepEqual(receiveRate({...report,framesReceived:undefined},previous),{mbps:1,fps:null});
  assert.deepEqual(receiveRate({...report,id:'other'},previous),{mbps:null,fps:null});
});

for(const mode of ['original','bitrate','framerate','both']) {
  test(`offline UI check ${mode} never opens signaling or mutates local SDP`,async()=>{
    const h=harness();h.run('controlArmed=controlWanted=false;');
    h.element('preview-experiment').value=mode;
    await h.element('offline-check').handlers.get('click')();
    assert.equal(h.sent.length,0);assert.equal(h.run('active'),false);
    assert.equal(h.peers.length,1);assert.equal(h.peers[0].closed,true);
    assert.equal(h.peers[0].localDescription.sdp,SDP);
    assert.match(h.element('experiment-status').textContent,/离线检查通过/);
    assert.match(h.element('experiment-status').textContent,/未连接设备/);
  });
}
test('selection does not connect; connection locks the captured mode until disconnect',async()=>{
  const h=harness();h.run('controlArmed=controlWanted=false;');
  h.element('preview-experiment').value='both';
  h.element('preview-experiment').handlers.get('change')();
  assert.equal(h.sent.length,0);assert.equal(h.run('active'),false);
  await h.run('connect()');
  assert.equal(h.element('preview-experiment').disabled,true);
  h.element('preview-experiment').value='original';
  await h.deliver({type:'hello',ip:'192.0.2.1'});
  const sent=h.sent.find(message=>message.type==='offer');
  assert.ok(sent);assert.match(sent.sdp,/b=TIAS:1000000/);assert.match(sent.sdp,/max-fps=1500/);
  assert.equal(h.peers[0].localDescription.sdp,SDP);
  assert.equal(h.sent.filter(m=>m.type==='preview'&&m.enabled).length,0);
  h.run('disconnect()');
  assert.equal(h.element('preview-experiment').disabled,false);
});
