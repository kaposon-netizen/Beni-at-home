"""Bounded classification of straight-line body motion from Robot telemetry."""

from collections import deque
from dataclasses import dataclass
import math


WINDOW_S = 1.25
DRIFT_WINDOW_S = 3.
MAX_GAP_S = .24
MAX_SAMPLE_AGE_S = .25
SPEED_LIMIT_CM_S = 16
ATTITUDE_LIMIT_TENTH_DEG = 80


@dataclass(frozen=True)
class BodySample:
    time: float
    speed_cm_s: float
    trip_m: float
    roll_tenth_deg: float
    pitch_tenth_deg: float


class StandstillHistory:
    def __init__(self):
        self.samples = deque(maxlen=160)

    def observe(self, stamp, robot):
        values = [robot.get(key) for key in ('velocity','trip_odom_dis','roll_angle','pitch_angle')]
        if (robot.get('robot_state') != 3 or robot.get('abnormal_flags', 0)
                or not all(type(value) in (int,float) and math.isfinite(value) for value in values)
                or values[1] < 0):
            self.samples.clear()
            return
        if self.samples:
            previous = self.samples[-1]
            if stamp <= previous.time:
                return
            if stamp - previous.time > MAX_GAP_S or values[1] < previous.trip_m:
                self.samples.clear()
        self.samples.append(BodySample(stamp, *values))
        while len(self.samples) >= 2 and stamp - self.samples[1].time >= DRIFT_WINDOW_S:
            self.samples.popleft()

    def evaluate(self, now):
        history = list(self.samples)
        if not history or not 0 <= now - history[-1].time <= MAX_SAMPLE_AGE_S:
            return {'state':'unknown','reason':'等待连续的新鲜站立遥测'}
        start = next((index for index in range(len(history)-1,-1,-1)
                      if history[-1].time-history[index].time >= WINDOW_S), None)
        rows = history[start:] if start is not None else []
        if len(rows)<8:
            return {'state':'unknown','reason':'等待连续的新鲜站立遥测'}
        peak = max(abs(row.speed_cm_s) for row in rows)
        roll = [row.roll_tenth_deg for row in rows]
        pitch = [row.pitch_tenth_deg for row in rows]
        roll_peak, pitch_peak = max(map(abs, roll)), max(map(abs, pitch))
        attitude = max(roll_peak, pitch_peak)
        trip = rows[-1].trip_m - rows[0].trip_m
        displacement = [0.]
        positive = negative = 0.
        same_direction_s = longest_s = 0.
        previous_direction = 0
        for before, after in zip(rows, rows[1:]):
            dt = after.time - before.time
            step = dt * (before.speed_cm_s + after.speed_cm_s) / 200
            displacement.append(displacement[-1] + step)
            positive += max(step, 0.)
            negative += max(-step, 0.)
            direction = (int(after.speed_cm_s >= 2) - int(after.speed_cm_s <= -2))
            same_direction_s = same_direction_s + dt if direction and direction == previous_direction else 0.
            longest_s = max(longest_s, same_direction_s)
            previous_direction = direction
        net = abs(displacement[-1])
        excursion = max(displacement) - min(displacement)
        metrics = {'window_s':round(rows[-1].time-rows[0].time,3), 'estimated_net_m':round(net,4),
                   'estimated_excursion_m':round(excursion,4),'trip_m':round(trip,4),'peak_speed_cm_s':peak,
                   'peak_attitude_tenth_deg':attitude, 'peak_roll_tenth_deg':roll_peak,
                   'peak_pitch_tenth_deg':pitch_peak, 'roll_span_tenth_deg':max(roll)-min(roll),
                   'pitch_span_tenth_deg':max(pitch)-min(pitch), 'longest_direction_s':round(longest_s,3),
                   'estimated_forward_m':round(positive,4),'estimated_reverse_m':round(negative,4)}
        net_long = 0.
        if history[-1].time-history[0].time >= DRIFT_WINDOW_S:
            net_long = abs(sum((a.speed_cm_s+b.speed_cm_s)*(b.time-a.time)/200
                               for a,b in zip(history,history[1:])))
            metrics['estimated_drift_m'] = round(net_long,4)
        exceeded = []
        if peak > SPEED_LIMIT_CM_S:
            exceeded.append(f'底盘峰值速度 {peak:g} cm/s 超过 {SPEED_LIMIT_CM_S} cm/s')
        for axis, value in (('横滚', roll_peak), ('俯仰', pitch_peak)):
            if value > ATTITUDE_LIMIT_TENTH_DEG:
                exceeded.append(f'机身{axis}角绝对值 {value/10:g}° 超过 {ATTITUDE_LIMIT_TENTH_DEG/10:g}°')
        def result(state, reason):
            # Translation and control eligibility answer different questions. A
            # sustained body tilt can coexist with a stationary wheel axle.
            return {'state':'unsafe' if exceeded else state,
                    'reason':'，'.join(exceeded) if exceeded else reason,
                    'translation_state':state, 'translation_reason':reason, **metrics}

        if peak > SPEED_LIMIT_CM_S:
            return result('unsafe','底盘速度超出原地平衡范围')
        if excursion > .036:
            return result('moving','速度积分显示机身往返幅度超限')
        if net_long > .028:
            return result('moving','连续三秒的速度积分显示净位移超限')
        if net > .018 or longest_s > .45:
            # An incomplete rocking cycle in the short window can resemble
            # straight travel. It must still block yaw while the evidence is ambiguous.
            if min(positive, negative) < .003 and net > .018:
                return result('moving','短窗估计位移超限，缺少反向回摆')
            return result('unsettled','短窗单向偏移或同向速度过长，等待回摆确认')
        if trip > .10:
            return result('unsettled','累计行程超出原地平衡窗口，等待复核')
        if peak <= 1 and trip <= .004:
            return result('still','机身静止')
        if min(positive, negative) >= .003 and abs(trip - positive - negative) <= .025:
            return result('balancing','速度交替且水平位移估计接近零')
        return result('unknown','速度方向与累计行程证据不足')
