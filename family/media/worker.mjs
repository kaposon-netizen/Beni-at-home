// Mac-owned media receiver. Listening is idle; ONLY authenticated /connect starts SDK.
import {RTCPeerConnection,RTCRtpCodecParameters} from 'werift';
import {spawn} from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {timingSafeEqual} from 'node:crypto';
import {H265Depayloader} from './hevc.mjs';
import {applyVideoLimits,videoExperiment} from '../../console/static/video-limits.js';

const ROOT=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
// Quarantined after real-device signaling failures. Offline media tests remain
// available; production SDK sessions use the previously verified browser path.
const BACKGROUND_ROBOT_CONNECTIONS_ENABLED=false;
export function makePeer(loopback=false){
  return new RTCPeerConnection({iceServers:[],iceUseDefaultStunServer:false,iceUseIpv6:false,iceUseTcp:false,
    ...(loopback?{iceInterfaceAddresses:{udp4:'127.0.0.1'}}:{}),bundlePolicy:'max-bundle',
    // Match the first H265 profile advertised by the original Mac browser.
    // This alignment is offline-only until original-browser control succeeds.
    codecs:{video:[new RTCRtpCodecParameters({mimeType:'video/H265',clockRate:90000,payloadType:49,
      parameters:'level-id=180;profile-id=1;tier-flag=0;tx-mode=SRST',
      rtcpFeedback:[{type:'nack'},{type:'nack',parameter:'pli'},{type:'goog-remb'}]}),
      new RTCRtpCodecParameters({mimeType:'video/rtx',clockRate:90000,payloadType:50,parameters:'apt=49'})]}});
}

export class JpegDecoder {
  constructor(onJpeg,onError=()=>{},fps=8){
    this.bytes=Buffer.alloc(0);this.onJpeg=onJpeg;this.failed=false;
    this.process=spawn('/opt/homebrew/bin/ffmpeg',['-v','error','-probesize','32768','-analyzeduration','0',
      '-f','hevc','-i','pipe:0','-vf',`fps=${fps},scale='min(1280,iw)':'min(960,ih)':force_original_aspect_ratio=decrease`,
      '-an','-c:v','mjpeg','-q:v','3','-f','image2pipe','pipe:1'],{stdio:['pipe','pipe','pipe']});
    this.process.on('error',()=>onError('本机视频解码器无法启动'));
    this.process.stdin.on('error',()=>{});
    this.process.stderr.on('data',()=>{}); // Never log stream bytes or private metadata.
    this.process.on('exit',code=>{if(code&& !this.failed)onError('本机 H.265 解码失败');});
    this.process.stdout.on('data',chunk=>{
      this.bytes=Buffer.concat([this.bytes,chunk]);
      if(this.bytes.length>2*1024*1024){this.close();onError('解码输出超过上限');return;}
      while(true){
        const begin=this.bytes.indexOf(Buffer.from([255,216]));
        const end=begin<0?-1:this.bytes.indexOf(Buffer.from([255,217]),begin+2);
        if(end<0)break;
        const jpeg=this.bytes.subarray(begin,end+2);this.bytes=this.bytes.subarray(end+2);onJpeg(jpeg);
      }
    });
  }
  push(data){
    if(this.failed||this.process.stdin.destroyed)return false;
    if(this.process.stdin.writableLength>2*1024*1024)return false;
    this.process.stdin.write(data);return true;
  }
  close(){this.failed=true;this.process.stdin.destroy();this.process.kill();}
}

