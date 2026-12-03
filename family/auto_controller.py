"""Execute the autonomous photographer policy through the existing guarded SDK bridge.

No automatic start, no model tool execution, and no device contact until a
parent starts a physically calibrated session. Low limits must already have
been established and verified during calibration; this code never raises them.
"""
import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, replace
import json
import math
import time
import uuid

from workflows import check_workflow
from brain import near_static_pair, scene_signal
from follow_vision import KeepsakeCandidate, keepsake_candidate
from perception import empty_view
from photographer import (CAMERA_MOVE_MAX_AGE, CAPTURE_FILES, SCENE_MAX_AGE, Calibration,
                          Decision, ImageYawComposition, ShotPolicy, best_face_frame, best_family_frame, confirmed_group,
                          framing_error, framing_hint, quick_moment, spotlight_regions, spotlight_target, valid_boxes,
                          yaw_candidate)
from scene import SCENE_CHANGE_LIMIT, SceneReading, ZONES, scene_distance

VOICE_CUES = {'look': '看一下我的镜头，好吗？', 'show_work': '可以把你们的作品给镜头看看吗？'}
FOLLOW_GROUP_GAP = 8
FOLLOW_CAPTURE_GAP = 30
SURVEY_YAW = (.28, -.28, -.28)


@dataclass(frozen=True)
class ScenePlan:
    result: dict
    frame: tuple
    recent: list
    reframe: bool


@dataclass(frozen=True)
class GuidedShot:
    candidate: KeepsakeCandidate
    start: float
    end: float
    frames: list

    @property
    def priority(self):
        candidate = self.candidate
        return candidate.local_motion, candidate.photo is not None, candidate.people

    @property
    def has_video_window(self):
        return len(self.frames) >= 8 and self.frames[-1][0]-self.frames[0][0] >= 1


