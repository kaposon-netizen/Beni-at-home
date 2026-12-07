import assert from 'node:assert/strict';
import {test} from 'node:test';
import {inputAxes} from './static/keyboard.js';
import {harness} from './test_browser_harness.mjs';

test('opposed keys cancel and steering can combine with driving',()=>{
  assert.deepEqual(inputAxes(new Set(['KeyW','KeyS','KeyD'])),{forward:0,turn:1,yaw:0,pitch:0});
});
test('gamepad requires a fresh shoulder-button press and stops on release or disconnect',()=>{
  const h=harness();
  const hold={pressed:true};
  const pad={index:0,id:'test gamepad',mapping:'standard',connected:true,buttons:[{},{},{},{},hold],
    axes:[0,-1,.5,.1]};
  h.pads.push(pad);
  h.element('gamepad-select').value='0';
  h.element('gamepad-save').handlers.get('click')();
  const pulse=()=>h.intervals.find(t=>t.ms===50).fn();
  pulse();
  assert.equal(h.sent.at(-1).axes.forward,0);
  hold.pressed=false;
  pulse();
  hold.pressed=true;
  pulse();
  assert.equal(h.sent.at(-1).axes.forward,1);
  assert(h.sent.at(-1).axes.yaw>0);
  assert.equal(h.sent.at(-1).axes.pitch,0);
  h.key('keydown','KeyS');
  assert.equal(h.sent.at(-1).axes.forward,-1);
  h.key('keyup','KeyS');
  assert.equal(h.sent.at(-1).axes.forward,0);
  pulse();
  assert.equal(h.sent.at(-1).axes.forward,0);
  hold.pressed=false;
  pulse();
  assert.equal(h.sent.at(-1).axes.forward,0);
  hold.pressed=true;
  pulse();
  pad.connected=false;
  h.windowEvents.get('gamepaddisconnected')({gamepad:pad});
  assert.equal(h.sent.at(-1).axes.forward,0);
});
test('keyup immediately sends neutral instead of keeping forward motion',()=>{
  const h=harness();h.key('keydown','KeyW');
  assert.equal(h.sent.at(-1).axes.forward,1);
  h.key('keyup','KeyW');assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:0,pitch:0});
});
test('blur clears keys and revokes control; heartbeat cannot resume old input',()=>{
  const h=harness();h.key('keydown','KeyW');h.windowEvents.get('blur')();
  assert.equal(h.sent.at(-2).axes.forward,0);
  assert.equal(h.sent.at(-1).reason,'页面失去焦点，遥控已停用');
  assert.equal(h.sent.at(-1).type,'control_disarm');
  const count=h.sent.length;h.intervals.find(t=>t.ms===50).fn();
  assert.equal(h.sent.length,count);assert.equal(h.run('controlArmed'),false);
});
test('hidden page stops sending directional input',()=>{
  const h=harness();h.key('keydown','ArrowRight');h.document.hidden=true;
  h.documentEvents.get('visibilitychange')();
  assert.equal(h.sent.at(-2).axes.yaw,0);assert.equal(h.sent.at(-1).type,'control_disarm');
  assert.equal(h.sent.at(-1).reason,'页面已隐藏，遥控已停用');
});
test('editing a text field cannot trigger driving',()=>{
  const h=harness();h.key('keydown','KeyW',{target:{closest:()=>({})}});
  assert.equal(h.sent.length,0);
});
test('disabled remote ignores keys and never arms from a keypress',()=>{
  const h=harness();h.run('controlArmed=false');h.key('keydown','KeyW');h.key('keydown','KeyR');
  assert.equal(h.sent.length,0);
});
test('pose hotkey ignores auto-repeat and sends exactly one pose request',()=>{
  const h=harness();h.run(`groups.Robot.data.robot_state=0;groups.Scheduler.data.is_locked=1;renderControl();`);
  h.key('keydown','KeyR',{repeat:true});assert.equal(h.sent.length,0);
  h.key('keydown','KeyR');h.key('keydown','KeyR',{repeat:true});
  assert.equal(h.sent.filter(m=>m.type==='control_pose').length,1);
  assert.equal(h.sent.at(-1).action,'stand');
});
test('Space clears motion and sends pause without waiting for heartbeat',()=>{
  const h=harness();h.key('keydown','KeyW');h.key('keydown','Space');
  assert.equal(h.sent.at(-2).axes.forward,0);assert.equal(h.sent.at(-1).type,'control_halt');
  assert.equal(h.run('controlArmed'),false);
});
test('lost pointer capture releases virtual joystick',()=>{
  const h=harness(),button=h.element('drive-pad');
  button.getBoundingClientRect=()=>({left:0,top:0,width:100,height:100});
  button.handlers.get('pointerdown')({pointerId:1,button:0,clientX:50,clientY:20,preventDefault(){}});
  assert.equal(h.sent.at(-1).axes.forward,1);
  button.handlers.get('lostpointercapture')({pointerId:1});
  assert.equal(h.sent.at(-1).axes.forward,0);
});
test('the maneuver button waits for released axes and only sends one request',()=>{
  const h=harness(),flip=h.element('flip_right');
  h.key('keydown','KeyD');
  flip.handlers.get('click')();
  assert.equal(h.sent.at(-1).type,'control_input');
  h.key('keyup','KeyD');
  flip.handlers.get('click')();
  flip.handlers.get('click')();
  assert.equal(h.sent.filter(message=>message.type==='control_maneuver').length,1);
  assert.deepEqual(h.sent.at(-1),{type:'control_maneuver',lease:'test-lease',action:'flip_right'});
  assert.equal(h.element('drive-pad').disabled,true);
  h.key('keydown','Space');
  assert.equal(h.sent.at(-1).type,'control_halt');
});

