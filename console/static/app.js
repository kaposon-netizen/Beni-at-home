import {AXIS_KEYS, ACTION_KEYS, joystickKeys, inputAxes, editableTarget, gamepadAxes} from './keyboard.js';
import {applyVideoLimits, videoExperiment, receiveRate} from './video-limits.js';
import {startFamilyFeed} from './family-feed.js';
import {createStereoSession} from './stereo.js';
import {initSDKTools} from './sdk-tools.js';

const $ = id => document.getElementById(id);
const video = $('video');
let ws = null, pc = null, channel = null, statsTimer = null;
let connectTimer = null;
let active = false, ready = false, previewEnabled = false, hasFrame = false;
let previewPending = null, lastPreviewActivity = 0;
let voicePreview = false;
let groups = {}, serverOffset = 0, lastStats = null, lastFrameAt = 0, lastMessageAt = 0;
let sendQueue = [], codecSupported = false, generation = 0;
let faultsPending = true;
let manualUnplugged = false;
let controlArmed = false, controlWanted = false, controlPending = false, canMove = false;
let maneuverPending = false;
let maneuverFeedback = '';
let controlLease = '', controlSequence = 0, posePending = null;
let connectionExperiment = 'original', offlineCheckBusy = false;
let wakeListener = null, wakeSuspended = false;
let remoteControlOwner = false, navigationStandPending = false;
let stereo = null;
const stageNames = ['tls','webrtc','zenoh','h265'];
const linkStages = {};
let firstFrameCallback = null, previewGeneration = 0, previewFrameBaseline = null;
$('preview-experiment').value = 'original';
const heldKeys = new Set();
const pointers = new Map();
const joysticks = ['drive','gimbal'].map(kind=>({
  kind, pad:$(`${kind}-pad`), knob:$(`${kind}-knob`),
}));
const codecs = globalThis.RTCRtpReceiver?.getCapabilities('video')?.codecs ?? [];
codecSupported = codecs.some(c => /\/H265$/i.test(c.mimeType));
$('codec-info').textContent = codecSupported ? '浏览器支持 H.265 接收' : '浏览器未声明 H.265 支持';

function log(message) {
  const row = document.createElement('li');
  row.textContent = `${new Date().toLocaleTimeString('zh-CN', {hour12:false})}  ${message}`;
  $('logs').prepend(row);
  while ($('logs').children.length > 40) $('logs').lastChild.remove();
}
function notice(message, error = false) {
  $('notice').textContent = message;
  $('notice').classList.toggle('error', error);
}
function badge(text, state = '') {
  $('connection').textContent = text;
  $('connection').className = `pill ${state}`;
}
function send(message) {
  const teachingControl = $('navigation-stereo')?.checked &&
    ['control_arm', 'control_disarm', 'control_input', 'control_halt'].includes(message.type);
  if (stereo && !teachingControl && (message.type.startsWith('control_') || message.type.startsWith('sdk_'))) return;
  if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}
const sdkTools = initSDKTools(send, ()=>{
  if (controlArmed || controlPending) releaseControl('离开控制台，已停用手动遥控');
});
let mapRequestAt = 0, mapRequestId = 0, lastMapFix = null;
let mapReplyHasId = false, mapRequestInvalidated = false;
let savedMap = null, savedMapLoading = false;
const mapMessage = (zh, en) => document.documentElement.lang === 'en' ? en : zh;

