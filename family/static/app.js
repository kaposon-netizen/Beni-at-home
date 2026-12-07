const $=id=>document.getElementById(id);
const familyPanel=$('tool-family');
const aiView=$('ai-view');
const albumView=$('album-view');
const familyViewOpen=()=>!aiView.hidden;
const API='/api/home';
let state=null, cid='child10', lastReply='', todoDraft=null;
let refreshing=false, autoPending=false, emergencyPending=false, galleryUrls=[], galleryKey='', galleryLoading=false, shownMoment=null;
let galleryRetry=false, memberRevision=0;
let reviewId=null, reviewDirty=false, announcedRisk=null;
let locatedPoint='';
let householdPoints=[], householdLandmarks=[];
function notice(text){$('family-notice').textContent=text;}
async function api(path,body,raw=false){
  const response=await fetch(API+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!response.ok){let error;try{error=await response.json();}catch{}throw Error(error?.error??'家庭服务尚未就绪，请先启动本机服务。');}
  return raw?response:response.json();
}
function action(fn){return async event=>{event?.preventDefault();try{await fn(event);}catch(error){notice(error.message);}};}
function selectTab(name,{updateURL=false}={}){
  for(const panel of familyPanel.querySelectorAll('.tab-panel'))panel.hidden=panel.id!==name;
  for(const button of familyPanel.querySelectorAll('[data-tab]')){
    const selected=button.dataset.tab===name;
    button.classList.toggle('selected',selected);
    button.setAttribute('aria-pressed',String(selected));
  }
  if(updateURL&&location.hash!==`#ai-${name}`)history.pushState(null,'',`#ai-${name}`);
}
const familyTabs=[...familyPanel.querySelectorAll('[data-tab]')];
async function openFamilyTab(name,{updateURL=false}={}){
  selectTab(name,{updateURL});
  if(name==='models')await loadModelSettings();
  if(name==='skills')await loadSkills();
  if(name==='household')await Promise.all([loadHousehold(),loadNavigation()]);
  if(name==='companion')await Promise.all([refreshDialogue(),loadPersona(),loadEyePreview()]);
  if(name==='memory')await memories();
}
for(const tab of familyTabs)tab.addEventListener('click',action(()=>openFamilyTab(tab.dataset.tab,{updateURL:true})));
function tabFromLocation(){
  if(location.hash==='#ai'){void openFamilyTab('models').catch(error=>notice(error.message));return;}
  if(!location.hash.startsWith('#ai-'))return;
  const selected=familyTabs.find(tab=>`#ai-${tab.dataset.tab}`===location.hash);
  if(selected)void openFamilyTab(selected.dataset.tab).catch(error=>notice(error.message));
}
async function refresh(){
  if(refreshing)return;refreshing=true;
  try{
    state=await api('/state');
    $('model-state').textContent='视觉模型 · '+localModelLabel((state.autophoto?.strategy==='guided'?state.keepsake_model:state.vision_model)??state.model);
    const localChat=localModelLabel(state.chat_model??state.model);
    $('chat-mode').textContent=state.chat_mode==='local'?'全本地 · '+localChat:
      state.cloud_label?'本地优先 · '+localChat+' · 复杂问题走 '+state.cloud_label:
      '云端尚未就绪，当前使用本机 · '+localChat;
    renderAuto();
    renderSurvey();
    $('speak-reply').disabled=!lastReply||speakingReply;
    const scene=state.last_analysis;
    const decisions={none:'跳过',photo:'拍照',video:'录短片',both:'照片和短片'};
    const interaction=scene?.activity?({none:'保持安静',look:'可以请大家看镜头',show_work:'可以请展示作品'}[scene.cue]):'';
    $('analysis').textContent=scene?.reason?[decisions[scene.capture],scene.title,scene.reason,interaction].filter(Boolean).join(' · '):'等待画面。';
    $('analysis-timing').hidden=scene?.decision_ms==null&&!scene?.analysis_max_edge;
    if(scene?.decision_ms!=null)$('analysis-timing').textContent=`候选帧到选片决定 ${scene.decision_ms} ms`;
    else if(scene?.analysis_max_edge)$('analysis-timing').textContent=`每帧分析长边最多 ${scene.analysis_max_edge} px · ${scene.inference_s} 秒 · 保存使用完整图传分辨率`;
    if(state.error)notice(state.error);
    const saved=state.autophoto?.saved_moment??state.autophoto?.yaw_moment;
    if(saved&&saved!==shownMoment&&!galleryLoading){
      await gallery();shownMoment=saved;
    }
    return state;
  }finally{refreshing=false;}
}
function renderAuto(){
  const auto=state?.autophoto??{}, connected=state?.device?.connected;
  const cueModesReady=typeof auto.cue_mode==='string';
  const picker=$('photo-mode');
  const strategy=$('moment-strategy');
  if(auto.active){picker.value=auto.mode;strategy.value=auto.strategy??'scene';$('cue-mode').value=auto.cue_mode??'speech';}
  const followFinishing=auto.mode==='follow'&&!auto.active;
  if(followFinishing)picker.value='follow';
  const fixed=picker.value==='fixed', yaw=picker.value==='yaw', mobile=picker.value==='mobile', follows=picker.value==='spotlight';
  const captureOnly=picker.value==='capture_only';
  const bodyFollow=picker.value==='follow';
  const followRunning=bodyFollow&&Boolean(auto.active||auto.starting||autoPending||emergencyPending||followFinishing);
  const followTrial=$('follow-trial');
  if(auto.active)$('survey').checked=auto.survey===true;
  const survey=follows&&$('survey').checked;
  strategy.querySelector('[value="guided"]').disabled=!follows;
  strategy.querySelector('[value="guided"]').hidden=!follows;
  strategy.querySelector('[value="scene"]').disabled=follows;
  strategy.querySelector('[value="scene"]').hidden=follows;
  strategy.querySelector('[value="showcase"]').hidden=!fixed;
  strategy.querySelector('[value="showcase"]').disabled=!fixed;
  if(!fixed&&strategy.value==='showcase')strategy.value='scene';
  if(yaw||captureOnly)strategy.value='fast';
  else if(follows&&strategy.value==='scene')strategy.value='guided';
  else if(!follows&&strategy.value==='guided')strategy.value='scene';
  $('autonomy-state').textContent=auto.active?({mobile:'移动机位运行中',fixed:'固定机位运行中',capture_only:'正在从当前镜头选片',yaw:'正在构图留念',spotlight:'孩子跟拍',follow:'机身跟随测试中'}[auto.mode]):bodyFollow?'机身跟随 · 成人测试':follows?'孩子跟拍':yaw?'仅转云台':fixed?'固定机位':captureOnly?'随镜头留念':auto.calibrated?'移动机位已就绪':'移动机位待标定';
  $('mode-hint').textContent=bodyFollow?'请先让 Beni 起身站稳，只让参与测试的成人入镜。锁定后底盘将跟随，最长 15 秒。Mac 自动保存选中的照片和短片。':follows?'让 Beni 先起身。孩子入镜后自动跟拍，短暂离开时等待重新入镜。照片和短片保存在本机。':fixed?'Beni 保持原位，从预览中自动保存照片和前后短片。':captureOnly?'先打开预览。Beni 可沿用机内跟随，Mac 在人物连续居中后保存照片和短片。':yaw?'Beni 站稳后，云台小幅调整构图，人物居中时保存一张照片和一段短片。':'完成真机标定后，Beni 会自动调整云台，在约 20 厘米范围内微调机位。';
  $('autophoto').textContent=followFinishing?'正在确认停车…':autoPending||auto.starting?'正在处理…':auto.active?(bodyFollow?'取消机身跟随':follows?'结束孩子跟拍':'结束自动摄影'):bodyFollow?'开始成人跟随测试':survey?'开始自主寻拍':follows?'开始孩子跟拍':'开启自动摄影';
  picker.disabled=Boolean(auto.active||auto.starting||autoPending||emergencyPending||followFinishing);
  strategy.disabled=picker.disabled||yaw||captureOnly;
  $('cue-mode').disabled=picker.disabled||!cueModesReady||strategy.value==='guided'||(!follows&&!bodyFollow&&strategy.value==='fast');
  $('follow-confirmation').hidden=!bodyFollow;
  $('follow-composition').hidden=!bodyFollow;
  for (const id of ['follow-layout','follow-distance','follow-angle','spotlight-selection']) $(id).disabled=picker.disabled;
  if (auto.active && bodyFollow && auto.follow_composition) {
    $('follow-layout').value=auto.follow_composition.parallel?'parallel':'tail';
    $('follow-distance').value=auto.follow_composition.distance;
    $('follow-angle').value=auto.follow_composition.angle;
  }
  const gimbal=state?.device?.gimbal;
  $('photo-gimbal-mode').hidden=!yaw;
  $('photo-gimbal-mode').textContent=gimbal?.pitch_v2?'云台可自动调整水平和俯仰。':'当前连接只启用水平构图。';
  followTrial.disabled=picker.disabled;
  const emergency=$('follow-emergency');
  emergency.hidden=!followRunning;
  emergency.disabled=emergencyPending;
  emergency.textContent=emergencyPending?'正在发送急停…':'急停';
  const stopConfirmed=auto.follow_stop_confirmed;
  $('follow-stop-state').hidden=!bodyFollow||autoPending||typeof stopConfirmed!=='boolean';
  $('follow-stop-state').textContent=stopConfirmed===true?'设备遥测已确认退出跟随并停稳。':'停车未确认，请用现场遥控器急停。';
  $('survey-options').hidden=!follows;
  $('survey').disabled=picker.disabled;
  $('survey-hint').hidden=!survey;
  $('risk-voice-option').hidden=!survey;
  $('risk-voice').disabled=picker.disabled;
  if(auto.active&&auto.survey)$('risk-voice').checked=auto.risk_voice;
  $('framing-note').hidden=!auto.framing_hint;
  $('framing-note').textContent=auto.framing_hint??'';
  $('cue-note').hidden=!auto.cue_note;
  $('cue-note').textContent=auto.cue_note??'';
  $('shot-note').hidden=!auto.shot_note;
  $('shot-note').textContent=auto.shot_note??'';
  $('native-clip-option').hidden=!fixed;
  $('native-clip').disabled=picker.disabled||!fixed;
  $('native-note').hidden=!auto.native_note;
  $('native-note').textContent=auto.native_note??'';
  const startBlocked=!cueModesReady||auto.native_busy||auto.guided_saving||!connected||(mobile&&!auto.calibrated)||(bodyFollow&&!followTrial.checked)||(captureOnly&&!state?.device?.preview);
  $('autophoto').disabled=Boolean(autoPending||emergencyPending||auto.starting||followFinishing||(!auto.active&&startBlocked));
  $('autophoto-state').textContent=followFinishing?'正在等待 Beni 回报退出跟随和停稳。':auto.active?(auto.reason||auto.error||(bodyFollow?'正在等待测试成人入镜':'正在观察 · 本次最多 15 分钟')):auto.guided_saving?'正在本机保存上一段留念。':auto.error||
    (!cueModesReady?'家庭服务需要更新后才能使用新版拍摄提醒':!connected?'请先连接 Beni':bodyFollow&&!followTrial.checked?'确认现场条件后即可开始':mobile&&!auto.calibrated?'移动机位待首次真机标定':follows&&auto.reason==='画面空闲，跟拍已结束'?auto.reason:'可以开始本次自动摄影');
}
$('photo-mode').addEventListener('change',()=>{
  $('follow-trial').checked=false;
  if($('photo-mode').value==='follow')$('moment-strategy').value='scene';
  if($('photo-mode').value==='spotlight')$('moment-strategy').value='guided';
  renderAuto();
});
$('moment-strategy').addEventListener('change',renderAuto);
$('survey').addEventListener('change',renderAuto);
$('follow-trial').addEventListener('change',renderAuto);
$('autophoto').addEventListener('click',action(async()=>{
  const mode=$('photo-mode').value, strategy=$('moment-strategy').value;
  const enabled=!state?.autophoto?.active;
  const options={};
  if (enabled&&mode==='follow') {
    if (!$('follow-distance').reportValidity() || !$('follow-angle').reportValidity()) return;
    options.follow_composition={distance:$('follow-distance').valueAsNumber, angle:$('follow-angle').valueAsNumber,
      parallel:$('follow-layout').value==='parallel'};
  }
  if (enabled&&mode==='spotlight') options.spotlight_assist=$('spotlight-selection').value==='id';
  autoPending=true;renderAuto();
  try {
    await api('/autophoto',{enabled,mode,strategy,follow_trial:enabled&&mode==='follow'&&$('follow-trial').checked,
      cue_mode:strategy==='guided'||strategy==='fast'&&!['spotlight','follow'].includes(mode)?'off':$('cue-mode').value,
      native_clip:mode==='fixed'&&$('native-clip').checked,survey:mode==='spotlight'&&$('survey').checked,risk_voice:$('risk-voice').checked,...options});
    await refresh();
    await gallery();
  } finally {
    if(enabled&&mode==='follow')$('follow-trial').checked=false;
    autoPending=false;renderAuto();
  }
}));
$('follow-emergency').addEventListener('click',action(async()=>{
  if(emergencyPending)return;
  emergencyPending=true;renderAuto();
  notice('正在发送急停。若 Beni 仍在移动，请用现场遥控器急停。');
  try {
    const result=await api('/autophoto',{enabled:false,emergency:true});
    notice(result.follow_stop_confirmed===true?'设备遥测已确认停稳。':'急停请求已发送，停车尚未确认。请使用现场遥控器。');
    await refresh();
  } catch(error) {
    throw Error(`急停未获设备确认，请立即使用现场遥控器。${error.message}`);
  } finally {
    emergencyPending=false;renderAuto();
  }
}));
function renderSurvey(){
  const context=state?.scene_context;
  $('scene-context').hidden=!context;
  if(context){
    const positions=context.positions??[];
    const positioned=['左侧','中间','右侧'].map(zone=>{
      const names=positions.filter(item=>item.zone===zone).map(item=>item.name);
      return names.length?`${zone}有${names.join('、')}`:'';
    }).filter(Boolean);
    const placed=new Set(positions.map(item=>item.name));
    const otherObjects=(context.objects??[]).filter(name=>!placed.has(name));
    const objects=[...positioned,otherObjects.join('、')].filter(Boolean).join('，');
    const relations=(context.relations??[]).map(item=>`${item.subject}在${item.object}${item.relation}`).join('，');
    const peopleZones=context.people_zones??[];
    const people=peopleZones.length?`人物位于画面${peopleZones.join('、')}`:context.people?'有人入镜':'未看清人物';
    const age=state?.scene_context_age_s;
    $('scene-context').textContent=[typeof age==='number'?`最近识别 · ${Math.round(age)} 秒前`:'',
      context.room==='不确定'?'房间类型不确定':context.room,
      people,objects,relations&&`画面中${relations}`,context.lighting].filter(Boolean).join(' · ');
  }
  const risk=state?.autophoto?.risk;
  $('risk-alert').hidden=!risk;
  if(risk&&risk.id!==announcedRisk){
    announcedRisk=risk.id;
    const warning=risk.title+'。'+risk.detail;
    $('risk-alert').textContent=warning;

  }
  $('scene-error').hidden=!state?.scene_error;
  $('scene-error').textContent=state?.scene_error??'';
  const review=state?.scene_review;
  if(!review||review.id===reviewId||reviewDirty)return;
  reviewId=review.id;
  const result=review.result;
  $('scene-review').hidden=false;
  $('scene-photo').src=API+'/scene/frame/'+encodeURIComponent(review.id);
  $('scene-result').textContent=[result.title,result.lighting,
    result.capture==='photo'?'建议拍摄':'建议跳过',result.composition,
    result.uses_labeled_example?'已参考本机标注':''].filter(Boolean).join(' · ');
  $('scene-objects').value=result.objects.join('，');
  $('scene-rating').value=result.capture==='photo'?'keep':'skip';
  $('scene-note').value='';
  $('scene-label-status').textContent='';
}
$('scene-label-form').addEventListener('input',()=>{reviewDirty=true;});
$('observe-scene').addEventListener('click',action(async()=>{
  const button=$('observe-scene'),result=$('observe-result');
  button.disabled=true;
  result.textContent='正在本机分析画面…';
  try {result.textContent=(await api('/scene/observe',{})).description;}
  catch(error){result.textContent=error.message;}
  finally{button.disabled=false;}
}));
for(const button of familyPanel.querySelectorAll('[data-expression]')) {
  button.addEventListener('click',action(async()=>{
    const result=$('expression-result');
    try {
      await api('/expression',{preset:button.dataset.expression});
      result.textContent='灯光指令已发送';
    } catch(error){result.textContent=error.message;}
  }));
}
for(const button of familyPanel.querySelectorAll('[data-skill-example]')){
  button.addEventListener('click',()=>{
    $('chat-text').value=button.dataset.skillExample;
    $('chat-text').focus();
  });
}
$('companion-skills').addEventListener('toggle',action(async()=>{
  if($('companion-skills').open)$('companion-city').value=(await api('/companion/settings')).weather_city;
}));
$('companion-city-form').addEventListener('submit',action(async()=>{
  const {weather_city}=await api('/companion/settings',{weather_city:$('companion-city').value});
  $('companion-city').value=weather_city;
  $('companion-city-status').textContent=weather_city?'默认天气城市已保存。':'已清除默认天气城市。';
}));
$('scene-label-form').addEventListener('submit',action(async()=>{
  const id=reviewId;
  await api('/scene/feedback',{id,objects:$('scene-objects').value.split(/[,，、\n]+/).map(s=>s.trim()).filter(Boolean),
    rating:$('scene-rating').value,note:$('scene-note').value});
  reviewDirty=false;
  $('scene-label-status').textContent='标注已保存在 Mac，后续会参考相似机位。';
}));
$('demo').addEventListener('click',action(async()=>{
  const result=await api('/demo');
  const phases={compose:'自主调整云台构图',reposition:'选择更近的受限机位',settle:'等待机身与画面稳定',cue_pending:'语音引导孩子看镜头',wait_look:'给孩子时间配合',capture_pending:'自动拍照、录像并保存前后片段',observe:'继续寻找值得留念的活动'};
  const seen=new Set();
  const events=result.events.filter(event=>{if(seen.has(event.phase))return false;seen.add(event.phase);return true;});
  $('demo-panel').hidden=false;$('demo-events').replaceChildren();
  for(const event of events){
    const row=document.createElement('li');row.textContent=phases[event.phase]??event.phase;
    if(event.cue)row.textContent+='：「'+event.cue+'」';
    $('demo-events').append(row);
  }
  notice(`离线仿真完成：自主完成 ${result.autonomous_capture_count} 轮拍摄，没有连接设备。`);
}));
$('close-demo').addEventListener('click',()=>{$('demo-panel').hidden=true;});

