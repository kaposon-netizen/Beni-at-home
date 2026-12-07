// Execute the actual page module with an in-memory DOM and WebSocket only.
import fs from 'node:fs';
import vm from 'node:vm';
import {AXIS_KEYS,ACTION_KEYS,joystickKeys,inputAxes,editableTarget,gamepadAxes} from './static/keyboard.js';
import {applyVideoLimits,videoExperiment,receiveRate} from './static/video-limits.js';
import {SDP} from './test_fixture_sdp.mjs';

export function harness() {
  const sent=[], intervals=[], timeouts=[], peers=[], pads=[], windowEvents=new Map(), documentEvents=new Map(), elements=new Map(), storage=new Map();
  let document, now=1000;
  function listen(map,type,fn) {
    const previous=map.get(type);
    map.set(type,previous?event=>{previous(event);fn(event);}:fn);
  }
  function element(id) {
    if(elements.has(id))return elements.get(id);
    const handlers=new Map(), classes=new Set();
    const el={id,disabled:false,textContent:'',children:[],dataset:{},style:{},hidden:false,
      classList:{add:name=>classes.add(name),remove:name=>classes.delete(name),contains:name=>classes.has(name),
        toggle(name,enabled){if(enabled??!classes.has(name))classes.add(name);else classes.delete(name);}},
      addEventListener:(type,fn)=>listen(handlers,type,fn), handlers,
      append(){}, prepend(){}, replaceChildren(...nodes){this.textContent=nodes.map(n=>n.textContent??'').join('');},
      closest(){return null;}, contains(target){return target===this||Boolean(target?.inPilot);},
      focus(){document.activeElement=this;}, setPointerCapture(){},
      pause(){this.paused=true;},play(){this.paused=false;return Promise.resolve();},
    };
    elements.set(id,el);return el;
  }
  const retentionFields=[];
  for(const name of ['album','logs','identity']){
    const field=element('data-retention-'+name);
    field.name=name;
    retentionFields.push(field);
    retentionFields[name]=field;
  }
  retentionFields.push(element('data-retention-submit'),element('data-cleanup'));
  element('data-retention-form').elements=retentionFields;
  const pilot=element('pilot');
  for(const id of ['control-arm','stand','fold','halt','drive-pad','gimbal-pad'])element(id).inPilot=true;
  const maneuvers=['jump','long_jump','flip_forward','flip_back','flip_left','flip_right'].map(maneuver=>
    Object.assign(element(maneuver),{dataset:{maneuver},inPilot:true}));
  element('home-map-canvas').getContext=()=>null;
  document={documentElement:{lang:'zh'},hidden:false,activeElement:pilot,hasFocus:()=>true,
    getElementById:element,createElement:()=>element(`generated-${elements.size}`),
    createTextNode:value=>({textContent:String(value)}),
    querySelectorAll:selector=>selector==='[data-maneuver]'?maneuvers:[],
    querySelector:()=>element('freshness'),
    addEventListener:(type,fn)=>listen(documentEvents,type,fn),
  };
  let wakeResponse;
  const wakeClaims=[];
  class FakeWebSocket {
    constructor(url){this.url=url;}
    static OPEN=1;
    readyState=1;
    send(message){sent.push(JSON.parse(message));}
    close(){this.readyState=3;}
  }
  const socket=new FakeWebSocket();
  class FakePeer {
    iceGatheringState='complete';
    constructor(options){this.options=options;peers.push(this);}
    addTransceiver(){return {setCodecPreferences(){}};}
    createDataChannel(){return {readyState:'connecting',close(){}};}
    async createOffer(){return {type:'offer',sdp:SDP};}
    async setLocalDescription(description){this.localDescription=description;this.originalDescription=description.sdp;}
    async setRemoteDescription(description){this.remoteDescription=description;}
    close(){this.closed=true;}
  }
  const context=vm.createContext({document,window:{addEventListener:(type,fn)=>listen(windowEvents,type,fn)},
    AXIS_KEYS,ACTION_KEYS,joystickKeys,inputAxes,editableTarget,gamepadAxes,recordingSocket:socket,
    navigator:{getGamepads:()=>pads},Option:function(text,value){this.textContent=text;this.value=value;},
    localStorage:{getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)},
    applyVideoLimits,videoExperiment,receiveRate,
    startFamilyFeed(){},
    initSDKTools(){return {render(){},reset(){},reply(){}};},
    WebSocket:FakeWebSocket,
    RTCPeerConnection:FakePeer,
    RTCRtpReceiver:{getCapabilities:()=>({codecs:[{mimeType:'video/H265',clockRate:90000}]})},
    performance:{now:()=>now},
    location:{host:'127.0.0.1:8765'},
    URLSearchParams, AbortController,
    setInterval:(fn,ms)=>{intervals.push({fn,ms});return intervals.length;},clearInterval(){},
    setTimeout:(fn,ms)=>{timeouts.push({fn,ms,cleared:false});return timeouts.length;},
    clearTimeout:id=>{if(timeouts[id-1])timeouts[id-1].cleared=true;},
    fetch:async (path,options)=>path==='/api/voice-sdk/claim'
      ?new Promise((resolve,reject)=>{
          wakeClaims.push(options.signal);
          wakeResponse=resolve;
          options.signal.addEventListener('abort',()=>reject(new Error('aborted')),{once:true});
        })
      :({json:async()=>({ip:'test',busy:false})}),console,
  });
  const source=fs.readFileSync(new URL('./static/app.js',import.meta.url),'utf8').replace(/^import .*?;\n/gm,'');
  vm.runInContext(source,context);
  vm.runInContext(`ready=true;ws=recordingSocket;controlArmed=controlWanted=true;controlLease='test-lease';canMove=true;
    groups={Robot:{data:{robot_state:3}},Scheduler:{data:{is_locked:0}},Pmu:{data:{soc:50,power_bits:0}}};
    renderControl();`,context);
  function key(type,code,extra={}) {
    const event={code,target:pilot,repeat:false,preventDefault(){},...extra};
    documentEvents.get(type)(event);return event;
  }
  async function deliver(message) {
    context.deliveredMessage=JSON.stringify(message);
    await vm.runInContext('ws.onmessage({data:deliveredMessage})',context);
  }
  return {sent,key,deliver,peers,pads,windowEvents,documentEvents,element,document,intervals,timeouts,context,wakeClaims,
    voiceWake:async ticket=>{
      wakeResponse({ok:true,status:200,json:async()=>({ticket})});
      await new Promise(resolve=>setImmediate(resolve));
    },
    advance:ms=>{now+=ms;},
    run:source=>vm.runInContext(source,context)};
}
