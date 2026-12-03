// Pure input mapping. Shared by browser UI and Node regression checks.
export const AXIS_KEYS = ['KeyW','KeyS','KeyA','KeyD','ArrowUp','ArrowDown','ArrowLeft','ArrowRight'];
export const ACTION_KEYS = ['KeyR','KeyF','Space','Escape'];
const DRIVE_SECTORS = [
  ['KeyD'], ['KeyS','KeyD'], ['KeyS'], ['KeyS','KeyA'],
  ['KeyA'], ['KeyW','KeyA'], ['KeyW'], ['KeyW','KeyD'],
];
const GIMBAL_SECTORS = [
  ['ArrowRight'], ['ArrowDown'], ['ArrowLeft'], ['ArrowUp'],
];
const NEUTRAL = [];

export function joystickKeys(x,y,kind) {
  const distance=Math.hypot(x,y);
  if (!Number.isFinite(distance) || distance<.22 || distance>1) return NEUTRAL;
  const sectors=kind==='drive'?DRIVE_SECTORS:GIMBAL_SECTORS;
  const index=Math.round(Math.atan2(y,x)*sectors.length/(2*Math.PI));
  return sectors[(index+sectors.length)%sectors.length];
}

export function inputAxes(keys) {
  return {
    forward: Number(keys.has('KeyW')) - Number(keys.has('KeyS')),
    turn: Number(keys.has('KeyD')) - Number(keys.has('KeyA')),
    yaw: Number(keys.has('ArrowRight')) - Number(keys.has('ArrowLeft')),
    pitch: Number(keys.has('ArrowUp')) - Number(keys.has('ArrowDown')),
  };
}
export function editableTarget(target) {
  return Boolean(target?.closest?.('input,textarea,select,[contenteditable="true"]'));
}

export function gamepadAxes(pad) {
  if (pad?.mapping !== 'standard' || !pad.connected || !pad.buttons[4]?.pressed) return inputAxes(new Set());
  const axis=(index,sign)=>{
    const value=pad.axes[index];
    return Number.isFinite(value)&&Math.abs(value)>.22
      ?sign*Math.sign(value)*Math.min(1,(Math.abs(value)-.22)/.78):0;
  };
  return {forward:axis(1,-1),turn:axis(0,1),yaw:axis(2,1),pitch:axis(3,-1)};
}