export class MediaWorker {
  constructor({token,root=ROOT}={}){
    this.root=root;this.token=token??fs.readFileSync(path.join(root,'data/bridge-token'),'utf8').trim();
    this.pc=null;this.ws=null;this.channel=null;this.ready=false;this.preview=false;this.generation=0;
    this.error='';this.phase='idle';this.lastPhase='idle';this.decoder=null;this.ring=[];this.ringBytes=0;this.queue=[];
    this.lastJpeg=0;this.lastRenew=0;this.lastPli=0;this.feed={need_frames:false,director:false};this.epoch=0;
    this.timer=setInterval(()=>this.tick().catch(()=>{}),500);this.timer.unref();
  }
  send(message){if(this.ws?.readyState===WebSocket.OPEN)this.ws.send(JSON.stringify(message));}
  async connect(mode='original'){
    if(!BACKGROUND_ROBOT_CONNECTIONS_ENABLED)throw Error('后台接收器暂时停用，请先在原 Beni 控制台连接；正在排查真机协商兼容性');
    videoExperiment(mode);
    if(this.ws)throw Error('已有媒体连接或正在协商');
    this.phase='connecting';this.error='';const epoch=++this.generation;
    const socket=new WebSocket('ws://127.0.0.1:8765/ws');this.ws=socket;socket.binaryType='arraybuffer';
    socket.onerror=()=>{if(this.ws===socket&&epoch===this.generation){this.error=this.error||('SDK 会话中断，阶段：'+this.lastPhase);this.disconnect();}};
    socket.onclose=()=>{if(this.ws===socket)this.disconnect();};
    socket.onmessage=async event=>{
      if(epoch!==this.generation)return;
      try{
        if(typeof event.data!=='string'){
          const bytes=Buffer.from(event.data);if(this.queue.length>=512)throw Error('本机数据通道积压');this.queue.push(bytes);this.drain();return;
        }
        const message=JSON.parse(event.data);
        if(message.type==='hello')await this.offer(mode,epoch);
        else if(message.type==='answer')await this.pc.setRemoteDescription({type:'answer',sdp:message.sdp});
        else if(message.type==='phase'){this.phase=message.phase;this.lastPhase=message.phase;if(message.phase==='ready')this.ready=true;}
        else if(message.type==='preview'){this.preview=message.enabled;if(!this.preview){this.decoder?.close();this.decoder=null;}}
        else if(message.type==='error'){this.error=String(message.message||('SDK 阶段超时：'+this.lastPhase)).slice(0,250);this.disconnect();}
      }catch(error){this.error=String(error.message).slice(0,250);this.disconnect();}
    };
  }
  async offer(mode,epoch){
    const peer=makePeer();this.pc=peer;
    const transceiver=peer.addTransceiver('video',{direction:'recvonly'});
    const depay=new H265Depayloader(frame=>this.frame(frame),()=>this.requestKeyframe());
    peer.ontrack=event=>{this.track=event.track;event.track.onReceiveRtp.subscribe(packet=>{this.lastSsrc=packet.header.ssrc;if(this.preview)depay.push(packet);});};
    this.receiver=transceiver.receiver;
    peer.connectionStateChange.subscribe(state=>{if(epoch===this.generation&&['failed','closed'].includes(state))this.disconnect();});
    const channel=peer.createDataChannel('beni',{ordered:true});this.channel=channel;
    channel.bufferedAmountLowThreshold=65536;channel.bufferedAmountLow.subscribe(()=>this.drain());
    channel.stateChanged.subscribe(state=>{if(state==='open'){this.send({type:'channel_open'});this.drain();}else if(state==='closed'&&epoch===this.generation)this.disconnect();});
    channel.onMessage.subscribe(data=>{if(epoch===this.generation&&this.ws?.readyState===WebSocket.OPEN){if(this.ws.bufferedAmount>65536){this.error='本机数据桥积压';this.disconnect();}else this.ws.send(data);}});
    await peer.setLocalDescription(await peer.createOffer());
    if(epoch!==this.generation)return;
    const offered=applyVideoLimits(peer.localDescription.sdp,mode);
    this.send({type:'offer',sdp:offered.sdp});
  }
  drain(){while(this.channel?.readyState==='open'&&this.queue.length&&this.channel.bufferedAmount<65536)this.channel.send(this.queue.shift());}
  requestKeyframe(){
    const now=Date.now();if(!this.preview||now-this.lastPli<1000)return;
    const track=this.track;
    const ssrc=track?.ssrc??track?.header?.ssrc??this.lastSsrc;
    if(ssrc){this.lastPli=now;this.receiver.sendRtcpPLI(ssrc).catch(()=>{});}
  }
  frame(frame){
    this.ring.push(frame);this.ringBytes+=frame.data.length;
    while(this.ring.length&&(Date.now()-this.ring[0].receivedAt>20000||this.ringBytes>32*1024*1024))this.ringBytes-=this.ring.shift().data.length;
    if(!this.decoder){if(!frame.key)return;this.decoder=new JpegDecoder(jpeg=>this.upload(jpeg),error=>{this.error=error;});}
    if(!this.decoder.push(frame.data))this.requestKeyframe();
  }
  async upload(jpeg){
    if(!this.preview||this.uploading||!this.feed.need_frames)return;
    this.uploading=true;
    try{
      const response=await fetch(`http://127.0.0.1:${Number(process.env.BENI_FAMILY_PORT || 8770)}/api/frame`,{method:'POST',headers:{'X-Family-Admin':this.token,'Content-Type':'image/jpeg'},body:jpeg,signal:AbortSignal.timeout(1500)});
      if(response.ok)this.lastJpeg=Date.now();
    }catch{}finally{this.uploading=false;}
  }
  async tick(){
    if(!this.ws)return;
    try{const response=await fetch(`http://127.0.0.1:${Number(process.env.BENI_FAMILY_PORT || 8770)}/api/feed`,{headers:{'X-Family-Admin':this.token},signal:AbortSignal.timeout(800)});if(response.ok)this.feed=await response.json();}catch{this.feed={need_frames:false,director:false};}
    if(this.preview&&this.feed.need_frames&&Date.now()-this.lastRenew>10000){this.lastRenew=Date.now();this.send({type:'preview_activity'});}
    if(this.preview&&Date.now()-this.lastJpeg>1500)this.requestKeyframe();
  }
  async clip({id,from_ms,to_ms}){
    if(!/^[0-9a-f]{32}$/.test(id)||!Number.isFinite(from_ms)||!Number.isFinite(to_ms)||to_ms<=from_ms||to_ms-from_ms>15000)throw Error('短片时间窗口无效');
    let frames=this.ring.filter(frame=>frame.receivedAt<=to_ms);
    let index=-1;for(let i=0;i<frames.length;i++)if(frames[i].key&&frames[i].receivedAt<=from_ms)index=i;
    if(index<0)index=frames.findIndex(frame=>frame.key&&frame.receivedAt>=from_ms);
    if(index<0)throw Error('候选窗口缺少关键帧');frames=frames.slice(index);
    if(frames.length<2)throw Error('候选视频帧不足');
    const ticks=(frames.at(-1).timestamp-frames[0].timestamp)>>>0;
    const fps=(frames.length-1)*90000/ticks;if(!Number.isFinite(fps)||fps<1||fps>120)throw Error('视频时间戳无效');
    const folder=path.join(this.root,'data/moments',id);if(!fs.existsSync(folder))throw Error('留念目录尚未创建');
    const child=spawn('/opt/homebrew/bin/ffmpeg',['-v','error','-y','-r',String(fps),'-f','hevc','-i','pipe:0','-c:v','copy','-tag:v','hvc1','-movflags','+faststart',path.join(folder,'clip.mp4')],{stdio:['pipe','ignore','ignore']});
    child.stdin.on('error',()=>{});child.stdin.end(Buffer.concat(frames.map(f=>f.data)));
    await new Promise((resolve,reject)=>{const timeout=setTimeout(()=>{child.kill();reject(Error('短片封装超时'));},15000);child.on('error',reject);child.on('close',code=>{clearTimeout(timeout);code===0?resolve():reject(Error('短片封装失败'));});});
    return {saved:true,source:'H265 preview, original encoded frames',fps:Math.round(fps*100)/100};
  }
  disconnect(){
    ++this.generation;this.ready=false;this.preview=false;this.phase='idle';
    const socket=this.ws,peer=this.pc;this.ws=this.pc=this.channel=null;this.queue=[];
    this.decoder?.close();this.decoder=null;this.ring=[];this.ringBytes=0;
    if(socket&&socket.readyState<2)socket.close();peer?.close().catch(()=>{});
  }
  close(){clearInterval(this.timer);this.disconnect();}
  status(){return {ready:this.ready,phase:this.phase,last_phase:this.lastPhase,error:this.error,preview:this.preview,background_receiver:true,connection_enabled:BACKGROUND_ROBOT_CONNECTIONS_ENABLED,robot_connected:this.ready};}
}

