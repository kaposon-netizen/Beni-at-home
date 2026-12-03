// The Mac browser decodes H.265. Forward JPEGs only for an explicit household
// capture session or an active paired remote preview. No media startup here.
export function startFamilyFeed(video, isPreviewActive, renewPreview=()=>{}, isVoicePreview=()=>false) {
  let mode={need_frames:false,fps:2}, checkedAt=0, uploadedAt=0;
  let busy=false,lastFrameId=-1,frameId=0,frameAt=0,frameCallback;
  let decodedId=0, decodedAt=0, background=false;
  let renewedAt=0;
  const canvas=document.createElement('canvas');
  const frameCallbacks=typeof video.requestVideoFrameCallback==='function';
  if(frameCallbacks){
    const presented=(now,metadata)=>{
      frameId=metadata.presentedFrames;frameAt=now;
      frameCallback=video.requestVideoFrameCallback(presented);
    };
    frameCallback=video.requestVideoFrameCallback(presented);
  }
  const timer=setInterval(async()=>{
    const hidden=document.hidden;
    if(busy||(hidden?!isVoicePreview():!isPreviewActive()&&!isVoicePreview())){
      if(!busy) background=false;
      return;
    }
    busy=true;
    try {
      const now=performance.now();
      if(now-checkedAt>1000) {
        checkedAt=now;
        const response=await fetch('/api/home/feed',{signal:AbortSignal.timeout(1500)});
        mode=response.ok?await response.json():{need_frames:false,fps:2};
      }
      if(hidden&&!mode.voice_capture)return;
      if(!frameCallbacks||hidden){
        const decoded=video.getVideoPlaybackQuality?.().totalVideoFrames ?? video.webkitDecodedFrameCount;
        if(Number.isFinite(decoded)&&decoded!==decodedId){decodedId=decoded;decodedAt=performance.now();}
        if(hidden&&!background){
          // Start counting after the scope becomes active so a frozen frame cannot be reused.
          background=true;
          decodedAt=0;
        }
      }
      if(!hidden) background=false;
      const useDecoded=hidden||!frameCallbacks;
      const captured=useDecoded?decodedAt:frameAt;
      const capturedId=useDecoded?-(decodedId+1):frameId;
      if(!mode.need_frames||now-uploadedAt<1000/(mode.fps===8?8:2)
          ||video.readyState<2||!video.videoWidth||!captured||capturedId===lastFrameId||performance.now()-captured>250)return;
      const scale=Math.min(1,1280/video.videoWidth,960/video.videoHeight);
      canvas.width=Math.floor(video.videoWidth*scale);
      canvas.height=Math.floor(video.videoHeight*scale);
      canvas.getContext('2d').drawImage(video,0,0,canvas.width,canvas.height);
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',.86));
      if(!blob||(document.hidden?!(isVoicePreview()&&mode.voice_capture):!isPreviewActive()&&!isVoicePreview()))return;
      if(!document.hidden&&(mode.director||mode.hunt_camera||mode.guard_camera||mode.journal_camera)&&now-renewedAt>10000){
        renewedAt=now;renewPreview();
      }
      uploadedAt=now;lastFrameId=capturedId;
      await fetch('/api/home/frame',{method:'POST',headers:{'Content-Type':'image/jpeg','X-Frame-Age-Ms':String(Math.ceil(performance.now()-captured))},body:blob,signal:AbortSignal.timeout(1500)});
    } catch {mode={need_frames:false,fps:2};}
    finally {busy=false;}
  },125);
  return ()=>{
    clearInterval(timer);
    if(frameCallbacks)video.cancelVideoFrameCallback(frameCallback);
  };
}
