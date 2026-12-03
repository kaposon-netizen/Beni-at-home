// Only rewrite the signaling copy AFTER setLocalDescription (RFC 9429 §5.4).
// These are requests to the remote sender, not proof of encoder behavior/power.
export const VIDEO_EXPERIMENTS = Object.freeze({
  original: Object.freeze({label:'原始模式', bitrate:null, fps:null}),
  bitrate: Object.freeze({label:'只限 1 Mbps', bitrate:1000000, fps:null}),
  framerate: Object.freeze({label:'只限 15 fps', bitrate:null, fps:15}),
  both: Object.freeze({label:'同时限制 1 Mbps + 15 fps', bitrate:1000000, fps:15}),
});

export function videoExperiment(mode) {
  if (!Object.hasOwn(VIDEO_EXPERIMENTS,mode)) throw new Error('未知的视频实验选项');
  return VIDEO_EXPERIMENTS[mode];
}

function numericLimit(value,name) {
  if (!/^\d+$/.test(value)||!Number.isSafeInteger(Number(value))||Number(value)<=0) {
    throw new Error(`${name} 已有数值无效，未改写 SDP`);
  }
  return Number(value);
}

export function applyVideoLimits(sdp,mode) {
  const experiment=videoExperiment(mode);
  if (typeof sdp!=='string'||sdp.split(/\r?\n/,1)[0]!=='v=0') throw new Error('无效的 SDP');
  if (mode==='original') return {sdp,mode,modified:false,videoSections:0};
  const newline=sdp.includes('\r\n')?'\r\n':'\n';
  const trailing=sdp.endsWith('\n');
  const lines=sdp.split(/\r?\n/);
  if (trailing) lines.pop();
  const session=[],media=[];
  for (const line of lines) {
    if (line.startsWith('m=')) media.push([]);
    (media.length?media.at(-1):session).push(line);
  }
  const inherited=session.find(line=>/^a=(recvonly|sendonly|sendrecv|inactive)$/.test(line))??'a=sendrecv';
  let modifiedSections=0;
  const patched=media.map(section=>{
    const [kind,port,transport,...formats]=section[0].slice(2).split(/\s+/);
    const direction=section.find(line=>/^a=(recvonly|sendonly|sendrecv|inactive)$/.test(line))??inherited;
    if(kind!=='video'||port.split('/')[0]==='0'||!transport.includes('RTP')
        ||!['a=recvonly','a=sendrecv'].includes(direction)) return section;
    let result=[...section];
    if(experiment.bitrate) {
      const inheritedRates=session.filter(line=>line.startsWith('b=TIAS:')).map(line=>numericLimit(line.slice(7),'TIAS'));
      const existing=result.filter(line=>line.startsWith('b=TIAS:')).map(line=>numericLimit(line.slice(7),'TIAS'));
      const limit=Math.min(experiment.bitrate,...inheritedRates,...existing);
      result=result.filter(line=>!line.startsWith('b=TIAS:'));
      const beforeAttribute=result.findIndex(line=>/^[ka]=/.test(line));
      result.splice(beforeAttribute<0?result.length:beforeAttribute,0,`b=TIAS:${limit}`);
    }
    if(experiment.fps) {
      const payloads=result.flatMap(line=>{
        const match=/^a=rtpmap:(\d+)\s+H265\/90000\s*$/i.exec(line);
        return match&&formats.includes(match[1])?[match[1]]:[];
      });
      if(!payloads.length)throw new Error('此浏览器的接收 SDP 未提供 H.265，不能声明 H.265 帧率限制');
      for(const payload of payloads) {
        const prefix=`a=fmtp:${payload} `;
        const indices=result.flatMap((line,index)=>line.startsWith(prefix)?[index]:[]);
        if(indices.length>1)throw new Error('H.265 fmtp 重复，未改写 SDP');
        const index=indices[0];
        const params=index===undefined?[]:result[index].slice(prefix.length).split(';').map(p=>p.trim()).filter(Boolean);
        const old=params.filter(p=>/^max-fps\s*=/i.test(p)).map(p=>numericLimit(p.split('=')[1].trim(),'max-fps'));
        // RFC 7798: pictures per 100 seconds; 15 fps => 1500, not 15.
        const maxFps=Math.min(experiment.fps*100,...old);
        const kept=params.filter(p=>!/^max-fps\s*=/i.test(p));
        const replacement=prefix+[...kept,`max-fps=${maxFps}`].join(';');
        if(index===undefined)result.push(replacement);else result[index]=replacement;
      }
    }
    modifiedSections++;
    return result;
  });
  if(!modifiedSections)throw new Error('SDP 中没有可接收的视频媒体段，未提出实验限制');
  return {sdp:[...session,...patched.flat()].join(newline)+(trailing?newline:''),mode,
    modified:true,videoSections:modifiedSections};
}

export function receiveRate(report,previous) {
  if(!previous||previous.id!==report.id)return {mbps:null,fps:null};
  const seconds=(report.timestamp-previous.timestamp)/1000;
  if(!(seconds>0))return {mbps:null,fps:null};
  const bytes=report.bytesReceived-previous.bytesReceived;
  const frames=report.framesReceived-previous.framesReceived;
  return {
    mbps:Number.isFinite(bytes)&&bytes>=0?bytes*8/seconds/1000000:null,
    fps:Number.isFinite(frames)&&frames>=0?frames/seconds:null,
  };
}
