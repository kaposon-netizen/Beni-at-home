"""Wheel-centre kinematics in the Beni URDF base frame (forward, left, up)."""
import math

import numpy as np


def _sagittal(x, z, angle):
    # The URDF specifies -Y as the rotation axis on both legs.
    cosine, sine = math.cos(angle), math.sin(angle)
    return cosine * x - sine * z, sine * x + cosine * z


def wheel_centres(joint_positions, *, zero_offsets, signs):
    """Return left and right wheel centres, in metres.

    Input follows the SDK order. Zero offsets and signs map the four leg
    encoder outputs to the URDF joint coordinates.
    """
    if len(joint_positions) != 7 or len(zero_offsets) != 4 or len(signs) != 4:
        raise ValueError("需要七个编码器读数和四个腿部关节的校准参数")
    if any(sign not in (-1, 1) for sign in signs):
        raise ValueError("腿部编码器符号必须为 1 或 -1")
    encoders = [joint_positions[i] for i in (0, 1, 3, 4)]
    angles = [sign * (encoder - offset)
              for sign, encoder, offset in zip(signs, encoders, zero_offsets)]
    if not all(math.isfinite(angle) for angle in angles):
        raise ValueError("腿部关节角无效")
    centres = []
    for hip, knee, side in ((angles[0], angles[1], 1), (angles[2], angles[3], -1)):
        knee_x, knee_z = _sagittal(-.070, 0., hip)
        wheel_x, wheel_z = _sagittal(0., -.075, hip + knee)
        centres.append([knee_x + wheel_x, side * (.048 + .024 + .008), knee_z + wheel_z])
    return np.asarray(centres)