const modelForm=$('ai-model-form');
let savedModelSettings=null, editingModelKey=false;
function localModelLabel(name){
  if(name==='qwen4:35b-a3b')return 'Qwen4-35B-A3B · 3-bit';
  return name==='beni-gemma4-e2b:q4_0'?'Google Gemma 4 E2B · Q4_0':name;
}
function syncCloudModelFields(){
  const {settings,has_key,external,inherited_provider,cloud_providers,force_local,cloud_config_error}=savedModelSettings;
  const fields=modelForm.elements;
  const provider=fields.provider.value;
  const hybrid=!force_local&&fields.mode.value==='hybrid';
  const custom=hybrid&&Object.hasOwn(cloud_providers,provider);
  const showResult=hybrid&&provider==='existing'&&external&&provider===settings.provider;
  $('ai-cloud-card').hidden=!hybrid;
  fields.provider.disabled=!hybrid;
  $('ai-routing-status').textContent=force_local?'服务以全本地模式启动。问答、识别和发声在 Mac 处理，实时天气和新闻暂停。':
    hybrid?'简单问题优先在 Mac 回答，复杂问题或本机答不上时走云端。家庭档案和画面问题留在本机。':
      '问答、识别和发声全部在 Mac 处理，实时天气和新闻暂停。';
  $('ai-cloud-effective').hidden=!showResult;
  $('ai-cloud-status').textContent=provider==='existing'&&!showResult?
    (inherited_provider?'保存后使用这台 Mac 已有的云端配置。':cloud_config_error||'尚未配置云端服务，目前只用本机模型回答。'):'';
  $('ai-cloud-inputs').hidden=!custom;
  fields.cloud_model.disabled=fields.cloud_voice.disabled=!custom;
  fields.cloud_model.required=custom;
  fields.cloud_voice.placeholder=fields.cloud_model.value||'沿用云端文字问答模型';
  const hasKey=has_key&&provider===settings.provider;
  $('ai-key-status').hidden=!(custom&&hasKey&&!editingModelKey);
  $('ai-key-entry').hidden=!custom||(hasKey&&!editingModelKey);
  fields.api_key.disabled=$('ai-key-entry').hidden;
  fields.api_key.required=custom&&!hasKey;
}
window.addEventListener("beni-language-changed", () => {
  if (!aiView.hidden && !document.getElementById("models").hidden) loadModelSettings().catch(error=>notice(error.message));
});
function renderModelSettings(data){
  const {settings,installed,defaults,external,cloud_providers,inherited_provider,force_local}=data;
  savedModelSettings=data;
  editingModelKey=false;
  const fields=modelForm.elements;
  const inheritedLabel=cloud_providers[inherited_provider];
  fields.provider.replaceChildren(new Option(inheritedLabel?inheritedLabel+'（Mac 已配置）':'使用 Mac 已有配置','existing'),
    ...Object.entries(cloud_providers).map(([id,label])=>new Option(label,id)));
  fields.mode.disabled=force_local;
  fields.mode.value=force_local?'local':settings.mode;
  for(const key of ['provider','cloud_model','cloud_voice'])fields[key].value=settings[key];
  fields.api_key.value='';
  {
    const kind='local';
    const select=fields.local;
    select.replaceChildren(new Option(localModelLabel(defaults[kind])+'（默认）',''));
    for(const {name,vision} of installed??[]){
      if(vision!==true)continue;
      select.add(new Option(localModelLabel(name),name));
    }
    if(settings[kind]&&![...select.options].some(option=>option.value===settings[kind])){
      const suffix=installed?'（已选，本机清单无此项）':'（已选）';
      select.add(new Option(localModelLabel(settings[kind])+suffix,settings[kind]));
    }
    select.value=settings[kind];
    select.disabled=false;
  }
  $('ai-local-effective').textContent=(installed?'本机已部署 '+installed.length+' 个模型。':'暂时无法读取本机模型清单。')+
    ' 场景视觉 '+data.scene_model+' · 智能留念 '+data.keepsake_model;
  $('ai-cloud-text').textContent=external?.text??'';
  $('ai-cloud-voice').textContent=external?.voice===external?.text&&external?.voice?
    external.voice+'（沿用文字问答）':external?.voice??'';
  syncCloudModelFields();
  modelForm.querySelector('[type=submit]').disabled=false;
}
modelForm.elements.provider.addEventListener('change',()=>{
  if(!savedModelSettings)return;
  const {settings}=savedModelSettings;
  for(const field of ['cloud_model','cloud_voice']){
    modelForm.elements[field].value=modelForm.elements.provider.value===settings.provider?settings[field]:'';
  }
  modelForm.elements.api_key.value='';
  editingModelKey=false;
  syncCloudModelFields();
});
modelForm.elements.mode.addEventListener('change',()=>{
  if(savedModelSettings)syncCloudModelFields();
});
modelForm.elements.cloud_model.addEventListener('input',()=>{
  if(savedModelSettings)syncCloudModelFields();
});
$('ai-key-change').addEventListener('click',()=>{
  editingModelKey=true;
  syncCloudModelFields();
  modelForm.elements.api_key.focus();
});
async function loadModelSettings(){
  renderModelSettings(await api('/studio/models'));
}
function studioForm(form,path,result,prepare,apply){
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    const submit=form.querySelector('[type=submit]');
    submit.disabled=true;
    result.textContent='正在保存…';
    try{
      const body=Object.fromEntries(new FormData(form));
      if(prepare)prepare(body);
      result.textContent=apply(await api(path,body))||'已保存。';
    }catch(error){result.textContent=error.message;}
    finally{submit.disabled=false;}
  });
}
studioForm(modelForm,'/studio/models',$('ai-model-result'),null,renderModelSettings);
const personaForm=$('persona-form');
function renderPersona(profile){
  for(const [key,val] of Object.entries(profile))personaForm.elements[key].value=val;
  $('persona-display-name').textContent=profile.name;
  $('persona-display-role').textContent=personaForm.elements.role.selectedOptions[0]?.textContent??'';
  const phrase='「'+profile.name+'，'+profile.name+'」';
  $('dialogue-wake').textContent='开启'+phrase+'唤醒';
  $('dialogue-wake-hint').textContent='待唤醒时说'+phrase+'，直接从机身听回答。';
}
async function loadPersona(){
  renderPersona(await api('/studio/persona'));
}
studioForm(personaForm,'/studio/persona',$('persona-result'),data=>{data.rate=Number(data.rate);},profile=>{
  renderPersona(profile);
  return '已保存。下次开始对话时应用新的唤醒名字与声音。';
});
const eyeButtons=[...document.querySelectorAll('[data-eye-preview]')];
const eyeDescriptions={
  listening:'青绿色缓慢呼吸，两眼保持亮起。',
  thinking:'淡蓝紫色光弧慢慢转动。',
  speaking:'柔和暖光随语音缓慢起伏。预览使用示例音量。',
};
const eyePixels=[...$('eye-preview-lenses').children].flatMap(lens=>Array.from({length:7},(_,index)=>{
  const angle=2*Math.PI*index/7-Math.PI/2;
  const dot=document.createElement('span');
  dot.className='eye-preview-pixel';
  dot.style.left=(50+33*Math.cos(angle))+'%';
  dot.style.top=(50+33*Math.sin(angle))+'%';
  lens.append(dot);
  return dot;
}));
const reduceEyeMotion=matchMedia('(prefers-reduced-motion: reduce)');
let eyePreviewData=null, eyePreviewLoad=null, eyePreviewMode='listening', eyeStart=0, eyeAnimation=0, lastEyeFrame=null;
function playEyePreview(){
  if(!eyePreviewData||eyeAnimation||!familyViewOpen()||$('companion').hidden||document.hidden)return;
  function render(now){
    eyeAnimation=0;
    if(!familyViewOpen()||$('companion').hidden||document.hidden)return;
    const frames=eyePreviewData.expressions[eyePreviewMode];
    const elapsed=Math.max(0,now-eyeStart);
    const index=reduceEyeMotion.matches?0:Math.floor(elapsed/eyePreviewData.interval_ms)%frames.length;
    const frame=frames[index];
    if(frame!==lastEyeFrame){
      for(const [i,pixel] of frame.entries()){
        eyePixels[i].style.setProperty('--eye-light','#'+(pixel>>>8).toString(16).padStart(6,'0'));
      }
      lastEyeFrame=frame;
    }
    if(!reduceEyeMotion.matches)eyeAnimation=requestAnimationFrame(render);
  }
  eyeAnimation=requestAnimationFrame(render);
}
function selectEyePreview(mode){
  eyePreviewMode=mode;
  eyeStart=performance.now();
  for(const button of eyeButtons)button.setAttribute('aria-pressed',String(button.dataset.eyePreview===mode));
  $('eye-preview-description').textContent=eyeDescriptions[mode];
  playEyePreview();
}
for(const button of eyeButtons)button.addEventListener('click',()=>selectEyePreview(button.dataset.eyePreview));
document.addEventListener('visibilitychange',playEyePreview);
reduceEyeMotion.addEventListener('change',playEyePreview);
async function loadEyePreview(){
  if(!eyePreviewData){
    eyePreviewLoad??=api('/expression/preview');
    try{
      eyePreviewData=await eyePreviewLoad;
    }catch(error){
      $('eye-preview-description').textContent='眼灯预览暂不可用。';
      return;
    }finally{eyePreviewLoad=null;}
    for(const button of eyeButtons)button.disabled=false;
  }
  selectEyePreview(eyePreviewMode);
}
const navigationForm=$('navigation-model-form');
const renderNavigation=data=>{navigationForm.elements.model.value=data.model;};
async function loadNavigation(){renderNavigation(await api('/studio/navigation'));}
studioForm(navigationForm,'/studio/navigation',$('navigation-model-result'),null,renderNavigation);
const skillForm=$('skill-form');
let editedSkill=null;
function editSkill(skill=null){
  editedSkill=skill?.id??null;
  skillForm.reset();
  if(skill)for(const key of ['name','trigger','kind','text'])skillForm.elements[key].value=skill[key];
  skillForm.hidden=false;
  skillForm.elements.name.focus();
}
$('new-skill').addEventListener('click',()=>editSkill());
$('cancel-skill').addEventListener('click',()=>{skillForm.hidden=true;});
async function skillChange(body){
  try{renderSkills(await api('/studio/skills',body));$('skills-result').textContent='已保存。';}
  catch(error){$('skills-result').textContent=error.message;}
}
function renderSkills({builtin,custom}){
  const render=(item,editable)=>{
    const card=recordElement('article','','card studio-skill');
    const options=recordElement('div','','row');
    const toggle=recordButton(item.enabled?'停用':'启用','button secondary',()=>skillChange({
      action:'toggle',id:item.id,enabled:!item.enabled
    }));
    toggle.setAttribute('aria-label',(item.enabled?'停用':'启用')+item.name);
    options.append(toggle);
    if(editable){
      options.append(recordButton('编辑','text-button',()=>editSkill(item)),
        recordButton('删除','text-button',()=>{if(window.confirm('删除「'+item.name+'」？'))void skillChange({action:'delete',id:item.id});}));
    }
    card.append(recordElement('h3',item.name),recordElement('p',item.description||(item.kind==='reply'?'固定回复':'本地模型提示'),'muted'),
      recordElement('p','试说「'+(item.trigger??item.example)+'」','small'),options);
    return card;
  };
  $('skill-cards').replaceChildren(...builtin.map(row=>render(row,false)),...custom.map(row=>render(row,true)));
}
async function loadSkills(){renderSkills(await api('/studio/skills'));}
studioForm(skillForm,'/studio/skills',$('skills-result'),data=>{data.action='save';data.id=editedSkill;},rows=>{
  renderSkills(rows);
  skillForm.hidden=true;
});

