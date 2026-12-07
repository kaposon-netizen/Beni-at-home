"""Local subject detection and camera-compensated motion for family keepsakes."""
from dataclasses import dataclass
import math
from pathlib import Path
from statistics import median

from perception import PeopleDetector
from photographer import best_family_frame, valid_boxes

MODEL_PATH = Path('model-bench/yolo26/yolo26n.mlmodelc')
SAMPLE_INTERVAL = .22


def inside(point, box, margin=0):
    x, y = point[:2]
    return (box['x'] - margin <= x <= box['x'] + box['w'] + margin
            and box['y'] - margin <= y <= box['y'] + box['h'] + margin)


def intersection_ratio(first, second):
    width = min(first['x']+first['w'], second['x']+second['w']) - max(first['x'], second['x'])
    height = min(first['y']+first['h'], second['y']+second['h']) - max(first['y'], second['y'])
    area = max(width,0)*max(height,0)
    return area / (first['w']*first['h'] + second['w']*second['h'] - area)


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[round(fraction*(len(ordered)-1))]


def affine(rows, component):
    coordinates = [(1, row[0], row[1], row[component]) for row in rows]
    matrix = [[sum(r[i]*r[j] for r in coordinates) for j in range(4)] for i in range(3)]
    for i in range(3):
        pivot = max(range(i, 3), key=lambda k: abs(matrix[k][i]))
        if abs(matrix[pivot][i]) < 1e-8:
            return None
        matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
        scale = matrix[i][i]
        matrix[i] = [value/scale for value in matrix[i]]
        for j in range(3):
            if i != j:
                scale = matrix[j][i]
                matrix[j] = [value-scale*factor for value, factor in zip(matrix[j],matrix[i])]
    return [row[-1] for row in matrix]


def background_fit(vectors):
    if len(vectors) < 55:
        return None
    rows = vectors
    for _ in range(4):
        dx, dy = affine(rows,2), affine(rows,3)
        if dx is None or dy is None:
            return None

        def predict(point):
            x, y = point[:2]
            return dx[0]+dx[1]*x+dx[2]*y, dy[0]+dy[1]*x+dy[2]*y

        def residual(point):
            return math.dist(point[2:], predict(point))

        rows = sorted(vectors,key=residual)[:round(len(vectors)*.72)]
    return predict, residual


def wrist_in_torso(pose, side):
    left, right, wrist = (pose.get(key) for key in ('left_shoulder','right_shoulder',side+'_wrist'))
    if not all((left,right,wrist)):
        return None
    dx, dy = right[0]-left[0], right[1]-left[1]
    scale = dx*dx + dy*dy
    if scale < .04**2:
        return None
    shoulder = left if side == 'left' else right
    x, y = wrist[0]-shoulder[0], wrist[1]-shoulder[1]
    return ((x*dx+y*dy)/scale, (y*dx-x*dy)/scale)


def wrist_shift(first, second, first_box, second_box):
    pairs = [[pose for pose in obs.get('poses', []) if pose.get('neck') and inside(pose['neck'],box)]
             for obs, box in ((first,first_box),(second,second_box))]
    if len(pairs[0]) != 1 or len(pairs[1]) != 1:
        return 0.
    shifts = []
    for side in ('left','right'):
        a, b = (wrist_in_torso(p[0],side) for p in pairs)
        if a is not None and b is not None:
            shifts.append(math.dist(a,b))
    return max(shifts,default=0.)


def classify_motion(vectors, first, second):
    before, after = ([b for b in obs['boxes'] if b['confidence'] >= .40] for obs in (first,second))
    background = [v for v in vectors if not any(inside(v,b,.05) for b in before+after)]
    fitted = background_fit(background)
    if fitted is None:
        return {'kind':'unknown'}
    predict, residual = fitted
    movement = median(math.hypot(*predict(v)) for v in background)
    noise = percentile([residual(v) for v in background],.75)
    evidence = {'background_pct':round(100*movement,2), 'background_error_pct':round(100*noise,2)}
    if movement >= .028:
        return {**evidence,'kind':'camera'}
    if noise >= .012:
        return {**evidence,'kind':'unknown'}
    events = []
    for body in before:
        center = (body['x']+body['w']/2, body['y']+body['h']/2)
        dx, dy = predict(center)
        adjusted = {**body,'x':body['x']+dx,'y':body['y']+dy}
        match = max(after,key=lambda b:intersection_ratio(adjusted,b),default=None)
        if match is None or intersection_ratio(adjusted,match) < .4:
            continue
        subject = [residual(v) for v in vectors if inside(v,body)]
        if len(subject) < 9:
            continue
        local = percentile(subject,.75)
        wrist = wrist_shift(first,second,body,match)
        if local >= max(.0085,noise+.0065) or (wrist >= .18 and local >= max(.005,noise+.0025)):
            events.append((local,wrist))
    if not events:
        return {**evidence,'kind':'still'}
    local, wrist = max(events)
    return {**evidence,'kind':'person','subject_pct':round(100*local,2),'wrist_shift':round(wrist,3)}