test('gimbal knob shows effective input and returns to center on release',()=>{
  const h=harness(),pad=h.element('gimbal-pad'),knob=h.element('gimbal-knob');
  pad.getBoundingClientRect=()=>({left:0,top:0,width:100,height:100});
  pad.handlers.get('pointerdown')({pointerId:2,button:0,clientX:80,clientY:50,preventDefault(){}});
  assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:1,pitch:0});
  assert.equal(knob.style.translate,'98% 0%');
  pad.handlers.get('pointermove')({pointerId:2,clientX:50,clientY:20});
  assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:0,pitch:1});
  assert.equal(knob.style.translate,'0% -98%');
  pad.handlers.get('pointerup')({pointerId:2});
  assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:0,pitch:0});
  assert.equal(knob.style.translate,'0% 0%');
});

test('circular drive combines diagonal axes and returns to neutral',()=>{
  const h=harness(), pad=h.element('drive-pad');
  pad.getBoundingClientRect=()=>({left:0,top:0,width:100,height:100});
  const pointer=(type,x,y)=>pad.handlers.get(type)({
    button:0,pointerId:8,clientX:x,clientY:y,preventDefault(){},
  });
  pointer('pointerdown',27,27);
  assert.deepEqual(h.sent.at(-1).axes,{forward:1,turn:-1,yaw:0,pitch:0});
  pointer('pointermove',73,27);
  assert.deepEqual(h.sent.at(-1).axes,{forward:1,turn:1,yaw:0,pitch:0});
  pointer('pointermove',73,73);
  assert.deepEqual(h.sent.at(-1).axes,{forward:-1,turn:1,yaw:0,pitch:0});
  pointer('pointermove',27,73);
  assert.deepEqual(h.sent.at(-1).axes,{forward:-1,turn:-1,yaw:0,pitch:0});
  pointer('pointermove',50,50);
  assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:0,pitch:0});
  pointer('pointermove',27,27);
  pointer('pointercancel',27,27);
  assert.deepEqual(h.sent.at(-1).axes,{forward:0,turn:0,yaw:0,pitch:0});
  const packetCount=h.sent.length;
  pointer('pointermove',73,27);
  assert.equal(h.sent.length,packetCount);
});

test('maneuver panel honors current manual unplugged confirmation',()=>{
  const h=harness();
  h.run('groups.Pmu.data.power_bits=1;manualUnplugged=true;renderControl();');
  assert.equal(h.element('long_jump').disabled,true, 'a missing speed sample blocks the long jump');
  h.run('groups.Robot.data.velocity=0;renderControl();');
  for(const action of ['jump','long_jump','flip_forward','flip_back','flip_left','flip_right']){
    assert.equal(h.element(action).disabled,false);
  }
  h.run('manualUnplugged=false;renderControl();');
  assert.equal(h.element('jump').disabled,true);
  h.run('groups.Pmu.data.power_bits=0;groups.Robot.data.velocity=11;renderControl();');
  assert.equal(h.element('jump').disabled,false);
  assert.equal(h.element('long_jump').disabled,true);
  assert.match(h.element('long_jump').title,/0.10/);
  h.run("groups.HmsSnapshot={data:{faults:[{code:'0xF0010005'}]}};renderControl();");
  assert.equal(h.element('jump').disabled,true);
  assert.match(h.element('maneuver-status').textContent,/低电量告警/);
  h.run('groups.HmsSnapshot.data.faults=[];ready=false;renderControl();');
  assert.match(h.element('maneuver-status').textContent,/请先连接/);
});

test('navigation stand is available without arming manual drive and sends only once',()=>{
  const h=harness();
  h.run("stereo={};controlArmed=false;manualUnplugged=true;groups.Pmu.data.power_bits=1;groups.Robot.data={robot_state:0,velocity:0};groups.Scheduler.data.is_locked=1;");
  h.element('navigation-stereo').checked=true;
  h.run('renderControl()');
  assert.equal(h.element('control-arm').disabled,true);
  assert.equal(h.element('stand').disabled,false);
  h.element('stand').handlers.get('click')();
  h.element('stand').handlers.get('click')();
  assert.deepEqual(h.sent.map(m=>m.type),['navigation_stand']);
  h.key('keydown','Space');
  assert.equal(h.sent.at(-1).type,'control_halt');
  assert.equal(h.element('drive-pad').disabled,true);
  h.element('navigation-stereo').checked=false;
  h.run('navigationStandPending=false;renderControl()');
  assert.equal(h.element('stand').disabled,true);
});


test('desktop teaching is available after standing with live stereo',()=>{
  const h=harness();
  h.element('navigation-stereo').checked=true;
  h.run("stereo={canPreview:true};previewEnabled=true;controlArmed=false;groups.Robot.data.robot_state=3;renderControl();");
  assert.equal(h.element('control-arm').disabled,false);
  assert.equal(h.element('fold').disabled,true);
  h.element('control-arm').handlers.get('click')();
  assert.equal(h.sent.at(-1).type,'control_arm');
});

test('stereo recording shortcut preserves the current remote lease and sends no motion',()=>{
  const h=harness();
  h.element('navigation-stereo').checked=true;
  h.run('stereo={canPreview:true};');
  let toggles=0;
  const record=h.element('stereo-record');
  record.disabled=false;
  record.click=()=>{toggles++;};
  h.key('keydown','KeyT');
  h.key('keydown','KeyT',{repeat:true});
  assert.equal(toggles,1);
  assert.equal(h.run('controlArmed'),true);
  assert.equal(h.sent.length,0);
});