function drawHomeMap(fix, stale) {
  const ctx = $('home-map-canvas')?.getContext('2d');
  if (!ctx) return;
  const {width, height} = ctx.canvas;
  ctx.clearRect(0, 0, width, height);
  if (!fix?.outline?.nodes?.length) return;
  const nodes = fix.outline.nodes;
  const point = fix.position_m;
  const depthCells = (fix.outline.depth_cells ?? []).map(([x, z]) => [(x + .5) / 10, 0, (z + .5) / 10]);
  const points = point ? [...nodes, ...depthCells, point] : [...nodes, ...depthCells];
  const xs = points.map(p => p[0]), zs = points.map(p => p[2]);
  const x0 = Math.min(...xs), z0 = Math.min(...zs);
  const dx = Math.max(...xs) - x0, dz = Math.max(...zs) - z0;
  const scale = Math.min((width - 80) / Math.max(dx, .6), (height - 80) / Math.max(dz, .6));
  const project = ([x, , z]) => [width / 2 + (x - x0 - dx / 2) * scale,
                                 height / 2 - (z - z0 - dz / 2) * scale];
  if (depthCells.length) {
    ctx.fillStyle = '#d6ddd8';
    const cellSize = scale / 10;
    for (const cell of depthCells) {
      const [x, y] = project(cell);
      ctx.fillRect(x - cellSize / 2, y - cellSize / 2, cellSize, cellSize);
    }
    ctx.fillStyle = '#314d40';
    ctx.font = '14px system-ui, sans-serif';
    ctx.fillText(mapMessage('浅色方格：双目深度观测', 'Shaded cells: stereo depth observations'), 12, height - 12);
  }
  ctx.strokeStyle = '#607d70';
  ctx.lineWidth = 4;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.beginPath();
  nodes.forEach((p, i) => i ? ctx.lineTo(...project(p)) : ctx.moveTo(...project(p)));
  ctx.stroke();
  ctx.fillStyle = '#314d40';
  ctx.font = '18px system-ui, sans-serif';
  for (const [label, index] of Object.entries(fix.outline.stations)) {
    const [x, y] = project(nodes[index]);
    ctx.fillRect(x - 3, y - 3, 6, 6);
    ctx.fillText(label, x + 8, y - 8);
  }
  if (!point) return;
  const [x, y] = project(point);
  const [right, , forward] = fix.forward_axis_world;
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(Math.atan2(right, forward));
  ctx.fillStyle = stale ? '#77736e' : '#b93d27';
  ctx.beginPath();
  ctx.moveTo(0, -14);
  ctx.lineTo(10, 9);
  ctx.lineTo(0, 5);
  ctx.lineTo(-10, 9);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

function markHomeMapUnavailable() {
  mapRequestInvalidated = true;
  if (mapReplyHasId) mapRequestAt = 0;
  text('home-map-status', mapMessage('未定位 · 请开启双目导航预览', 'Location unavailable · enable stereo navigation preview'));
  drawHomeMap(lastMapFix ?? savedMap, true);
}

$('home-map')?.addEventListener('toggle', async ({currentTarget}) => {
  if (!currentTarget.open || savedMapLoading) return;
  savedMapLoading = true;
  try {
    const response = await fetch('/api/navigation/map');
    if (!response.ok) return;
    const map = await response.json();
    savedMap = map.outline ? map : null;
    if (!lastMapFix) drawHomeMap(savedMap, true);
  } catch {
    // Live positioning remains available even if the saved map cannot be loaded.
  } finally {
    savedMapLoading = false;
  }
});

setInterval(() => {
  if (!$('home-map')?.open || $('console-view').hidden || document.hidden) return;
  if (!ready || !previewEnabled || !$('navigation-stereo')?.checked) {
    markHomeMapUnavailable();
    return;
  }
  if (mapRequestAt && performance.now() - mapRequestAt < 2200) return;
  if (mapRequestAt) {
    text('home-map-status', mapMessage('定位更新超时', 'Location update timed out'));
    drawHomeMap(lastMapFix, true);
    // Older services omit the ID. Drain their single outstanding reply first.
    if (!mapReplyHasId) {
      mapRequestInvalidated = true;
      return;
    }
  }
  mapRequestInvalidated = false;
  mapRequestAt = performance.now();
  send({type: 'navigation_map_position', request_id: ++mapRequestId});
}, 1300);

function renderStageTimes(now = performance.now()) {
  for (const name of stageNames) {
    const stage = linkStages[name];
    const elapsed = stage?.elapsed ?? (stage?.started != null ? now-stage.started : null);
    text(`stage-${name}-time`, elapsed == null ? '—' : `${Math.round(Math.max(0,elapsed))} ms`);
  }
}
function showStage(name, state, label, started = null, elapsed = null) {
  linkStages[name] = {state,started,elapsed};
  $(`stage-${name}`).dataset.state = state;
  text(`stage-${name}-status`,label);
  renderStageTimes();
}
function startStage(name, label) {
  if (linkStages[name]?.state !== 'ok') {
    showStage(name,'running',label,linkStages[name]?.started ?? performance.now());
  }
}
function endStage(name, state, label, measured = null) {
  const prior = linkStages[name];
  const elapsed = Number.isFinite(measured) && measured >= 0 ? measured
    : prior?.elapsed ?? (prior?.started != null ? performance.now()-prior.started : null);
  showStage(name,state,label,null,elapsed);
}
function resetLinkProgress() {
  for (const name of stageNames) showStage(name,'idle',name === 'h265' ? '未开启' : '待开始');
  text('link-attempt','本次连接');
}
function updateLinkPhase(message) {
  switch (message.phase) {
    case 'auth': startStage('tls','正在配对'); break;
    case 'signaling':
      endStage('tls','ok','配对成功',message.tls_ms);
      startStage('webrtc','正在协商');
      break;
    case 'waiting_answer': startStage('webrtc','等待 SDP 应答'); break;
    case 'webrtc': startStage('webrtc','正在连通'); break;
    case 'zenoh_ready':
    case 'ready': endStage('zenoh','ok','业务就绪',message.zenoh_ms); break;
  }
}
function stopFirstFrameObservation() {
  previewGeneration += 1;
  if (firstFrameCallback !== null) video.cancelVideoFrameCallback?.(firstFrameCallback);
  firstFrameCallback = null;
  previewFrameBaseline = null;
}
function acceptPreviewFrame(width,height) {
  lastFrameAt = Date.now();
  if (linkStages.h265?.state === 'running') endStage('h265','ok','首帧已到达');
  hasFrame=true;$('video-placeholder').hidden=true;$('video-dot').classList.add('online');
  text('video-live','LIVE · 实时画面');
  if (width && height) text('video-format',`${width} × ${height} · H.265`);
  badge('设备在线','online');
}
function observeFirstPreviewFrame() {
  stopFirstFrameObservation();
  const epoch = previewGeneration;
  previewFrameBaseline = video.getVideoPlaybackQuality?.().totalVideoFrames ?? null;
  showStage('h265','running','等待首帧',performance.now());
  if (!video.requestVideoFrameCallback) return;
  const receive = (_, metadata) => {
    if (epoch !== previewGeneration || !previewEnabled) return;
    if ((metadata.presentationTime ?? Infinity) < linkStages.h265.started) {
      firstFrameCallback = video.requestVideoFrameCallback(receive);
      return;
    }
    firstFrameCallback = null;
    acceptPreviewFrame(metadata.width ?? video.videoWidth,metadata.height ?? video.videoHeight);
  };
  firstFrameCallback = video.requestVideoFrameCallback(receive);
}
function resetVideo(title, hint) {
  hasFrame = false;
  $('video-placeholder').hidden = false;
  $('video-title').textContent = title;
  $('video-hint').textContent = hint;
  $('video-dot').classList.remove('online');
  $('video-live').textContent = '画面未接入';
}
function drainChannel() {
  while (channel?.readyState === 'open' && sendQueue.length && channel.bufferedAmount < 524288) {
    channel.send(sendQueue.shift());
  }
}
async function waitIce(peer) {
  if (peer.iceGatheringState === 'complete') return;
  await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {cleanup(); reject(new Error('本机网络候选地址收集超时'));}, 10000);
    function cleanup() {clearTimeout(timeout); peer.removeEventListener('icegatheringstatechange', changed);}
    function changed() {if (peer.iceGatheringState === 'complete') {cleanup(); resolve();}}
    peer.addEventListener('icegatheringstatechange', changed);
  });
}
function createPreviewPeer() {
  const peer = new RTCPeerConnection({iceServers: [], bundlePolicy: 'max-bundle'});
  const transceiver = peer.addTransceiver('video', {direction:'recvonly'});
  if (codecSupported) {
    transceiver.setCodecPreferences(codecs.filter(c => /\/(H265|rtx|red|ulpfec)$/i.test(c.mimeType)));
  } else {
    log('当前浏览器未声明 H.265，可能只能读取状态；请尝试新版 Chrome 或 Safari。');
  }
  if (stereo) {
    const extra = peer.addTransceiver('video', {direction:'recvonly'});
    extra.setCodecPreferences(codecs.filter(c => /\/(H265|rtx|red|ulpfec)$/i.test(c.mimeType)));
    stereo.attach(extra.receiver);
  }
  return peer;
}
async function startPeer(token) {
  const peer = createPreviewPeer();
  pc = peer;
  peer.ontrack = event => {
    if (token !== generation) return;
    // Both camera tracks may share an MSID. Bind each player to its own receiver track.
    const stream = new MediaStream([event.track]);
    if (stereo && event.transceiver === peer.getTransceivers()[1]) {
      stereo.track(stream);
      return;
    }
    video.srcObject = stream;
    if (previewEnabled) video.play().catch(() => {
      if (token === generation && previewEnabled) notice('画面已到达，请点击视频区域开始播放。');
    });
    log('视频轨道已就绪，预览需手动开启');
  };
  peer.onconnectionstatechange = () => {
    if (token !== generation) return;
    log(`WebRTC: ${peer.connectionState}`);
    if (peer.connectionState === 'connected' && linkStages.webrtc?.state !== 'ok') {
      endStage('webrtc','ok','已连通');
    }
    if (['failed','closed'].includes(peer.connectionState) && active) {
      disconnect('WebRTC 连接已断开，请检查机器人网络后重连。', true);
    }
    if (peer.connectionState === 'disconnected') notice('网络连接暂时中断，正在等待恢复…', true);
  };
  const peerChannel = peer.createDataChannel('beni', {ordered:true});
  channel = peerChannel;
  peerChannel.binaryType = 'arraybuffer';
  peerChannel.bufferedAmountLowThreshold = 131072;
  peerChannel.onbufferedamountlow = () => {
    if (token === generation) drainChannel();
  };
  peerChannel.onopen = () => {
    if (token !== generation) return;
    if (linkStages.webrtc?.state !== 'ok') endStage('webrtc','ok','已连通');
    startStage('zenoh','等待业务会话');
    send({type:'channel_open'}); log('数据通道已打开'); drainChannel();
  };
  peerChannel.onclose = () => {if (active && token === generation) disconnect('机器人数据通道已关闭，请重新连接。', true);};
  peerChannel.onmessage = event => {
    if (token !== generation) return;
    if (event.data instanceof ArrayBuffer && event.data.byteLength && ws?.readyState === WebSocket.OPEN) {
      if (ws.bufferedAmount > (controlArmed ? 65536 : 4194304)) {disconnect('本机数据桥积压，请重新连接。', true); return;}
      ws.send(event.data);
    }
  };
  const offer = await peer.createOffer();
  if (token !== generation) return;
  await peer.setLocalDescription(offer);
  if (token !== generation) return;
  await waitIce(peer);
  if (token !== generation) return;
  // Keep the browser's local description intact. Restrict only the wire copy.
  const offered=applyVideoLimits(peer.localDescription.sdp,connectionExperiment);
  send({type:'offer', sdp:offered.sdp});
  const label=videoExperiment(connectionExperiment).label;
  text('experiment-status',connectionExperiment==='original'?'本次使用原始协商；未附加实验限制。':`本次已提出「${label}」请求；Beni 是否执行及省电效果尚未验证。`);
  log(`视频协商：${label}${offered.modified?'（实验请求，未验证）':''}`);
  log('本机候选地址已就绪，正在请求机器人应答');
}
for (const [selected, other] of [['navigation-stereo','stereo-mode'], ['stereo-mode','navigation-stereo']]) {
  $(selected)?.addEventListener('change', () => {
    if ($(selected).checked && $(other)) $(other).checked=false;
  });
}
let previewAutoClose = localStorage.getItem('beni-preview-auto-close') === 'on';
$('preview-auto-close').checked = previewAutoClose;
async function connect({powerOnly = false, wakeTicket = ''} = {}) {
  if (offlineCheckBusy) return;
  if ((powerOnly || wakeTicket) && active) return;
  if (active) {disconnect('已断开连接。'); return;}
  const navigation=!powerOnly&&!wakeTicket&&!!$('navigation-stereo')?.checked;
  const wantStereo=navigation||(!powerOnly&&!wakeTicket&&$('stereo-mode').checked);
  if (wantStereo&&!codecSupported) {
    notice('静态双目采集需要支持 H.265 的浏览器。',true);
    return;
  }
  stereo=wantStereo?createStereoSession(previewActivity):null;
  connectionExperiment=(powerOnly||wakeTicket||stereo)?'original':$('preview-experiment').value;
  videoExperiment(connectionExperiment); // Validate before opening any connection.
  generation += 1;
  const token = generation;
  if (!powerOnly) groups = {};
  text('obstacle',obstacleReading(values('Robot')?.obstacle_dis));
  resetLinkProgress();
  lastStats = null; lastFrameAt = 0; ready = false; previewEnabled = voicePreview = false; sendQueue = [];
  previewPending = null; lastPreviewActivity = 0;
  active = true;
  connectTimer=setTimeout(()=>{if(token===generation&&active&&!ready)disconnect('连接超过 25 秒，已停止尝试；不会自动重连。',true);},25000);
  renderExperimentControls();
  $('connect').textContent = '断开连接';
  $('preview').disabled = true;
  $('preview').textContent = '开启预览';
  badge('连接中');
  resetVideo('正在连接 Beni', '配对、协商和视频解码需要几秒钟');
  notice(powerOnly?'正在查电量，收到读数后会自动断开。':'正在建立本地控制台连接…');
  const params = new URLSearchParams();
  if(powerOnly)params.set('mode','power');
  if(stereo)params.set('mode',navigation?'navigation':'stereo');
  if(wakeTicket)params.set('wake',wakeTicket);
  if (wantStereo) {
    try {
      // The previous WebSocket can close before the server releases its SDK observer.
      const deadline = performance.now() + 8000;
      while (token === generation && active) {
        const response = await fetch('/api/info', {cache:'no-store', signal:AbortSignal.timeout(1500)});
        if (token !== generation || !active) return;
        if (!response.ok) throw new Error('本地控制台状态读取失败');
        const info = await response.json();
        if (token !== generation || !active) return;
        if (info.busy === false) break;
        if (performance.now() >= deadline) throw new Error('上一条 SDK 会话仍在使用，请等待释放后再连接双目');
        notice('等待当前 SDK 会话释放…');
        await new Promise(resolve => setTimeout(resolve, 250));
      }
    } catch (error) {
      if (token === generation && active) disconnect(error.message, true);
      return;
    }
    if (token !== generation || !active) return;
  }
  if (!previewAutoClose && !powerOnly && !wakeTicket) params.set('preview_auto_close','0');
  ws = new WebSocket(`ws://${location.host}/ws${params.size?'?'+params:''}`);
  ws.binaryType = 'arraybuffer';
  ws.onmessage = async event => {
    if (token !== generation) return;
    if (event.data instanceof ArrayBuffer) {
      sendQueue.push(event.data);
      if (sendQueue.length > 512) {disconnect('数据通道发送队列溢出，请重新连接。', true); return;}
      drainChannel(); return;
    }
    try {
      const message = JSON.parse(event.data);
      switch (message.type) {
        case 'hello':
          $('address').textContent = message.ip;
          await startPeer(token);
          break;
        case 'phase':
          updateLinkPhase(message);
          if (!ready && message.phase !== 'ready') notice(message.message);
          log(message.message);
          if (message.phase === 'ready') {
            if (powerOnly) {
              disconnect('本机服务未启用查电量模式，请重启控制台后再试。',true);
              break;
            }
            clearTimeout(connectTimer);connectTimer=null;
            ready = true; badge('数据已连接','online');
            sdkTools.render({},!stereo);
            renderControl();
            $('preview').disabled = !previewEnabled && !!stereo && !stereo.canPreview && !$('navigation-stereo')?.checked;
            resetVideo('预览未开启', '点击「开启预览」查看画面');
            if (codecSupported) notice('');
            else notice('浏览器未声明 H.265 视频能力。可尝试新版 Chrome 或 Safari。',true);
          }
          break;
        case 'answer': {
          const peer = pc;
          await peer.setRemoteDescription({type:'answer',sdp:message.sdp});
          if (token !== generation) return;
          if (stereo) {
            stereo.negotiated(peer.getTransceivers()[1]?.currentDirection);
            if (navigation) send({type:'navigation_track',available:stereo.canPreview});
            if (ready && !previewEnabled && previewPending===null) $('preview').disabled=!stereo.canPreview && !navigation;
          }
          log('已应用机器人应答');
          break;
        }
        case 'power_snapshot': {
          if (!powerOnly) break;
          if (linkStages.zenoh?.state !== 'ok') endStage('zenoh','ok','业务就绪');
          groups.Pmu = message.sample;
          render();
          const time = new Date(message.sample.received_at * 1000).toLocaleTimeString('zh-CN', {hour12:false});
          disconnect(`电量 ${message.sample.data.soc}%（${time} 取样），已自动断开。`);
          break;
        }
        case 'preview': {
          const wasEnabled = previewEnabled;
          previewPending = null;
          previewEnabled = message.enabled;
          voicePreview = previewEnabled && message.reason === 'voice';
          stereo?.preview(previewEnabled);
          $('preview').disabled = !previewEnabled && !!stereo && !stereo.canPreview && !$('navigation-stereo')?.checked;
          $('preview').textContent = previewEnabled ? '关闭预览' : '开启预览';
          $('preview').dataset.active = String(previewEnabled);
          if (!previewEnabled) {
            markHomeMapUnavailable();
            stopFirstFrameObservation();
            if (message.reason === 'initial') showStage('h265','idle','未开启');
            else endStage('h265','stopped',linkStages.h265?.state === 'running' ? '已关闭，未收到首帧' : '预览已关闭');
            video.pause();
            const messageText=message.reason==='idle'?'闲置 30 秒，预览已自动关闭':
              message.reason==='hidden'?'页面已隐藏，预览已自动关闭':
              message.reason==='initial'?'视频预览未开启':'预览已关闭';
            resetVideo(messageText, '点击「开启预览」查看画面');
            if (message.reason==='idle' || message.reason==='hidden') notice(messageText);
            else if (message.reason!=='initial') notice('');
            text('fps','— fps'); text('bitrate','— Mbps'); text('frames','—');
            text('experiment-observed','实际接收：预览未开启');
            badge('数据已连接','online');
          }
          else if (!wasEnabled) {
            lastPreviewActivity=0; lastStats=null; lastFrameAt=0;
            observeFirstPreviewFrame();
            notice('');
            const epoch=previewGeneration;
            video.play().catch(()=>{
              if (previewEnabled && epoch===previewGeneration) notice('请点击视频区域开始播放。');
            });
          }
          if(previewAutoClose&&document.hidden&&previewEnabled&&!voicePreview)requestPreview(false,'hidden');
          log(message.reason==='initial'?'视频预览默认关闭，等待手动开启':previewEnabled?'机器人已确认开启预览':'机器人已确认关闭预览');
          break;
        }
        case 'preview_error':
          previewPending=null; previewEnabled=message.enabled;
          if (!previewEnabled) {
            voicePreview = false;
            markHomeMapUnavailable();
          }
          if (!previewEnabled) endStage('h265','error','预览未开启');
          $('preview').disabled=!ready || (!previewEnabled && !!stereo && !stereo.canPreview && !$('navigation-stereo')?.checked);
          $('preview').textContent=previewEnabled?'关闭预览':'开启预览';
          $('preview').dataset.active = String(previewEnabled);
          notice(message.message,true); log(message.message);
          break;
        case 'navigation_map_position': {
          if (!mapRequestAt) break;
          if (message.request_id === mapRequestId) mapReplyHasId = true;
          else if (mapReplyHasId || message.request_id != null) break;
          mapRequestAt = 0;
          if (mapRequestInvalidated || !ready || !previewEnabled || !$('navigation-stereo')?.checked) break;
          if (message.outline?.nodes?.length) {
            if (!message.error || lastMapFix?.outline?.version !== message.outline.version
                || lastMapFix?.display_only !== message.display_only || !lastMapFix?.position_m) {
              lastMapFix = message;
            }
          }
          text('home-map-status', message.error
            ? (lastMapFix?.position_m ? mapMessage('最后确认的位置 · ', 'Last confirmed position · ')
              : message.display_only ? mapMessage('示教草图 · ', 'Teaching draft · ') : '') + message.error
            : message.display_only ? mapMessage('已定位 · 示教草图', 'Located · teaching draft')
              : mapMessage('已定位 · 示教轨迹', 'Located · recorded route'));
          drawHomeMap(lastMapFix, Boolean(message.error));
          break;
        }
        case 'navigation_snapshot': {
          // Keep large PNGs off the WebSocket used for joystick and device data.
          Promise.resolve(stereo?.snapshot()).then(frame=>fetch('/api/navigation/frame', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-Beni-Frame-Request': message.request},
            body: JSON.stringify(frame ?? null),
          })).catch(() => {}); // The matching server request has a bounded timeout.
          break;
        }
        case 'sensor_batches':
          stereo?.telemetry(message.batches);
          break;
        case 'telemetry':
          groups = message.groups; serverOffset = message.server_time * 1000 - Date.now();
          faultsPending = message.faults_pending;
          stereo?.recordTelemetry?.(groups);
          lastMessageAt = Date.now();
          $('messages').textContent = `${message.messages.toLocaleString()} 条`;
          if (message.control) {
            if (canMove && !message.control.can_move) {clearKeys(); sendControlInput();}
            manualUnplugged = message.control.manual_unplugged === true;
            canMove = message.control.can_move;
            posePending = message.control.pose_pending;
            maneuverPending = Boolean(message.control.maneuver_pending);
            if (!message.control.armed) remoteControlOwner=false;
            if (!message.control.armed && controlArmed) {
              controlArmed = controlWanted = false; controlLease = ''; clearKeys();
              controlMessage(message.control.reason);
            }
            renderControl();
          }
          render();
          sdkTools.render(groups,ready&&!stereo,serverOffset,message.sdk_tracking);
          break;
        case 'sdk_result':
          sdkTools.reply(message);
          break;
        case 'control':
          controlPending = false;
          remoteControlOwner = Boolean(message.armed && message.control_source && message.control_source !== 'desktop');
          if (remoteControlOwner) {
            controlArmed=controlWanted=false; controlLease=''; clearKeys();
            const owner = message.control_source;
            const source = owner === 'parent:voice' ? '语音动作' : owner.startsWith('remote:') ? '小方机'
              : owner.startsWith('auto:hunt:') ? '寻物导航' : owner.startsWith('auto:') ? '自动摄影' : '其他控制端';
            controlMessage(source + '正在控制机身，电脑可立即暂停'); renderControl(); break;
          }
          if (message.armed && !controlWanted) {
            send({type:'control_disarm',reason:'启用请求已取消'}); break;
          }
          controlArmed = message.armed; controlLease = message.lease;
          manualUnplugged = message.manual_unplugged === true;
          canMove = message.can_move; posePending = message.pose_pending;
          maneuverPending = Boolean(message.maneuver_pending);
          if (!controlArmed) {controlWanted = false; clearKeys();}
          controlMessage(message.reason);
          renderControl();
          if (controlArmed) sendControlInput();
          break;
        case 'navigation_stand_result':
          navigationStandPending=false;
          controlMessage(message.message,!message.confirmed);
          renderControl();
          break;
        case 'control_error':
          controlPending = false;
          if (maneuverPending) maneuverFeedback = message.message;
          maneuverPending = false;
          if (!controlArmed) controlWanted = false;
          clearKeys(); sendControlInput();
          controlMessage(message.message,true); log(message.message);
          renderControl();
          break;
        case 'maneuver':
          maneuverPending = message.pending === true;
          maneuverFeedback = message.message;
          renderControl();
          break;
        case 'fault_pending':
          faultsPending = true;
          document.querySelector('[data-fresh="HmsSnapshot"]').textContent = '等待刷新';
          break;
        case 'log': log(message.message); break;
        case 'error': disconnect(message.message,true); break;
      }
    } catch(error) {
      if (token === generation) disconnect(`连接失败：${error.message}`, true);
    }
  };
  ws.onerror = () => {if (token === generation) disconnect('无法连接本地服务，或另一个页面已占用 SDK 连接。',true);};
  ws.onclose = () => {if (token === generation && active) disconnect('连接已结束。请检查网络或其他客户端占用后重连。',true);};
  if (!powerOnly) statsTimer = setInterval(updateStats,1000);
}
function disconnect(message = '已断开连接。', error = false) {
  stopFirstFrameObservation();
  for (const name of stageNames) {
    if (['running','pending'].includes(linkStages[name]?.state)) {
      endStage(name,error?'error':'stopped',error?'未完成':'已停止');
    }
  }
  text('link-attempt',error?'上次连接中断':'上次连接');
  clearTimeout(connectTimer);connectTimer=null;
  remoteControlOwner=navigationStandPending=false;
  releaseControl('连接结束，遥控已停用');
  active = ready = previewEnabled = voicePreview = false;
  lastMapFix = null;
  mapRequestAt = 0;
  mapReplyHasId = false;
  markHomeMapUnavailable();
  sdkTools.reset();
  previewPending = null;
  generation += 1;
  clearInterval(statsTimer);
  if (ws?.readyState === WebSocket.OPEN) send({type:'stop'});
  ws?.close(); ws = null;
  channel?.close(); channel = null;
  pc?.close(); pc = null;
  video.srcObject = null;
  stereo?.close(); stereo=null;
  $('connect').textContent = '连接 Beni';
  $('preview').disabled = true;
  $('preview').textContent = '开启预览';
  $('preview').dataset.active = 'false';
  badge(error ? '连接中断' : '未连接', error ? 'error' : '');
  resetVideo('画面未连接', '点击“连接 Beni”重新接入');
  notice(message,error); log(message); renderFreshness();
  renderControl();
  renderExperimentControls();
  text('experiment-status','已断开。实验选项在下次连接时提出，Beni 支持与省电效果未验证。');
  text('experiment-observed','实际接收：尚未接收视频');
}

