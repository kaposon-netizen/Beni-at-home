"""Firmware-specific pitch input and handoff configuration."""
import base64
import math


def pitch_profile(observer):
    profile = getattr(observer, "app", {}).get("pitch_profile")
    version = observer.latest.get("VersionRsp", {}).get("data", {}).get("firmware_version")
    if not profile or not version or base64.b64decode(version).hex() != profile["firmware_hex"]:
        return {}
    return profile


def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError("俯仰配置必须是 JSON 对象")
    firmware = bytes.fromhex(profile["firmware_hex"])
    if len(firmware) != 4 or type(profile.get("stick_v2")) is not bool:
        raise ValueError("俯仰配置须包含四字节固件号和 stick_v2")
    if type(profile.get("up_stick_sign")) is not int or profile["up_stick_sign"] not in (-1, 1):
        raise ValueError("俯仰杆量向上方向须为 -1 或 1")
    ends = [profile.get(name) for name in ("legacy_rad_at_0", "legacy_rad_at_62")]
    if any(value is not None for value in ends) and (
            any(type(value) not in (int, float) or not math.isfinite(value) or abs(value) > math.pi for value in ends)
            or abs(ends[0] - ends[1]) < .05):
        raise ValueError("旧版俯仰标定须提供两个不同的有限弧度端点")
    return {**profile, "firmware_hex": firmware.hex()}


def remember_manual_pitch(observer, reply):
    """Only call with the matching, successful Camera Manual response."""
    radians = reply.get("pitch_handoff", {}).get("held_pitch_rad")
    if type(radians) not in (int, float) or not math.isfinite(radians) or abs(radians) > math.pi:
        return
    profile = pitch_profile(observer)
    start, end = (profile.get(name) for name in ("legacy_rad_at_0", "legacy_rad_at_62"))
    code = (radians - start) * 62 / (end - start) if start is not None else None
    if code is not None and -.5 <= code <= 62.5:
        observer.control.pitch_target = min(62., max(0., code))
        observer.pitch_needs_hold = False
    else:
        # Keep the robot's latched target in v2. Never infer a radians-to-code mapping.
        observer.pitch_needs_hold = True