const guardianForm=$('guardian-form');
const guardianNotifications=$('guardian-notifications-form');
const notificationsPanel=$('tool-notifications');
const toolsView=$('sdk-tools');
const clawBotPhases={unbound:'未绑定',connecting:'已绑定，正在连接微信…',await_message:'请在 ClawBot 单聊发一条消息来开启会话。',
  ready:'已接入微信单聊。',retry:'微信暂时不可用，正在重连。',expired:'微信登录已失效，请重新扫码绑定。'};
const clawBotBinding={requesting:'正在向微信申请二维码…',scan:'请用手机微信扫描二维码。',scanned:'请在手机微信确认绑定。',
  verify:'请输入手机微信上显示的验证码。',expired:'二维码已过期，请重新扫码绑定。',
  verify_code_blocked:'验证码尝试次数过多，请重新扫码。',binded_redirect:'这只 ClawBot 已绑定，请在手机微信确认绑定状态。',
  error:'暂时无法完成微信绑定，请稍后重试。'};
const bindingInProgress=new Set(['requesting','scan','scanned','verify']);
let guardianRoute=[], guardianPoints=[], savedGuardianRoute=null, guardianError='', guardianBusy=false, guardianLoading=false;
let notificationsReady=false, notificationsLoading=false, clawBotBusy=false;
function showGuardian(data){
  const state=data.status;
  const phases={idle:'待启动',waiting:'等待到达巡检点',locating:'正在核对地标',checking:'正在检查画面',stopped:'已退出',complete:'巡检完成'};
  $('guardian-status').textContent=[phases[state.phase],state.point,state.message,guardianError,
    state.progress[1]?state.progress.join('/')+' 个地点':'',
    !state.active&&(data.settings.points.length?'开始前请在控制台开启预览。':'请先添加并保存巡检路线。')
  ].filter(Boolean).join(' · ');
  $('guardian-start').disabled=guardianBusy||state.active||!data.settings.points.length;
  $('guardian-stop').disabled=guardianBusy||!state.active;
  renderGuardianChecks('guardian-warnings',data.warnings);
  renderGuardianChecks('guardian-checks',data.routine);
}
function renderGuardianChecks(id,checks){
  const list=$(id);
  const key=JSON.stringify(checks);
  if(list.dataset.records===key)return;
  const deliveries={pending:'待处理',accepted:'服务商已接收',failed:'发送失败',debounced:'已在去重窗口内',disabled:'未启用',
    await_message:'会话待激活',unavailable:'未连接',not_needed:'无需补发',interrupted:'发送中断',
    configuration_changed:'配置已变更，已跳过'};
  const channelNames={clawbot:'个人微信',wecom:'旧通知渠道',sms:'短信'};
  list.replaceChildren(...checks.map(check=>{
    const date=new Date(check.created*1000);
    const stamp=recordElement('time',date.toLocaleString('zh-CN'));
    stamp.dateTime=date.toISOString();
    const channels=Object.entries(check.notifications).map(([key,status])=>
      (channelNames[key]??'通知')+' '+(deliveries[status]??status));
    const item=recordElement('li');
    item.append(recordElement('strong',check.details.title),recordElement('span',check.point,'muted'),stamp);
    if(check.details.evidence)item.append(recordElement('p',check.details.evidence,'muted'));
    if(channels.length)item.append(recordElement('span',channels.join(' · '),'muted'));
    if(check.details.record_id){
      item.append(recordElement('span','异常编号 '+check.id.slice(0,10).toUpperCase(),'muted'));
      item.append(recordButton('查看现场照片','text-button',event=>showRecordMedia(
        {id:check.details.record_id,kind:'risk',record:{title:check.details.title}},'photo.jpg',event.currentTarget)));
    }
    return item;
  }));
  list.dataset.records=key;
  $(id+'-empty').hidden=checks.length>0;
}
function showGuardianRoute(){
  $('guardian-route').replaceChildren(...guardianRoute.map((id,index)=>{
    const item=recordElement('li',guardianPoints.find(point=>point.id===id)?.name??id);
    for(const [text,offset] of [['上移',-1],['下移',1]]){
      const button=recordButton(text,'text-button',()=>{
        [guardianRoute[index],guardianRoute[index+offset]]=[guardianRoute[index+offset],guardianRoute[index]];
        showGuardianRoute();
      });
      button.disabled=index+offset<0||index+offset>=guardianRoute.length;
      item.append(button);
    }
    item.append(recordButton('移除','text-button',()=>{guardianRoute.splice(index,1);showGuardianRoute();}));
    return item;
  }));
}
function hydrateGuardianRoute(data){
  if(savedGuardianRoute===null||JSON.stringify(guardianRoute)===JSON.stringify(savedGuardianRoute)){
    guardianRoute=data.settings.points.slice();
  }
  savedGuardianRoute=data.settings.points;
  const select=$('guardian-point');
  if(JSON.stringify(guardianPoints)!==JSON.stringify(data.points)){
    const selected=select.value;
    guardianPoints=data.points;
    select.replaceChildren(...guardianPoints.map(point=>new Option(point.name,point.id)));
    if(guardianPoints.some(point=>point.id===selected))select.value=selected;
  }
  select.disabled=!guardianPoints.length;
  $('guardian-add-point').disabled=!guardianPoints.length;
  guardianForm.querySelector('[type=submit]').disabled=false;
  showGuardianRoute();
}
function renderNotifications({settings,clawbot}){
  for(const key of ['sms_account','sms_from','sms_to'])guardianNotifications.elements[key].value=settings[key];
  guardianNotifications.elements.sms_enabled.checked=settings.sms_enabled;
  const field=guardianNotifications.elements.sms_token;
  field.value='';
  field.placeholder=settings.has_sms_token?'已保存，留空沿用':'填写服务商凭据';
  notificationsReady=true;
  guardianNotifications.querySelectorAll('fieldset, button').forEach(control=>{control.disabled=false;});
  showNotificationState({settings,clawbot});
}
function showNotificationState({settings,clawbot}){
  $('guardian-notify-state').textContent='短信 '+(settings.sms_enabled?'已启用':'未启用');
  if(!clawbot)return;
  const pending=bindingInProgress.has(clawbot.binding);
  $('clawbot-status').textContent=clawBotBinding[clawbot.binding]??clawBotPhases[clawbot.phase]??'连接状态未知';
  $('clawbot-bind').hidden=pending;
  $('clawbot-bind').textContent=clawbot.bound?'重新扫码':'扫码绑定';
  $('clawbot-cancel').hidden=!pending;
  $('clawbot-unlink').hidden=!clawbot.bound||pending;
  $('clawbot-pin-form').hidden=clawbot.binding!=='verify';
  const qr=$('clawbot-qr');
  qr.hidden=!clawbot.qr;
  if(!clawbot.qr)qr.removeAttribute('src');
  else if(qr.getAttribute('src')!==clawbot.qr)qr.src=clawbot.qr;
  for(const button of ['clawbot-bind','clawbot-cancel','clawbot-unlink'])$(button).disabled=clawBotBusy;
}
async function loadNotifications(){
  if(toolsView.hidden||notificationsPanel.hidden||document.hidden||notificationsLoading||clawBotBusy)return;
  notificationsLoading=true;
  try{
    const data=await api('/studio/notifications');
    if(clawBotBusy)return;
    if(notificationsReady)showNotificationState(data);
    else renderNotifications(data);
  }catch(error){$('guardian-notify-state').textContent=error.message;}
  finally{notificationsLoading=false;}
}
const notificationsVisibility=new MutationObserver(loadNotifications);
for(const panel of [toolsView,notificationsPanel]){
  notificationsVisibility.observe(panel,{attributes:true,attributeFilter:['hidden']});
}
studioForm(guardianNotifications,'/studio/notifications',$('guardian-notifications-result'),body=>{
  body.sms_enabled=guardianNotifications.elements.sms_enabled.checked;
},renderNotifications);
async function changeClawBot(clawbot_action, pin){
  if(clawBotBusy)return;
  clawBotBusy=true;
  $('clawbot-result').textContent='';
  try{
    const data=await api('/studio/notifications',{clawbot_action,pin});
    clawBotBusy=false;
    showNotificationState(data);
  }catch(error){$('clawbot-result').textContent=error.message;}
  finally{clawBotBusy=false;}
}
$('clawbot-bind').addEventListener('click',()=>changeClawBot('bind'));
$('clawbot-cancel').addEventListener('click',()=>changeClawBot('cancel'));
$('clawbot-unlink').addEventListener('click',()=>changeClawBot('unlink'));
$('clawbot-pin-form').addEventListener('submit',event=>{
  event.preventDefault();
  const pin=$('clawbot-pin');
  void changeClawBot('pin',pin.value);
  pin.value='';
});
void loadNotifications();
setInterval(loadNotifications,3500);
async function loadGuardian(){
  if(guardianLoading||guardianBusy)return;
  guardianLoading=true;
  try{
    const data=await api('/studio/guardian');
    if(guardianBusy)return;
    showGuardian(data);
    if(!savedGuardianRoute||JSON.stringify(savedGuardianRoute)!==JSON.stringify(data.settings.points)||
      JSON.stringify(guardianPoints)!==JSON.stringify(data.points))hydrateGuardianRoute(data);
  }catch(error){$('guardian-status').textContent=error.message;}
  finally{guardianLoading=false;}
}
$('guardian-add-point').addEventListener('click',()=>{
  const id=$('guardian-point').value;
  if(id&&guardianRoute.length<12&&!guardianRoute.includes(id)){guardianRoute.push(id);showGuardianRoute();}
});
studioForm(guardianForm,'/studio/guardian',$('guardian-config-result'),body=>{
  body.action='save_route';
  body.points=guardianRoute.slice();
},data=>{guardianError='';guardianRoute=data.settings.points.slice();showGuardian(data);hydrateGuardianRoute(data);});
for(const command of ['start','stop']){
  $('guardian-'+command).addEventListener('click',async event=>{
    const button=event.currentTarget;
    button.disabled=true;
    guardianBusy=true;
    try{
      const data=await api('/studio/guardian',{action:command});
      guardianError='';
      guardianBusy=false;
      showGuardian(data);
    }catch(error){guardianError=error.message;$('guardian-status').textContent=guardianError;button.disabled=false;}
    finally{guardianBusy=false;}
  });
}
setInterval(()=>{
  if(!albumView.hidden&&recordView==='guardian'&&!document.hidden)void loadGuardian();
},3500);

