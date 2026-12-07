const LABELS = {
  sent:'已发送', accepted:'设备已接受', confirmed:'状态已确认', partial:'设备部分接受', unknown:'结果未知',
};
const RESULT_LABELS = {
  elapsed_ms:'往返耗时（ms）', tracking:'跟踪已启动', reason:'原因',
  applied_mask:'已应用字段掩码', failed_mask:'失败字段掩码', value:'设备值', previous:'原值',
  level:'等级', matched:'读回一致', enabled:'开启', pitch_rad:'俯仰保持目标（rad）',
  zoom:'倍率', fault_count:'当前故障数', serial:'序列号', pending:'等待完成',
  network_mode:'网络模式码', wifi_state:'配网状态码', ssid:'网络', ipv4:'IPv4', code:'返回码',
  target:'目标编号', submode:'子模式码',
};
const TRACK = new Set(['spotlight','follow','follow_parallel']);
const EXTERNAL = new Set(['track_stop','halt']);

const bytes = value => Uint8Array.from(atob(value ?? ''), char => char.charCodeAt(0));
const decodedText = value => new TextDecoder().decode(bytes(value)).replace(/\0.*$/s,'');
const hexBytes = value => Array.from(bytes(value),byte=>byte.toString(16).padStart(2,'0')).join('');
const signedByte = value => ((value ?? 0) << 24) >> 24;
const trackedMetric = value => Number.isInteger(value) && value>=0 && value<65535 ? value:'—';
const recordingState = status => status?.recording_state ?? status?.rec_state;
const formatSize = (width,height) => width > 0 && height > 0 ? `${width} × ${height}`:'';
export function versionText(version) {
  const hardware=decodedText(version.hardware_version);
  const packed=version.major_version;
  return [
    version.firmware_version && `固件 0x${hexBytes(version.firmware_version)}`,
    version.hardware_version && `硬件 ${/^[ -~]+$/.test(hardware)?hardware:`0x${hexBytes(version.hardware_version)}`}`,
    version.loader_version && `引导 0x${hexBytes(version.loader_version)}`,
    Number.isInteger(packed) && packed>=0 && packed<=255 && `协议 ${packed>>4}.${packed&15}`,
    version.minor_version!=null && `独立副版本 ${version.minor_version}`,
    version.is_mass_product!=null && (version.is_mass_product&1?'量产版本':'非量产版本'),
  ].filter(Boolean).join(' · ');
}

function setOptions(select, entries, placeholder) {
  const signature=JSON.stringify(entries);
  if (select.dataset.options===signature) return;
  const selected=select.value;
  select.replaceChildren(new Option(placeholder,''),...entries.map(([value,label])=>new Option(label,value)));
  if (entries.some(([value])=>String(value)===selected)) select.value=selected;
  select.dataset.options=signature;
}

function formValues(form) {
  const data={};
  for (const field of form.elements) {
    if (!field.name || field.tagName==='BUTTON') continue;
    if (field.type==='checkbox') data[field.name]=field.checked;
    else if (field.value!=='') data[field.name]=field.type==='number' || 'number' in field.dataset ? Number(field.value):field.value;
  }
  return data;
}

function setupToolTabs(panel) {
  const navigation=panel.querySelector('.tool-tabs');
  const tabs=[...navigation.querySelectorAll('a')];
  const pages=tabs.map(tab=>document.getElementById(tab.hash.slice(1)));
  navigation.setAttribute('role','tablist');
  function select(index,{updateURL=false,focus=false}={}) {
    tabs.forEach((tab,tabIndex)=>{
      const active=index===tabIndex;
      tab.setAttribute('aria-selected',String(active));
      tab.tabIndex=active?0:-1;
      pages[tabIndex].hidden=!active;
    });
    if (updateURL && location.hash!==tabs[index].hash) history.pushState(null,'',tabs[index].hash);
    if (focus) tabs[index].focus();
    pages[index].dispatchEvent(new Event('tool-selected'));
  }
  function selectFromLocation() {
    const index=tabs.findIndex(tab=>tab.hash===location.hash);
    if (index>=0 || ['#tools','#sdk-tools'].includes(location.hash)) select(Math.max(index,0));
  }
  tabs.forEach((tab,index)=>{
    tab.setAttribute('role','tab');
    tab.setAttribute('aria-controls',pages[index].id);
    pages[index].setAttribute('role','tabpanel');
    pages[index].setAttribute('aria-labelledby',tab.id);
    tab.addEventListener('click',event=>{
      if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      event.preventDefault();
      select(index,{updateURL:true});
    });
    tab.addEventListener('keydown',event=>{
      const next={
        ArrowLeft:(index+tabs.length-1)%tabs.length,
        ArrowRight:(index+1)%tabs.length,
        Home:0, End:tabs.length-1, ' ':index,
      }[event.key];
      if (next===undefined) return;
      event.preventDefault();
      select(next,{updateURL:true,focus:true});
    });
  });
  select(0);
  if (location.hash.startsWith('#tool-')) requestAnimationFrame(selectFromLocation);
  window.addEventListener('hashchange',selectFromLocation);
}