function renderExperimentControls() {
  $('preview-experiment').disabled=active||offlineCheckBusy;
  $('stereo-mode').disabled=active||offlineCheckBusy;
  if ($('navigation-stereo')) $('navigation-stereo').disabled=active||offlineCheckBusy;
  $('offline-check').disabled=active||offlineCheckBusy;
  $('connect').disabled=offlineCheckBusy;
  $('power-snapshot').disabled=active||offlineCheckBusy;
  $('offline-check').textContent=offlineCheckBusy?'检查中…':'离线检查';
  syncVoiceConnectionListener();
}
$('preview-experiment').addEventListener('change',()=>{
  if(active)return;
  const label=videoExperiment($('preview-experiment').value).label;
  text('experiment-status',`已选择「${label}」，将在下次连接时提出。Beni 支持与省电效果未验证。`);
});
$('offline-check').addEventListener('click',async()=>{
  if(active||offlineCheckBusy)return;
  const mode=$('preview-experiment').value;
  let peer;
  offlineCheckBusy=true;renderExperimentControls();
  try {
    peer=createPreviewPeer();
    peer.createDataChannel('beni',{ordered:true});
    await peer.setLocalDescription(await peer.createOffer());
    const original=peer.localDescription.sdp;
    const checked=applyVideoLimits(original,mode);
    if(peer.localDescription.sdp!==original)throw new Error('离线检查未保持本地描述不变');
    text('experiment-status',`离线检查通过：${videoExperiment(mode).label}，${checked.modified?'协商副本已改写':'SDP 保持原样'}。未连接设备，Beni 执行与省电效果未验证。`);
    // Codec-only diagnostics omit ICE passwords, candidates and fingerprints.
    const mediaSummary=original.split(/\r?\n/).filter(line=>/^m=|^a=(group:|rtpmap:|fmtp:)/.test(line));
    log('本机媒体协商能力：'+mediaSummary.join(' · '));
    log(`离线 SDP 检查通过：${videoExperiment(mode).label}；没有发送协商消息`);
  } catch(error) {
    text('experiment-status',`离线检查未通过：${error.message}。未连接设备。`);
    log(`离线 SDP 检查失败：${error.message}`);
  } finally {
    peer?.close();offlineCheckBusy=false;renderExperimentControls();
  }
});