let recordPage=1, recordMore=false, recordPending=false, recordView='', mediaLoad=0, mediaURL='';
let journalObserving=false;
let recordQuery='', recordRevision=0, recordPeoplePromise=null, recordPersonEditing=null;
const recordDialog=$('record-media-dialog');
const peopleDialog=$('record-people-dialog');
const recordMemberSelect=$('records-member');
const localDate=new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'long',day:'numeric',weekday:'short'});
const localTime=new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});

function recordElement(tag,text,className){
  const element=document.createElement(tag);
  if(text)element.textContent=text;
  if(className)element.className=className;
  return element;
}
function recordButton(text,className,click){
  const button=recordElement('button',text,className);
  button.type='button';
  button.addEventListener('click',click);
  return button;
}
function recordTitle(moment){
  return moment.record?.title ?? (moment.summary_status==='unavailable'?'标题待生成':'AI 正在总结');
}
function recordPath(moment,name){
  const namespace=moment.kind&&(moment.kind!=='album'||name==='clip.mp4')?'/journal-media/':'/media/';
  return namespace+encodeURIComponent(moment.id)+'/'+encodeURIComponent(name);
}
async function recordAsset(moment,name){
  const response=await api(recordPath(moment,name),undefined,true);
  return URL.createObjectURL(await response.blob());
}
async function showRecordMedia(moment,name,trigger){
  const request=++mediaLoad;
  if(mediaURL)URL.revokeObjectURL(mediaURL);
  mediaURL='';
  const title=recordTitle(moment), video=name==='clip.mp4'||name==='original.mp4';
  const body=$('record-media-body'), download=$('record-media-download');
  $('record-media-title').textContent=title;
  recordDialog.returnFocus=trigger;
  download.removeAttribute('href');
  download.hidden=true;
  body.replaceChildren(recordElement('p','正在载入…','muted'));
  recordDialog.showModal();
  if(video){
    const media=document.createElement('video');
    media.controls=true;
    media.playsInline=true;
    media.preload='metadata';
    media.addEventListener('loadedmetadata',()=>{
      if(request===mediaLoad&&recordDialog.open)download.hidden=false;
    },{once:true});
    media.addEventListener('error',()=>{
      if(request!==mediaLoad||!recordDialog.open)return;
      body.textContent='短片暂时无法播放。';
      download.hidden=false;
    },{once:true});
    media.src=download.href=API+recordPath(moment,name);
    download.download=title+'.mp4';
    body.replaceChildren(media);
    return;
  }
  try{
    const url=await recordAsset(moment,name);
    if(request!==mediaLoad||!recordDialog.open){URL.revokeObjectURL(url);return;}
    mediaURL=url;
    const media=document.createElement('img');
    media.src=url;
    media.alt=title;
    body.replaceChildren(media);
    download.href=url;
    download.download=title+'.jpg';
    download.hidden=false;
  }catch{
    if(request===mediaLoad&&recordDialog.open)body.textContent='原文件暂时无法打开。';
  }
}
recordDialog.addEventListener('close',()=>{
  if(recordDialog.open)return;
  ++mediaLoad;
  const body=$('record-media-body');
  const video=body.querySelector('video');
  if(video){
    video.pause();
    video.removeAttribute('src');
    video.load();
  }
  body.replaceChildren();
  $('record-media-download').removeAttribute('href');
  if(mediaURL)URL.revokeObjectURL(mediaURL);
  mediaURL='';
  const trigger=recordDialog.returnFocus;
  if(trigger?.isConnected)trigger.focus();
  else $('records-'+recordView+'-tab')?.focus();
  recordDialog.returnFocus=null;
});
recordDialog.addEventListener('click',event=>{if(event.target===recordDialog)recordDialog.close();});

