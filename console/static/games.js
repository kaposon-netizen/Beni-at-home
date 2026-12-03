const $=id=>document.getElementById(id);

const view=$('games-view');
const video=$('video');
const signal=$('game-signal');
const motion=$('game-motion');
const start=$('game-start');
const stop=$('game-stop');
const judge=$('game-judge');
const spinner=$('game-spinner');
const spin=$('spin-wheel');
const turns=5;
const canvas=document.createElement('canvas');
canvas.width=64;
canvas.height=36;
const context=canvas.getContext('2d',{willReadFrequently:true});

let phase='ready',round=0,completedRounds=0,score=0,rotation=0,settledRotation=0;
let phaseTimer=null,motionTimer=null,spinTimer=null;
let selectedGame='statues';
let reference=null,motionSeen=false;
let showcaseTimer=null,showcaseEnd=0;
let showcaseRound=null;

function showPhase(value, title, text) {
  phase=value;
  signal.dataset.phase=value;
  $('game-phase').textContent=title;
  $('game-instruction').textContent=text;
  const running=value==='green'||value==='red';
  start.disabled=running;
  stop.disabled=!running;
  judge.disabled=value!=='red';
}
let activeCue=null;
function cancelCue() {
  if (!activeCue) return;
  const game_cue=activeCue;
  activeCue=null;
  fetch('/api/home/speak',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({game_cue,cancel:true}),keepalive:true}).catch(()=>{});
}
for(const [setting,status] of [['game-voice','game-voice-status'],['showcase-voice','showcase-voice-status']]){
  $(setting).addEventListener('change',()=>{
    if(!$(setting).checked){cancelCue();$(status).textContent='';}
  });
}
async function sayWithBeni(text, lifetime=6500) {
  cancelCue();
  const voiceSetting=selectedGame==='showcase'?'showcase-voice':'game-voice';
  if (!$(voiceSetting).checked) return;
  const feedback=$(`${voiceSetting}-status`);
  feedback.textContent='';
  const cue=crypto.randomUUID().replaceAll('-','');
  activeCue=cue;
  try {
    const response=await fetch('/api/home/speak',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text,game_cue:cue,expires_ms:Date.now()+lifetime}),signal:AbortSignal.timeout(8000)});
    const result=await response.json();
    if(activeCue===cue&&(!response.ok||!(result.frames_sent>0)))feedback.textContent='Beni 语音未发出，请看屏幕提示。';
  } catch {if(activeCue===cue)feedback.textContent='Beni 语音未发出，请看屏幕提示。';}
  finally {if(activeCue===cue)activeCue=null;}
}
function stopMotion() {
  clearInterval(motionTimer);
  motionTimer=null;
  motionSeen=false;
  reference=null;
}
function motionMessage(text) {
  const output=$('game-motion-status');
  if (output.textContent!==text) output.textContent=text;
}
function sampleMotion() {
  if (motionSeen) return;
  if ($('preview').dataset.active!=='true'||video.readyState<2||!video.videoWidth||!context) {
    reference=null;
    motionMessage('打开预览后可提示画面变化。');
    return;
  }
  context.drawImage(video,0,0,canvas.width,canvas.height);
  const pixels=context.getImageData(0,0,canvas.width,canvas.height).data;
  const light=new Uint8Array(canvas.width*canvas.height);
  for(let index=0;index<light.length;index+=1){
    const offset=index*4;
    light[index]=(pixels[offset]*3+pixels[offset+1]*6+pixels[offset+2])/10;
  }
  if (!reference) {
    reference=light;
    motionMessage('正在对照红灯后的画面。');
    return;
  }
  // Remove uniform exposure drift. Changes still need a human referee.
  let drift=0;
  for(let index=0;index<light.length;index+=1) drift+=light[index]-reference[index];
  drift/=light.length;
  let changed=0;
  for(let index=0;index<light.length;index+=1) if(Math.abs(light[index]-reference[index]-drift)>22) changed+=1;
  if (changed/light.length>.09) {
    motionSeen=true;
    motionMessage('画面有明显变化，请家长确认是否有人动。');
  }
}
function monitorRed() {
  stopMotion();
  if (motion.checked&&phase==='red') motionTimer=setInterval(sampleMotion,170);
  else motionMessage('');
}
function endGame(title='游戏结束') {
  cancelCue();
  clearTimeout(phaseTimer);
  stopMotion();
  motionMessage('');
  showPhase('finished',title,`完成 ${completedRounds} 轮 · 家长判罚 ${score} 次`);
}
function green() {
  stopMotion();
  motionMessage('');
  round+=1;
  $('game-round').textContent=`第 ${round} / ${turns} 轮`;
  showPhase('green','绿灯','可以走。');
  sayWithBeni('绿灯，可以走',2700);
  phaseTimer=setTimeout(red,2700+Math.random()*2400);
}
function red() {
  showPhase('red','红灯','一二三，木头人！');
  sayWithBeni('一二三，木头人',3100);
  phaseTimer=setTimeout(()=>{
    completedRounds+=1;
    if(round===turns)endGame();
    else green();
  },3100+Math.random()*1350);
  monitorRed();
}
start.addEventListener('click',()=>{
  round=0;
  completedRounds=0;
  score=0;
  $('game-voice-status').textContent='';
  $('game-score').textContent='判罚 0 次';
  green();
});
stop.addEventListener('click',()=>endGame());
judge.addEventListener('click',()=>{
  if(phase!=='red')return;
  score+=1;
  $('game-score').textContent=`判罚 ${score} 次`;
});
motion.addEventListener('change',monitorRed);