function controlMessage(message, error = false) {
  $('control-status').textContent = message;
  $('control-status').classList.toggle('error',error);
}
function clearKeys() {
  heldKeys.clear(); pointers.clear();
  padReleased=false;
  showKeys();
}
function activeKeys() {return new Set([...heldKeys,...[...pointers.values()].flatMap(input=>input.keys)]);}
let savedPad=localStorage.getItem('beni-gamepad'), padIndex=null, padReleased=false, previousPad=null, padListKey='';
const gamepads=()=>Array.from(navigator.getGamepads?.()??[]).filter(pad=>pad?.connected&&pad.mapping==='standard');
function activePad() {
  const matches=gamepads().filter(pad=>pad.id===savedPad);
  return matches.find(pad=>pad.index===padIndex)??(matches.length===1?matches[0]:null);
}
function controlAxes(){
  const keys=activeKeys();
  if(keys.size){
    padReleased=false;
    return inputAxes(keys);
  }
  const idle=inputAxes(keys);
  if(!controlArmed||!canMove||posePending||maneuverPending||document.hidden||!document.hasFocus()
      ||!$('pilot').contains(document.activeElement))return idle;
  const pad=activePad();
  if(pad?.index!==previousPad){previousPad=pad?.index;padReleased=false;}
  if(!pad?.buttons[4]?.pressed){padReleased=true;return idle;}
  return padReleased?gamepadAxes(pad):idle;
}
function renderGamepads(){
  const pads=gamepads();
  const select=$('gamepad-select');
  const key=JSON.stringify(pads.map(pad=>[pad.index,pad.id]));
  if(key!==padListKey){
    const selected=select.value;
    select.replaceChildren(...pads.map(pad=>new Option(pad.id,String(pad.index))));
    if(pads.some(pad=>String(pad.index)===selected))select.value=selected;
    padListKey=key;
  }
  $('gamepad-save').disabled=!pads.length;
  $('gamepad-remove').disabled=!savedPad;
  const paired=activePad();
  $('gamepad-state').textContent=paired?'已添加 · '+paired.id:savedPad?'已保存，等待该手柄输入。':'等待兼容的手柄输入。';
}
$('gamepad-save').addEventListener('click',()=>{
  const pad=gamepads().find(item=>String(item.index)===$('gamepad-select').value);
  if(!pad)return;
  savedPad=pad.id;padIndex=pad.index;padReleased=false;
  localStorage.setItem('beni-gamepad',savedPad);
  renderGamepads();
});
$('gamepad-remove').addEventListener('click',()=>{
  savedPad=null;padIndex=null;padReleased=false;localStorage.removeItem('beni-gamepad');
  renderGamepads();
});
window.addEventListener('gamepaddisconnected',event=>{
  if(event.gamepad.index===previousPad){
    previousPad=null;padReleased=false;
    sendControlInput();
  }
  renderGamepads();
});
window.addEventListener('gamepadconnected',renderGamepads);
setInterval(()=>{if(!$('remote').hidden&&!$('ai-view').hidden)renderGamepads();},800);
renderGamepads();
function showKeys() {
  const {forward,turn,yaw,pitch}=controlAxes();
  for (const {kind,pad,knob} of joysticks) {
    const [x,y]=kind==='drive'?[turn,-forward]:[yaw,-pitch];
    const distance=Math.hypot(x,y);
    const travel=98/Math.max(1,distance);
    knob.style.translate=`${x*travel}% ${y*travel}%`;
    pad.classList.toggle('is-deflected',distance!==0);
  }
}
function sendControlInput() {
  if (!controlArmed || !controlLease) return;
  const input={type:'control_input',lease:controlLease,sequence:++controlSequence,
    sent_at:Date.now(),axes:controlAxes()};
  send(input);
  stereo?.recordInput?.(input);
}
function releaseControl(message='遥控已停用') {
  const wasActive = controlArmed || controlWanted;
  clearKeys(); sendControlInput();
  controlWanted = controlArmed = controlPending = false;
  controlLease = ''; canMove = false; posePending = null; maneuverPending = false; maneuverFeedback = '';
  if (wasActive) send({type:'control_disarm',reason:message});
  controlMessage(message); renderControl();
}
function renderControl() {
  const robot=values('Robot'), scheduler=values('Scheduler');
  const teachingReady = $('navigation-stereo')?.checked && previewEnabled && stereo?.canPreview && robot?.robot_state === 3;
  $('control-arm').disabled=(!!stereo&&!controlArmed&&!teachingReady)||!ready||controlPending||remoteControlOwner;
  if ($('pilot-mode-note')) $('pilot-mode-note').textContent = !stereo ? '' :
    ($('navigation-stereo')?.checked
      ? '双目导航会话：开启预览后可低速前后移动。松开前后方向键可原地转向。完整遥控请使用普通连接。'
      : '双目静态采集会话。完整遥控请使用普通连接。');
  $('turn-power').disabled=controlArmed||controlPending||remoteControlOwner;
  $('control-arm').textContent=controlPending?'正在启用…':controlArmed?'停用遥控':stereo?'启用低速示教':'启用遥控';
  $('control-badge').textContent=controlArmed?'已启用':controlPending?'正在启用':'未启用';
  $('control-badge').classList.toggle('enabled',controlArmed);
  $('halt').disabled=!ready||(!!stereo&&!$('navigation-stereo')?.checked);
  const pmu=values('Pmu');
  const bits=pmu?.power_bits;
  const batteryOnly=Number.isInteger(bits)&&bits>=0&&bits<=255&&(bits&3)===0;
  $('confirm-manual-unplugged').hidden=!ready||(!!stereo&&!$('navigation-stereo')?.checked)||bits!==1||manualUnplugged||remoteControlOwner;
  $('confirm-manual-unplugged').disabled=controlPending;
  const posturePowerReady=batteryOnly||(manualUnplugged&&bits===1);
  const navStand = stereo && $('navigation-stereo')?.checked;
  const standEnabled = navStand ? !controlArmed && ready && !navigationStandPending && !remoteControlOwner && !scheduler?.is_paused
    && robot?.robot_state===0 && Number.isFinite(robot.velocity) && Math.abs(robot.velocity)<=10 : controlArmed && !stereo;
  $('stand').disabled=!posturePowerReady||!standEnabled||maneuverPending||Boolean(posePending)||!robot||![0,3].includes(robot.robot_state??0)||!scheduler?.is_locked;
  $('fold').disabled=!!stereo||!posturePowerReady||!controlArmed||maneuverPending||Boolean(posePending)||robot?.robot_state!==3;
  const inputAvailable=controlArmed&&canMove&&!posePending&&!maneuverPending;
  for(const {pad} of joysticks) pad.disabled=!inputAvailable;
  const blocker = maneuverBlocker(pmu, robot, scheduler, batteryOnly);
  const longJumpMoving = !Number.isFinite(robot?.velocity) || Math.abs(robot.velocity) >= 10;
  const longJumpReason = '立定跳远需要平移速度低于 0.10 米/秒。';
  const pilotHadFocus = $('pilot')?.contains(document.activeElement);
  for(const button of document.querySelectorAll('[data-maneuver]')) {
    const reason = blocker || (button.dataset.maneuver === 'long_jump' && longJumpMoving ? longJumpReason : '');
    button.disabled = Boolean(reason);
    button.title = reason;
  }
  if (pilotHadFocus && (controlArmed || controlPending) && !$('pilot').contains(document.activeElement)) {
    $('pilot').focus({preventScroll:true});
  }
  text('maneuver-status', maneuverPending && maneuverFeedback ? maneuverFeedback :
    blocker || maneuverFeedback || (longJumpMoving ? longJumpReason : '松开方向键和摇杆，清空周围及上方空间后再操作。'));
}
function maneuverBlocker(pmu, robot, scheduler, batteryOnly) {
  if (!ready) return '请先连接 Beni。';
  if (stereo) return '当前双目会话已停用手动特技。';
  if (remoteControlOwner) return '其他终端正在控制 Beni。';
  if (!Number.isInteger(pmu?.power_bits) || pmu.power_bits < 0 || pmu.power_bits > 255) return '等待机身供电状态。';
  if (pmu.power_bits & 2) return '特技已停用：机身报告正在充电。';
  if (!batteryOnly && !(pmu.power_bits===1 && manualUnplugged)) return '特技已停用：机身报告外部供电，请核对本次连接的拔线状态。';
  if (!Number.isInteger(pmu.soc) || pmu.soc < 0 || pmu.soc > 100) return '等待机身电量。';
  if (pmu.soc < 25) return `电量 ${pmu.soc}%，特技需要至少 25%。`;
  if (values('HmsSnapshot')?.faults?.some(fault=>['0xF0010005','0xF0010006'].includes(fault.code)))
    return '机身低电量告警仍未解除，特技已停用。';
  if (!controlArmed) return '请先在本页启用遥控。网页失焦后会自动停用。';
  if (posePending) return '等待起身或收纳完成。';
  if (maneuverPending) return '正在发送特技指令。';
  if (scheduler?.is_paused) return '机身已暂停，请先解除暂停。';
  if (robot?.robot_state !== 3 || scheduler?.is_locked) return '请先起身，等待机身进入活动状态。';
  if (!canMove) return '正在等机身、供电和故障状态就绪，请查看遥控状态。';
  return '';
}
function requestPose(action) {
  if ($(action==='stand'?'stand':'fold').disabled) return;
  if (stereo) {
    if (action==='stand' && $('navigation-stereo')?.checked && ready && !navigationStandPending) {
      $('pilot').focus({preventScroll:true});
      navigationStandPending=true; renderControl();
      send({type:'navigation_stand'});
    }
    return;
  }
  if (!controlArmed) return;
  clearKeys(); sendControlInput();
  $('pilot').focus({preventScroll:true});
  posePending=action; renderControl();
  send({type:'control_pose',lease:controlLease,action});
}
function halt() {
  if (!ready) return;
  clearKeys(); sendControlInput();
  send({type:'control_halt'});
  controlWanted=controlArmed=controlPending=maneuverPending=false;controlLease='';canMove=false;
  controlMessage('正在请求暂停，等待设备状态确认');renderControl();
}
$('control-arm').addEventListener('click',()=>{
  if (controlArmed) {releaseControl("已点击停用遥控");return;}
  if (!ready||controlPending) return;
  $('pilot').focus({preventScroll:true});
  controlWanted=controlPending=true;controlSequence=0;
  controlMessage('正在申请相机手动模式…');renderControl();
  send({type:'control_arm',turn_power:Number($('turn-power').value||0.35)});
});
$('confirm-manual-unplugged').addEventListener('click',()=>{
  if(controlArmed) releaseControl('已点击停用遥控');
  send({type:'confirm_manual_unplugged'});
});
$('stand').addEventListener('click',()=>requestPose('stand'));
$('fold').addEventListener('click',()=>requestPose('fold'));
$('halt').addEventListener('click',halt);
for(const button of document.querySelectorAll('[data-maneuver]')) {
  button.addEventListener('click',()=>{
    if(button.disabled||maneuverPending)return;
    if(Object.values(controlAxes()).some(Boolean)){maneuverFeedback='请先松开方向键和摇杆，再请求跳跃或空翻。';renderControl();return;}
    $('pilot').focus({preventScroll:true});
    maneuverPending=true;
    maneuverFeedback='正在核对机身和电量…';
    renderControl();
    send({type:'control_maneuver',lease:controlLease,action:button.dataset.maneuver});
  });
}
document.addEventListener('keydown',event=>{
  if (event.code==='Escape'&&(controlArmed||controlPending)) {event.preventDefault();releaseControl("已按 Esc 停用遥控");return;}
  if (editableTarget(event.target)||event.metaKey||event.ctrlKey||event.altKey
      ||!$('pilot').contains(document.activeElement)) return;
  if (!controlArmed && !(event.code==='Space' && navigationStandPending)) return;
  if (controlArmed && event.code==='KeyT' && stereo && $('navigation-stereo')?.checked) {
    const record=$('stereo-record');
    if (record && !record.disabled) {
      event.preventDefault();
      if (!event.repeat) record.click();
    }
    return;
  }
  if (![...AXIS_KEYS,...ACTION_KEYS].includes(event.code)) return;
  event.preventDefault();
  if (event.repeat) return;
  if (event.code==='Space') {halt();return;}
  if (event.code==='KeyR') {requestPose('stand');return;}
  if (event.code==='KeyF') {requestPose('fold');return;}
  if (!canMove||posePending||maneuverPending) return;
  heldKeys.add(event.code);showKeys();sendControlInput();
});
document.addEventListener('keyup',event=>{
  if (!AXIS_KEYS.includes(event.code)) return;
  if (heldKeys.delete(event.code)) {event.preventDefault();showKeys();sendControlInput();}
});
for (const {kind,pad} of joysticks) {
  function track(event) {
    const input=pointers.get(event.pointerId);
    if (input?.pad!==pad) return;
    const rect=pad.getBoundingClientRect();
    const x=2*(event.clientX-rect.left)/rect.width-1;
    const y=2*(event.clientY-rect.top)/rect.height-1;
    const keys=joystickKeys(x,y,kind);
    if (keys===input.keys) return;
    input.keys=keys;
    showKeys();sendControlInput();
  }
  pad.addEventListener('pointerdown',event=>{
    if (pad.disabled||event.button!==0||[...pointers.values()].some(input=>input.pad===pad)) return;
    event.preventDefault();
    $('pilot').focus({preventScroll:true});
    pad.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId,{pad,keys:[]});
    track(event);
  });
  pad.addEventListener('pointermove',track);
  for (const type of ['pointerup','pointercancel','lostpointercapture']) {
    pad.addEventListener(type,event=>{
      if (pointers.get(event.pointerId)?.pad!==pad) return;
      pointers.delete(event.pointerId);
      showKeys();sendControlInput();
    });
  }
}
window.addEventListener('blur',()=>releaseControl('页面失去焦点，遥控已停用'));
document.addEventListener('visibilitychange',()=>{
  if(document.hidden) {
    releaseControl('页面已隐藏，遥控已停用');
    if(previewAutoClose&&ready&&!voicePreview&&(previewEnabled||previewPending===true))requestPreview(false,'hidden');
  }
});
document.addEventListener('focusin',event=>{
  if((controlArmed||controlPending)&&!$('pilot').contains(event.target))releaseControl('已离开遥控区域，遥控已停用');
});
setInterval(()=>{
  if(!controlArmed)return;
  if(document.hidden||!document.hasFocus()||!$('pilot').contains(document.activeElement)) {
    releaseControl('遥控区域失去焦点，遥控已停用');return;
  }
  if((channel?.bufferedAmount??0)>65536){disconnect('控制通道积压，已断开遥控连接。',true);return;}
  if(savedPad)showKeys();
  sendControlInput();
},50);
function values(name) {return groups[name]?.data;}
function text(id, value) {$(id).textContent = value;}
function obstacleReading(distance) {
  if (distance === undefined || distance === null) return '未上报';
  if (!Number.isInteger(distance) || distance < 0 || distance >= 65535) return '无效读数';
  return distance === 0 ? '设备回报 0 cm' : `${distance} cm`;
}
function render() {
  const power=values('Pmu'), robot=values('Robot'), scheduler=values('Scheduler');
  text('obstacle',obstacleReading(robot?.obstacle_dis));
  if (power) {
    const soc=power.soc, bits=power.power_bits;
    const validSoc=Number.isInteger(soc)&&soc>=0&&soc<=100;
    const validBits=Number.isInteger(bits)&&bits>=0&&bits<=255;
    $('battery').replaceChildren(document.createTextNode(validSoc?soc:'—'),Object.assign(document.createElement('small'),{textContent:'%'}));
    $('battery-fill').style.width = `${validSoc?soc:0}%`;
    $('battery-fill').style.background = soc<25?'#ff855a':'#81d9ab';
    text('external-power',validBits?(bits&1?'已检测到':'未检测到'):'未知');
    text('charging',validBits?(bits&2?'是':'否'):'未知');
    text('contact-power',validBits?(bits&4?'开启':'关闭'):'未知');
    text('type-c-power',validBits?(bits&8?'开启':'关闭'):'未知');
    $('charging').classList.toggle('good',validBits&&Boolean(bits&2));
    text('power-hint',validBits&&(bits&1)&&!(bits&2)?'设备报告有外部供电、未在充电；若实际已拔线，需核对设备状态。':'');
    text('power-alert', power.abnormal_flags?'电源存在异常':'');
  }
  if (robot) {
    text('robot-state',['未驱动','正在起身','正在收纳','活动状态'][robot.robot_state??0]??'未知状态');
    text('speed',((robot.velocity??0)/100).toFixed(2));
    text('pitch',((robot.pitch_angle??0)/10).toFixed(1));
    text('roll',((robot.roll_angle??0)/10).toFixed(1));
    text('gimbal',((robot.gimbal_angle??0)/10).toFixed(1));
    text('height',`${((robot.height??0)/10).toFixed(1)} cm`);
    text('odometry',`${Number(robot.trip_odom_dis??0).toFixed(1)} m`);
  }
  if (scheduler) {
    const mode=Number(scheduler.current_mode??0), sub=Number(scheduler.sub_mode??0);
    text('mode',mode===1?(['相机 · 手动','相机 · 聚焦','相机 · 跟随'][sub]??`相机 · ${sub}`):mode===3?(sub===2?'宠物 · 回基站':'宠物 · 待机'):`任务 ${mode}`);
    text('lock',scheduler.is_locked?'未起身 / 过渡中':'已起身');
    text('pause',scheduler.is_paused?'已暂停':'未暂停');
    const flags=Number(scheduler.obstacle_avoidance_flags??0);
    text('avoidance',flags&4?'用户控制介入':flags&2?'已生效':flags&1?'已请求，未生效':'未开启');
  }
  const storage=values('Storage');
  if (storage) {
    const total=Number(storage.internal_total_space??0),used=Number(storage.internal_used_space??0);
    text('storage', total?`${(used/1048576).toFixed(1)} / ${(total/1048576).toFixed(1)} GiB`:'容量未知');
    $('storage-bar').value=total?used/total*100:0;
    text('sd',storage.msd_active?'存储正被电脑占用':`SD 卡：${['未插入','可用','未挂载','异常'][storage.sd_status??0]??'未知'}`);
  }
  const camera=values('Camera');
  if (camera && !hasFrame) text('video-format',camera.vt_width?`${camera.vt_width} × ${camera.vt_height??'—'} · H.265`:'H.265');
  const hms=values('HmsSnapshot');
  if (hms) {
    $('faults').replaceChildren();
    if (!hms.faults?.length) {
      const row=document.createElement('p');row.className='good';row.textContent='当前未报告有效故障';$('faults').append(row);
    } else for (const fault of hms.faults) {
      const row=document.createElement('div');row.className='fault-row';
      const code=document.createElement('code');code.textContent=fault.code;
      const description=document.createElement('p');description.textContent=fault.description;
      row.append(code,description);$('faults').append(row);
    }
  }
  $('raw').textContent=JSON.stringify(Object.fromEntries(Object.entries(groups).map(([key,value])=>[key,value.data])),null,2);
  renderFreshness();
}
function renderFreshness() {
  const videoFresh=ready && previewEnabled && hasFrame && Date.now()-lastFrameAt<2500;
  text('cap-see',videoFresh?'收到新画面':previewEnabled?'等待新帧':'预览未开');
  const recent=name=>groups[name] && Date.now()+serverOffset-groups[name].received_at*1000<3000;
  const manual=controlArmed&&canMove&&recent('Robot')&&recent('Scheduler');
  const power=values('Pmu')?.power_bits;
  text('cap-move',!ready?'等待连接':remoteControlOwner?'其他终端控制中':
    manual?'遥控可用':!recent('Pmu')?'等待电源反馈':
    power===1&&!manualUnplugged?'机身报告外部供电':values('Scheduler')?.is_paused?'机身已暂停':
    controlPending?'正在启用':controlArmed?'等待运动条件':'遥控未启用');

  for (const element of document.querySelectorAll('[data-fresh]')) {
    const group=groups[element.dataset.fresh];
    if (!group) {element.textContent='等待数据';element.classList.remove('stale');continue;}
    const age=(Date.now()+serverOffset)/1000-group.received_at;
    const stale=!ready||age>(element.dataset.fresh==='HmsSnapshot'?20:5);
    element.classList.toggle('stale',stale);
    element.textContent=!ready?'已断开 · 最后读数':element.dataset.fresh==='HmsSnapshot'&&faultsPending?'等待刷新':stale?`${Math.floor(age)} 秒未更新`:'实时更新';
  }
}
async function updateStats() {
  const peer = pc, epoch = previewGeneration;
  if (!peer) return;
  try {
    const stats=await peer.getStats();
    if (pc !== peer) return;
    for (const report of stats.values()) {
      if (previewEnabled&&epoch===previewGeneration&&report.type==='inbound-rtp'&&report.kind==='video'&&(!stereo||report.mid===peer.getTransceivers()[0].mid)) {
        const frames=report.framesDecoded??0;
        const measured=receiveRate(report,lastStats);
        const rateText=measured.mbps===null?'码率等待采样':`${measured.mbps.toFixed(2)} Mbps`;
        const fpsText=measured.fps===null?'接收帧率未提供或等待采样':`${measured.fps.toFixed(1)} fps`;
        text('experiment-observed',`实际接收：${rateText} · ${fpsText}；不代表已省电。`);
        const advanced = lastStats?.id === report.id && frames > lastStats.frames;
        if (lastStats?.id === report.id) {
          const seconds=(report.timestamp-lastStats.timestamp)/1000;
          const bitrate=seconds>0?(report.bytesReceived-lastStats.bytesReceived)*8/seconds/1e6:0;
          text('bitrate',`${Math.max(0,bitrate).toFixed(2)} Mbps`);
          text('fps',`${report.framesPerSecond??Math.round(Math.max(0,frames-lastStats.frames)/Math.max(seconds,.001))} fps`);
        }
        lastStats={id:report.id,timestamp:report.timestamp,bytesReceived:report.bytesReceived,frames,
          framesReceived:report.framesReceived};
        text('frames',frames.toLocaleString());
        const presented = video.getVideoPlaybackQuality?.().totalVideoFrames;
        const fresh = advanced || (previewFrameBaseline !== null && presented > previewFrameBaseline);
        if (fresh && (linkStages.h265?.state === 'ok' || !video.requestVideoFrameCallback)) {
          acceptPreviewFrame(report.frameWidth??video.videoWidth,report.frameHeight??video.videoHeight);
        } else if (previewEnabled&&lastFrameAt&&Date.now()-lastFrameAt>=4000) {
          resetVideo('画面暂时中断','正在等待新的视频帧；可尝试暂停后重新开启预览');
        }
        if (presented != null) previewFrameBaseline = presented;
      }
      if(report.type==='candidate-pair'&&report.state==='succeeded'&&report.currentRoundTripTime!=null) text('rtt',`${Math.round(report.currentRoundTripTime*1000)} ms`);
    }
    if (ready&&Date.now()-lastMessageAt>7000) notice('设备状态更新中断，请检查连接。',true);
  } catch(error) {log(`视频统计：${error.message}`);}
}
$('connect').addEventListener('click',()=>connect());
$('power-snapshot').addEventListener('click',()=>connect({powerOnly:true}));
function requestPreview(enabled,reason='manual') {
  if(!ready||previewPending===enabled||(enabled && stereo && !stereo.canPreview && !$('navigation-stereo')?.checked))return;
  previewPending=enabled;
  if (enabled) showStage('h265','pending','正在开启预览');
  $('preview').disabled=true;
  $('preview').textContent=enabled?'正在开启…':'正在关闭…';
  send({type:'preview',enabled,reason});
}
function previewActivity() {
  if(!ready||!previewEnabled||document.hidden)return;
  const now=Date.now();
  if(now-lastPreviewActivity<3000)return;
  lastPreviewActivity=now;
  send({type:'preview_activity'});
}
for(const type of ['pointerdown','pointermove','keydown','wheel'])document.addEventListener(type,previewActivity,{passive:true});
$('preview').addEventListener('click',()=>requestPreview(!previewEnabled));
$('preview-auto-close').addEventListener('change',()=>{
  previewAutoClose=$('preview-auto-close').checked;
  localStorage.setItem('beni-preview-auto-close',previewAutoClose?'on':'off');
  if(ready)send({type:'preview_auto_close',enabled:previewAutoClose});
});
$('fullscreen').addEventListener('click',()=>{
  if(document.fullscreenElement) document.exitFullscreen(); else $('video-stage').requestFullscreen().catch(()=>{});
});
video.addEventListener('click',()=>{if(previewEnabled)video.play().catch(()=>{});});
setInterval(()=>{
  renderFreshness();
  if (active) renderStageTimes();
},1000);
startFamilyFeed(video,()=>ready&&previewEnabled&&hasFrame&&(!stereo||$('navigation-stereo')?.checked),()=>send({type:'preview_activity'}),
  ()=>ready&&previewEnabled&&voicePreview&&!stereo);