function recordThumb(moment,url){
  if(!url){
    const pending=moment.summary_status==='pending'&&!moment.image;
    return recordElement('span',pending?'正在准备图片':'图片暂不可用','record-no-image');
  }
  const button=recordButton('', 'record-thumb',event=>showRecordMedia(moment,moment.image,event.currentTarget));
  button.setAttribute('aria-label','查看大图 · '+recordTitle(moment));
  const image=recordElement('img');
  image.src=url;
  image.alt='';
  button.append(image);
  return button;
}
function recordTime(moment,label){
  const date=new Date(moment.created*1000);
  const time=recordElement('time',label(date));
  time.dateTime=date.toISOString();
  return time;
}
async function recordPeople(){
  if(!recordPeoplePromise)recordPeoplePromise=api('/children').then(value=>value.children).catch(error=>{
    recordPeoplePromise=null;
    throw error;
  });
  return recordPeoplePromise;
}
async function loadRecordPeople(){
  const people=await recordPeople();
  const current=recordMemberSelect.value;
  recordMemberSelect.replaceChildren(new Option('全部成员',''),new Option('未标记人物','unmarked'),
    ...people.map(person=>new Option(person.name,person.id)));
  if([...recordMemberSelect.options].some(option=>option.value===current))recordMemberSelect.value=current;
}
function editRecordPeople(moment){
  return recordButton(moment.members?.length?'编辑人物':'标记人物','text-button',async()=>{
    try{
      const people=await recordPeople();
      if(albumView.hidden||peopleDialog.open)return;
      const names=new Set((moment.members??[]).map(person=>person.id));
      const options=$('record-people-options');
      options.replaceChildren(recordElement('legend','画面里有哪些家庭成员？'));
      for(const person of people){
        const label=recordElement('label','','check');
        const input=recordElement('input');
        input.type='checkbox';
        input.name='members';
        input.value=person.id;
        input.checked=names.has(person.id);
        label.append(input,document.createTextNode(person.name));
        options.append(label);
      }
      recordPersonEditing=moment.id;
      $('record-people-status').textContent='';
      peopleDialog.showModal();
    }catch(error){$('records-search-status').textContent=error.message;}
  });
}
$('record-people-cancel').addEventListener('click',()=>peopleDialog.close());
$('record-people-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const submit=event.submitter??event.currentTarget.querySelector('[type=submit]');
  submit.disabled=true;
  try{
    await api('/moments/people',{id:recordPersonEditing,members:new FormData(event.currentTarget).getAll('members')});
    peopleDialog.close();
    recordPage=1;
    ++recordRevision;
    void gallery();
  }catch(error){$('record-people-status').textContent=error.message;}
  finally{submit.disabled=false;}
});
function renderAlbum(moments,urls){
  return moments.map(moment=>{
    const card=recordElement('article','','moment');
    const detail=recordElement('div','','record-card-details');
    detail.append(recordElement('h3',recordTitle(moment)),recordTime(moment,date=>date.toLocaleString('zh-CN')));
    if(moment.members?.length)detail.append(recordElement('p',moment.members.map(person=>person.name).join('、'),'record-album-people'));
    const controls=recordElement('div','','record-card-actions');
    if(moment.files.includes('photo.jpg')&&moment.image){
      controls.append(recordButton('保存照片','text-button',async event=>{
        const button=event.currentTarget;
        button.disabled=true;
        try{
          const url=await recordAsset(moment,'photo.jpg');
          const download=recordElement('a');
          download.href=url;
          download.download=recordTitle(moment)+'.jpg';
          download.click();
          setTimeout(()=>URL.revokeObjectURL(url),10000);
        }catch{recordStatus('照片暂时无法保存。');}
        finally{button.disabled=false;}
      }));
    }
    const playback=moment.playback??(moment.files.includes('clip.mp4')?'clip.mp4':null);
    if(playback){
      controls.append(recordButton(playback==='original.mp4'?'播放高清原片':'播放预览短片','text-button',
        event=>showRecordMedia(moment,playback,event.currentTarget)));
    }
    if(playback==='original.mp4'&&moment.files.includes('clip.mp4')){
      controls.append(recordButton('播放预览','text-button',event=>showRecordMedia(moment,'clip.mp4',event.currentTarget)));
    }else if(playback!=='original.mp4'&&(playback||moment.source==='device_recorded')){
      if(moment.source==='device_recorded') detail.append(recordElement('p','机身已录制 · 等待导入','muted'));
      const input=document.createElement('input');
      input.type='file';input.accept='.mp4,.mov';input.hidden=true;
      const button=recordButton('导入机身原片','text-button',()=>input.click());
      input.addEventListener('change',async()=>{
        const file=input.files[0]; if(!file)return;
        button.disabled=true;button.textContent='正在导入…';
        try{
          const response=await fetch(API+'/moments/'+encodeURIComponent(moment.id)+'/original',{method:'POST',body:file});
          if(!response.ok)throw Error((await response.json()).error||'导入失败');
          ++recordRevision;await gallery();
        }catch(error){recordStatus(error.message);}
        finally{input.value='';button.disabled=false;button.textContent='导入机身原片';}
      });
      controls.append(button,input);
    }
    controls.append(editRecordPeople(moment));
    detail.append(controls);
    card.append(recordThumb(moment,urls.get(moment.id)),detail);
    return card;
  });
}
function renderLog(moments,urls){
  const days=[];
  let previous='',list;
  for(const moment of moments){
    const day=localDate.format(moment.created*1000);
    if(day!==previous){
      list=recordElement('ol','','record-timeline');
      const section=recordElement('section','','record-day');
      section.append(recordElement('h3',day),list);
      days.push(section);
      previous=day;
    }
    const row=recordElement('li','','record-entry');
    const info=recordElement('div','','record-entry-info');
    const facts=recordElement('dl','','record-facts');
    const record=moment.record;
    const people=record?.people_count;
    const known=moment.members?.map(person=>person.name).join('、');
    const fields=[
      ['地点／地址',record?.place||(record?.room?'可能在'+record.room:'地点未确认')],
      ['人物',known||(people===0?'未见人物':Number.isInteger(people)?people+' 人 · 身份未确认':
        record?.people_present?'有人 · 人数未确认':'人数未确认')],
      ['物体',record?.objects?.join('、')||'暂无确认物体'],
      ['主题',record?.theme||'主题未确认'],
    ];
    if(record?.activity)fields.push(['活动',record.activity]);
    if(record?.positions?.length)fields.push(['位置',record.positions.map(item=>item.zone+'有'+item.name).join('、')]);
    if(record?.relations?.length)fields.push(['关系',record.relations.map(item=>item.subject+'在'+item.object+item.relation).join('、')]);
    if(record?.warning?.detail)fields.push(['风险线索',record.warning.detail]);
    for(const [label,value] of fields){
      const field=recordElement('div');
      field.append(recordElement('dt',label),recordElement('dd',value));
      facts.append(field);
    }
    const actions=recordElement('div','','record-log-actions');
    const category={album:'已收入相册',risk:'疑似风险',observation:'家庭观察'}[moment.kind];
    if(category)actions.append(recordElement('span',category,'record-log-kind'));
    if(record?.changes?.length)actions.append(recordElement('span',record.changes.join('、')+'变化'));
    if(moment.clip){
      actions.append(recordButton('播放 5 秒','text-button',event=>showRecordMedia(moment,moment.clip,event.currentTarget)));
    }else{
      actions.append(recordElement('span',moment.clip_status==='pending'?'正在整理 5 秒片段':'未留存完整 5 秒画面'));
    }
    actions.append(editRecordPeople(moment));
    info.append(recordElement('h4',recordTitle(moment)),facts,actions);
    row.append(recordTime(moment,date=>localTime.format(date)), info, recordThumb(moment,urls.get(moment.id)));
    list.append(row);
  }
  return days;
}
function recordStatus(message){
  $('records-status').textContent=message;
  $('records-status').hidden=!message;
}
function showJournalStatus(state){
  journalObserving=state.observing;
  $('journal-observation').textContent=journalObserving?'结束观察':'开始观察';
  $('journal-observation').disabled=state.automatic&&!journalObserving;
  $('journal-status').textContent=state.error||(state.automatic?'自动摄影期间会同时记录关键事件。':
    journalObserving?(state.receiving?'正在观察，检测到关键事件时保存 5 秒短片。预览关闭后观察也会结束。':
      '正在等待预览画面。关闭预览或切到其他标签页会结束观察。'):
      '开启预览后可开始观察。独立观察沿用预览的 30 秒闲置关闭设置。');
}
async function gallery({retry=false}={}){
  if(albumView.hidden||recordView==='guardian')return;
  if(galleryLoading){
    galleryRetry ||= retry;
    return;
  }
  retry ||= galleryRetry;
  galleryRetry=false;
  galleryLoading=true;
  const view=recordView;
  const revision=recordRevision;
  const log=view==='log';
  const params=new URLSearchParams({page:recordPage});
  if(recordMemberSelect.value)params.set('member',recordMemberSelect.value);
  if(recordQuery){
    params.set('q',recordQuery);
    params.set('tz',Intl.DateTimeFormat().resolvedOptions().timeZone);
  }
  const filtered=params.has('member')||params.has('q');
  const stagedUrls=new Map();
  try{
    const {moments,has_more,journal}=await api((log?'/journal':'/moments')+'?'+params,retry?{}:undefined);
    if(view!==recordView||revision!==recordRevision||albumView.hidden)return;
    if(journal)showJournalStatus(journal);
    const key=JSON.stringify([view,recordPage,moments,has_more]);
    recordMore=has_more;
    recordPending=moments.some(moment=>moment.summary_status==='pending'||moment.clip_status==='pending');
    const failed=moments.filter(moment=>moment.summary_status==='unavailable').length;
    recordStatus(!moments.length?(filtered?'没有符合条件的记录。可清除筛选，或在记录里补充人物标记。':
      log?'检测到的关键事件和相册留念会出现在这里。':'保存的照片和短片会出现在这里。'):
      recordPending?'正在本机整理…':failed&&!log?failed+' 条还没有生成标题，刷新可重试。':'');
    if(key!==galleryKey||retry){
      await Promise.all(moments.map(async moment=>{
        const image=moment.thumbnail||moment.image;
        if(!image)return;
        try{stagedUrls.set(moment.id,await recordAsset(moment,image));}catch{}
      }));
      if(view!==recordView||revision!==recordRevision||albumView.hidden)return;
      $(log?'family-log':'gallery').replaceChildren(...(log?renderLog(moments,stagedUrls):renderAlbum(moments,stagedUrls)));
      for(const url of galleryUrls)URL.revokeObjectURL(url);
      galleryUrls=[...stagedUrls.values()];
      stagedUrls.clear();
      galleryKey=key;
    }
    if(view!==recordView||albumView.hidden)return;
    $('records-pages').hidden=recordPage===1&&!has_more;
    $('records-prev').disabled=recordPage===1;
    $('records-next').disabled=!has_more;
    $('records-page').textContent='第 '+recordPage+' 页';
  }catch(error){
    if(view===recordView&&revision===recordRevision){
      $(log?'family-log':'gallery').replaceChildren();
      galleryKey='';
      $('records-pages').hidden=true;
      recordStatus(error.message);
    }
  }finally{
    for(const url of stagedUrls.values())URL.revokeObjectURL(url);
    galleryLoading=false;
    if((view!==recordView||revision!==recordRevision||galleryRetry)&&!albumView.hidden)void gallery();
  }
}
function recordsFromLocation(){
  if(albumView.hidden)return;
  const view=location.hash==='#records-log'?'log':
    ['#records-guardian','#ai-guardian'].includes(location.hash)?'guardian':'album';
  if(view!==recordView){
    recordView=view;
    recordPage=1;
    const guardian=view==='guardian';
    $('record-search-form').hidden=guardian;
    $('records-search-status').hidden=guardian;
    $('records-status').hidden=true;
    $('records-pages').hidden=true;
    for(const name of ['album','log','guardian']){
      const tab=$('records-'+name+'-tab');
      $('records-'+name+'-panel').hidden=view!==name;
      if(name===view)tab.setAttribute('aria-current','page');
      else tab.removeAttribute('aria-current');
    }
  }
  if(view==='guardian'){void loadGuardian();return;}
  void loadRecordPeople().catch(error=>{$('records-search-status').textContent=error.message;});
  void gallery();
}
function applyRecordQuery(){
  recordQuery=$('records-query').value.trim();
  recordPage=1;
  ++recordRevision;
  $('records-clear').hidden=!recordQuery&&!recordMemberSelect.value;
  $('records-search-status').textContent='';
  void gallery();
}
$('record-search-form').addEventListener('submit',event=>{
  event.preventDefault();
  applyRecordQuery();
});
recordMemberSelect.addEventListener('change',applyRecordQuery);
$('records-clear').addEventListener('click',()=>{
  $('records-query').value=recordMemberSelect.value='';
  applyRecordQuery();
});
$('refresh-gallery').addEventListener('click',()=>recordView==='guardian'?loadGuardian():gallery({retry:true}));
$('journal-observation').addEventListener('click',async()=>{
  const button=$('journal-observation');
  button.disabled=true;
  try{showJournalStatus(await api('/journal/observation',{enabled:!journalObserving}));}
  catch(error){$('journal-status').textContent=error.message;button.disabled=false;}
});
$('records-prev').addEventListener('click',()=>{if(!galleryLoading&&recordPage>1){recordPage--;void gallery();}});
$('records-next').addEventListener('click',()=>{if(!galleryLoading&&recordMore){recordPage++;void gallery();}});
let memoryScope='family', memoryRequest=0;
const memoryKinds={
  family:{guidance:'家庭约定',preference:'共同习惯',episode:'家庭往事'},
  personal:{interest:'爱好',preference:'个人偏好',strength:'擅长的事',support:'需要的帮助',episode:'个人往事'},
};
const memberProfileForm=$('member-profile-form');
function showMemberProfile(owner,profile){
  memberProfileForm.dataset.owner=owner??'';
  memberProfileForm.reset();
  for(const [field,value] of Object.entries(profile??{}))memberProfileForm.elements[field].value=value;
  memberProfileForm.querySelector('[type=submit]').disabled=!owner;
  $('member-profile-result').textContent='';
}
memberProfileForm.addEventListener('submit',async event=>{
  event.preventDefault();
  const owner=memberProfileForm.dataset.owner;
  const submit=event.submitter??memberProfileForm.querySelector('[type=submit]');
  if(owner!==cid||memoryScope!=='personal')return;
  submit.disabled=true;
  try{
    await api('/memory/'+owner,{action:'profile',profile:Object.fromEntries(new FormData(memberProfileForm))});
    if(owner===memberProfileForm.dataset.owner)$('member-profile-result').textContent='画像和嘱托已保存。';
  }catch(error){
    if(owner===memberProfileForm.dataset.owner)$('member-profile-result').textContent=error.message;
  }finally{
    if(owner===memberProfileForm.dataset.owner)submit.disabled=false;
  }
});
function memoryOwner(){return memoryScope==='family'?'family':cid;}
function selectMemoryScope(scope){
  memoryScope=scope;
  const shared=scope==='family';
  $('memory-family').setAttribute('aria-pressed',String(shared));
  $('memory-personal').setAttribute('aria-pressed',String(!shared));
  $('memory-member').hidden=$('member-todos').hidden=shared;
  $('member-profile-card').hidden=shared;
  showMemberProfile(null,null);
  $('memory-scope-title').textContent=shared?'家庭记忆':'个人记忆';
  $('memory-scope-help').textContent=shared?'小贝和已识别的家庭成员聊天时，可以参考这些共享记忆。':'各成员的爱好、偏好和往事独立保存。';
  $('memory-kind').replaceChildren(...Object.entries(memoryKinds[scope]).map(([value,label])=>new Option(label,value)));
  $('memory-text').value='';
  $('memory-text').placeholder=shared?'例如：周六晚饭后是全家一起读书的时间':'例如：喜欢搭积木，最爱拼太空飞船';
  $('memories').replaceChildren();
  $('todos').replaceChildren();
}
function memoryCard(memory,owner){
  const row=recordElement('article','','memory');
  const header=recordElement('div','','memory-card-head');
  const source=memory.source==='parent_set'?'家长确认':memory.source==='child_said'?'成员自述':'待核对';
  header.append(recordElement('small',memory.confirmed?'已确认 · '+source:'待确认'));
  const edit=recordButton('编辑','text-button',()=>{
    form.hidden=false;
    edit.hidden=true;
    body.focus();
  });
  header.append(edit);
  row.append(header,recordElement('p',memory.text));
  for(const op of memory.confirmed?['forget']:['confirm','forget']){
    const button=recordButton(op==='confirm'?'确认记住':'删除','text-button',action(async()=>{
      if(op==='forget'&&!window.confirm('删除这条记忆？'))return;
      await api('/memory/'+owner,{action:op,id:memory.id});
      await memories();
    }));
    header.append(button);
  }
  const form=recordElement('form');
  form.hidden=true;
  const kind=$('memory-kind').cloneNode(true);
  kind.removeAttribute('id');
  kind.value=memory.kind;
  kind.setAttribute('aria-label','记忆类型');
  const body=recordElement('textarea');
  body.rows=3;
  body.maxLength=400;
  body.required=true;
  body.value=memory.text;
  body.setAttribute('aria-label','记忆内容');
  const save=recordElement('button','保存修改');
  save.type='submit';
  const cancel=recordButton('取消','text-button',()=>{
    form.hidden=true;
    edit.hidden=false;
    kind.value=memory.kind;
    body.value=memory.text;
    edit.focus();
  });
  form.append(body,kind,save,cancel);
  row.append(form);
  form.addEventListener('submit',action(async()=>{
    save.disabled=true;
    try{
      await api('/memory/'+owner,{action:'edit',id:memory.id,kind:kind.value,text:body.value});
      if(memoryOwner()===owner){await memories();notice('记忆已更新。');}
    }finally{save.disabled=false;}
  }));
  return row;
}
async function memories(){
  if($('memory').hidden)return;
  const selected=memoryOwner(), request=++memoryRequest;
  const value=await api('/memory/'+selected);
  if(request!==memoryRequest||selected!==memoryOwner())return;
  if(memoryScope==='personal'&&memberProfileForm.dataset.owner!==selected)showMemberProfile(selected,value.profile);
  const groups=Object.entries(memoryKinds[memoryScope]).map(([kind,label])=>{
    const group=recordElement('section','','memory-group');
    const rows=value.memories.filter(memory=>memory.kind===kind);
    group.append(recordElement('h4',label),...(rows.length?rows.map(memory=>memoryCard(memory,selected)):
      [recordElement('p','暂无记录','muted')]));
    return group;
  });
  $('memories').replaceChildren(...groups);
  $('todos').replaceChildren();
  for(const todo of value.todos){
    const row=document.createElement('div');row.className='todo-item'+(todo.done?' done':'');
    const text=document.createElement('span');text.textContent=todo.text+(todo.due?' · '+new Date(todo.due).toLocaleString('zh-CN'):'');row.append(text);
    if(!todo.done){const button=document.createElement('button');button.className='text-button';button.textContent='已完成';button.addEventListener('click',action(async()=>{await api('/todo/'+selected,{id:todo.id,done:true});await memories();}));row.append(button);}
    $('todos').append(row);
  }
}
for(const scope of ['family','personal']){
  $('memory-'+scope).addEventListener('click',action(async()=>{
    if(scope===memoryScope)return;
    selectMemoryScope(scope);
    await memories();
  }));
}
selectMemoryScope('family');
async function loadChildren(){
  const {children}=await api('/children');$('child').replaceChildren();
  recordPeoplePromise=Promise.resolve(children);
  for(const child of children){const option=document.createElement('option');option.value=child.id;option.textContent=child.age?`${child.name} · ${child.age} 岁`:`${child.name} · 成人`;$('child').append(option);}
  for(const id of ['household-child','memory-child']){
    $(id).replaceChildren(...Array.from($('child').options,option=>option.cloneNode(true)));
    $(id).value=cid;
  }
  $('child').value=cid;
}
async function changeChild(child){
  ++memberRevision;
  cid=child;
  for(const id of ['child','household-child','memory-child'])$(id).value=child;
  if(memoryScope==='personal')$('memory-text').value='';
  showMemberProfile(null,null);
  lastReply='';showTodoDraft();$('conversation').replaceChildren();$('speak-reply').disabled=true;
  $('chat-text').value=$('todo-text').value=$('todo-due').value=$('new-name').value='';
  $('new-name').hidden=$('save-name').hidden=true;
  localVoiceDraft=null;replyHost=null;$('route-message').value='';
  $('identity-face').value='';$('identity-voice').value='';
  $('memories').replaceChildren();$('todos').replaceChildren();
  $('identity-status').textContent='';
  for(const button of familyPanel.querySelectorAll('[data-identity-delete]'))button.disabled=true;
  showLocation({});$('room-result').textContent='';$('route-events').hidden=true;
  await memories();
  if($('identity-settings').open)await renderEnrollment();
}
$('child').addEventListener('change',action(()=>changeChild($('child').value)));
$('memory-child').addEventListener('change',action(()=>changeChild($('memory-child').value)));
$('household-child').addEventListener('change',action(async()=>{
  await changeChild($('household-child').value);await loadHousehold();
}));
$('rename').addEventListener('click',()=>{$('new-name').hidden=$('save-name').hidden=false;$('new-name').focus();});
$('save-name').addEventListener('click',action(async()=>{
  if($('save-name').hidden)return;
  const revision=memberRevision, name=$('new-name').value;
  await api('/children',{child_id:cid,name});
  if(revision===memberRevision&&name===$('new-name').value){
    $('new-name').value='';
    $('new-name').hidden=$('save-name').hidden=true;
  }
  await loadChildren();
}));
function turn(role,text){const row=document.createElement('p');row.className='turn';const name=document.createElement('strong');name.textContent=role;row.append(name,document.createTextNode(text));$('conversation').append(row);row.scrollIntoView({block:'nearest'});}
function showTodoDraft(text='',child=cid){
  todoDraft=text?{text,child}:null;
  $('todo-draft').hidden=!todoDraft;
  $('todo-draft-text').textContent=text;
}
let dialogueState={},dialoguePending=false,dialoguePolling=false,dialogueRevision=0;
function renderDialogue(){
  const view=dialogueState;
  const idleWakeStandby = Boolean(view.active && view.wake_mode && view.continuous && view.phase === 'armed');
  $('dialogue-wake').disabled=dialoguePending||view.active||(view.standby_enabled&&!view.standby_paused);
  $('dialogue-wake').textContent=view.standby_enabled?'恢复常驻唤醒':'开启语音唤醒';
  $('dialogue-start').disabled=dialoguePending||(view.active&&!idleWakeStandby);
  $('dialogue-stop').disabled=dialoguePending||view.phase==='stopping'||
    (!view.active&&(!view.standby_enabled||view.standby_paused));
  $('dialogue-stop').textContent=(view.active&&!view.wake_mode)?'结束对话':(view.standby_enabled?'暂停常驻唤醒':'结束对话');
  $('dialogue-profile').disabled=dialoguePending||(view.active&&!idleWakeStandby);
  $('dialogue-routing').textContent=view.routing_mode==='local'?'全本地问答':
    view.cloud_available?'本地优先，复杂问题按 AI 设置使用云端。':view.routing_mode?'当前使用本机问答，云端尚未就绪。':'';
  if(view.local_voice_model)$('dialogue-voice-model').textContent=localModelLabel(view.local_voice_model);
  $('dialogue-first-wait').disabled=$('dialogue-idle-wait').disabled=dialoguePending||view.active||view.standby_enabled;

  const timings=view.reply_timings_ms??{};
  const link=view.audio_timings_ms??{};
  const asrModel={sensevoice:'SenseVoice',whisper:'Whisper'}[view.asr_backend];
  const replyFields=[['endpoint_silence','断句静音'],['speech_gate','人声确认'],['recognition',asrModel||'语音识别'],
    ['recognition_overlap','句尾并行识别'],['capture_to_recognized','断句到转写就绪'],['speaker_identity','身份核对'],
    ['first_text',typeof timings.tts_reused==='boolean'?'首字':'首段回答'],['first_pcm','首段童声']];
  const linkFields=[['mic_start_ack','麦克风开启'],['mic_ack_to_first_pcm','回传首帧'],
    ['mic_mean_frame_interval','回传帧间隔'],['playback_pipe_to_publish','播报首包发出']];
  const timingText=[Number.isFinite(timings.vad_frame)?'流式 VAD 每帧 '+timings.vad_frame.toFixed(2)+' ms':'',
    ...replyFields.filter(([key])=>Number.isFinite(timings[key]))
    .map(([key,label])=>label+' '+(timings[key]/1000).toFixed(2)+' 秒'),
    timings.draft_lead_ms>0?'首段童声提前 '+timings.draft_lead_ms+' ms':'',
    timings.drafts_discarded>0?'已丢弃 '+timings.drafts_discarded+' 个语音草稿':'',
    typeof timings.tts_reused==='boolean'?(timings.tts_reused?'云童声复用连接':'云童声新连接'):'',
    Number.isFinite(timings.tts_session_ms)?'云童声会话 '+timings.tts_session_ms+' ms':'',
    Number.isFinite(timings.tts_from_text_ms)?'云童声首包 '+timings.tts_from_text_ms+' ms':'',
    timings.tts_fallback?'已切回本地童声':'',
    view.interruptions>0?'说话打断 '+view.interruptions+' 次':'',
    view.echo_ignored>0?'已过滤自身回声 '+view.echo_ignored+' 次':'',
    Number.isFinite(view.last_interruption?.cancel_ms)?'最近一次从检测到停发 '+view.last_interruption.cancel_ms+' ms':'',
    Number.isFinite(view.last_interruption?.next_capture_to_packet_ms)?
      '插话断句到新回答首包 '+view.last_interruption.next_capture_to_packet_ms+' ms':'',
    Number.isFinite(view.capture_end_to_first_packet_ms)?'断句到首个音频包 '+(view.capture_end_to_first_packet_ms/1000).toFixed(2)+' 秒':'',
    ...linkFields.filter(([key])=>Number.isFinite(link[key]))
    .map(([key,label])=>label+' '+Number(link[key].toFixed(1))+' ms')].filter(Boolean).join(' · ');
  $('dialogue-timings').textContent=timingText;
  $('dialogue-timings').hidden=!timingText;
  const phase={idle:view.standby_enabled&&!view.standby_paused?'等待本地唤醒。':'唤醒监听已关闭。',connecting:'正在连接 Beni 的机身音频…',armed:'等你说「小贝小贝」或「Beni Beni」',checking_wake:'正在核对唤醒词…',
    listening:'请对 Beni 说话',thinking:'Beni 正在想一想…',
    speaking:'正在向 Beni 扬声器发送回答…',stopping:'正在关闭 Beni 麦克风…'};
  const stopNote=view.stop_confirmed===true?'设备已确认停止收音。':view.stop_confirmed===false?'未收到停止收音回执。':'';
  const person=view.wake_mode&&view.reply?(view.person?`档案 · ${view.person}`:'通用对话'):'';
  const remaining=view.active&&view.wake_mode&&view.seconds_left>0?`本轮监听还剩 ${Math.ceil(view.seconds_left/60)} 分钟。`:'';
  const commandWait=view.command_wait_s>0?'还可继续说 '+view.command_wait_s+' 秒。':'';
  const source=view.audio_source;
  const soundStatus=view.active&&source?.channels===1?'机身回传单声道，声源方向未知。':
    view.speaker_candidate?.source||source?.bearing?.direction||'';
  const provider=view.reply?({cloud:'云端回答',local:'本机回答',local_scene:'本机识图'}[view.reply_provider]||''):'';
  const eyes={listening:'眼睛 · 聆听',thinking:'眼睛 · 思考',speaking:'眼睛 · 说话'}[view.eye_expression?.phase];
  const standby=view.standby_enabled?(view.standby_paused?'常驻唤醒已暂停。':'常驻唤醒已启用。'):'';
  const status=[phase[view.phase],standby,remaining,commandWait,
    person,provider,eyes,soundStatus,view.message,
    view.standby_message!==view.message?view.standby_message:'',stopNote].filter(Boolean).join(' ');
  if($('dialogue-status').textContent!==status)$('dialogue-status').textContent=status;
  for(const [id,value,prefix] of [['dialogue-transcript',view.transcript,'听到'],['dialogue-reply',view.reply,'回答']]){
    $(id).hidden=!value;
    $(id).textContent=value?`${prefix} · ${value}`:'';
  }
}
async function refreshDialogue(){
  if(dialoguePending||dialoguePolling)return;
  dialoguePolling=true;
  const revision=dialogueRevision;
  try{
    const view=await api('/dialogue');
    if(revision===dialogueRevision){dialogueState=view;renderDialogue();}
  }finally{dialoguePolling=false;}
}
async function changeDialogue(command){
  if(dialoguePending)return;
  dialoguePending=true;dialogueRevision++;renderDialogue();
  try{
    dialogueState=await api('/dialogue',{action:command,child_id:command==='start'&&$('dialogue-profile').checked?cid:null,
      first_command_seconds:$('dialogue-first-wait').valueAsNumber,idle_seconds:$('dialogue-idle-wait').valueAsNumber});
  }finally{dialoguePending=false;renderDialogue();}
}
$('dialogue-start').addEventListener('click',action(()=>changeDialogue('start')));
$('dialogue-wake').addEventListener('click',action(()=>changeDialogue('arm_wake')));
$('dialogue-stop').addEventListener('click',action(()=>changeDialogue('stop')));
setInterval(()=>{
  if(dialogueState.active||dialogueState.standby_enabled||(!aiView.hidden&&!$('companion').hidden))refreshDialogue().catch(()=>{});
},1000);
async function renderEnrollment(){
  const selected=cid;
  const data=await api('/identity-enrollment');
  if(selected!==cid)return;
  const counts=data.members[selected]??{};
  const unavailable=Object.entries(data.models).filter(([,available])=>!available).map(([kind])=>kind==='face'?'人脸':'声纹');
  $('identity-status').textContent=`已登记人脸 ${counts.face??0} 份、声纹 ${counts.voice??0} 份`
    +(unavailable.length?` · 缺少本机${unavailable.join('、')}模型`:'');
  for(const button of familyPanel.querySelectorAll('[data-identity-delete]'))button.disabled=!counts[button.dataset.identityDelete];
}
$('identity-settings').addEventListener('toggle',action(async()=>{
  if($('identity-settings').open)await renderEnrollment();
}));
$('identity-add-adult').addEventListener('submit',action(async()=>{
  const input=$('identity-adult-name');
  const result=await api('/children',{action:'add_adult',name:input.value.trim()});
  input.value='';await loadChildren();await changeChild(result.id);
}));
$('identity-sample-form').addEventListener('submit',event=>event.preventDefault());
async function enrollmentFile(file,kind){
  if(kind==='voice')return file;
  if(file.size>16*1024*1024)throw Error('请选择小于 16 MB 的 JPEG');
  const image=await createImageBitmap(file);
  try{
    const scale=Math.min(1,960/image.width,720/image.height);
    const canvas=document.createElement('canvas');
    canvas.width=Math.round(image.width*scale);canvas.height=Math.round(image.height*scale);
    canvas.getContext('2d').drawImage(image,0,0,canvas.width,canvas.height);
    return await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',.9));
  }finally{image.close();}
}
for(const button of $('identity-sample-form').querySelectorAll('[data-enrollment]')){
  button.addEventListener('click',action(async()=>{
    const kind=button.dataset.enrollment,selected=cid;
    const input=$('identity-'+kind),file=input.files[0];
    if(!file)throw Error('请先选择登记样本');
    button.disabled=true;
    try{
      const sample=await enrollmentFile(file,kind);
      if(!sample||sample.size>775_000)throw Error('登记样本大小超限');
      const data=await new Promise((resolve,reject)=>{
        const reader=new FileReader();
        reader.onload=()=>resolve(String(reader.result).split(',',2)[1]);
        reader.onerror=()=>reject(Error('无法读取登记样本'));
        reader.readAsDataURL(sample);
      });
      await api('/identity-enrollment',{kind,child_id:selected,sample:data});
      if(cid===selected)input.value='';
      await renderEnrollment();
    }finally{button.disabled=false;}
  }));
}
for(const button of familyPanel.querySelectorAll('[data-identity-delete]')){
  button.addEventListener('click',action(async()=>{
    const selected=cid,kind=button.dataset.identityDelete;
    const member=$('child').selectedOptions[0]?.textContent??'当前成员';
    if(!window.confirm(`删除「${member}」的${kind==='face'?'人脸':'声纹'}登记？`))return;
    await api('/identity-enrollment',{action:'delete',child_id:selected,kind});
    await renderEnrollment();
  }));
}
let localVoiceDraft=null,replyHost=null,speakingReply=false;
$('room-mic-form').addEventListener('submit',action(async()=>{
  const button=$('room-mic-start'), revision=memberRevision;
  button.disabled=true;
  notice('正在开启机身麦克风，听一句后会自动停止。');
  try{
    const host=$('room-mic-host').value.trim();
    const result=await api('/room-mic',{host});
    if(revision!==memberRevision)return;
    $('chat-text').value=result.transcript;
    localVoiceDraft=host;
    $('chat-text').focus();
    notice('已在 Mac 转写，请核对后发送。此条问答使用本机模型。');
  }finally{button.disabled=false;}
}));
$('chat-form').addEventListener('submit',action(async()=>{
  const selected=cid,text=$('chat-text').value.trim();if(!text)return;
  const revision=memberRevision;
  const capturedHost=localVoiceDraft;localVoiceDraft=null;
  $('send-chat').disabled=true;$('chat-text').value='';
  try{
    $('conversation').querySelector('.chat-empty')?.remove();turn($('child').selectedOptions[0]?.textContent?.split(' · ')[0]||'你',text);notice('Beni 正在想一想…');
    const answer=await api('/chat',{child_id:selected,text,local_only:Boolean(capturedHost)});
    if(revision!==memberRevision)return;
    lastReply=answer.reply;turn('Beni',answer.reply);
    replyHost=capturedHost;
    if(answer.household_task){
      const task=answer.household_task;
      const link=document.createElement('button');link.type='button';link.className='text-button';link.textContent='查看家庭任务';
      link.addEventListener('click',action(async()=>{
        await openFamilyTab('household',{updateURL:true});
        if(revision!==memberRevision)return;
        if(task.point_id)$('task-point').value=task.point_id;
        if(task.announcement)$('route-message').value=task.announcement;
        updateRouteLandmarks();
        if(task.reply)showLocation(task);
      }));
      $('conversation').append(link);
    }
    if(answer.todo_draft)showTodoDraft(answer.todo_draft,selected);
    await memories();
    if(revision!==memberRevision)return;
    const notes={local:'本机回复已完成。',local_data:'已从本机档案回复。',local_tool:'已完成本机工具处理。',local_scene:'已在本机处理画面问题。',
      local_fallback:'云端暂未响应，本机备用模型已回复。',live_info:'实时查询已结束。',local_private:'这段话未保存到家庭档案。'};
    notice(notes[answer.provider]??'云端回复已完成。');await refresh();
    if(revision===memberRevision&&capturedHost)await speakReply();
  }finally{$('send-chat').disabled=false;}
}));
$('cancel-draft').addEventListener('click',()=>showTodoDraft());
$('save-draft').addEventListener('click',action(async()=>{
  const draft=todoDraft;
  if(!draft||draft.child!==cid)return;
  $('save-draft').disabled=true;
  try{
    await api('/todo/'+draft.child,{text:draft.text,due:''});
    if(todoDraft===draft)showTodoDraft();
    await memories();
    notice('待办已保存。');
  }finally{$('save-draft').disabled=false;}
}));
async function speakReply(){
  if(!lastReply||speakingReply)return;
  speakingReply=true;$('speak-reply').disabled=true;
  try{
    const result=await api('/speak',{text:lastReply.slice(0,140),host:replyHost});
    notice(`回答已发送给 Beni 扬声器（${result.frames_sent} 帧）。`);
  }catch(error){notice(`文字回答已生成，Beni 播报未完成。${error.message}`);}
  finally{speakingReply=false;$('speak-reply').disabled=!lastReply;}
}
$('speak-reply').addEventListener('click',action(speakReply));
async function loadHousehold(){
  const child=cid,revision=huntRevision;
  const {items,points,landmarks,calibration,hunt}=await api('/household?child_id='+encodeURIComponent(child));
  if(cid!==child)return;
  householdPoints=points;householdLandmarks=landmarks;
  $('hunt-landmarks').replaceChildren(...landmarks.map(tag=>recordElement('li',tag.id+' · '+tag.name)));
  if(revision===huntRevision&&!huntPending)showHunt(hunt);
  showLandmarkCalibration(calibration);
  const tags=$('calibration-tag'), previousTag=tags.value;
  tags.replaceChildren(new Option('选择正对镜头的地标',''),
    ...landmarks.map(tag=>new Option(`${tag.id} · ${tag.name}`,tag.id)));
  tags.value=landmarks.some(tag=>String(tag.id)===previousTag)?previousTag:'';
  const names=[...new Set(items.map(item=>item.name))];
  $('item-names').replaceChildren(...names.map(name=>new Option(name,name)));
  const oldItem=$('record-name').value;
  $('record-name').replaceChildren(new Option('选择物品',''),...names.map(name=>new Option(name,name)));
  $('record-name').value=names.includes(oldItem)?oldItem:'';
  for(const id of ['locate-point','record-point','task-point']){
    const select=$(id),previous=select.value;
    select.replaceChildren(new Option(id==='locate-point'?'尚未标注当前机位':'选择观察点',''),
      ...points.map(point=>new Option(point.name,point.id)));
    select.value=points.some(point=>point.id===previous)?previous:'';
  }
  updateRouteLandmarks();
}
function updateRouteLandmarks(){
  const select=$('route-next-tag'), previous=select.value;
  const route=householdPoints.find(point=>point.id===$('task-point').value)?.tags??[];
  const names=new Map(householdLandmarks.map(tag=>[tag.id,tag.name]));
  const tags=route.filter(tag=>names.has(tag));
  select.replaceChildren(...tags.map(tag=>new Option(`${tag} · ${names.get(tag)}`,tag)));
  if(tags.some(tag=>String(tag)===previous))select.value=previous;
  select.disabled=!tags.length;
  $('review-waypoint').disabled=!tags.length;
}
function householdRequest(action,fields={}){
  return api('/household',{action,child_id:cid,...fields});
}
const huntLabels={idle:'准备放置物品',surveying:'正在巡看',ready:'可以提问',searching:'正在回想',
  awaiting_confirmation:'等待答复',guiding:'正在带路',found:'已看到目标',blocked:'本轮受阻',stopped:'已停止'};
