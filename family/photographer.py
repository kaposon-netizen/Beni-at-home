"""Autonomous composition policy; pure decisions, no networking or model motor tools.

The first physical release is bounded: gimbal composition and tiny forward
viewpoint adjustments within a calibrated distance budget. No blind reverse,
unmapped room traversal, jumps, or flips. Calibration is required before start.
"""
from dataclasses import dataclass, field
import math


ZERO={"forward":0.,"turn":0.,"yaw":0.,"pitch":0.}
CAPTURE_FILES = {'none': (), 'photo': ('photo.jpg',), 'video': ('clip.mp4',),
                 'both': ('photo.jpg', 'clip.mp4')}
PHOTO_DECISION_BUDGET = .85  # From the preview capture timestamp, including transport and queueing.
SHOWCASE_VOTE_AGE = 5.0  # Recheck near-identical shots at least this often.
SUBJECT_MAX_AGE = .30
SCENE_MAX_AGE = 15.
CAMERA_MOVE_MAX_AGE = 8.
FRAMING_DEAD_ZONE = .08


@dataclass
class Calibration:
    verified: bool=False
    perception_verified: bool=False
    gimbal_verified: bool=False
    body_verified: bool=False
    yaw_image_sign: int=0
    pitch_image_sign: int=0
    forward_sign: int=0
    max_measured_speed_m_s: float=0
    firmware: str=""

    def check(self):
        if not all(value is True for value in (self.verified,self.perception_verified,self.gimbal_verified,self.body_verified)):
            raise ValueError("自动摄影需要先完成真机的取景、方向、低速与避障标定；当前不会连接或移动 Beni")
        if any(type(value) is not int or value not in (-1,1) for value in (self.yaw_image_sign,self.pitch_image_sign,self.forward_sign)):
            raise ValueError("标定缺少实际轴向")
        if not isinstance(self.firmware,str) or not self.firmware or type(self.max_measured_speed_m_s) not in (int,float) or not 0<self.max_measured_speed_m_s<=.08:
            raise ValueError("标定缺少固件记录或实测低速上限")


@dataclass
class Decision:
    phase: str
    axes: dict=field(default_factory=lambda:dict(ZERO))
    cue: str=""
    capture: bool=False
    reason: str=""
    stop: bool=False


def valid_boxes(boxes):
    selected=[]
    for box in boxes:
        if not isinstance(box,dict):
            continue
        values=[box.get(k) for k in ('x','y','w','h','confidence')]
        if not all(type(n) in (int,float) and math.isfinite(n) for n in values):
            continue
        x,y,w,h,c=values
        if c>=.65 and 0<=x<1 and 0<=y<1 and 0<w<=1 and 0<h<=1 and x+w<=1.01 and y+h<=1.01:
            selected.append(box)
    return selected


def group_box(boxes, faces=(), *, allow_faces=False):
    bodies, faces = valid_boxes(boxes), valid_boxes(faces)
    count = max(len(bodies), len(faces))
    if not count or count > 2 or (not bodies and not allow_faces):
        return None
    selected = bodies + faces
    left=min(b['x'] for b in selected);top=min(b['y'] for b in selected)
    right=max(b['x']+b['w'] for b in selected);bottom=max(b['y']+b['h'] for b in selected)
    return {'x':left,'y':top,'w':right-left,'h':bottom-top,'count':count,'body_count':len(bodies)}


def framing_error(box):
    return box['x'] + box['w']/2 - .5, box['y'] + box['h']/2 - .5


def group_change(first, second):
    return max(abs(first[key] - second[key]) for key in ('x', 'y', 'w', 'h'))


def confirmed_group(now, latest, previous, *, allow_faces=False):
    if not latest or not previous or latest.get('error') or previous.get('error'):
        return None
    if not 0 <= now - latest['captured_at'] <= SUBJECT_MAX_AGE:
        return None
    if not .08 <= latest['captured_at'] - previous['captured_at'] <= SUBJECT_MAX_AGE:
        return None
    box = group_box(latest.get('boxes', ()), latest.get('faces', ()), allow_faces=allow_faces)
    prior = group_box(previous.get('boxes', ()), previous.get('faces', ()), allow_faces=allow_faces)
    if not box or not prior or box['count'] != prior['count']:
        return None
    return box if group_change(box, prior) <= .10 else None


