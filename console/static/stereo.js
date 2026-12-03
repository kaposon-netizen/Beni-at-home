// Hold PNG snapshots only during a user-started diagnostic recording.
const MAX_FRAMES = 600;
const MAX_BYTES = 48 * 1024 * 1024;
const MAX_PENDING = 3;
const MAX_BATCHES = 4000;

function base64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(',') + 1));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

export class StereoSequence {
  constructor() {
    this.entries = new Map();
    this.pending = new Set();
    this.batches = [];
    this.bytes = 0;
    this.dropped = 0;
    this.missingBatches = 0;
    this.full = false;
  }

  frame(rtp, canvas, timing) {
    if (this.full || !Number.isInteger(rtp) || this.pending.size >= MAX_PENDING || this.entries.has(rtp)) {
      this.dropped++;
      return;
    }
    const entry = {rtp, timing};
    this.entries.set(rtp, entry);
    // toBlob snapshots the current canvas before asynchronous PNG encoding.
    const encode = new Promise(resolve => canvas.toBlob(resolve, 'image/png'))
      .then(blob => {
        if (!blob || blob.size + this.bytes > MAX_BYTES) {
          if (blob) this.full = true;
          this.dropped++;
          this.entries.delete(rtp);
          return;
        }
        entry.blob = blob;
        this.bytes += blob.size;
      }).catch(() => {
        this.entries.delete(rtp);
        this.dropped++;
      }).finally(() => this.pending.delete(encode));
    this.pending.add(encode);
    if (this.entries.size >= MAX_FRAMES) this.full = true;
  }

  timing(rtp, timing) {
    const entry = this.entries.get(rtp);
    if (entry) entry.timing = timing;
  }

  batch(batch) {
    if (this.batches.length >= MAX_BATCHES) return;
    const previous = this.batches.at(-1);
    if (previous) {
      const distance = (batch.batch_seq - previous.batch_seq) >>> 0;
      if (!distance || distance >= 0x80000000) return;
      this.missingBatches += distance - 1;
    }
    this.batches.push(batch);
    if (this.batches.length >= MAX_BATCHES) this.full = true;
  }

  async finish() {
    await Promise.all(this.pending);
    const parts = ['{"format":"beni-stereo-sequence-v1","frames":['];
    let count = 0;
    for (const {rtp, timing, blob} of this.entries.values()) {
      if (!timing || !blob) {
        this.dropped++;
        continue;
      }
      if (count) parts.push(',');
      parts.push(JSON.stringify({...timing, rtp, png:await base64(blob)}));
      count++;
    }
    this.entries.clear();
    parts.push('],"batches":', JSON.stringify(this.batches), ',"dropped_frames":', String(this.dropped),
      ',"missing_batches":', String(this.missingBatches), '}');
    return {count, dropped:this.dropped, blob:new Blob(parts, {type:'application/json'})};
  }
}

const SAMPLE_TYPES = ['body_imu','gimbal_imu','joints'];
const MAX_EYE_SKEW_NS = 5_000_000n;

function finiteVector(values, length) {
  return Array.isArray(values) && values.length === length && values.every(Number.isFinite);
}

export function alignStereo(timing, batches) {
  const left=BigInt(timing.left_mono_ns), right=BigInt(timing.right_mono_ns);
  const exposure=(left+right)/2n;
  const samples={};
  for (const type of SAMPLE_TYPES) {
    let before, after;
    for (const batch of batches) {
      for (const sample of batch[type] ?? []) {
        if (typeof sample?.sample_ts_ns !== 'string' || !/^[0-9]{1,20}$/.test(sample.sample_ts_ns)) continue;
        if (type === 'joints' ? (sample.online_mask & 100) !== 100 ||
          !finiteVector(sample.position,7) || !finiteVector(sample.velocity,7) :
          sample.online !== 1 || !finiteVector(sample.gyro,3) || !finiteVector(sample.accel,3)) continue;
        const delta=BigInt(sample.sample_ts_ns)-exposure;
        if (delta <= 0 && (!before || delta > before.delta)) before={sample,delta};
        if (delta >= 0 && (!after || delta < after.delta)) after={sample,delta};
      }
    }
    if (before && after && before.delta >= -30_000_000n && after.delta <= 30_000_000n) {
      samples[type]={before:before.sample, after:after.sample,
        before_ms:Number(before.delta)/1e6, after_ms:Number(after.delta)/1e6};
    }
  }
  const eyeSkew = right >= left ? right - left : left - right;
  const stereo_synced = eyeSkew <= MAX_EYE_SKEW_NS;
  const sensors_aligned = SAMPLE_TYPES.every(type=>samples[type]);
  return {exposure_ns:String(exposure), eye_offset_ms:Number(right-left)/1e6, samples,
    stereo_synced, sensors_aligned, aligned:stereo_synced && sensors_aligned};
}