const huntRequests={hunt_start:'准备巡看',hunt_ask:'正在查找巡看记录',hunt_confirm:'正在准备带路',
  hunt_resume:'重新核对路段',hunt_stop:'正在停止',hunt_reset:'正在清空',hunt_decline:'正在结束带路邀请'};
let huntState=null,huntPending='',huntRevision=0,huntPolling=false;
function huntError(text){
  $('hunt-error').hidden=!text;
  $('hunt-error').textContent=text;
}
function showHunt(state){
  huntState=state;
  const phase=state?.phase, readyToStart=['idle','stopped','blocked'].includes(phase);
  $('hunt-phase').textContent=huntRequests[huntPending]??huntLabels[phase]??'未就绪';
  const message=state?.message||'等待家庭服务提供巡看状态。';
  if($('hunt-message').textContent!==message)$('hunt-message').textContent=message;
  $('hunt-setup').hidden=!readyToStart;
  $('hunt-start').disabled=!!huntPending||!readyToStart;
  $('hunt-question').hidden=!['ready','awaiting_confirmation','found'].includes(phase);
  $('hunt-ask').disabled=!!huntPending;
  $('hunt-answer').hidden=phase!=='awaiting_confirmation';
  $('hunt-confirm').disabled=$('hunt-decline').disabled=!!huntPending;
  $('hunt-stop').hidden=!state?.active&&!['surveying','searching','guiding'].includes(phase)&&
    !['hunt_start','hunt_ask','hunt_confirm','hunt_stop'].includes(huntPending);
  $('hunt-stop').disabled=huntPending==='hunt_stop'||huntPending==='hunt_reset';
  $('hunt-reset').hidden=!phase||phase==='idle';
  $('hunt-reset').disabled=!!huntPending;
  $('hunt-resume').hidden=phase!=='blocked'||state?.can_resume!==true;
  $('hunt-resume').disabled=!!huntPending;
  const names=new Map(householdLandmarks.map(tag=>[tag.id,tag.name]));
  const route=state?.route??[],visited=state?.visited??[];
  const progress=$('hunt-progress');
  progress.hidden=!route.length;
  progress.replaceChildren(...route.map((tag,index)=>{
    const seen=visited[index]===tag;
    const point=recordElement('li',(seen?'✓ ':'')+(names.get(tag)??tag));
    if(seen)point.classList.add('visited');
    if(phase==='surveying'&&index===visited.length)point.setAttribute('aria-current','step');
    return point;
  }));
  const figure=$('hunt-evidence'), photo=$('hunt-photo'), src=state?.evidence_url;
  const hasEvidence=typeof src==='string'&&/^\/api\/home\/household\/hunt-evidence\/[\w-]+$/.test(src);
  figure.hidden=!hasEvidence;
  if(hasEvidence){
    const current=state.evidence_kind==='current', target=state.target||'物品';
    $('hunt-caption').textContent=(current?'抵达后重新看到':'巡看时最后看到')+' · '+target;
    figure.classList.toggle('current',current);
    photo.alt=(current?'抵达时核对':'巡看时留存')+'的'+target+'照片';
    if(photo.getAttribute('src')!==src)photo.src=src;
  }else photo.removeAttribute('src');
}
async function submitHunt(command,fields={}){
  const stop=command==='hunt_stop';
  if(huntPending&&!stop)return;
  const revision=++huntRevision;
  huntPending=command;
  huntError('');
  showHunt(huntState);
  try{
    const state=await householdRequest(command,fields);
    if(revision!==huntRevision)return;
    if(command==='hunt_reset'||command==='hunt_start')$('hunt-name').value='';
    huntState=state;
  }catch(error){
    if(revision===huntRevision)huntError(error.message);
  }finally{
    if(revision===huntRevision){huntPending='';showHunt(huntState);}
  }
}
$('hunt-setup').addEventListener('submit',action(()=>{
  const parts=$('hunt-route').value.trim().split(/[,，、\s]+/),tags=parts.map(Number);
  if(tags.length>6||tags.length!==new Set(tags).size||parts.some(tag=>!/^\d{2}$/.test(tag))||
     tags.some(tag=>tag<31||tag>42)){
    huntError('请输入 1 至 6 个不同的地标编号（31 至 42），用逗号或空格隔开。');
    return;
  }
  return submitHunt('hunt_start',{tags,shared_remote:$('hunt-recipient').value,manual_survey:$('hunt-manual-survey').checked});
}));
$('hunt-question').addEventListener('submit',action(()=>{
  const name=$('hunt-name').value.trim();
  if(name)return submitHunt('hunt_ask',{name});
  huntError('请输入要找的物品。');
}));
for(const actionName of ['stop','reset','resume','confirm','decline']){
  $('hunt-'+actionName).addEventListener('click',()=>submitHunt('hunt_'+actionName));
}
async function pollHunt(){
  if(!familyViewOpen()||$('household').hidden||document.hidden||huntPending||huntPolling)return;
  const revision=huntRevision,child=cid;
  huntPolling=true;
  try{
    const hunt=await api('/household/hunt-status');
    if(revision===huntRevision&&child===cid)showHunt(hunt);
  }catch{
    if(revision===huntRevision)$('hunt-phase').textContent='状态更新中断';
  }finally{huntPolling=false;}
}
setInterval(pollHunt,2500);
document.addEventListener('visibilitychange',pollHunt);
function showLocation(result){
  $('locate-result').textContent=result.reply??'';
  const sighting=result.sighting, photo=$('item-evidence'), caption=$('sighting-caption');
  caption.hidden=!sighting||result.status==='last_seen';
  if(!caption.hidden){
    const place=[sighting.point_name,sighting.location].filter(Boolean).join(' · ');
    const when=new Date(sighting.seen_at*1000).toLocaleString('zh-CN',{hour12:false});
    caption.textContent=[sighting.source==='vision'?'镜头核对':'手动记录',place,when].filter(Boolean).join(' · ');
  }
  photo.hidden=!sighting?.has_photo;
  photo.removeAttribute('src');
  if(sighting?.has_photo)photo.src=API+'/household/evidence/'+encodeURIComponent(sighting.item_id)+'?child_id='+encodeURIComponent(cid);
  locatedPoint=sighting?.point_id??'';
  $('locate-route').hidden=!locatedPoint;
}
async function compressedPhoto(input){
  const file=input.files[0];if(!file)return '';
  const url=URL.createObjectURL(file);
  try{
    const image=new Image();image.src=url;await image.decode();
    const scale=Math.min(1,900/Math.max(image.naturalWidth,image.naturalHeight));
    const canvas=document.createElement('canvas');
    canvas.width=Math.round(image.naturalWidth*scale);canvas.height=Math.round(image.naturalHeight*scale);
    canvas.getContext('2d').drawImage(image,0,0,canvas.width,canvas.height);
    return canvas.toDataURL('image/jpeg',.82).split(',')[1];
  }finally{URL.revokeObjectURL(url);}
}
async function runHousehold(button,work){
  if(button?.disabled)return;
  if(button)button.disabled=true;
  try{await work();}finally{if(button)button.disabled=false;}
}
function showLandmarkCalibration(calibration){
  $('landmark-calibration').textContent=calibration
    ? `${calibration.width} × ${calibration.height} 预览已标定`
    : '尚未标定距离';
}
$('navigation-front').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  await householdRequest('hunt_front');
  $('navigation-check-result').textContent='已核对当前机身正前方。';
})));
$('navigation-check').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const status=$('navigation-check-result');
  status.textContent='正在核对当前会话的导航数据…';
  try{
    const {source,stations,calibrated,stereo_reason}=await householdRequest('navigation_check');
    if(source==='main_landmark'){
      status.textContent=!calibrated?'主摄地标导航 · 请先标定主摄距离':stations.length?'主摄地标导航 · 当前可见 '+stations.join('、'):'主摄地标导航 · 当前未见可测距地标';
      const reason={session_mode:'本次 SDK 连接未协商机身双目',missing_track:'机身未启用双目视频轨',missing_map:'缺少双目路线地图'}[stereo_reason];
      if(reason) status.textContent=reason+'。'+status.textContent;
      return;
    }
    status.textContent=`已收到同步双目帧。地图观察点 ${stations.join('、')}`;
  }catch(error){status.textContent=error.message;}
})));
$('scan-landmarks').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const status=$('landmark-result'), list=$('landmark-list');
  status.textContent='正在读取连续画面…';
  list.hidden=true;
  try{
    const {landmarks,calibrated}=await householdRequest('scan_landmarks');
    if(!landmarks.length){
      status.textContent='本次画面里没有读到稳定的家庭地标。';
      return;
    }
    status.textContent=calibrated?'本次画面可见的地标 · 距离从镜头算起':'本次画面可见的地标 · 当前画面尺寸尚未标定';
    list.replaceChildren(...landmarks.map(tag=>{
      const item=document.createElement('li');
      const distance=tag.distance_m===null
        ? (calibrated?'距离读数不稳':'待标定')
        : `约 ${tag.distance_m.toFixed(2)} 米`;
      const angle=tag.bearing_deg;
      const bearing=Number.isFinite(angle)
        ? (angle===0?'主摄正中':`主摄${angle<0?'左':'右'}侧 ${Math.abs(angle)}°`) : '主摄方位待确认';
      item.textContent=`${tag.id} · ${tag.name} · ${distance} · ${bearing}`;
      return item;
    }));
    list.hidden=false;
    if(landmarks.length===1){
      $('task-point').value=landmarks[0].point_id;
      $('locate-point').value=landmarks[0].point_id;
      updateRouteLandmarks();
    }
  }catch(error){status.textContent=error.message;}
})));
$('calibrate-landmarks').addEventListener('submit',action(event=>runHousehold(event.submitter,async()=>{
  const status=$('landmark-result');
  $('landmark-list').hidden=true;
  status.textContent='正在读取标定地标…';
  try{
    const {calibration}=await householdRequest('calibrate_landmarks',{
      tag_id:Number($('calibration-tag').value),distance_m:$('calibration-meters').valueAsNumber
    });
    showLandmarkCalibration(calibration);
    status.textContent='已保存镜头标定。扫描时会显示估算距离。';
  }catch(error){status.textContent=error.message;}
})));
$('register-item').addEventListener('submit',action(event=>runHousehold(event.submitter,async()=>{
  const child=cid, photo=await compressedPhoto($('item-photo'));
  if(cid!==child)return;
  await householdRequest('add_item',{name:$('item-name').value,description:$('item-description').value,
    shared:$('item-shared').checked,photo});
  $('register-item').reset();await loadHousehold();notice('物品已登记。');
})));
$('register-point').addEventListener('submit',action(event=>runHousehold(event.submitter,async()=>{
  const tags=$('point-tags').value.trim();
  if(tags&&!/^\d+(?:[,，\s]+\d+)*$/.test(tags))throw Error('地标请按路线顺序填写数字编号。');
  await householdRequest('add_point',{name:$('point-name').value,tags:tags?tags.split(/[,，\s]+/).map(Number):[]});
  $('register-point').reset();await loadHousehold();notice('观察点已登记。');
})));
$('record-item').addEventListener('submit',action(event=>runHousehold(event.submitter,async()=>{
  const child=cid, photo=await compressedPhoto($('record-photo'));
  if(cid!==child)return;
  const {sighting}=await householdRequest('record',{name:$('record-name').value,point_id:$('record-point').value,
    location:$('record-location').value,photo});
  if(cid===child)showLocation({reply:'最后见到的位置已记录。',sighting});
})));
$('locate-item').addEventListener('submit',action(event=>runHousehold(event.submitter,async()=>{
  const child=cid;showLocation({reply:'正在核对当前画面和本机记录…'});
  const result=await householdRequest('locate',{name:$('locate-name').value,point_id:$('locate-point').value});
  if(cid===child)showLocation(result);
})));
$('locate-route').addEventListener('click',()=>{
  $('task-point').value=locatedPoint;
  updateRouteLandmarks();
  $('task-point').focus();
});
$('task-point').addEventListener('change',updateRouteLandmarks);
$('review-waypoint').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const child=cid, point=$('task-point').value, tag=$('route-next-tag').value;
  const status=$('room-result');
  $('route-events').hidden=true;
  status.textContent='正在核对地标和前方画面…';
  try{
    const result=await householdRequest('review_waypoint',{point_id:point,tag_id:Number(tag)});
    if(cid!==child||$('task-point').value!==point||$('route-next-tag').value!==tag)return;
    const landmark=result.landmark, visual=result.visual;
    const distance=landmark?.distance_m==null?'':`镜头距离约 ${landmark.distance_m.toFixed(2)} 米`;
    const bearing=landmark?.bearing_deg==null?'':`镜头偏角 ${landmark.bearing_deg}°`;
    const evidence=visual?.evidence??(result.model==='unavailable'?'视觉复核暂不可用':'');
    status.textContent=[result.reason,distance,bearing,evidence].filter(Boolean).join('。');
  }catch(error){
    if(cid===child&&$('task-point').value===point&&$('route-next-tag').value===tag)status.textContent=error.message;
  }
}).finally(updateRouteLandmarks)));
$('observe-room').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const child=cid;
  $('route-events').hidden=true;
  $('room-result').textContent='正在比较连续画面…';
  try{
    const result=await householdRequest('observe',{point_id:$('task-point').value});
    if(cid===child)$('room-result').textContent=result.reply;
  }catch(error){if(cid===child)$('room-result').textContent=error.message;}
})));
$('replay-route').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const child=cid;
  $('route-events').hidden=true;
  $('room-result').textContent='';
  const report=await householdRequest('replay',{point_id:$('task-point').value,scenario:$('route-scenario').value,message:$('route-message').value.trim()});
  if(cid!==child)return;
  $('room-result').textContent=`路线演练 · ${report.destination} · ${report.arrived?'确认到达并停稳':'中止'}`;
  $('route-events').replaceChildren(...report.events.map(event=>{
    const li=document.createElement('li');li.textContent=event.reason;return li;
  }));
  if(report.announcement){const cue=document.createElement('li');cue.textContent=`模拟到达后说「${report.announcement}」`;$('route-events').append(cue);}
  $('route-events').hidden=false;
})));
$('confirm-announcement').addEventListener('click',action(event=>runHousehold(event.currentTarget,async()=>{
  const point=$('task-point').value, child=cid;
  const message=$('route-message').value.trim();
  $('room-result').textContent='正在核对目标地标、距离和停稳状态…';
  const result=await householdRequest('confirm_announcement',{point_id:point,message});
  if(cid!==child||$('task-point').value!==point||$('route-message').value.trim()!==message)return;
  $('room-result').textContent=`已核对${result.destination}附近和停稳状态，并向 Beni 扬声器发送「${result.announcement}」。`;
})));