const challenges=[
  ['分享','每人说一件今天让自己笑出来的事。','选一件最想记住的小事，讲给家人听。'],
  ['观察','在十秒内找到三件同一种颜色的物品。','观察周围，找两个形状一样的东西。'],
  ['想象','如果客厅变成海底，沙发会变成什么？','用三个词编一个关于机器人和月亮的故事。'],
  ['动作','原地做一个超级英雄姿势，保持三秒。','用手比出一个动物，让大家猜。'],
  ['声音','模仿雨点、风或者小猫，让大家猜。','用拍手打一个节奏，让下一位学一遍。'],
  ['合作','两个人一起摆出一颗爱心。','每个人轮流说一句，一起接完一个故事。'],
];

spin.addEventListener('click',()=>{
  const index=Math.floor(Math.random()*challenges.length);
  const [category,...prompts]=challenges[index];
  spin.disabled=true;
  rotation+=1080+(360-index*60-rotation%360+360)%360;
  spinner.style.rotate=`${rotation}deg`;
  spinTimer=setTimeout(()=>{
    settledRotation=rotation;
    $('wheel-category').textContent=category;
    $('wheel-result').textContent=prompts[Math.floor(Math.random()*prompts.length)];
    spin.disabled=false;
    spinTimer=null;
  },matchMedia('(prefers-reduced-motion: reduce)').matches?0:750);
});
function stopActiveGame() {
  if (phase==='green'||phase==='red') endGame('本局已停止');
  if (showcaseTimer!==null) finishShowcase(false);
  if (spinTimer!==null) {
    clearTimeout(spinTimer);
    spinTimer=null;
    rotation=settledRotation;
    spinner.style.rotate=`${rotation}deg`;
    spin.disabled=false;
  }
}
function selectGame(name) {
  if(name===selectedGame)return;
  stopActiveGame();
  selectedGame=name;
  for(const game of ['statues','wheel','showcase']) {
    const selected=name===game;
    $(`game-${game}`).hidden=!selected;
    $(`select-${game}`).setAttribute('aria-pressed',String(selected));
  }
}
$('select-statues').addEventListener('click',()=>selectGame('statues'));
$('select-wheel').addEventListener('click',()=>selectGame('wheel'));
$('select-showcase').addEventListener('click',()=>selectGame('showcase'));

const showcasePrompts=['告诉大家它叫什么，指给大家看你最喜欢的部分。',
  '选一个细节，告诉大家你是怎样做出来的。','把作品转一下，展示一个刚才看不到的地方。'];
