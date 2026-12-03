"""Per-pixel animations for the two seven-LED eyes."""
import math

PIXELS_PER_EYE = 7
FRAME_INTERVAL = .05
TRANSITION_SECONDS = 1.0
LOOP_SECONDS = {"listening": 7., "thinking": 7.5, "speaking": 8.}


# The worker accepts these bytes on the existing local eyes control socket.
EXPRESSIVE_EYES = {"affection": b"\x06", "curious": b"\x07", "encouraging": b"\x08", "concerned": b"\x09"}
PALETTES = {"affection": ((86,32,49),(154,69,90)), "curious": ((24,56,74),(61,112,136)),
            "encouraging": ((32,66,43),(76,123,69)), "concerned": ((72,49,24),(125,88,42))}
LOOP_SECONDS.update(dict.fromkeys(("speaking", *PALETTES), 12.))

def smoothstep(value):
    x = min(1., max(0., value))
    return x * x * (3. - 2. * x)


def mix(a, b, weight):
    return tuple(round(start + (end - start) * weight) for start, end in zip(a, b))


def rgbw(channels):
    return sum(channel << shift for channel, shift in zip(channels, (24, 16, 8, 0)))


def blend_frames(before, after, elapsed):
    weight = smoothstep(elapsed / TRANSITION_SECONDS)
    shifts = (24, 16, 8, 0)
    return [rgbw(mix(tuple(old >> shift & 255 for shift in shifts),
                    tuple(new >> shift & 255 for shift in shifts), weight))
            for old, new in zip(before, after)]


def eye_pixels(mode, age):
    period = LOOP_SECONDS[mode]
    phase = (age % period) / period
    pixels = []
    for direction in (1, -1):
        for index in range(PIXELS_PER_EYE):
            angle = direction * index / PIXELS_PER_EYE
            if mode == "listening":
                arc = .5 + .5 * math.cos(math.tau * (angle - .13))
                breathe = .5 - .5 * math.cos(math.tau * phase)
                color = mix((24, 59, 54), (54, 109, 100), .25 + .35 * arc + .14 * breathe)
            elif mode == "thinking":
                arc = .5 + .5 * math.cos(math.tau * (phase - angle))
                color = mix((42, 44, 88), (76, 80, 132), .16 + .44 * arc)
            else:
                palette = PALETTES.get(mode, ((76, 40, 29), (145, 90, 55)))
                arc = .5 + .5 * math.cos(math.tau * angle)
                breath = .5 - .5 * math.cos(math.tau * phase)
                color = mix(*palette, .22 + .12 * arc + .05 * breath)
            pixels.append(rgbw(color))
    return pixels


def preview_frames():
    """Sample the same frames used on Beni using an example speech envelope."""
    expressions = {}
    for mode, period in LOOP_SECONDS.items():
        frames = []
        for step in range(round(period / FRAME_INTERVAL)):
            age = step * FRAME_INTERVAL
            frames.append(eye_pixels(mode, age))
        expressions[mode] = frames
    return {"interval_ms": round(FRAME_INTERVAL * 1000), "expressions": expressions}