$('memory-form').addEventListener('submit',action(async()=>{
  const owner=memoryOwner();
  await api('/memory/'+owner,{kind:$('memory-kind').value,text:$('memory-text').value});
  if(memoryOwner()===owner)$('memory-text').value='';
  await memories();
  notice(owner==='family'?'已添加家庭记忆。':'已添加个人记忆。');
}));
$('todo-form').addEventListener('submit',action(async()=>{
  const revision=memberRevision, text=$('todo-text').value, due=$('todo-due').value;
  if(!text.trim())return;
  await api('/todo/'+cid,{text,due:due?new Date(due).toISOString():''});
  if(revision!==memberRevision)return;
  if(text===$('todo-text').value&&due===$('todo-due').value)$('todo-text').value=$('todo-due').value='';
  await memories();
}));
$('pair').addEventListener('click',action(async()=>{
  const {code}=await api('/pairing',{});$('pair-code').textContent=code;notice('请在小方机输入配对码，三分钟内有效。');
  setTimeout(()=>{if($('pair-code').textContent===code)$('pair-code').textContent='已过期';},180000);
}));
async function clients(){
  const value=await api('/clients');$('paired-clients').replaceChildren();
  const recipients=$('hunt-recipient'), chosen=recipients.value;
  recipients.replaceChildren(new Option('仅在 Mac 和机身使用',''));
  for(const cid of value.clients){
    recipients.add(new Option('同步到小方机 · '+cid.slice(-6),cid,false,cid===chosen));
    const row=document.createElement('div');row.className='memory';
    row.append(document.createTextNode('已配对小方机 · '+cid.slice(-6)));
    const button=document.createElement('button');button.className='text-button';button.textContent='解除配对';
    button.addEventListener('click',action(async()=>{await api('/clients',{client_id:cid});await clients();notice('已解除这台小方机的配对。');}));row.append(button);$('paired-clients').append(row);
  }
}
$('refresh-clients').addEventListener('click',action(clients));
let initialized=false;
async function startFamilyTools() {
  if (!familyViewOpen() || initialized) return;
  initialized=true;
  try {
    await refresh();await loadChildren();await memories();await clients();
  } catch(error) {
    initialized=false;
    notice(error.message);
  }
}
const viewChanges=new MutationObserver(()=>{
  void startFamilyTools();
  recordsFromLocation();
});
for (const view of [aiView,albumView]) viewChanges.observe(view,{attributes:true,attributeFilter:['hidden']});
window.addEventListener('hashchange',tabFromLocation);
window.addEventListener('hashchange',recordsFromLocation);
recordsFromLocation();
tabFromLocation();
void startFamilyTools();
setInterval(()=>{
  if (initialized && (familyViewOpen() || state?.autophoto?.active)) refresh().catch(()=>{});
},2000);
setInterval(()=>{if(!albumView.hidden&&!document.hidden&&(recordView==='log'||recordPending||state?.feed?.director||state?.autophoto?.active))void gallery();},3000);

async function refreshHomeCapabilities(){
  if(document.hidden || $('console-view').hidden || refreshHomeCapabilities.pending)return;
  refreshHomeCapabilities.pending=true;
  try{
    const state=await api('/capabilities');
    const recent=(age,seconds)=>Number.isFinite(age)&&age<=seconds;
    $('cap-hear').textContent=state.active?(recent(state.mic_age_s,2)?'正在收音':'等待音频帧'):'收音未开';
    $('cap-speak').textContent=state.active&&recent(state.output_age_s,.5)?'正在发送音频':
      recent(state.output_age_s,10)?'最近已发送音频':'等待播报';
    $('home-task').textContent=state.task||'';
    $('home-task').hidden=!state.task;
  }catch{
    $('cap-hear').textContent=$('cap-speak').textContent='家庭服务未响应';
    $('home-task').hidden=true;
  }finally{refreshHomeCapabilities.pending=false;}
}
void refreshHomeCapabilities();
setInterval(refreshHomeCapabilities,1500);