fetch('/api/info').then(r=>r.json()).then(info=>{
  text('address',info.ip||'未导入凭据');
  text('project-version',info.version||'—');
  if(info.busy)notice('已有控制台页面连接设备，请先在该页面断开。');
}).catch(()=>notice('本地服务未响应，请先启动控制台。',true));

async function listenForVoiceConnection(signal){
  while(!signal.aborted){
    try{
      const response = await fetch('/api/voice-sdk/claim',{method:'POST',signal});
      if(response.status===204)continue;
      if(!response.ok)throw new Error('唤醒连接暂不可用');
      const {ticket} = await response.json();
      if(typeof ticket==='string'&&!signal.aborted)await connect({wakeTicket:ticket});
    }catch{
      if(!signal.aborted)await new Promise(resolve=>setTimeout(resolve,1500));
    }
  }
}
function syncVoiceConnectionListener() {
  if (active||offlineCheckBusy||wakeSuspended) {
    wakeListener?.abort();
    wakeListener=null;
  } else if (!wakeListener) {
    wakeListener=new AbortController();
    void listenForVoiceConnection(wakeListener.signal);
  }
}
window.addEventListener('pagehide',()=>{
  wakeSuspended=true;
  syncVoiceConnectionListener();
  disconnect('页面已关闭。');
});
window.addEventListener('pageshow',()=>{
  wakeSuspended=false;
  syncVoiceConnectionListener();
});
syncVoiceConnectionListener();