function setupPageNavigation(onLeaveConsole) {
  const navigation=document.querySelector('.site-nav');
  const links=[...navigation.querySelectorAll('[data-view]')];
  const consoleView=document.getElementById('console-view');
  const previewHosts={
    ai:document.getElementById('ai-preview'), games:document.getElementById('games-preview'),
  };
  const preview=document.getElementById('live-preview');
  const household=document.getElementById('household');
  const huntPreview=document.getElementById('hunt-preview');
  const views={
    console:consoleView,
    album:document.getElementById('album-view'),
    ai:document.getElementById('ai-view'),
    games:document.getElementById('games-view'),
    tools:document.getElementById('sdk-tools'),
  };
  let previous='console';
  function route(scroll) {
    const hash=location.hash.slice(1);
    const active=['records','records-album','records-log','records-guardian','ai-guardian'].includes(hash)?'album':
      hash==='tool-family'||hash.startsWith('ai-')?'ai':
      hash==='sdk-tools'||hash.startsWith('tool-')?'tools':
      Object.hasOwn(views,hash)?hash:'console';
    if (previous==='console' && active!=='console') onLeaveConsole();
    for (const [name,view] of Object.entries(views)) {
      if (view.hidden!==(name!==active)) view.hidden=name!==active;
    }
    for (const link of links) {
      if (link.dataset.view===active) link.setAttribute('aria-current','page');
      else link.removeAttribute('aria-current');
    }
    const host=active==='ai'&&household&&!household.hidden&&huntPreview
      ?huntPreview:(previewHosts[active] ?? consoleView);
    if (preview.parentElement!==host) {
      const before=host===consoleView?document.getElementById('pilot'):null;
      if (typeof host.moveBefore==='function') host.moveBefore(preview,before);
      else {
        const video=document.getElementById('video');
        const playing=video?.srcObject&&!video.paused;
        host.insertBefore(preview,before);
        if(playing&&video.paused)void video.play().catch(()=>{});
      }
    }
    if (scroll && previous!==active) window.scrollTo(0,0);
    previous=active;
  }
  route(false);
  if(household&&huntPreview)new MutationObserver(()=>route(false)).observe(household,{attributes:true,attributeFilter:['hidden']});
  window.addEventListener('hashchange',()=>route(true));
}