export function createServer(worker){
  return http.createServer(async(request,response)=>{
    response.setHeader('Content-Type','application/json');response.setHeader('Cache-Control','no-store');
    const provided=Buffer.from(request.headers['authorization']??''),expected=Buffer.from('Bearer '+worker.token);
    if(request.headers.host!=='127.0.0.1:8772'||request.headers.origin||provided.length!==expected.length||!timingSafeEqual(provided,expected)){response.writeHead(403);response.end('{}');return;}
    try{
      let value={};if(request.method==='POST'){let bytes='';for await(const data of request){bytes+=data;if(bytes.length>8192)throw Error('请求过大');}value=JSON.parse(bytes||'{}');}
      if(request.url==='/state'&&request.method==='GET')value=worker.status();
      else if(request.url==='/connect'&&request.method==='POST'){await worker.connect(value.mode);value=worker.status();}
      else if(request.url==='/disconnect'&&request.method==='POST'){worker.disconnect();value=worker.status();}
      else if(request.url==='/clip'&&request.method==='POST')value=await worker.clip(value);
      else{response.writeHead(404);response.end('{}');return;}
      response.end(JSON.stringify(value));
    }catch(error){response.writeHead(409);response.end(JSON.stringify({error:String(error.message).slice(0,250)}));}
  });
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  const worker=new MediaWorker();const server=createServer(worker);server.listen(8772,'127.0.0.1',()=>console.log('Beni media worker idle on 127.0.0.1:8772; robot disconnected'));
  for(const signal of ['SIGINT','SIGTERM'])process.on(signal,()=>{worker.close();server.close(()=>process.exit());});
}