function finishShowcase(completed){
  cancelCue();
  clearInterval(showcaseTimer);showcaseTimer=null;
  $('showcase-signal').dataset.phase='finished';
  $('showcase-title').textContent=completed?'作品展示完成':'本轮已停止';
  $('showcase-start').disabled=false;$('showcase-stop').disabled=true;
  $('showcase-save').disabled=!completed;
  if(!completed)showcaseRound=null;
}
$('showcase-start').addEventListener('click',()=>{
  showcaseRound={saving:false,saved:false};
  showcaseEnd=performance.now()+20000;
  $('showcase-result').textContent='';
  $('showcase-voice-status').textContent='';
  $('showcase-signal').dataset.phase='green';
  $('showcase-title').textContent='给我看看你的作品';
  const prompt=showcasePrompts[Math.floor(Math.random()*showcasePrompts.length)];
  $('showcase-prompt').textContent=prompt;$('showcase-time').textContent='20 秒';
  $('showcase-start').disabled=true;$('showcase-stop').disabled=false;$('showcase-save').disabled=true;
  sayWithBeni(prompt);
  showcaseTimer=setInterval(()=>{
    const seconds=Math.max(0,Math.ceil((showcaseEnd-performance.now())/1000));
    $('showcase-time').textContent=`${seconds} 秒`;
    if(seconds===0)finishShowcase(true);
  },200);
});
$('showcase-stop').addEventListener('click',()=>finishShowcase(true));

function nextVideoFrame() {
  return new Promise((resolve,reject)=>{
    let callback,interval;
    const timeout=setTimeout(()=>{
      if(callback!==undefined)video.cancelVideoFrameCallback(callback);
      clearInterval(interval);
      reject(new Error('镜头没有收到新画面，请检查预览后重试。'));
    },1000);
    const ready=()=>{
      clearTimeout(timeout);
      clearInterval(interval);
      resolve();
    };
    if(typeof video.requestVideoFrameCallback==='function'){
      callback=video.requestVideoFrameCallback(ready);
    }else{
      const count=()=>video.getVideoPlaybackQuality?.().totalVideoFrames ?? video.webkitDecodedFrameCount;
      const before=count();
      interval=setInterval(()=>{if(count()>before)ready();},50);
    }
  });
}

$('showcase-save').addEventListener('click',async()=>{
  const button=$('showcase-save'), result=$('showcase-result');
  const current=showcaseRound;
  if(!current||current.saving||current.saved||showcaseTimer!==null)return;
  if($('preview').dataset.active!=='true'||!video.videoWidth||video.readyState<2){result.textContent='先开启镜头预览，再保存照片。';return;}
  const source=video.srcObject;
  const available=()=>showcaseRound===current&&!view.hidden&&!document.hidden&&selectedGame==='showcase'
    &&$('preview').dataset.active==='true'&&video.srcObject===source&&video.readyState>=2&&video.videoWidth>0;
  current.saving=true;
  button.disabled=true;
  result.textContent='正在读取新画面…';
  try{
    await nextVideoFrame();
    if(!available())throw new Error('作品展示或预览已结束，请重新保存。');
    const snapshot=document.createElement('canvas');
    const scale=Math.min(1,1280/video.videoWidth,960/video.videoHeight);
    snapshot.width=Math.floor(video.videoWidth*scale);snapshot.height=Math.floor(video.videoHeight*scale);
    snapshot.getContext('2d').drawImage(video,0,0,snapshot.width,snapshot.height);
    const jpeg=await new Promise(resolve=>snapshot.toBlob(resolve,'image/jpeg',.83));
    if(!jpeg)throw new Error('暂时没有可保存的画面');
    if(!available())throw new Error('作品展示或预览已结束，请重新保存。');
    const saved=await fetch('/api/home/capture',{method:'POST',headers:{'Content-Type':'image/jpeg'},body:jpeg,signal:AbortSignal.timeout(6000)});
    if(!saved.ok){
      const feedback=await saved.json().catch(()=>null);
      throw new Error(feedback?.error??'照片未能写入家庭相册');
    }
    current.saved=true;
    if(showcaseRound===current)result.textContent='作品照片已保存到家庭相册。';
  }catch(error){if(showcaseRound===current)result.textContent=error.message;}
  finally{
    current.saving=false;
    if(showcaseRound===current)button.disabled=current.saved;
  }
});
new MutationObserver(()=>{if(view.hidden)stopActiveGame();}).observe(view,{attributes:true,attributeFilter:['hidden']});
document.addEventListener('visibilitychange',()=>{if(document.hidden)stopActiveGame();});