export function initSDKTools(send, onLeaveConsole) {
  const $ = id => document.getElementById(id);
  const panel=$('sdk-tools');
  if (!panel) return {render(){},reset(){},reply(){}};
  setupPageNavigation(onLeaveConsole);
  setupToolTabs(panel);
  const consoleRoot=$('main-content');
  const buttons=[...consoleRoot.querySelectorAll('button[data-sdk]')];
  const requests=new Map();
  const lights=Array.from({length:14},(_,index)=>{
    const row=document.createElement('div');
    const number=document.createElement('span');
    const color=document.createElement('input');
    const white=document.createElement('input');
    number.textContent=String(index+1);
    color.type='color'; color.value='#000000'; color.setAttribute('aria-label',`灯 ${index+1} RGB`);
    white.type='number'; white.min='0'; white.max='255'; white.value='0'; white.setAttribute('aria-label',`灯 ${index+1} 白光`);
    row.append(number,color,white); $('sdk-lights').append(row);
    return {color,white};
  });
  $('sdk-zoom').replaceChildren(...Array.from({length:11},(_,index)=>{
    const zoom=10+index;
    return new Option(`${(zoom/10).toFixed(1)}×`,zoom);
  }));
  $('sdk-fill-lights').addEventListener('click',()=>{
    if (!$('sdk-light-white').reportValidity()) return;
    for (const light of lights) {
      light.color.value=$('sdk-light-color').value;
      light.white.value=$('sdk-light-white').value;
    }
  });
  let ready=false, prepared=false, tracking=false, nextID=0, currentGroups={}, offset=0;
  let trackingStarted=0, lastStopID=0;
  const cancelPendingTrack=()=>{
    const pendingTrack=[...requests.values()].some(item=>TRACK.has(item.action));
    if (tracking || pendingTrack) {
      tracking=false; lastStopID=nextID;
      send({type:'sdk_command',action:'track_stop',id:++nextID,data:{}});
    }
  };
  window.addEventListener('blur',cancelPendingTrack);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)cancelPendingTrack();});
  const status=(text,error=false,quick=false)=>{
    const output=$(quick?'sdk-quick-feedback':'sdk-feedback');
    output.textContent=text;
    output.classList.toggle('error',error);
  };
  const values=(name,age=Infinity)=>{
    const entry=currentGroups[name];
    return entry && (Date.now()+offset)/1000-entry.received_at<=age ? entry.data:null;
  };
  const updateButtons=()=>{
    const busy=[...requests.values()].some(item=>!EXTERNAL.has(item.action));
    const rc=$('sdk-controllers').options.length>1;
    const target=$('sdk-target').options.length>1;
    for (const button of buttons) {
      const action=button.dataset.sdk;
      button.disabled=!ready || (busy && !EXTERNAL.has(action)) ||
        (action==='wifi_commit' && !prepared) ||
        (action==='highlight' && recordingState(values('Camera',2))!==1) ||
        (TRACK.has(action) && (tracking || !target)) ||
        (['rc_vibration_get','rc_vibration_set','rc_calibrate_start','rc_calibrate_stop'].includes(action) && !rc);
    }
    $('sdk-connection').textContent=ready?'业务连接已就绪':'连接后可操作';
  };

  function reply(message) {
    const item=requests.get(message.id);
    if (!item) return;
    requests.delete(message.id);
    const {action,label,quick}=item;
    const result=message.result ?? {};
    const state=LABELS[result.state] ?? '结果未知';
    const feedback=`${label} · ${message.ok ? state:message.message}`;
    const parts=[];
    if (message.ok) {
      if (result.note) parts.push(result.note);
      if (result.version) parts.push(versionText(result.version));
      for (const [key,label] of Object.entries(RESULT_LABELS)) {
        const value=result[key];
        if (value != null) parts.push(`${label} ${typeof value==='boolean'?(value?'是':'否'):value}`);
      }
      if (action==='wifi_scan') {
        const rows=(result.networks ?? []).map(network=>{
          const entry=document.createElement('li');
          const security=['开放','WEP','WPA','WPA2','WPA3','WPA2/WPA3'][network.security] ?? '未知加密';
          entry.textContent=`${network.ssid} · ${security} · ${network.rssi} dBm · 信道 ${network.channel}`;
          const use=document.createElement('button');
          use.type='button'; use.className='sdk-network-use'; use.textContent='使用';
          use.addEventListener('click',()=>{
            panel.querySelector('input[name=ssid]').value=network.ssid;
            if (network.security>=0 && network.security<=5) panel.querySelector('select[name=security]').value=network.security;
          });
          entry.append(' ',use);
          return entry;
        });
        $('sdk-networks').replaceChildren(...rows);
        parts.push(`列出 ${rows.length} 个，设备发现 ${result.total_found} 个`);
      }
    }
    status(quick?[feedback,...parts].join(' · '):feedback,!message.ok,quick);
    if (!quick) $('sdk-result').textContent=parts.join(' · ');
    if (action==='wifi_prepare') prepared=result.prepared===true;
    if (TRACK.has(action) && result.tracking===true && message.id>lastStopID && !document.hidden && document.hasFocus()) {
      tracking=true; trackingStarted=Date.now();
      send({type:'sdk_hold'});
    } else if (TRACK.has(action) && result.tracking===true) {
      tracking=false; lastStopID=nextID;
      send({type:'sdk_command',action:'track_stop',id:++nextID,data:{}});
    }
    updateButtons();
  }

  async function run(form, button) {
    const action=button.dataset.sdk;
    const quick=$('quick-capture').contains(form);
    if (!quick) form.after($('sdk-feedback-wrap'));
    if (action==='halt') {
      tracking=false; lastStopID=nextID; send({type:'control_halt'});
      status('已提交立即暂停，在机身状态查看暂停反馈。');
      return;
    }
    if (action==='track_stop') { tracking=false; lastStopID=nextID; }
    const data=formValues(form);
    if (action==='lights' || action==='lights_off') {
      data.lights=lights.map(({color,white})=>action==='lights_off'?0:
        Number.parseInt(color.value.slice(1),16)*256+Number(white.value));
    }
    const id=++nextID;
    requests.set(id,{action,label:button.textContent.trim(),quick});
    if (!quick) $('sdk-result').textContent='';
    status(`${button.textContent.trim()} · 等待结果…`,false,quick);
    updateButtons();
    if (action!=='speak') {
      send({type:'sdk_command',action:action==='lights_off'?'lights':action,id,data});
      if (action==='wifi_prepare') {
        form.elements.psk.value='';
        prepared=false;
      }
      if (action==='wifi_commit' && data.confirm) prepared=false;
      updateButtons();
      return;
    }
    try {
      const response=await fetch('/api/home/speak',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({text:data.text ?? ''})});
      const result=await response.json();
      if (!response.ok) reply({id,ok:false,message:result.error ?? 'Mac 语音服务请求失败'});
      else reply({id,ok:true,result:{state:result.frames_sent?'sent':'unknown',
        note:`发送 ${result.frames_sent ?? 0} 帧 · ${result.stop_confirmed?'设备确认关闭音频会话':'设备未确认关闭音频会话'} · 请以现场可闻为准`}});
    } catch {
      reply({id,ok:false,message:'无法完成 Mac 语音服务请求'});
    }
  }
  for (const form of consoleRoot.querySelectorAll('form[data-sdk-form]')) {
    form.addEventListener('submit',event=>{
      event.preventDefault();
      if (ready && event.submitter && !event.submitter.disabled) void run(form,event.submitter);
    });
  }
  function stopKeepingAlive() {
    lastStopID=nextID;
    if (!tracking) return;
    tracking=false;
    send({type:'sdk_command',id:++nextID,action:'track_stop'});
    status('已退出跟踪操作，请查看设备状态。');
  }
  window.addEventListener('blur',stopKeepingAlive);
  document.addEventListener('visibilitychange',()=>{if (document.hidden) stopKeepingAlive();});
  setInterval(()=>{if (ready && tracking && !document.hidden && document.hasFocus()) send({type:'sdk_hold'});},500);
  function render(groups,connected,serverOffset=0,ownsTracking) {
    currentGroups=connected?groups:{};
    offset=serverOffset;
    ready=connected;
    const camera=values('Camera',3), media=values('MediaChanged'), exposure=values('CaptureStatus');
    const cameraRecording=recordingState(camera);
    const recordState=['空闲','正在录像','预录／起录中'][cameraRecording] ?? '未知';
    const shortRecordText=cameraRecording===1 || cameraRecording===2 ? recordState:'';
    const quickRecordState=$('quick-record-state');
    if (quickRecordState.textContent!==shortRecordText) quickRecordState.textContent=shortRecordText;
    const mediaChange=media ? ['未知','录像已停止','重扫完成','拍照完成','存储恢复','存储离线'][media.change_reason ?? 0]:null;
    $('sdk-camera-state').textContent=camera?[
      `录像 ${recordState} · 协议 v${camera.record_response_version ?? '—'}`,`倍率 ${camera.zoom_data?camera.zoom_data/10:'—'}×`,
      `防抖状态码 ${camera.eis_status ?? '—'}`,mediaChange && `最近媒体事件 ${mediaChange}`,
    ].filter(Boolean).join(' · '):'等待设备上报相机状态';
    $('sdk-camera-format').textContent=camera?[
      formatSize(camera.cur_snap_width,camera.cur_snap_height) && `拍照 ${formatSize(camera.cur_snap_width,camera.cur_snap_height)}`,
      formatSize(camera.cur_rec_width,camera.cur_rec_height) &&
        `录像 ${formatSize(camera.cur_rec_width,camera.cur_rec_height)} · ${camera.rec_frame_rate ?? '—'} fps · ${camera.cur_rec_bitrate ?? '—'} Mbps`,
      formatSize(camera.vt_width,camera.vt_height) &&
        `图传 ${formatSize(camera.vt_width,camera.vt_height)} · ${camera.vt_frame_rate ?? '—'} fps · ${camera.vt_bitrate ?? '—'} kbps`,
      camera.cur_lux>0 && `照度 ${camera.cur_lux} lux`,
    ].filter(Boolean).join(' ｜ '):'';
    $('sdk-exposure-state').textContent=exposure?
      `专业模式 ${exposure.is_pro_mode?'开':'关'} · 快门 ${exposure.shutter_ns ?? '—'} ns · ISO ${exposure.iso ?? '—'} · 色温 ${exposure.wb_kelvin ?? '—'} K · EV ${exposure.ev_compensation ?? '—'}`:
      '等待设备上报拍摄参数';
    const list=values('TrackingTargets',.7);
    const targets=(list?.targets ?? []).slice(0,list?.target_count ?? 0).filter(target=>(target.target_state ?? 0)===0 && target.id!==255);
    setOptions($('sdk-target'), targets.map(target=>{
      const column=target.center_pos_x < .34?'左侧':target.center_pos_x > .66?'右侧':'中央';
      return [target.id ?? 0,`目标 ${target.id ?? 0} · 画面${column}`];
    }),targets.length?'选择目标':'暂无可选人物');
    const track=values('Tracking',2), schedule=values('Scheduler',.75);
    const mode=schedule?.sub_mode===2?(bytes(schedule.sub_mode_state)[0]===1?'平行跟随':'尾随'):
      schedule?.sub_mode===1?'聚焦':'手动';
    if (tracking && ownsTracking===false && Date.now()-trackingStarted>1300) tracking=false;
    $('sdk-tracking-state').textContent=track?
      [schedule?.current_mode===1?mode:null,`跟踪 ${['空闲','正在跟踪','已丢失'][track.status ?? 0] ?? '未知'}`,
       track.status===1?`目标 ${track.tracking_id ?? 0} · 距离 ${trackedMetric(track.horizontal_dis)} cm · 速度 ${trackedMetric(track.horizontal_speed)} cm/s`:null,
       `UWB ${track.uwb_follow_enabled?'生效':'未生效'}`].filter(Boolean).join(' · '):
      '等待设备上报跟踪状态';
    const mics=new Map();
    for (const group of ['MicSaved','MicScan']) {
      for (const mic of values(group)?.entries ?? []) {
        const mac=hexBytes(mic.mac);
        if (mac.length===12 && mac!=='000000000000') mics.set(mac,decodedText(mic.name) || mac);
      }
    }
    setOptions($('sdk-mics'),[...mics],mics.size?'选择蓝牙麦克风':'等待扫描或已保存列表');
    const mic=values('MicStatus',3), voice=values('VoiceLanguage',3);
    const languages=['简体中文','美式英语'];
    const resources=voice && languages.filter((_,index)=>voice.supported_mask & (1<<index));
    $('sdk-mic-state').textContent=[
      ...(mic?[
      mic.switching?'正在切换':`音源 ${['关闭','内置','蓝牙'][mic.active_kind ?? 0] ?? '未知'}`,
      mic.input_valid===1?`输入电平 ${mic.input_level ?? '—'}`:mic.input_valid===0?'输入无效':'输入状态未上报',
      `录像收音 ${['关','开'][mic.record_audio_enabled] ?? '未知'}`,
      ]:['等待设备上报麦克风状态']),
      voice && `设备语言 ${languages[voice.current_language-1] ?? '未知'}`,
      resources && `提示资源 ${resources.join('、') || (voice.supported_mask===0?'无':'未知')}`,
    ].filter(Boolean).join(' · ');
    const controllers=(values('UwbRc',3)?.entries ?? []).filter(rc=>rc.receiver_type===7 && [1,17,33,49].includes(rc.receiver_index));
    const stick=values('RcStick',3), calibrate=values('RcCalibrateStatus',30), rcState=values('RcState',30);
    setOptions($('sdk-controllers'),controllers.map(rc=>[rc.receiver_index,`遥控器 ${rc.receiver_index} · ${rc.battery ?? '—'}%`]),
      controllers.length?'选择原厂遥控器':'没有在线遥控器');
    $('sdk-rc-state').textContent=[
      controllers.length ? controllers.map(rc=>`编号 ${rc.receiver_index} · ${rc.battery ?? '—'}% · ${rc.is_charging?'充电中':'未充电'} · 信号 ${rc.rssi ?? '—'} dBm`).join('；'):
        '等待设备上报在线遥控器', stick && `摇杆 ${signedByte(stick.x)} / ${signedByte(stick.y)}`,
      calibrate && `校准进度 ${calibrate.progress ?? 0}%（状态码 ${calibrate.status ?? 0}）`,
      rcState && `最近按键 ${rcState.key_id ?? 0}（事件码 ${rcState.event_type ?? 0}）`,
    ].filter(Boolean).join(' · ');
    // Read-only stereo sessions still receive device version telemetry.
    const version=groups?.VersionRsp?.data;
    $('sdk-device-state').textContent=version?versionText(version) || '设备版本未提供':'等待设备信息';
    updateButtons();
  }
  function reset() {
    requests.clear(); tracking=false; prepared=false;
    panel.querySelector('.tool-tabs').after($('sdk-feedback-wrap'));
    $('sdk-networks').replaceChildren();
    $('sdk-result').textContent='';
    status('');
    status('',false,true);
    render({},false);
  }
  render({},false);
  return {render,reset,reply};
}