def spotlight_regions(observation):
    bodies = valid_boxes(observation.get('boxes', ()))
    regions = list(bodies)
    for face in valid_boxes(observation.get('faces', ())):
        x, y = face['x'] + face['w']/2, face['y'] + face['h']/2
        if any(b['x'] <= x <= b['x'] + b['w'] and b['y'] <= y <= b['y'] + b['h'] for b in bodies):
            continue
        left, right = max(0., x - face['w']), min(1., x + face['w'])
        bottom = min(1., face['y'] + min(.24, face['h'] * 2.5))
        regions.append({'x':left, 'y':face['y'], 'w':right-left, 'h':bottom-face['y']})
    return regions


def spotlight_target(now, latest, targets, *, group_framing=False):
    """Match a contemporaneous device target to a local person."""
    if not latest or latest.get('error') or not 0 <= now - latest['captured_at'] <= .45:
        return None
    current = spotlight_regions(latest)
    group = group_box(latest.get('boxes', ()), latest.get('faces', ())) if group_framing else None
    # The gimbal centres the selected person. Pick the anchor that leaves the
    # most room for the whole visible group after that horizontal shift.
    preferred_x = group['x'] + group['w']/2 if group and group['count'] == 2 else .5
    matches = []
    for target in targets:
        x, y = target.get('center_pos_x'), target.get('center_pos_y')
        target_id = target.get('id', 0)
        if (type(target_id) is not int or not 0 <= target_id < 255
                or target.get('target_state', 0) not in (0, 1)
                or not all(type(value) in (int, float) and 0 <= value <= 1 for value in (x, y))):
            continue
        inside = [b for b in current if b['x'] <= x <= b['x'] + b['w'] and b['y'] <= y <= b['y'] + b['h']]
        if len(inside) != 1:
            continue
        matches.append((abs(x - preferred_x), target_id, current.index(inside[0])))
    if not matches:
        return None
    matches.sort()
    _, selected, body_index = matches[0]
    if any(candidate == selected or body == body_index for _, candidate, body in matches[1:]):
        return None
    return selected


def showcase_view(jpeg):
    """Keep enough colour and local detail to distinguish two actions in the same room."""
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
    if image is None:
        raise ValueError('无法读取展示画面')
    height, width = image.shape[:2]
    scale = min(1., 192/max(width, height))
    return cv2.resize(image, (max(1, round(width*scale)), max(1, round(height*scale))), interpolation=cv2.INTER_AREA)


def same_showcase_view(reference, current):
    """Only carry a vote across near-identical pixels, allowing minor camera translation."""
    import cv2
    import numpy as np

    if reference.shape != current.shape or min(current.shape[:2]) < 24:
        return False
    if np.array_equal(reference, current):
        return True
    height, width = current.shape[:2]
    gray_ref = cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray_cur = cv2.cvtColor(current, cv2.COLOR_BGR2GRAY).astype(np.float32)
    (dx, dy), strength = cv2.phaseCorrelate(gray_ref, gray_cur)
    if strength < .65 or abs(dx) > width*.045 or abs(dy) > height*.045:
        return False
    aligned = cv2.warpAffine(reference, np.float32([[1,0,dx],[0,1,dy]]), (width,height),
                             borderMode=cv2.BORDER_REPLICATE)
    # Smooth resampling edges before differencing and compare the actual overlap.
    pad_x, pad_y = math.ceil(abs(dx)) + 1, math.ceil(abs(dy)) + 1
    aligned = cv2.GaussianBlur(aligned, (5,5), .9)
    current = cv2.GaussianBlur(current, (5,5), .9)
    change = cv2.absdiff(aligned, current)[pad_y:-pad_y, pad_x:-pad_x].max(axis=2).astype(np.float32)
    # Check a sliding local window as well as the whole shot. A changed hand or
    # object must invalidate a vote even if all of the background still matches.
    local = cv2.blur((change > 24).astype(np.float32), (9,9))
    return change.mean() < 6 and local.max() < .32