class AutoPhotographer:
    def __init__(self,hub):
        self.hub=hub
        self.policy=ShotPolicy(Calibration())
        self.active=False;self.starting=False
        self.owner='';self.lease='';self.sequence=0
        self.latest_people=None;self.last_decision=None
        self.recent_people = deque(maxlen=64)
        self.control_task=None;self.effect_task=None;self.limit_task=None
        self.limits_at=0.;self.limits_ok=False;self.until=0.;self.error=''
        self.mode = None
        self.strategy = 'scene'
        self.fast_group = None
        self.operator_revision = 0
        self.connection = None
        self.opened_preview = False
        self.started_at = 0.
        self.lifecycle = asyncio.Lock()
        self.scene = None
        self.last_shot = self.last_prompt = -float('inf')
        self.allow_cues = False
        self.cue_mode = 'off'
        self.cue_note = ''
        self.shot_note = ''
        self.native_clip_enabled = False
        self.native_task = None
        self.native_stop = None
        self.native_note = ''
        self.yaw_steps = []
        self.yaw_moment = None
        self.follow_since = 0.
        self.follow_moment_id = None
        self.follow_stop_confirmed = None
        self.follow_cancel_requested = False
        self.follow_input = None
        self.follow_composition = {"distance": 2., "angle": 0, "parallel": False}
        self.spotlight_assist = True
        self.pitch_v2 = False
        self.follow_people = 0
        self.follow_saved = 0
        self.follow_cutoff = None
        self.survey = False
        self.scene_task = None
        self.context_task = None
        self.guided_pending = None
        self.guided_seen = None
        self.context_next = 0.
        self.context_visible_at = 0.
        self.context_activity = None
        self.context_photo = None
        self.risk = None
        self.risk_voice = False
        self.warning_times = {}
        self.near_since = None
        self.survey_sample = None
        self.survey_saved_signature = None
        self.last_saved = None

    def calibration(self):
        path=self.hub.root/'calibration.json'
        if not path.is_file():return Calibration()
        return Calibration(**json.loads(path.read_text()))

    def status(self):
        try:self.calibration().check();ready=True
        except Exception:ready=False
        return {'active':self.active,'starting':self.starting,'calibrated':ready,'mode':self.mode,
            'phase':self.last_decision.phase if self.active and self.last_decision else 'observe' if self.active else 'off',
            'reason':self.last_decision.reason if self.last_decision else '',
            'error':self.error,'native_note':self.native_note,'cue_mode':self.cue_mode,'cue_note':self.cue_note,
            'shot_note':self.shot_note,
            'native_busy':self.native_task is not None,
            'guided_saving':self.strategy == 'guided' and self.context_task is not None,
            'automatic_body_range_m':.20,'free_room_navigation':False,
            'framing_hint': framing_hint(self.subject(time.monotonic())) if self.active else '',
            'strategy': self.strategy, 'yaw_steps': self.yaw_steps, 'yaw_moment': self.yaw_moment,
            'saved_moment': self.last_saved, 'follow_input': self.follow_input,
             'follow_composition': self.follow_composition, 'spotlight_assist': self.spotlight_assist,
            'pitch_v2': self.pitch_v2, 'follow_saved': self.follow_saved, 'follow_stop_confirmed': self.follow_stop_confirmed,
            'survey': self.survey, 'risk': self.risk, 'risk_voice': self.risk_voice}

    def previous_people(self):
        return self.recent_people[-2] if len(self.recent_people) >= 2 else None

    def subject(self, now):
        return confirmed_group(now, self.latest_people, self.previous_people())

    async def device(self, action, **values):
        if action in ("arm", "arm_image_yaw", "spotlight_start", "follow_start"):
            values["operator_revision"] = self.operator_revision
        return await self.hub.bridge(action, owner=self.owner, connection=self.connection, **values)

    @staticmethod
    def stationary(state, *, balance_allowed=False):
        telemetry = state.get('groups', {}).get('Robot', {})
        robot = telemetry.get('data', {})
        if (not 0 <= time.time() - telemetry.get('received_at', 0) < 1
                or robot.get('robot_state') not in (0, 3) or robot.get('abnormal_flags', 0)):
            return False
        motion = state.get('body_motion')
        if balance_allowed and robot.get('robot_state') == 3 and motion is not None:
            return motion.get('state') in ('still', 'balancing')
        return abs(robot.get('velocity', 999)) <= 1

    async def start(self, voice_cues=False, mode='mobile', native_clip=False, cue_mode=None, strategy='scene', survey=False,
                    follow_trial=False, require_preview=False, follow_composition=None, spotlight_assist=True,
                    pitch_v2=None, risk_voice=False):
        if type(spotlight_assist) is not bool or (pitch_v2 is not None and type(pitch_v2) is not bool):
            raise ValueError('自动摄影构图开关无效')
        if follow_composition is None:
            follow_composition = {"distance": 2., "angle": 0, "parallel": False}
        if not isinstance(follow_composition, dict) or follow_composition.keys() != {"distance", "angle", "parallel"}:
            raise ValueError('机身跟随构图参数无效')
        distance, angle, parallel = (follow_composition[key] for key in ("distance", "angle", "parallel"))
        if (type(distance) not in (int, float) or not 1.5 <= distance <= 3.
                or type(angle) is not int or not -45 <= angle <= 45 or type(parallel) is not bool):
            raise ValueError('本机跟随测试仅支持距离 1.5–3 米、角度 −45° 到 +45° 的整数')
        if mode not in ('fixed', 'capture_only', 'mobile', 'yaw', 'spotlight', 'follow'):
            raise ValueError('自动摄影模式无效')
        if (strategy not in ('fast', 'scene', 'guided', 'showcase')
                or (strategy == 'guided' and mode != 'spotlight')
                or (strategy == 'showcase' and mode != 'fixed')):
            raise ValueError('自动摄影挑选方式无效')
        if cue_mode is None:
            cue_mode = 'speech' if voice_cues else 'off'
        if cue_mode not in ('speech', 'off'):
            raise ValueError('拍摄提示方式无效')
        if mode == 'yaw' and (strategy != 'fast' or native_clip or cue_mode != 'off'):
            raise ValueError('仅云台构图使用快速留念和本机相册')
        if mode == 'capture_only' and (strategy != 'fast' or native_clip or cue_mode != 'off'):
            raise ValueError('随镜头留念使用静默的快速留念和本机相册')
        if mode == 'spotlight' and (strategy not in ('fast','guided') or native_clip):
            raise ValueError('孩子跟拍使用快速或智能留念和本机相册')
        if strategy == 'guided' and not self.hub.guided.model.is_dir():
            raise ValueError('缺少本机 YOLO26n Core ML 模型，无法启用智能留念')
        if mode == 'follow' and (follow_trial is not True or native_clip):
            raise ValueError('首次机身跟随需要确认成人旁站、拔线和实体遥控器可用，并使用本机相册')
        if survey and mode != 'spotlight':
            raise ValueError('自主寻拍需要使用云台跟拍模式')
        calibration = self.calibration() if mode == 'mobile' else None
        if calibration:
            calibration.check()  # Before any attempt to access the SDK bridge.
        async with self.lifecycle:
            check_workflow(self.hub, "autophoto")
            if self.active:
                raise ValueError('请先结束当前自动摄影')
            if self.context_task is not None:
                raise ValueError('上一段留念正在本机选片')
            if self.native_task:
                raise ValueError('Beni 相机正在确认上一段原片的录像状态')
            self.starting = True
            self.error = ''
            self.follow_stop_confirmed = None
            self.follow_cancel_requested = False
            self.owner = 'auto:' + uuid.uuid4().hex
            try:
                state = await self.hub.bridge('state')
                if not state.get('connected') or not state.get('connection'):
                    raise ValueError('请先在本页连接 Beni，再开启自动摄影')
                tracking_mode = mode in ('spotlight','follow')
                balance_allowed = mode in ('fixed', 'yaw') and strategy in ('fast', 'showcase')
                if tracking_mode:
                    robot = state.get('groups', {}).get('Robot', {})
                    if (not 0 <= time.time() - robot.get('received_at', 0) <= .75
                            or robot.get('data', {}).get('robot_state') not in ((0, 3) if survey else (3,))):
                        raise ValueError('请先让 Beni 起身，再开启跟拍')
                if (state.get('control', {}).get('armed') or state.get('control', {}).get('negotiating')
                        or state.get('spotlight', {}).get('active')
                        or (not tracking_mode and mode != 'capture_only'
                            and not self.stationary(state, balance_allowed=balance_allowed))):
                    raise ValueError('请先停用遥控，等 Beni 停稳')
                if mode == 'follow':
                    self.check_survey_posture(state)
                    if not self.stationary(state,balance_allowed=True):
                        raise ValueError('先等 Beni 原地站稳')
                self.connection = state['connection']
                self.operator_revision = state.get('control', {}).get('operator_revision', 0)
                self.survey = survey
                self.risk_voice = survey and risk_voice
                if survey:
                    self.check_survey_posture(state)
                    if robot['data']['robot_state'] == 0:
                        await self.stand_for_survey()
                if mode == 'yaw':
                    self.check_yaw_body(state)
                    if pitch_v2 and not state.get('gimbal', {}).get('pitch_v2'):
                        raise ValueError('当前 Beni 固件还未核实支持俯仰杆量 v2')
                self.pitch_v2 = (mode == 'yaw' and pitch_v2 is not False
                                 and state.get('gimbal', {}).get('pitch_v2') is True)
                self.spotlight_assist = spotlight_assist
                self.follow_composition = dict(follow_composition)
                if calibration:
                    groups = state.get('groups', {})
                    if groups.get('VersionRsp', {}).get('data', {}).get('firmware_version') != calibration.firmware:
                        raise ValueError('固件与标定记录不同，需要重新核验')
                    if groups['Robot']['data']['robot_state'] != 3 or groups.get('Scheduler', {}).get('data', {}).get('is_locked', 1):
                        raise ValueError('移动机位需要已起身并停稳的 Beni')
                    power = groups.get('Pmu', {}).get('data', {})
                    if power.get('power_bits', 3) & 3 or power.get('soc', 0) < 20:
                        raise ValueError('供电状态或电量不满足移动机位条件')
                    await self.check_limits(all_parameters=True)
                    if not self.limits_ok:
                        raise ValueError('设备限速尚未确认；先完成低速标定')
                    grant = await self.device('arm')
                    self.lease, self.sequence = grant['lease'], grant.get('next_sequence', 0)
                    await self.device('avoidance', lease=self.lease)
                state = await self.hub.bridge('state')
                if state.get('control', {}).get('operator_revision', 0) != self.operator_revision:
                    raise ValueError('人工遥控或急停已接管，请重新启动自动摄影')
                if state.get('connection') != self.connection or state.get('preview_pending'):
                    raise ValueError('连接或预览状态发生变化，请确认后再开启')
                if (require_preview or mode == 'capture_only') and not state.get('preview'):
                    raise ValueError('请先打开 Beni 的镜头预览，再开始拍摄')
                self.opened_preview = not state.get('preview')
                if self.opened_preview:
                    await self.device('preview', enabled=True)
                self.started_at = time.monotonic()
                self.until = self.started_at + (45 if mode == 'follow' else 35 if mode == 'yaw' else 900)
                self.mode = mode
                self.strategy, self.fast_group = strategy, None
                self.last_decision = self.latest_people = self.scene = None
                self.recent_people.clear()
                self.cue_mode = cue_mode
                self.allow_cues = cue_mode != 'off'
                self.cue_note = ''
                self.shot_note = ''
                self.yaw_steps = []
                self.yaw_moment = None
                self.follow_since = 0.
                self.follow_moment_id = None
                self.follow_input = None
                self.follow_people = self.follow_saved = 0
                self.follow_cutoff = None
                self.risk = self.near_since = None
                self.warning_times.clear()
                self.survey_sample = self.survey_saved_signature = self.last_saved = None
                self.context_next = self.context_visible_at = 0.
                self.context_activity = self.context_photo = None
                self.guided_pending = None
                self.guided_seen = None
                if tracking_mode or mode == 'capture_only' or strategy == 'showcase':
                    self.last_shot = -float('inf')
                self.native_clip_enabled = native_clip if mode == "fixed" else mode != "capture_only"
                self.native_note = ''
                self.hub.begin_auto_frames(self.until)
                if calibration:
                    self.policy = ShotPolicy(calibration)
                    self.policy.allow_cues = self.allow_cues
                    self.policy.start(self.started_at)
                self.active = True
                if activity := getattr(self.hub, "activity", None):
                    activity.record("capture", "auto_session", "automatic", "started",
                                    mode=mode, strategy=strategy, survey=survey, native_clip=native_clip)
                run = {'fixed': self.watch_passive_capture, 'capture_only': self.watch_passive_capture,
                       'mobile': self.loop, 'yaw': self.compose_yaw,
                       'spotlight': self.watch_spotlight, 'follow': self.watch_spotlight}
                self.control_task = asyncio.create_task(run[mode]())
                if calibration:
                    self.limit_task = asyncio.create_task(self.limit_loop())
            except (Exception, asyncio.CancelledError) as exc:
                self.error = str(exc)[:250]
                await self._stop()
                raise
            finally:
                self.starting = False

    async def check_limits(self,all_parameters=False):
        self.limits_ok=False
        values={}
        for pid in ((1,2,3,16,17,18) if all_parameters else (1,2)):
            result=await self.device('parameter_query',param_id=pid)
            value=result.get('param_value')
            if type(value) not in (int,float) or not math.isfinite(value):raise ValueError('设备没有返回有效运行参数')
            values[pid]=value
        self.limits_ok=0<values[1]<=.0801 and 0<values[2]<=30.001
        self.limits_at=time.monotonic()

    async def limit_loop(self):
        while self.active:
            await asyncio.sleep(1)
            try:await self.check_limits()
            except Exception:self.limits_ok=False

    async def loop(self):
        try:
            while self.active:
                started=time.monotonic()
                if started>self.until:self.error='本次十五分钟自动摄影已结束';break
                state=await self.hub.bridge('state');state['server_time']=time.time()
                if state.get('control',{}).get('owner')!=self.owner:raise ValueError('自动摄影的控制授权已撤销')
                state['speed_limit_ok']=self.limits_ok and started-self.limits_at<2
                self.check_feed(state, started)
                decision=self.policy.decide(time.monotonic(),state,self.latest_people,self.previous_people())
                self.last_decision=decision
                if decision.stop:self.error=decision.reason;break
                await self.device('input',lease=self.lease,sequence=self.sequence,
                    sent_at=time.time()*1000,axes=decision.axes)
                self.sequence+=1
                if decision.cue and not self.effect_task:
                    self.effect_task=asyncio.create_task(self.cue(decision.cue))
                elif decision.capture and not self.effect_task:
                    self.effect_task=asyncio.create_task(self.capture())
                await asyncio.sleep(max(0,.05-(time.monotonic()-started)))
        except asyncio.CancelledError:raise
        except Exception as exc:self.error=str(exc)[:250]
        finally:
            if self.active:asyncio.create_task(self.stop(emergency=True, owner=self.owner))

    def check_feed(self, state, now):
        if state.get("control", {}).get("operator_revision", 0) != self.operator_revision:
            raise ValueError("人工遥控或急停已接管，自动摄影已结束")
        if not state.get('connected') or state.get('connection') != self.connection:
            raise ValueError('设备连接已结束')
        if now - self.started_at > 8 and (not state.get('preview') or now - self.hub.frame_at > 3):
            raise ValueError('收不到新鲜画面，自动摄影已结束')

    @staticmethod
    def check_yaw_body(state):
        groups = state.get('groups', {})
        now = time.time()
        robot = groups.get('Robot', {})
        scheduler = groups.get('Scheduler', {})
        tracking = groups.get('Tracking', {})
        body = state.get('body_motion') or {}
        if (any(not 0 <= now - packet.get('received_at', 0) <= .75 for packet in (robot, scheduler))
                or robot.get('data', {}).get('robot_state') != 3
                or scheduler.get('data', {}).get('is_locked') != 0
                or scheduler.get('data', {}).get('is_paused') != 0 or body.get('state') not in ('still', 'balancing')
                or not 0 <= now - tracking.get('received_at', 0) <= 2
                or tracking.get('data', {}).get('status') != 0):
            raise ValueError('仅云台构图需要 Beni 已站稳、未暂停且跟随空闲')

    async def check_yaw_state(self):
        state = await self.hub.bridge('state')
        self.check_feed(state, time.monotonic())
        self.check_yaw_body(state)
        control = state.get('control', {})
        if self.lease:
            if control.get('owner') != self.owner or not control.get('armed') or not state.get('preview'):
                raise ValueError('云台授权或预览已结束')
        elif control.get('armed'):
            raise ValueError('另一控制端正在使用 Beni')

    async def await_yaw_candidate(self, since, timeout):
        try:
            async with asyncio.timeout(timeout):
                while True:
                    await self.check_yaw_state()
                    candidate = yaw_candidate(time.monotonic(), self.recent_people, since)
                    if candidate:
                        return candidate
                    await asyncio.sleep(.08)
        except TimeoutError:
            raise ValueError('等待连续稳定的人物画面超时') from None

    async def compose_yaw(self):
        composition = ImageYawComposition()
        owner = self.owner
        since = self.started_at
        try:
            self.last_decision = Decision('observe', reason='检测人物位置，等待画面稳定')
            while True:
                result, frame, box = await self.await_yaw_candidate(since, 2.7 if composition.pulses else 10)
                offset, vertical = framing_error(box)
                step = {'x': round(offset, 4), 'y': round(vertical, 4), 'people': box['count']}
                self.yaw_steps.append(step)
                yaw = composition.next_pulse(box)
                pitch = composition.next_pitch(box) if self.pitch_v2 and not yaw else 0.
                if not yaw and not pitch:
                    break
                self.last_decision = Decision('compose', reason='小幅转动云台，等待新画面')
                if not self.lease:
                    options = {'pitch_v2': True} if self.pitch_v2 else {}
                    self.lease = (await self.device('arm_image_yaw', **options))['lease']
                options = {'pitch': pitch} if pitch else {}
                await self.device('pulse_image_yaw', lease=self.lease, yaw=yaw, **options)
                step.update(yaw=yaw, **options)
                since = time.monotonic() + .40
            if self.lease:
                await self.device('disarm', lease=self.lease)
                self.lease = ''
            self.last_decision = Decision('capture_pending', reason='人物已居中，正在保存照片和短片')
            result['reason'] = ('人物在水平和垂直中心附近稳定入镜' if self.pitch_v2
                                else '人物在水平中心附近连续稳定入镜')
            self.hub.last_analysis = result
            save = asyncio.create_task(self.hub.save_moment(result['title'], result['reason'], analyzed=frame,
                post_seconds=4, capture='both', window_start=since))
            self.effect_task = save
            while not save.done():
                await self.check_yaw_state()
                await asyncio.wait({save}, timeout=.15)
            self.yaw_moment = save.result()
            self.last_saved = self.yaw_moment
            if not (self.hub.root / 'moments' / self.yaw_moment / 'clip.mp4').is_file():
                raise ValueError('已保存照片，短片画面不足或编码失败')
            self.shot_note = '人物居中后已保存照片和短片'
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)[:250]
        finally:
            if self.active:
                # Let a concurrent stop finish its cancellation independently.
                asyncio.create_task(self.stop(owner=owner))

    async def watch_passive_capture(self):
        try:
            while self.active and time.monotonic() < self.until:
                state = await self.hub.bridge('state')
                self.check_feed(state, time.monotonic())
                if state.get('control', {}).get('armed'):
                    raise ValueError('检测到遥控接管，自动摄影已结束')
                if self.mode == 'fixed' and not self.stationary(state, balance_allowed=self.strategy in ('fast', 'showcase')):
                    raise ValueError('检测到设备移动，固定机位摄影已结束')
                await asyncio.sleep(.5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)[:250]
        finally:
            if self.active:
                asyncio.create_task(self.stop(owner=self.owner))

    def reported_targets(self, state, image_at):
        packet = state.get('groups', {}).get('TrackingTargets', {})
        data = packet.get('data', {})
        count = data.get('target_count', 0)
        age = time.time() - packet.get('received_at', 0)
        image_age = time.monotonic() - image_at
        return (data.get('targets', ())[:count]
                if 0 <= age <= .65 and abs(age - image_age) <= .45 and 1 <= count <= 5 else ())

    @staticmethod
    def check_survey_posture(state):
        groups = state.get('groups', {})
        scheduler = groups.get('Scheduler', {})
        power = groups.get('Pmu', {})
        tracking = groups.get('Tracking', {})
        now = time.time()
        flags = power.get('data', {}).get('power_bits')
        if (any(not 0 <= now - item.get('received_at', 0) <= timeout
                for item, timeout in ((scheduler,.75),(power,5),(tracking,2)))
                or scheduler.get('data', {}).get('is_paused') != 0
                or tracking.get('data', {}).get('status') != 0
                or type(flags) is not int or flags & 10 or power['data'].get('soc',0) < 20):
            raise ValueError('自主寻拍需要电量充足、充电线拔下、跟随空闲且设备未暂停')

    async def stand_for_survey(self):
        grant = await self.device('arm')
        self.lease = grant['lease']
        try:
            reply = await self.device('pose', pose='stand', lease=self.lease, await_confirmed=True)
            if reply.get('confirmed') is not True:
                raise ValueError('设备未确认起身')
            self.lease = ''
            self.check_survey_posture(await self.hub.bridge('state'))
        finally:
            await self.release_survey_control()

    async def release_survey_control(self):
        if self.lease:
            try:
                await self.device('disarm', lease=self.lease)
            except ValueError:
                state = await self.hub.bridge('state')
                if state.get('control', {}).get('armed') and state['control'].get('owner') == self.owner:
                    raise
            self.lease = ''

    async def survey_turn(self, value):
        grant = await self.device('arm_image_yaw')
        self.lease = grant['lease']
        try:
            await self.device('pulse_image_yaw', yaw=value, lease=self.lease)
            await asyncio.sleep(.25)
        finally:
            await self.release_survey_control()

    def warn(self, code, title, detail):
        now = time.time()
        if now - self.warning_times.get(code,0.) >= 25:
            self.warning_times[code] = now
            self.risk = {'id':uuid.uuid4().hex,'code':code,'title':title,'detail':detail,'at':now}
            if self.active and self.risk_voice:
                event, owner = self.risk, self.owner
                def current():
                    return (self.active and self.owner == owner and self.risk is event
                            and self.risk_voice and 0 <= time.time() - event["at"] < 8)
                self.hub.spawn(self.hub.speak(f"{title}。{detail}"[:250], owner, self.connection, still_current=current))


    def survey_telemetry(self, state, now):
        groups = state.get('groups', {})
        hms = groups.get('HmsSnapshot', {})
        faults = hms.get('data', {}).get('faults', ())
        if 0 <= time.time() - hms.get('received_at', 0) <= 20 and any(f.get('severity',0) >= 2 for f in faults):
            self.warn('fault','Beni 报告设备异常','请查看控制台里的设备故障状态。')
            return
        robot = groups.get('Robot', {})
        near = robot.get('data', {}).get('obstacle_dis')
        # This firmware can report zero throughout an unobstructed session.
        # A distance warning needs a sustained positive measurement.
        if 0 <= time.time() - robot.get('received_at', 0) <= .75 and type(near) is int and 1 <= near <= 35:
            if self.near_since is None:
                self.near_since = now
            elif now - self.near_since >= .8:
                self.warn('near','Beni 与附近物体距离较近',f'设备最近距离约 {near} 厘米，请留意周围。')
        else:
            self.near_since = None

    async def inspect_survey_frame(self, frame, empty):
        owner = self.owner
        try:
            people = min(self.recent_people, key=lambda item:abs(item['captured_at']-frame[0]), default=None)
            zones = set()
            if people and not people.get('error') and abs(people['captured_at']-frame[0]) <= .18:
                zones = {ZONES[min(2,int(3*(box['x']+box['w']/2)))] for box in spotlight_regions(people)}
            signal = await scene_signal(frame[1])
            now = time.monotonic()
            if self.survey_sample:
                sampled_at, was_empty, signature = self.survey_sample
                if empty == was_empty and now - sampled_at < 25 and scene_distance(signal.signature, signature) < SCENE_CHANGE_LIMIT:
                    return
            example = self.hub.store.matching_scene_example(signal.signature) if empty else None
            async with asyncio.timeout(12):
                result = await self.hub.brain.scene(frame[1], signal, example)
            if not await self.hub.frame_matches_scene(frame,signal) or not self.active or self.owner != owner:
                return
            if result['people'] and zones:
                result = {**result, 'people_zones':[zone for zone in ZONES if zone in zones]}
            self.survey_sample = (time.monotonic(), empty, signal.signature)
            self.hub.scene_context = SceneReading(result,frame[0],signal,self.connection)
            self.hub.journal.observe(frame,result)
            if warning := result['warning']:
                self.warn(warning['code'], warning['title'], warning['detail'])
            if empty and not result['people']:
                self.hub.scene_reviews.append({'id':uuid.uuid4().hex,'result':result,'frame':frame[1],
                                               'signature':signal.signature})
                if (result['capture'] == 'photo' and self.last_decision.phase == 'observe'
                        and (not self.survey_saved_signature or scene_distance(signal.signature,self.survey_saved_signature) >= 10)):
                    self.last_saved = await self.hub.save_moment(result['title'],result['composition'],
                                                                analyzed=frame,capture='photo')
                    self.survey_saved_signature = signal.signature
                    self.shot_note = '已保存一张空场照片'
            self.hub.scene_error = ''
        except (ValueError, RuntimeError, OSError, TimeoutError) as exc:
            self.hub.scene_error = "本机场景分析暂时不可用：" + (str(exc)[:100] or type(exc).__name__)
        finally:
            self.scene_task = None

    async def watch_spotlight(self):
        owner = self.owner
        moving_follow = self.mode == 'follow'
        tracking_action = 'follow' if moving_follow else 'spotlight'
        chosen = None
        chosen_at = 0.
        active_target = None
        last_visible = 0.
        last_visible_frame = 0.
        visible_since = None
        search_since = self.started_at
        survey_step = 0
        next_turn, next_review = self.started_at + 2.8, self.started_at + 2.
        self.last_decision = Decision('observe', reason='等待成人清楚入镜' if moving_follow else '等待孩子清楚入镜')
        try:
            while self.active and time.monotonic() < self.until:
                state = await self.hub.bridge('state')
                now = time.monotonic()
                if moving_follow and self.follow_cancel_requested:
                    break
                self.check_feed(state, now)
                if state.get('control', {}).get('armed'):
                    raise ValueError('遥控已接管，孩子跟拍结束')
                if self.survey:
                    self.survey_telemetry(state, now)
                people = self.latest_people or {}
                detected_at = people.get('captured_at', 0.)
                targets = self.reported_targets(state, detected_at if active_target is None else self.hub.frame_at)
                if active_target is not None:
                    targets = [t for t in targets if t.get('id', 0) == active_target]
                target = spotlight_target(now, people, targets,
                                          group_framing=self.survey and active_target is None)
                self.follow_input = {'targets': len(targets), 'people': len(people.get('boxes', ())),
                                     'faces': len(people.get('faces', ())), 'matched': target is not None}
                if self.survey and state.get('preview') and self.hub.frame and 0 <= now - self.hub.frame_at <= .6:
                    candidate_packet = state.get('groups', {}).get('TrackingTargets', {})
                    no_device_target = (0 <= time.time() - candidate_packet.get('received_at',0) <= .65
                                        and candidate_packet.get('data', {}).get('target_count',0) == 0)
                    empty = active_target is None and no_device_target and empty_view(self.recent_people, self.hub.frame_at)
                    if now >= next_review and not self.scene_task and not self.context_task and not self.hub.scene_query_active:
                        next_review = now + 5.
                        self.scene_task = asyncio.create_task(self.inspect_survey_frame((self.hub.frame_at,self.hub.frame),empty))
                    if (empty and now >= next_turn and survey_step < len(SURVEY_YAW)
                            and not self.scene_task and not self.hub.scene_query_active
                            and (state.get('body_motion') or {}).get('state') in ('still','balancing')
                            and not (self.risk and time.time() - self.risk['at'] < 8)):
                        value = SURVEY_YAW[survey_step]
                        try:
                            await self.survey_turn(value)
                        except ValueError:
                            survey_step = len(SURVEY_YAW)
                        else:
                            survey_step += 1
                        next_turn = time.monotonic() + 2.5
                if active_target is None:
                    if now - search_since > (24 if search_since == self.started_at else 30):
                        self.last_decision = Decision('off', reason='画面空闲，跟拍已结束')
                        break
                    if (state.get('preview') and target is not None and target == chosen
                            and chosen_at >= search_since and 0 < detected_at - chosen_at <= .75):
                        options = ({'composition': self.follow_composition} if moving_follow else
                                   {'assist': True} if self.spotlight_assist else {})
                        reply = await self.device(tracking_action+'_start', target=target, **options)
                        if reply.get('tracking') is False and reply.get('reason') == 'candidate_gone':
                            chosen, chosen_at = None, detected_at
                            await asyncio.sleep(.22)
                            continue
                        if reply.get('tracking') is not True or reply.get('target') != target:
                            raise ValueError('Beni 未确认锁定人物')
                        active_target = target
                        last_visible = self.follow_since = time.monotonic()
                        last_visible_frame = self.hub.frame_at
                        self.context_next = self.follow_since + .75
                        reason = ('Beni 机身正在跟随成人，Mac 正在选片' if moving_follow else
                                  'Beni 正在跟拍并理解家庭场景' if self.survey else 'Beni 正在跟拍，自动挑选照片和短片')
                        self.last_decision = Decision('tracking', reason=reason)
                    if detected_at != chosen_at:
                        chosen, chosen_at = target, detected_at
                else:
                    if not state.get('preview') or now - self.hub.frame_at > .8:
                        raise ValueError('实时画面中断，孩子跟拍已结束')
                    hold = await self.device(tracking_action+'_hold')
                    # After selection the device owns the ID. Local box detection
                    # can miss a turning, moving, or partly cropped person.
                    native_visible = hold.get('tracking') is True and len(targets) == 1 and targets[0].get('target_state', 0) != 2 and all(
                        type(targets[0].get(axis)) in (int, float) and .06 <= targets[0][axis] <= .94
                        for axis in ('center_pos_x','center_pos_y'))
                    if native_visible:
                        if visible_since is None:
                            visible_since = now
                        last_visible = now
                        self.context_visible_at = now
                        last_visible_frame = self.hub.frame_at
                    else:
                        visible_since = None
                        if hold.get('reason') == 'target_lost' or now - last_visible > (.65 if moving_follow else 2):
                            self.follow_since = 0.
                            if self.context_task and self.strategy != 'guided':
                                self.context_task.cancel()
                            if self.follow_cutoff and not self.follow_cutoff.done():
                                self.follow_cutoff.set_result(last_visible_frame)
                            if moving_follow:
                                self.last_decision = Decision('off', reason='成人离开画面，本次跟随结束')
                                break
                            await self.device('spotlight_stop')
                            active_target = chosen = None
                            search_since = time.monotonic()
                            self.last_decision = Decision('observe', reason='人物离开画面，等待重新入镜')
                    if visible_since is not None and now - visible_since >= .65 and not self.effect_task:
                        if self.strategy == 'guided':
                            self.schedule_guided_keepsake(now)
                        elif self.survey or (moving_follow and self.strategy == 'scene'):
                            self.schedule_family_context(now)
                        else:
                            self.follow_moment(now, local_match=target is not None)
                await asyncio.sleep(.22)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)[:250]
        finally:
            if self.active:
                asyncio.create_task(self.stop(owner=owner,preserve_guided=self.strategy=='guided'))

    def follow_moment(self, now, *, local_match):
        since_shot = now - self.last_shot
        if since_shot < FOLLOW_GROUP_GAP:
            return
        observations = [item for item in self.recent_people if item['captured_at'] >= self.follow_since]
        candidate = quick_moment(now, observations, self.fast_group) if local_match else None
        if candidate:
            result, frame, box = candidate
            if since_shot < FOLLOW_CAPTURE_GAP and result['people_count'] == self.follow_people:
                return
        elif not self.follow_moment_id and not self.fast_group:
            result, frame, box = ({'capture':'both','interesting':True,'people_count':1,
                'detector':'Beni Spotlight'}, (self.hub.frame_at, self.hub.frame), None)
        else:
            return
        reason = '双人连续同框' if result['people_count'] == 2 else '孩子连续清楚入镜'
        result.update(title='跟拍留念', reason=reason, cue='look' if self.allow_cues else 'none')
        pre_frames = [item for item in self.hub.frames if item[0] >= max(frame[0] - 4, self.follow_since)]
        if self.accept_scene(result, frame, pre_frames):
            self.fast_group = box
            self.follow_people = result['people_count']
            self.hub.last_analysis = result

    def schedule_guided_keepsake(self, now):
        if now-self.last_shot < FOLLOW_GROUP_GAP or (not self.context_task and now < self.context_next):
            return
        candidate = keepsake_candidate(self.recent_people,now,self.follow_since,
                                       photo_only=now-self.follow_since >= 5)
        if candidate is None:
            return
        shot = self.freeze_guided_shot(candidate)
        rank = candidate.event[0], shot.priority
        if self.guided_seen is not None and rank <= self.guided_seen:
            return
        self.guided_seen = rank
        if self.context_task:
            # Analyse at most one more window after a rejected result. Keep the
            # best frame set even if its preview frames expire during inference.
            if self.guided_pending is None or shot.priority > self.guided_pending.priority:
                self.guided_pending = shot
            return
        self.context_next = now + 2.
        self.context_task = asyncio.create_task(self.guided_keepsake(shot,self.owner))

    def freeze_guided_shot(self, candidate):
        event_at = candidate.event[0]
        start = max(self.follow_since,event_at-1.8)
        # Keep a bounded copy before inference; the camera session can end meanwhile.
        end = min(self.recent_people[-1]['captured_at'],event_at+.75)
        for observation in self.recent_people:
            at = observation['captured_at']
            if observation.get('motion',{}).get('kind') in ('camera','unknown'):
                if start <= at < event_at:
                    start = at
                elif event_at < at <= end:
                    end = at
                    break
        frames = [item for item in self.hub.frames if start <= item[0] <= end]
        shot = GuidedShot(candidate,start,end,frames)
        if candidate.local_motion and candidate.photo and shot.has_video_window and candidate.photo not in frames:
            stamps = {stamp for stamp, _ in frames}
            candidates = [item for item in self.recent_people if item['captured_at'] in stamps
                          and item.get('motion',{}).get('kind') in ('still','person')
                          and len(valid_boxes(item.get('faces', ()))) >= candidate.people]
            photo = best_family_frame(candidates,start,end,candidate.people)
            shot = replace(shot,candidate=replace(candidate,photo=photo))
        return shot

    async def guided_keepsake(self, shot, owner):
        try:
            for _ in range(2):
                if not shot or self.owner != owner or time.monotonic()-shot.candidate.event[0] > 12:
                    return
                candidate = shot.candidate
                async with asyncio.timeout(12):
                    result = await self.hub.brain.guided_keepsake(candidate)
                if self.owner != owner or time.monotonic()-candidate.event[0] > 18:
                    return
                if result['capture'] in ('video','both') and not shot.has_video_window:
                    result['capture'] = 'photo' if result['capture']=='both' else 'none'
                result['interesting'] = result['capture'] != 'none'
                self.hub.last_analysis = result
                if result['interesting']:
                    self.last_shot = time.monotonic()
                    cutoff = asyncio.get_running_loop().create_future()
                    cutoff.set_result(shot.end)
                    await self.archive_scene(result,candidate.event,shot.frames,preferred_photo=candidate.photo,
                                             window_start=shot.start,cutoff=cutoff)
                    return
                shot, self.guided_pending = self.guided_pending, None
        except (ValueError,RuntimeError,OSError,TimeoutError):
            if self.owner == owner:
                self.hub.last_analysis = {'capture':'none','reason':'本机留念判断暂时不可用，继续观察'}
        finally:
            self.guided_pending = None
            self.context_task = None

    def schedule_family_context(self, now):
        if (self.scene_task or self.context_task or now < self.context_next
                or now - self.last_shot < FOLLOW_GROUP_GAP):
            return
        recent = [frame for frame in self.hub.frames if frame[0] >= max(self.follow_since, now - 1.5)]
        if not recent or now - recent[-1][0] > .5:
            return
        frames = [recent[-1]]
        if recent[-1][0] - recent[0][0] >= .45:
            frames.insert(0,recent[0])
        self.context_next = now + 5.
        self.context_task = asyncio.create_task(self.family_context(frames,self.follow_since))

    def current_family_context(self, lock_time):
        return (self.active and self.follow_since == lock_time
                and 0 <= time.monotonic() - self.context_visible_at <= .75
                and 0 <= time.monotonic() - self.hub.frame_at <= .75)

    async def family_context(self, frames, lock_time):
        try:
            async with asyncio.timeout(10):
                result = await self.hub.brain.family_activity([jpeg for _,jpeg in frames])
            if not self.current_family_context(lock_time):
                return
            if not self.allow_cues or (self.risk and time.time() - self.risk['at'] < 8):
                result['cue'] = 'none'
            self.hub.last_analysis = result
            if result['activity'] not in ('unknown', 'passing'):
                self.hub.journal.observe(frames[-1], {**result, 'people': result['people_count'] > 0})
            if not result['interesting']:
                return
            frame = frames[result['best_frame_index']]
            now = time.monotonic()
            if now - frame[0] > 6:
                return
            same_activity = result['activity'] == self.context_activity and result['people_count'] == self.follow_people
            if same_activity:
                if now - self.last_shot < FOLLOW_CAPTURE_GAP:
                    return
                if not result['motion_observed'] and self.context_photo and await near_static_pair(self.context_photo,frame[1]):
                    return
            if not self.current_family_context(lock_time):
                return
            prior = [item for item in self.hub.frames if item[0] >= max(lock_time,frame[0]-4)]
            if self.accept_scene(result,frame,prior):
                self.context_activity = result['activity']
                self.context_photo = frame[1]
                self.follow_people = result['people_count']
        except (ValueError,RuntimeError,OSError,TimeoutError):
            if self.current_family_context(lock_time):
                self.hub.last_analysis = {'capture':'none','reason':'本机场景判断暂时不可用，继续观察'}
        finally:
            self.context_task = None

    def accept_scene(self, result, frame, recent):
        now = time.monotonic()
        if not self.active or not self.started_at <= frame[0] <= now < self.until:
            return
        if self.strategy == 'showcase' and result.get('activity') != 'show_work':
            return
        age = now - frame[0]
        if self.mode == 'mobile' and age <= SCENE_MAX_AGE and not self.effect_task:
            if not result['interesting']:
                self.scene = None
                self.policy.clear_scene()
                return
            if now < self.policy.next_capture:
                return
            reframe = result.get('reframe', result['capture'] == 'photo')
            self.scene = ScenePlan(result, frame, recent, reframe)
            self.policy.interesting(frame[0], result['capture'], result['people_count'], reframe=reframe)
            self.policy.scene_cue = result['cue'] if age <= 3 else 'none'
            self.policy.allow_cues = self.allow_cues and result['capture'] == 'photo'
            return True
        elif (self.mode in ('fixed', 'capture_only', 'spotlight','follow') and result['interesting'] and age <= 48 and not self.effect_task
                and now - self.last_shot >= (FOLLOW_GROUP_GAP if self.mode in ('spotlight','follow') else 30)):
            self.last_shot = now
            options = {}
            if self.mode in ('spotlight','follow'):
                self.follow_cutoff = asyncio.get_running_loop().create_future()
                options = {'window_start': self.follow_since, 'cutoff': self.follow_cutoff}
            elif self.mode == 'capture_only':
                options = {'preferred_photo': frame}
            self.effect_task = asyncio.create_task(self.archive_scene(result, frame, recent, **options))
            return True

    async def archive_scene(self, result, frame, recent, *, window_start=None, cutoff=None, preferred_photo=None):
        try:
            capture = result['capture']
            outputs = CAPTURE_FILES[capture]
            wants_photo, wants_video = 'photo.jpg' in outputs, 'clip.mp4' in outputs
            cue = VOICE_CUES.get(result['cue'])
            post_seconds = 4
            now = time.monotonic()
            people = self.latest_people
            people_visible = (people and 0 <= now - people['captured_at'] <= .5
                              and (valid_boxes(people.get('boxes', [])) or valid_boxes(people.get('faces', []))))
            expected = result.get('people_count', 1)
            first = frame[0] - .6 if window_start is None else max(frame[0] - .6, window_start)
            last = frame[0] + .6 if cutoff is None or not cutoff.done() else min(frame[0] + .6, cutoff.result())
            select_frame = best_family_frame if cutoff is not None else best_face_frame
            nearby = (preferred_photo or select_frame(self.recent_people, first, last, expected)) if wants_photo else None
            if nearby and cutoff is not None:
                self.shot_note = '从同一瞬间选择家人入镜更完整的照片'
            else:
                self.shot_note = '选取同一瞬间脸部更清楚的照片' if nearby else '保留模型选中的原始画面'
            original_frame = nearby or frame
            live_block = ''
            if now - frame[0] > 8:
                live_block = '发现的瞬间已过去'
            elif not people_visible or (cutoff is not None and cutoff.done()):
                live_block = '当前画面未确认有人'
            native = None
            if wants_video and self.native_clip_enabled and not self.native_task:
                if live_block:
                    self.native_note = '本轮仅保存本机片段 · ' + live_block
                else:
                    native = self.begin_native(self.owner, self.connection, post_seconds, cutoff=cutoff, lease=self.lease)
            if wants_photo and self.allow_cues and cue:
                if live_block:
                    self.cue_note = '本轮跳过拍摄提示 · ' + live_block
                elif now - self.last_prompt < 120:
                    self.cue_note = '本轮跳过拍摄提示 · 两分钟内已提醒过'
                elif await self.play_cue(cue):
                    cue_ended = time.monotonic()
                    await asyncio.sleep(2.2)
                    until = time.monotonic() if cutoff is None or not cutoff.done() else cutoff.result()
                    reaction = select_frame(self.recent_people, cue_ended+.2, until, expected)
                    if reaction:
                        original_frame = reaction
                        if wants_video and 'activity' in result:
                            # Keep the original action in the clip when the cue comes later.
                            post_seconds = min(8, max(post_seconds, reaction[0] - frame[0] + .35))
                        self.shot_note = '已从语音请求之后的画面重新选片'
                    else:
                        self.shot_note = '提示后未找到人数匹配的清晰脸部，保留原来的抓拍'
            if wants_video:
                mid = await self.hub.save_moment(result['title'], result['reason'], analyzed=frame,
                    pre_frames=recent, post_seconds=post_seconds, capture=capture,
                    photo_jpeg=original_frame[1] if wants_photo else None,
                    window_start=window_start, cutoff=cutoff)
            else:
                mid = await self.hub.save_moment(result['title'], result['reason'], analyzed=original_frame, capture=capture)
            if native:
                self.link_native(mid, native)
            if self.mode == 'capture_only':
                self.last_saved = mid
                if not (self.hub.root / 'moments' / mid / 'clip.mp4').is_file():
                    raise ValueError('已保存居中照片，短片画面不足或编码失败')
                self.shot_note = '人物居中后已保存照片和短片'
            elif cutoff is not None:
                self.follow_moment_id = mid
                self.last_saved = mid
                self.follow_saved += 1
                clip = (self.hub.root / 'moments' / mid / 'clip.mp4').is_file()
                detail = ('照片和短片' if wants_photo else '短片') if clip else '照片'
                self.shot_note = f'已保存 {self.follow_saved} 次留念 · 最近一次保存了{detail}'
            elif capture == 'video':
                self.shot_note = '已保存动作短片'
        except ValueError as exc:
            self.error = str(exc)[:250]
        except Exception as exc:
            self.error = '本轮自动留念未全部完成：' + type(exc).__name__
        finally:
            if cutoff is not None and self.follow_cutoff is cutoff:
                self.follow_cutoff = None
            self.effect_task = None

    def begin_native(self, owner, connection, duration, *, cutoff=None, lease=None):
        if self.native_task or not connection:
            return None
        self.native_stop = asyncio.Event()
        self.native_task = asyncio.create_task(self.save_native_clip(
            owner, connection, self.native_stop, duration, cutoff, lease))
        return self.native_task

    def link_native(self, mid, task):
        def completed(done):
            if not done.cancelled():
                self.hub.store.record_album_capture(mid, done.result() is True)
        task.add_done_callback(completed)

    async def save_native_clip(self, owner, connection, stop, duration, cutoff, lease):
        try:
            if stop.is_set():
                return
            self.native_note = '正在等待 Beni 确认原片起录'
            scope = {'lease':lease} if lease else {'capture_mode':'fixed'}
            start = await self.hub.bridge('record_start', owner=owner, connection=connection, album_hd=True, **scope)
            if start.get('confirmed') is not True:
                raise ValueError('未确认录像启动')
            self.native_note = 'Beni 正在录制原片'
            waiter = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait({waiter,cutoff} if cutoff is not None else {waiter},
                                   timeout=max(1,duration),return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
                await asyncio.gather(waiter,return_exceptions=True)
            finished = await self.hub.bridge('record_stop', owner=owner, connection=connection)
            if finished.get('confirmed') is not True:
                raise ValueError('未确认录像停止')
            self.native_note = 'Beni 已确认录像结束 · 原片需从设备导出'
            return True
        except Exception:
            self.native_clip_enabled = False
            self.native_note = '原片录像未获确认，本轮暂停机内录像。请查看 Beni 的录像状态。'
        finally:
            self.native_task = None
            self.native_stop = None

    async def play_cue(self, text):
        self.last_prompt = time.monotonic()
        try:
            reply = await self.hub.speak(text, self.owner, connection=self.connection)
            if not reply:
                return False
            closure = '已确认结束通话' if reply['stop_confirmed'] else '未确认结束通话'
            self.cue_note = f"已发送 {reply['frames_sent']} 帧中文语音 · {closure}"
            return reply['stop_confirmed']
        except Exception:
            self.cue_note = '未完成拍摄提示'
            return False

    async def cue(self,text):
        try:
            if self.active:await self.play_cue(text)
        finally:
            self.policy.cue_finished(time.monotonic());self.effect_task=None

    async def capture(self):
        started_recording=False;success=False;attempted_stop=False
        recording_attempted=False;photo_requested=False;terminate=False
        try:
            plan = self.scene
            if not self.active or plan is None:
                return
            scene = plan.result
            capture = scene['capture']
            outputs = CAPTURE_FILES[capture]
            wants_photo, wants_video = 'photo.jpg' in outputs, 'clip.mp4' in outputs
            state=await self.hub.bridge('state');camera=state.get('groups',{}).get('Camera',{}).get('data',{})
            age = time.monotonic() - plan.frame[0]
            max_age = CAMERA_MOVE_MAX_AGE if wants_video else SCENE_MAX_AGE
            if not self.active or not 0 <= age <= max_age or not self.stationary(state):
                return
            box = self.subject(time.monotonic())
            in_frame = (box and box['count'] >= min(scene['people_count'],2)
                        and max(map(abs, framing_error(box))) <= .15)
            frame = plan.frame
            if plan.reframe:
                if not in_frame or 'jpeg' not in self.latest_people:
                    return
                frame = (self.latest_people['captured_at'], self.latest_people['jpeg'])
            if (wants_video and in_frame and age <= 4 and camera.get('record_response_version')==2
                    and camera.get('rec_state',0)==0 and camera.get('recording_state',0)==0):
                recording_attempted=True
                try:
                    response = await self.device('record_start',lease=self.lease,album_hd=True)
                    started_recording = response.get('confirmed') is True
                    if not started_recording:
                        raise ValueError('机身起录未确认')
                except (ValueError,RuntimeError,TimeoutError):
                    terminate=True
                    self.native_note='机身起录未确认，保留预览短片'
            if wants_photo and not wants_video:
                photo=await self.device('photo',lease=self.lease)
                photo_requested=photo.get('requested') is True
            # A native photo request is not claimed as a downloaded/saved original.
            mid=await self.hub.save_moment(scene['title'], scene['reason'], analyzed=frame,
                pre_frames=plan.recent if wants_video else (), post_seconds=4 if wants_video else 0, capture=capture)
            success=bool(mid)
            if success and self.strategy == 'fast' and plan.reframe:
                self.fast_group = box
            self.shot_note = '已保存停稳并重新构图后的画面' if plan.reframe else '已保存动作发生时的画面'
            if started_recording:
                attempted_stop=True
                response=await asyncio.shield(self.device('record_stop'))
                if response.get('confirmed') is not True:
                    raise ValueError('机身停录未确认')
                if success:
                    self.hub.store.record_album_capture(mid,True)
        except Exception as exc:
            self.error='本轮拍摄未完全确认：'+type(exc).__name__
            if recording_attempted:
                terminate=True
                self.error='设备录像结果未确认，自动摄影停止；请查看设备录像状态，不自动重发或反向操作'
        finally:
            if started_recording and not attempted_stop:
                try:await asyncio.shield(self.device('record_stop'))
                except Exception:
                    terminate=True;self.error='设备录像关闭结果未确认，请查看设备状态'
            self.scene=None
            self.policy.capture_finished(time.monotonic(),success or photo_requested);self.effect_task=None
            if terminate and self.active:asyncio.create_task(self.stop(owner=self.owner))

    async def stop(self,emergency=False,owner=None,*,preserve_guided=False):
        async with self.lifecycle:
            if owner is None or owner == self.owner:
                await self._stop(emergency,preserve_guided=preserve_guided)

    async def _stop(self, emergency=False, *, preserve_guided=False):
        was_active = self.active
        self.active=False;self.policy.stop()
        if self.native_stop:
            self.native_stop.set()
        if was_active:
            self.hub.end_auto_frames()
        context = None if preserve_guided and self.strategy == 'guided' else self.context_task
        tasks=[task for task in (self.control_task,self.limit_task,self.effect_task,self.scene_task,context)
               if task and task is not asyncio.current_task()]
        for task in tasks:task.cancel()
        # Revoke motion BEFORE waiting for audio/recording cleanup.
        if self.lease:
            with suppress(Exception):
                await self.device('auto_halt' if emergency else 'disarm',lease=self.lease)
        if self.mode in ('spotlight','follow') and self.connection:
            try:
                result = await self.device('follow_stop' if self.mode == 'follow' else 'spotlight_stop')
                if self.mode == 'follow':
                    self.follow_stop_confirmed = result.get('stop_confirmed')
            except Exception as exc:
                if self.mode == 'follow':
                    self.follow_stop_confirmed = False
                    self.error = '机身跟随停车未确认，请用现场遥控器暂停'
                elif not self.error:
                    self.error = str(exc)[:250]
        self.lease=''
        await asyncio.gather(*tasks,return_exceptions=True)
        self.control_task=self.limit_task=self.effect_task=None
        if self.opened_preview:
            with suppress(Exception):await self.device('preview',enabled=False)
        if was_active and (activity := getattr(self.hub, "activity", None)):
            activity.record("capture", "auto_session", "automatic", "stopped",
                            mode=self.mode, emergency=emergency, follow_stop_confirmed=self.follow_stop_confirmed)
        self.opened_preview=False
        self.connection=self.mode=self.scene=self.latest_people=None
        self.recent_people.clear()