class GuidedVision:
    def __init__(self, data_dir):
        self.model = data_dir/MODEL_PATH
        self.people = PeopleDetector('--follow-model',str(self.model))
        self.flow = PeopleDetector('--flow')
        self.previous = None

    def reset(self):
        self.previous = None

    async def person_moved(self, images):
        """Verify foreground movement without changing the photographer's tracking state."""
        if all(image == images[0] for image in images[1:]):
            return False
        try:
            people = [await self.people.request(image) for image in images]
            if any(result is None or not isinstance(result.get('boxes'),list) for result in people):
                return False
            kinds = []
            for first, second, before, after in zip(images, images[1:], people, people[1:]):
                flow = await self.flow.request(first,second)
                if flow is None or not isinstance(flow.get('vectors'),list):
                    return False
                kinds.append(classify_motion(flow['vectors'],before,after)['kind'])
            return 'person' in kinds and all(kind in ('person','still') for kind in kinds)
        except (OSError,ValueError,TimeoutError):
            return False

    async def observe(self, jpeg, captured_at):
        result = await self.people.detect(jpeg,captured_at)
        if result is None:
            return None
        result['jpeg'] = jpeg
        result['motion'] = {'kind':'unknown'}
        previous, self.previous = self.previous, result
        if previous and .16 <= captured_at-previous['captured_at'] <= .6:
            try:
                flow = await self.flow.request(previous['jpeg'],jpeg)
                if flow and isinstance(flow.get('vectors'),list):
                    result['motion'] = classify_motion(flow['vectors'],previous,result)
            except (OSError,ValueError,TimeoutError):
                pass  # Keep target detection available but require new motion evidence to record.
        return result

    async def close(self):
        self.reset()
        await self.people.close()
        await self.flow.close()


@dataclass(frozen=True)
class KeepsakeCandidate:
    contact: tuple
    event: tuple
    photo: tuple | None
    people: int
    local_motion: bool


def keepsake_candidate(observations, now, since, *, photo_only=False):
    recent = [p for p in observations if max(since,now-2.4) <= p['captured_at'] <= now
              and not p.get('error') and 'jpeg' in p]
    if len(recent) < 3 or now-recent[-1]['captured_at'] > .5:
        return None
    window = [p for p in recent if p['captured_at'] >= recent[-1]['captured_at']-.75]
    if window and window[0] is recent[0] and window[0].get('motion',{}).get('kind') == 'unknown':
        window = window[1:]  # The first frame has no predecessor for optical flow.
    if not window or any(p.get('motion',{}).get('kind') not in ('still','person') for p in window):
        return None
    events = [p for p in window if p['motion']['kind'] == 'person']
    moving = len(events) >= 3 or (len(events) >= 2 and any(p['motion'].get('wrist_shift',0) >= .18 for p in events))
    even_frames = [p for p in recent if p.get('motion',{}).get('kind') in ('still','person')]
    people = min(2,max((len(p['boxes']) for p in even_frames),default=0))
    if not people:
        return None
    clear = [p for p in even_frames if len(valid_boxes(p['faces'])) >= people]
    photo = best_family_frame(clear,now-.65,recent[-1]['captured_at'],people)
    if not moving:
        # A single local movement is too weak for video, but it can be the
        # start of an action. Wait before spending the current slot on a still.
        if (not photo_only or not photo or any(p['motion']['kind']=='person' for p in even_frames)
                or len(clear)<3 or clear[-1]['captured_at']-clear[0]['captured_at'] < .4):
            return None
    if moving:
        moment = events[-1]
        event = (moment['captured_at'],moment['jpeg'])
    else:
        event = photo
    # Keep the first frame, the action frame and the current frame in time order.
    contact = tuple(sorted({p[0]:p for p in ((recent[0]['captured_at'],recent[0]['jpeg']),
                      event,(recent[-1]['captured_at'],recent[-1]['jpeg']))}.values()))
    return KeepsakeCandidate(contact,event,photo,people,moving)