def local_photo_decision(observation, previous=None, *, centered=False, baseline=None, keep_clip=False):
    """Judge the supplied JPEG using subject placement, exposure and edge detail."""
    faces = valid_boxes(observation.get('faces', ()))
    bodies = valid_boxes(observation.get('boxes', ()))
    regions = faces or bodies
    count = max(len(faces), len(bodies))
    result = dict(capture='none', interesting=False, people_count=count, motion_observed=False,
                  title='', reason='画面未检出清楚的人物', cue='none', reframe=False,
                  detector=observation.get('source', 'macOS Vision'))
    if not regions:
        return result, None
    left = min(r['x'] for r in regions)
    right = max(r['x'] + r['w'] for r in regions)
    top = min(r['y'] for r in regions)
    bottom = max(r['y'] + r['h'] for r in regions)
    group = dict(x=left, y=top, w=right-left, h=bottom-top, count=count)
    if centered and abs(framing_error(group)[0]) > YAW_CENTER:
        result['reason'] = '人物尚未居中'
        return result, group
    if (left < .01 or right > .99 or top < .01
            or min(r['h'] for r in regions) < (.045 if faces else .16)):
        result['reason'] = '人物过小或构图被裁切'
        return result, group
    if baseline and baseline['count'] == count and group_change(baseline, group) < .14:
        result['reason'] = '已保留相同构图'
        return result, group
    if not faces and not confirmed_group(observation['captured_at'], observation, previous):
        result['reason'] = '仅见人体，等待相邻帧确认'
        return result, group

    import cv2
    import numpy as np
    image = cv2.imdecode(np.frombuffer(observation['jpeg'], dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError('无法读取候选照片')
    h, w = image.shape
    target = observation.get('showcase_region')
    if target and len(target) == 4:
        x,y,tw,th = target
        patch = image[max(0,int(y*h)):min(h,int((y+th)*h)),max(0,int(x*w)):min(w,int((x+tw)*w))]
        if min(patch.shape) >= 8 and np.percentile(patch,95)-np.percentile(patch,5) < 5:
            # Nothing identifiable is visible between the pointing and supporting
            # hands. A full-frame language model can infer an item from the pose.
            result['showcase_evidence'] = 'unresolved_target'
    for r in regions:
        roi = image[int(r['y']*h):int((r['y']+r['h'])*h), int(r['x']*w):int((r['x']+r['w'])*w)]
        if roi.size == 0:
            return result, group
        sample = cv2.resize(roi, (64, 64), interpolation=cv2.INTER_AREA)
        if not 18 < sample.mean() < 238 or cv2.Laplacian(sample, cv2.CV_32F).var() < 18:
            result['reason'] = '人物区域曝光或清晰度不足'
            return result, group
    motion = observation.get('motion', {}).get('kind') == 'person'
    result.update(capture='both' if keep_clip or motion else 'photo', interesting=True,
                  title='家庭留念', reason='人物清楚入镜，构图与曝光合适',
                  motion_observed=motion, reframe=bool(bodies) and not motion)
    return result, group


def quick_moment(now, observations, baseline, *, centered=False):
    """Find stable arrivals or changes in a group using only local geometry."""
    if len(observations) < 2:
        return None
    latest, previous = observations[-1], observations[-2]
    box = confirmed_group(now, latest, previous, allow_faces=True)
    if not box:
        return None
    end = latest['captured_at']
    window = [item for item in observations if end - 1.3 <= item['captured_at'] <= end]
    if len(window) < 4 or end-window[0]['captured_at'] < .65:
        return None
    if any(after['captured_at']-before['captured_at'] > SUBJECT_MAX_AGE for before,after in zip(window,window[1:])):
        return None
    groups = [group_box(item.get('boxes', ()), item.get('faces', ()), allow_faces=True) for item in window]
    if any(item.get('error') or not group or group['count'] != box['count'] for item,group in zip(window,groups)):
        return None
    if centered and any(abs(framing_error(group)[0]) > YAW_CENTER for group in groups):
        return None
    if baseline and baseline['count'] == box['count'] and group_change(baseline,box) < .14:
        return None
    changed = group_change(groups[0],box) >= .14
    frame = best_face_frame(window, end-.6, end, box['count']) or (end, latest['jpeg'])
    result = {'capture': 'both', 'interesting': True, 'cue': 'none', 'people_count': box['count'],
              'motion_observed': changed, 'title': '玩耍片段' if changed else '自然留念',
              'reason': '人物位置明显变化' if changed else '人物连续入镜',
              'detector': 'macOS Vision', 'reframe': not changed and box['body_count'] > 0}
    return result, frame, box


YAW_CENTER = .065
YAW_MAX_INITIAL_OFFSET = .20


def yaw_candidate(now, observations, since):
    """Only evaluate stable groups in frames captured after the last move."""
    window = [item for item in observations if since <= item['captured_at'] and now - item['captured_at'] <= 1.2]
    candidate = quick_moment(now, window, None)
    if not candidate:
        return None
    result, frame, box = candidate
    if not box['body_count']:
        return None
    offset, vertical = framing_error(box)
    for item in window:
        group = group_box(item['boxes'], item['faces'], allow_faces=True)
        ex, ey = framing_error(group)
        if (not group['body_count'] or abs(ex-offset) > .035 or abs(ey-vertical) > .045
                or group_change(group, box) > .065):
            return None
    return result, frame, box


@dataclass
class ImageYawComposition:
    direction: int = 1
    pulses: int = 0
    previous: dict | None = None
    previous_pitch: dict | None = None

    def next_pitch(self, box):
        _, vertical = framing_error(box)
        if abs(vertical) <= .085:
            return 0.
        if self.pulses >= 5 or abs(vertical) > .15:
            raise ValueError("人物超出小幅俯仰调整范围")
        if self.previous_pitch:
            _, last_vertical = framing_error(self.previous_pitch)
            if self.previous_pitch['count'] != box['count'] or abs(last_vertical) - abs(vertical) < .008:
                raise ValueError("俯仰调整后人物未向画面中心移动")
        self.pulses += 1
        self.previous_pitch = box
        self.previous = None
        # A high subject requires looking up, which moves the subject down in the frame.
        return -math.copysign(.24, vertical)

    def next_pulse(self, box):
        offset, vertical = framing_error(box)
        if abs(vertical) > .15 or abs(offset) > YAW_MAX_INITIAL_OFFSET:
            raise ValueError('人物偏离小幅水平构图的范围')
        if self.previous:
            prior, prior_vertical = framing_error(self.previous)
            if (self.previous['count'] != box['count'] or abs(vertical - prior_vertical) > .055
                    or max(abs(box[k] - self.previous[k]) for k in ('w', 'h')) > .075):
                raise ValueError('转动后的人物或构图变化过大')
            improvement = abs(prior) - abs(offset)
            if abs(offset) > YAW_CENTER and improvement < .008:
                if self.pulses == 1 and improvement <= -.008:
                    self.direction = -self.direction
                else:
                    raise ValueError('画面没有向中心移动，已结束调整')
        if abs(offset) <= YAW_CENTER:
            return 0.
        if self.pulses >= 5:
            raise ValueError('本轮云台调整额度已用完')
        self.pulses += 1
        self.previous = box
        return math.copysign(.30, offset) * self.direction


def framing_hint(box):
    if not box:
        return '等待连续人物画面'
    ex, ey = framing_error(box)
    horizontal = '偏左' if ex < -FRAMING_DEAD_ZONE else '偏右' if ex > FRAMING_DEAD_ZONE else ''
    vertical = '偏上' if ey < -FRAMING_DEAD_ZONE else '偏下' if ey > FRAMING_DEAD_ZONE else ''
    return '人物' + horizontal + vertical if horizontal or vertical else '人物已居中'


def best_face_frame(observations, start, end, expected):
    """Rank nearby existing frames using face count, head angle and visible face area."""
    best = None
    best_score = None
    for obs in observations:
        stamp = obs['captured_at']
        if not start <= stamp <= end or 'jpeg' not in obs:
            continue
        faces = valid_boxes(obs['faces'])
        if len(faces) < max(1, expected):
            continue
        frontal = sum(type(face.get('yaw')) in (int,float) and abs(face['yaw']) <= .5 for face in faces)
        area = sum(face['confidence'] * face['w'] * face['h'] for face in faces)
        score = (len(faces), frontal, area, stamp)
        if best_score is None or score > best_score:
            best, best_score = (stamp, obs['jpeg']), score
    return best


def best_family_frame(observations, start, end, expected):
    """Choose a nearby image that keeps the group in frame before favouring close-ups."""
    best = None
    best_score = None
    for obs in observations:
        stamp = obs['captured_at']
        if not start <= stamp <= end or obs.get('error') or 'jpeg' not in obs:
            continue
        faces = valid_boxes(obs.get('faces', ()))
        group = group_box(obs.get('boxes', ()), faces, allow_faces=True)
        if not group or group['count'] != expected:
            continue
        ex, ey = framing_error(group)
        horizontal_margin = min(group['x'], 1 - group['x'] - group['w'])
        upper_margin = min((face['y'] for face in faces), default=group['y'])
        frontal = sum(type(face.get('yaw')) in (int,float) and abs(face['yaw']) <= .5 for face in faces)
        score = (horizontal_margin >= .035 and upper_margin >= .025,
                 len(faces), frontal, -(abs(ex) + .5 * abs(ey)), stamp)
        if best_score is None or score > best_score:
            best, best_score = (stamp, obs['jpeg']), score
    return best


class ShotPolicy:
    def __init__(self,calibration):
        self.calibration=calibration
        self.enabled=False
        self.phase='off'
        self.stable_since=None
        self.origin_odom=None
        self.last_cue=-1000.
        self.next_capture=0.
        self.step_until=0.
        self.rest_until=0.
        self.wait_until=0.
        self.interesting_at=-1000.
        self.scene_capture='none'
        self.scene_reframe=False
        self.scene_people=0
        self.allow_cues=True
        self.scene_cue='none'

    def start(self,now):
        self.calibration.check()
        self.enabled=True;self.phase='observe';self.stable_since=None;self.origin_odom=None
        self.next_capture=now;self.step_until=self.rest_until=0.
        self.clear_scene()

    def stop(self):
        self.enabled=False;self.phase='off'

    def cue_finished(self,now):
        if self.enabled and self.phase=='cue_pending':self.phase='wait_look';self.wait_until=now+1.2

    def capture_finished(self,now,success):
        if self.enabled:
            self.clear_scene()
            self.phase='cooldown';self.next_capture=now+(30 if success else 5)

    def interesting(self,now,capture,people,*,reframe):
        self.interesting_at=now
        self.scene_capture=capture
        self.scene_reframe=reframe
        self.scene_people=people

    def clear_scene(self):
        self.interesting_at = -1000.
        self.scene_capture = 'none'
        self.scene_reframe = False
        self.scene_people = 0
        self.scene_cue = 'none'
        self.stable_since = None
        self.step_until = 0.

    def decide(self,now,state,observation,previous):
        if not self.enabled:return Decision('off')
        def blocked(reason,stop=False,phase='waiting'):
            self.stable_since=None;self.step_until=0
            if stop:self.stop()
            return Decision('stopped' if stop else phase,reason=reason,stop=stop)
        if not state.get('connected') or not state.get('control',{}).get('armed'):
            return blocked('SDK 会话或自动控制授权已失效',True)
        if not state.get('speed_limit_ok',False):return blocked('等待确认设备实际限速')
        groups=state.get('groups',{})
        for name,age in (('Robot',.25),('Scheduler',.25),('Pmu',5),('HmsSnapshot',20)):
            item=groups.get(name,{})
            if not 0<=state.get('server_time',0)-item.get('received_at',-1000)<=age:
                return blocked('设备状态过期',True)
        robot=groups['Robot']['data'];scheduler=groups['Scheduler']['data'];power=groups['Pmu']['data']
        if power.get('power_bits',0)&3:return blocked('检测到外部供电或充电',True)
        if power.get('soc',0)<20:return blocked('电量不足，结束自动摄影',True)
        if robot.get('abnormal_flags',0) or power.get('abnormal_flags',0) or scheduler.get('is_paused',0):
            return blocked('设备异常或暂停',True)
        if any(int(f.get('severity',3))>=2 for f in groups['HmsSnapshot']['data'].get('faults',[])):
            return blocked('设备报告故障',True)
        if abs(robot.get('velocity',0))>8 or abs(robot.get('roll_angle',0))>80 or abs(robot.get('pitch_angle',0))>80:
            return blocked('实测速度或姿态超出自动摄影范围',True)
        if robot.get('robot_state')!=3 or scheduler.get('is_locked',1) or not state.get('control',{}).get('can_move'):
            return blocked('等待起身和手动模式就绪')
        if self.phase in ('cue_pending','capture_pending'):
            return Decision(self.phase)
        if now<self.next_capture:
            return blocked('拍摄间隔中', phase='cooldown')
        scene_age = now-self.interesting_at
        if self.scene_capture == 'none' or not 0 <= scene_age <= SCENE_MAX_AGE:
            return blocked('等待值得留念的互动', phase='observe')
        if not self.scene_reframe:
            if scene_age > CAMERA_MOVE_MAX_AGE:
                return blocked('动作片段已过保存窗口', phase='observe')
            if abs(robot.get('velocity',0))>1:
                return blocked('停止调整机位，等待机身停稳')
            self.phase='capture_pending';self.step_until=0
            return Decision('capture_pending',capture=True,reason='保留动作发生前后的画面')
        box=confirmed_group(now,observation,previous)
        if not box or box['count'] < min(self.scene_people,2):
            return blocked('等待连续人物画面')
        if self.phase=='wait_look' and now<self.wait_until:return Decision('wait_look')
        odom=robot.get('trip_odom_dis')
        if type(odom) not in (int,float) or not math.isfinite(odom):return blocked('缺少有效里程数据')
        if self.origin_odom is None:self.origin_odom=odom
        travelled=odom-self.origin_odom
        if travelled<-.01:return blocked('里程计发生回退',True)
        ex,ey=framing_error(box)
        axes=dict(ZERO)
        if abs(ex)>FRAMING_DEAD_ZONE or abs(ey)>FRAMING_DEAD_ZONE:
            if scene_age > CAMERA_MOVE_MAX_AGE:
                return blocked('拍摄机会已过去，等待重新识别', phase='observe')
            self.phase='compose';self.stable_since=None;self.step_until=0
            if abs(ex)>FRAMING_DEAD_ZONE:
                axes['yaw']=max(-.22,min(.22,-ex*self.calibration.yaw_image_sign*.8))
            if abs(ey)>FRAMING_DEAD_ZONE:
                axes['pitch']=max(-.18,min(.18,-ey*self.calibration.pitch_image_sign*.8))
            angle=robot.get('gimbal_angle')
            if type(angle) not in (int,float) or not math.isfinite(angle) or abs(angle)>200:axes['yaw']=0.
            pitch=state.get('control',{}).get('pitch_reference',31)
            if not 20<=pitch<=42 or pitch>=42 and axes['pitch']>0 or pitch<=20 and axes['pitch']<0:axes['pitch']=0.
            return Decision('compose',axes,reason='调整云台，让检测到的人物进入同一构图')
        can_approach = (scene_age <= CAMERA_MOVE_MAX_AGE and box['body_count'] == box['count']
                        and box['w'] < .28 and box['h'] < .40)
        obstacle = robot.get('obstacle_dis', 65535)
        flags = scheduler.get('obstacle_avoidance_flags', 0)
        avoidance_ready = flags & 14 == 10
        if self.step_until>now:
            if not can_approach or obstacle==65535 or obstacle<120 or not avoidance_ready or travelled>=.20:
                self.step_until=0;self.rest_until=now+.8
                reason = '设备回报用户控制已介入，停止机位微调' if flags & 4 else '停止机位微调，重新观察'
                return Decision('settle', reason=reason)
            axes['forward']=.12*self.calibration.forward_sign
            return Decision('reposition',axes,reason='短距离前向调整机位')
        if now<self.rest_until:return Decision('settle')
        if can_approach and travelled<.18 and 150<=obstacle<65535 and avoidance_ready:
            self.phase='reposition';self.stable_since=None;self.step_until=now+.20;self.rest_until=now+1.
            axes['forward']=.12*self.calibration.forward_sign
            return Decision('reposition',axes,reason='远景中人物偏小，选择更近的受限机位')
        if abs(robot.get('velocity',0))>1:return blocked('等待机身停稳')
        if self.stable_since is None:self.stable_since=now
        if now-self.stable_since<.8:return Decision('settle',reason='等待画面稳定')
        wide_pair=box['count']>=2 and box['w']>.85
        if self.allow_cues and now-self.last_cue>=120 and (wide_pair or len(observation.get('faces',[]))<box['count'] or self.scene_cue=='show_work'):
            self.phase='cue_pending';self.last_cue=now
            cue='你们可以坐得靠近彼此一点，让我把你们一起拍进去吗？' if wide_pair else '可以把你们的作品给镜头看看吗？' if self.scene_cue=='show_work' else '看一下我的镜头，好吗？'
            self.scene_cue='none'
            return Decision('cue_pending',cue=cue,reason='稳定后适度引导，不在行驶时要求孩子配合')
        self.phase='capture_pending'
        return Decision('capture_pending',capture=True,reason='构图和机身已稳定，自动拍摄')