// Local data management settings. The API stays on the Mac-only console port.
async function dataRequest(body){
  const response=await fetch('/api/home/data',body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  let payload={};
  try{payload=await response.json();}catch{}
  if(!response.ok)throw Error(payload.error||'家庭服务尚未就绪，请先启动本机服务。');
  return payload;
}
let dataPending=false;
let dataRevision=0;
let dataLock=null;

function dataResult(id,text,error=false){
  const node=$(id);
  node.textContent=text;
  node.classList.toggle('error',error);
}

function updateDataControls(){
  const inactive=dataPending||!dataLock;
  const enabled=dataLock?.enabled;
  const unlocked=dataLock?.unlocked;
  const locked=enabled&&!unlocked;
  $('data-refresh').disabled=dataPending;
  $('data-current-pin-label').hidden=!enabled;
  $('data-pin').disabled=inactive||!enabled;
  $('data-new-pin').disabled=inactive;
  $('data-unlock').disabled=inactive||!locked;
  $('data-lock-set').disabled=inactive;
  $('data-lock-set').textContent=enabled?'修改口令':'设置口令';
  $('data-lock-clear').disabled=inactive||!enabled;
  $('data-lock-now').disabled=inactive||!unlocked;
  for(const field of $('data-retention-form').elements)field.disabled=inactive||locked;
  for(const name of ['album','logs','identity'])$('data-delete-'+name).disabled=inactive||locked;
}

function dataRun(id,task){
  return async event=>{
    event.preventDefault();
    if(dataPending||!dataLock)return;
    dataPending=true;
    ++dataRevision;
    updateDataControls();
    try{dataResult(id,await task(event));}
    catch(error){dataResult(id,error.message,true);}
    finally{
      await loadFamilyData();
      dataPending=false;
      updateDataControls();
    }
  };
}
function familyBytes(value){
  const bytes=Number(value)||0;
  if(bytes<1024)return `${bytes} B`;
  if(bytes<1024*1024)return `${(bytes/1024).toFixed(1)} KB`;
  return `${(bytes/1024/1024).toFixed(1)} MB`;
}
function renderFamilyData({retention,usage,lock}){
  dataLock=lock;
  dataResult('data-lock-state',!lock.enabled?'家长锁未设置 · 当前由本机授权保护':
    lock.unlocked?`家长会话已解锁 · 剩余 ${lock.expires_in} 秒`:'家长会话已锁定 · 请先输入口令');
  for(const name of ['album','logs','identity'])$('data-retention-form').elements[name].value=retention[name];
  updateDataControls();
  const list=document.createElement('dl');
  list.className='compact';
  function row(label,value){
    const group=document.createElement('div');
    const term=document.createElement('dt');
    const detail=document.createElement('dd');
    term.textContent=label;
    detail.textContent=value;
    group.append(term,detail);
    list.append(group);
  }
  for(const [name,label] of Object.entries({album:'家庭相册',logs:'家庭日志',identity:'身份资料'})){
    row(label,`${usage[name].records} 条 · ${familyBytes(usage[name].bytes)}`);
  }
  if(usage.database)row('数据库文件（含写入日志）',familyBytes(usage.database.bytes));
  if(usage.legacy?.records)row('旧格式记录',`${usage.legacy.records} 条，请检查迁移记录`);
  $('data-usage').replaceChildren(list);
}
async function loadFamilyData(){
  const revision=++dataRevision;
  try{
    const state=await dataRequest();
    if(revision===dataRevision)renderFamilyData(state);
  }catch(error){
    if(revision!==dataRevision)return;
    dataLock=null;
    updateDataControls();
    dataResult('data-lock-state',error.message,true);
    $('data-usage').textContent='数据状态暂不可用，请刷新重试。';
  }
}
if($('tool-data')){
  const pin=()=>$('data-pin').value.trim();
  const requirePin=()=>{if(!pin())throw Error('请先填写 6 到 12 位数字口令');return pin();};
  $('data-lock-form').addEventListener('submit',dataRun('data-lock-result',async event=>{
    event.preventDefault();
    const result=await dataRequest({action:'unlock',pin:requirePin()});
    $('data-pin').value='';
    return result.lock.enabled?'家长会话已解锁。':'家长锁未设置。';
  }));
  $('data-lock-set').addEventListener('click',dataRun('data-lock-result',async()=>{
    const newPin=$('data-new-pin').value;
    if(!/^[0-9]{6,12}$/.test(newPin))throw Error('新口令需要 6 到 12 位数字');
    const body={action:'set_lock',pin:newPin};
    if(dataLock.enabled)body.current=requirePin();
    await dataRequest(body);
    $('data-pin').value='';
    $('data-new-pin').value='';
    return body.current?'家长口令已修改。':'家长锁已设置。';
  }));
  $('data-lock-clear').addEventListener('click',dataRun('data-lock-result',async()=>{
    const result=await dataRequest({action:'clear_lock',pin:requirePin()});
    $('data-pin').value='';
    return result.lock.enabled?'家长锁仍然开启。':'家长锁已关闭。';
  }));
  $('data-lock-now').addEventListener('click',dataRun('data-lock-result',async()=>{
    const result=await dataRequest({action:'lock'});
    return result.lock.enabled?'已锁定家长会话。':'家长锁未设置，无需锁定。';
  }));
  $('data-retention-form').addEventListener('submit',dataRun('data-retention-result',async event=>{
    event.preventDefault();
    const values={};
    for(const name of ['album','logs','identity'])values[name]=Number(event.target.elements[name].value);
    await dataRequest({action:'retention',values});
    return '保留期限已保存。';
  }));
  $('data-cleanup').addEventListener('click',dataRun('data-retention-result',async()=>{
    const result=await dataRequest({action:'cleanup'});
    const removed=result.removed??{};
    return `已清理相册 ${removed.album??0} 条、日志 ${removed.logs??0} 条、个人记忆与对话 ${removed.identity??0} 条。`;
  }));
  const remove=name=>dataRun('data-delete-result',async()=>{
    const labels={album:'全部家庭相册',logs:'全部家庭日志、卫士记录、场景样本和寻物照片（含参考图）',identity:'个人画像、人脸声纹、个人记忆、待办和对话历史'};
    // Confirmation prevents accidental clicks; the server enforces parent authorization.
    if(!window.confirm(`确定删除本机${labels[name]}？此操作不可撤销。`))return '已取消。';
    await dataRequest({action:'delete',category:name,confirm:true});
    return `已删除${labels[name]}。`;
  });
  $('data-delete-album').addEventListener('click',remove('album'));
  $('data-delete-logs').addEventListener('click',remove('logs'));
  $('data-delete-identity').addEventListener('click',remove('identity'));
  const refresh=()=>{if(!dataPending)void loadFamilyData();};
  $('tool-data').addEventListener('tool-selected',refresh);
  $('data-refresh').addEventListener('click',refresh);
  updateDataControls();
  if(location.hash==='#tool-data')refresh();
}