// One component per diagnostic peer. The decoded RTP timestamp joins pixels to SEI.
export function createStereoSession() {
  const select=id=>document.getElementById(id);
  const video=select('stereo-video'), sheet=select('stereo-pair');
  const ctx=sheet.getContext('2d');
  let worker, callback, active=false, decoded=0, missing=0, errors=false, latest, current=null;
  let presentedAt=-Infinity;
  let status='正在协商双目轨', negotiated=null;
  let batches=[], seiCount=0, seenBatches=0, batchGaps=0, lastSeq=null, matched=0;
  let eyeTimed=0, eyeSynced=0, sensorMatched=0;
  const sei=new Map(), frames=new Map();
  const recordButton=select('stereo-record'), recordState=select('stereo-record-state');
  let recording=null, exporting=false, closed=false;
  const hasWorker=typeof RTCRtpScriptTransform === 'function';
  const skew=[], offsets={body_imu:[],gimbal_imu:[],joints:[]};
  function render() {
    if (closed) return;
    const text=current!==null ? `已拆出左右目 640 × 480 · ${decoded} 帧` : status;
    select('stereo-state').textContent=`${text} · 左右目同步 ${eyeSynced}/${eyeTimed} 帧 · 传感器对时 ${sensorMatched} 帧`+
      (latest ? ` · 近帧左右曝光差 ${latest.eye_offset_ms.toFixed(3)} ms` : '')+
      (!hasWorker ? ' · 浏览器不支持读取帧内时间戳' : errors ? ' · 帧内数据读取已停止' :
       missing ? ` · 缺 SEI ${missing} 帧` : '');
    select('stereo-save').disabled=current===null || !active;
    recordButton.disabled=exporting || (!recording && (!active || current===null || !hasWorker || errors));
    recordButton.textContent=recording ? '结束并保存序列' : '录制双目序列';
    if (recording) recordState.textContent=`正在录制 · ${recording.entries.size} 帧 · ${recording.batches.length} 批传感器数据`;
  }
  function join() {
    for (const [rtp, frame] of frames) {
      const timing=sei.get(rtp);
      if (!timing) continue;
      const result=alignStereo(timing,batches);
      if (!frame.counted) {
        frame.counted=true;
        eyeTimed++;
        if (result.stereo_synced) eyeSynced++;
        if (skew.length<1200) skew.push(Math.abs(result.eye_offset_ms));
      }
      if (rtp===current) latest=result;
      if (!result.sensors_aligned) continue;
      frames.delete(rtp);
      sensorMatched++;
      if (result.aligned) matched++;
      if (offsets.body_imu.length<1200) {
        for (const type of SAMPLE_TYPES) offsets[type].push(
          Math.min(-result.samples[type].before_ms,result.samples[type].after_ms));
      }
    }
    render();
  }
  function presented(_, metadata) {
    if (!active) return;
    if (video.videoWidth===640 && video.videoHeight===960) {
      ctx.drawImage(video,0,0,640,480,0,0,640,480);
      ctx.drawImage(video,0,480,640,480,640,0,640,480);
      decoded++;
      presentedAt=performance.now();
      if (recording) {
        recording.frame(metadata.rtpTimestamp,sheet,sei.get(metadata.rtpTimestamp));
        if (recording.full) finishRecording();
      }
      latest=null;
      if (Number.isInteger(metadata.rtpTimestamp)) {
        const rtp=metadata.rtpTimestamp;
        frames.set(rtp,{counted:false});
        current=rtp;
      } else {
        current={};
      }
      if (frames.size>45) frames.delete(frames.keys().next().value);
    } else if (video.videoWidth) {
      current=null; presentedAt=-Infinity; status=`收到 ${video.videoWidth} × ${video.videoHeight}，与双目格式不符`;
    }
    join();
    callback=video.requestVideoFrameCallback(presented);
  }
  const percentile=values=>values.length ? [...values].sort((a,b)=>a-b)[Math.ceil(values.length*.95)-1] : null;
  function summary() {
    const timing=sei.get(current);
    return {pair_format:'left-right-640x480', timing_version:1, eye_sync_limit_ms:Number(MAX_EYE_SKEW_NS)/1e6,
      decoded_pairs:decoded, sei_frames:seiCount, missing_sei:missing, sensor_batches:seenBatches,
      missing_batches:batchGaps, eye_timed_frames:eyeTimed, eye_synced_frames:eyeSynced,
      sensor_aligned_frames:sensorMatched, aligned_frames:matched, eye_abs_p95_ms:percentile(skew),
      sensor_nearest_p95_ms:Object.fromEntries(SAMPLE_TYPES.map(k=>[k,percentile(offsets[k])])),
      latest:timing ? {...timing,...alignStereo(timing,batches)} : null};
  }
  const download=(name,url)=>{
    const link=document.createElement('a');
    link.download=name;
    link.href=url;
    link.click();
  };
  const save=()=>{
    if (current===null || !active) return;
    const stamp=new Date().toISOString().replaceAll(':','-');
    download(`beni-stereo-${stamp}.png`,sheet.toDataURL('image/png'));
    const url=URL.createObjectURL(new Blob([JSON.stringify(summary(),null,2)],{type:'application/json'}));
    download(`beni-stereo-${stamp}.json`,url);
    setTimeout(()=>URL.revokeObjectURL(url),5000);
  };
  async function finishRecording() {
    if (!recording) return;
    const sequence=recording;
    recording=null;
    exporting=true;
    recordState.textContent='正在整理双目序列';
    render();
    try {
      const result=await sequence.finish();
      if (result.count) {
        const url=URL.createObjectURL(result.blob);
        download(`beni-stereo-sequence-${new Date().toISOString().replaceAll(':','-')}.json`,url);
        setTimeout(()=>URL.revokeObjectURL(url),5000);
      }
      if (closed) return;
      recordState.textContent=result.count
        ? `已导出 ${result.count} 帧 · 未收录 ${result.dropped} 帧` : '未取得带曝光时间的图像对';
    } catch {
      if (!closed) recordState.textContent='双目序列导出失败';
    } finally {
      exporting=false;
      render();
    }
  }
  recordButton.onclick=()=>{
    if (recording) return finishRecording();
    if (recordButton.disabled) return;
    recording=new StereoSequence();
    // Keep one packet before the first frame so inertial interpolation can bracket it.
    if (batches.length) recording.batch(batches[batches.length-1]);
    render();
  };
  select('stereo-save').onclick=save;
  return {
    snapshot() {
      const timing=sei.get(current);
      if (!active || errors || !timing || performance.now()-presentedAt>200) return null;
      return {...timing,png:sheet.toDataURL('image/png').split(',')[1]};
    },
    get canPreview() { return negotiated === true; },
    negotiated(direction) {
      negotiated=direction==='recvonly' || direction==='sendrecv';
      status=negotiated?'双目轨已协商，等待开启预览':'设备未启用第二条视频轨';
      render();
    },
    attach(receiver) {
      if (!hasWorker) return;
      worker=new Worker(new URL('./stereo-worker.js',import.meta.url),{type:'module'});
      worker.onmessage=({data})=>{
        if (!active) return;
        if (data.timing) {
          if (!sei.has(data.rtp)) seiCount++;
          sei.set(data.rtp,data.timing);
          recording?.timing(data.rtp,data.timing);
          if (sei.size>120) sei.delete(sei.keys().next().value);
        }
        missing=data.missing ?? missing;
        errors=Boolean(data.ended)||errors;
        join();
      };
      worker.onerror=()=>{errors=true;render();};
      receiver.transform=new RTCRtpScriptTransform(worker);
    },
    track(stream) {
      video.srcObject=stream;
      if (active) video.play().catch(()=>{});
    },
    preview(enabled) {
      if (active===enabled) return;
      active=enabled;
      if (enabled) {
        status=negotiated===false?'设备未启用第二条视频轨':'等待双目首帧';
        video.play().catch(()=>{});
        callback=video.requestVideoFrameCallback(presented);
      } else {
        finishRecording();
        video.cancelVideoFrameCallback(callback);
        video.pause();
        frames.clear();
        sei.clear();
        current=null;
        latest=null;
        status=negotiated?'双目预览已关闭':'设备未启用第二条视频轨';
      }
      render();
    },
    telemetry(incoming) {
      for (const batch of incoming) {
        if (lastSeq !== null) {
          const added=(batch.batch_seq-lastSeq)>>>0;
          if (!added||added>=0x80000000) continue;
          batchGaps+=added-1;
        }
        lastSeq=batch.batch_seq;
        seenBatches++;
        batches.push(batch);
        recording?.batch(batch);
        if (recording?.full) finishRecording();
      }
      batches=batches.slice(-75);
      join();
    },
    summary,
    close() {
      this.preview(false);
      closed=true;
      worker?.terminate();
      video.srcObject=null;
      recordButton.onclick=null;
      recordButton.disabled=true;
      select('stereo-save').onclick=null;
      select('stereo-save').disabled=true;
    }
  };
}
