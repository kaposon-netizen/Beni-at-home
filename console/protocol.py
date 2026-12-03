"""Explicit Protobuf schema for documented telemetry and console controls."""
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory, json_format
import sdk_protocol

U32, U64, I32, F32, BYTES = 13, 4, 17, 2, 12  # Signed fields use sint32 (ZigZag).

# Field numbers follow docs/protocol-reference.md; never infer from Python order.
SCHEMAS = {
    "Pmu": [("soc", 1, U32), ("power_bits", 2, U32), ("abnormal_flags", 3, U32)],
    "Robot": [("robot_state", 1, U32), ("velocity", 2, I32),
        ("trip_odom_dis", 3, F32), ("obstacle_dis", 4, U32),
        ("pitch_angle", 5, I32), ("gimbal_angle", 6, I32),
        ("roll_angle", 7, I32), ("height", 8, U32), ("sport_mode", 9, U32),
        ("abnormal_flags", 10, U32), ("session_odom_dis", 11, F32)],
    "Scheduler": [("current_mode", 1, U32), ("sub_mode", 2, U32),
        ("request_source", 3, U32), ("is_locked", 4, U32),
        ("is_paused", 5, U32), ("timestamp_ns", 6, U64),
        ("sub_mode_state", 7, BYTES), ("ego_active", 8, U32),
        ("obstacle_avoidance_flags", 9, U32)],
    "Storage": [(name, i + 1, U32) for i, name in enumerate([
        "internal_used_space", "internal_total_space", "sd_used_space", "sd_total_space",
        "storage_type", "sd_status", "sd_transfer_speed", "sd_fs_type",
        "internal_threshold_alert", "sd_threshold_alert", "internal_exported_to_host",
        "msd_active", "recording_min_free_space_mb"])],
    "Camera": [(name, i + 1, U32) for i, name in enumerate([
        "rec_state", "cur_rec_width", "cur_rec_height", "cur_rec_bitrate",
        "cur_snap_width", "cur_snap_height", "camera_width", "camera_height",
        "rec_frame_rate", "vt_width", "vt_height", "vt_frame_rate", "vt_bitrate",
        "eis_status", "pro_shutter_idx", "pro_iso_idx", "pro_ev_idx", "pro_wb_idx",
        "rec_duration_s", "zoom_data", "current_mode", "current_preset", "cur_lux",
        "lux_level", "current_profile_id", "recording_state", "record_response_version"])],
    "Tracking": [(name, i + 1, U32) for i, name in enumerate([
        "status", "tracking_id", "target_type", "horizontal_dis", "horizontal_speed",
        "uwb_follow_enabled"])],
    "TrackingTargets": [("target_count", 1, U32)],
    "TrackingCancelReq": [("selected_id", 1, U32), ("start_tracking", 2, U32),
        ("selected_pos_x", 3, F32), ("selected_pos_y", 4, F32), ("request_mode", 5, U32),
        ("reserved1", 6, U32), ("reserved2", 7, U32), ("reserved3", 8, U32)],
    "TrackingCancelRsp": [("result", 1, U32), ("selected_id", 2, U32),
        ("start_tracking", 3, U32), ("reserved", 4, U32)],
    "VersionReq": [],
    "VersionRsp": [("ret_code", 1, U32), ("major_version", 2, U32),
        ("minor_version", 3, U32), ("hardware_version", 4, BYTES),
        ("loader_version", 5, BYTES), ("firmware_version", 6, BYTES), ("is_mass_product", 7, U32)],
    "PreviewReq": [("version", 1, U32), ("operation", 2, U32),
        ("enabled", 3, U32), ("session_id", 4, BYTES), ("stream_mask", 5, U32)],
    "PreviewRsp": [("ret_code", 1, U32), ("enabled", 2, U32), ("stream_mask", 3, U32)],
    "SensorBatch": [("version", 1, U32), ("batch_seq", 2, U32)],
    "Joystick": [("joystick", 1, U64)],
    "AudioOpReq": [("operation_type", 1, U32)],
    "AudioOpRsp": [("ret_code", 1, U32)],
    "AudioStatus": [("record_enabled", 1, U32), ("record_executor_version", 2, U32)],
    "VoiceLanguage": [("version", 1, U32), ("source_monotonic_ns", 2, U64),
                      ("supported_mask", 3, U32), ("current_language", 4, U32)],
    "SpeakerPlayCmd": [("sound_effect_id", 1, U32)],
    "SpeakerPlayRsp": [("ret_code", 1, U32)],
    "ParameterQueryReq": [("mode_type",1,U32),("param_id",2,U32),("reserved",3,BYTES)],
    "ParameterQueryRsp": [("mode_type",1,U32),("param_id",2,U32),("ret_code",3,U32),("reserved",4,U32),("param_value",5,F32)],
    "ParameterUpdateReq": [("mode_type",1,U32),("param_id",2,U32),("param_value",3,F32),("reserved",4,BYTES)],
    "ParameterUpdateRsp": [("ret_code",1,U32),("reserved",2,BYTES)],
    "CameraRecordReq": [("action",1,U32),("request_id",2,U64)],
    "CameraRecordRsp": [("action",1,U32),("request_id",2,U64),("ret_code",3,U32),("state",4,U32)],
    "AudioPlayback": [("encoding_type", 1, U32), ("sample_rate", 2, U32),
        ("channels", 3, U32), ("frame_duration_ms", 4, U32), ("timestamp", 5, U32),
        ("seq_num_audio", 6, U32), ("data_size", 7, U32), ("data", 8, BYTES)],
    "CameraUnified": [(name, i + 1, U32) for i, name in enumerate([
        "cmd_type", "trigger_flags", "zoom_data", "eis_enable", "eis_level", "horizon_lock",
        "storage_type", "raw_record_enable", "record_profile_id", "vt_config_index",
        "pro_mode_enable", "exp_time_index", "iso_index", "ev_index", "wb_index", "reserved"])],
    "MissionReq": [("version", 1, U32), ("mission_id", 2, U32),
        ("sub_mode", 3, U32), ("mode_params", 4, BYTES)],
    "MissionRsp": [("result_code", 1, U32), ("current_mission_id", 2, U32),
        ("current_sub_mode", 3, U32), ("error_code_lo", 4, U32), ("error_code_hi", 5, U32)],
    "HmsQuery": [("filter_kind", 1, U32), ("_pad0", 2, U32),
        ("module_id", 3, U32), ("request_id", 4, U64)],
    "HmsSnapshot": [("at_offset", 1, U64), ("count", 2, U32),
        ("module_ids", 3, U32, True), ("fault_codes", 4, U32, True),
        ("instance_ids", 5, U32, True), ("severities", 6, U32, True),
        ("first_assert_ts", 7, U64, True), ("last_update_ts", 8, U64, True),
        ("daemon_instance_id", 9, U64), ("state_revision", 10, U64),
        ("recovery_state", 11, U32), ("ret_code", 12, U32), ("request_id", 13, U64)],
    "HmsEvent": [("offset", 1, U64), ("module_id", 2, U32), ("fault_code", 3, U32),
        ("instance_id", 4, U32), ("kind", 5, U32), ("severity", 6, U32),
        ("timestamp_ms", 7, U64), ("daemon_instance_id", 8, U64),
        ("state_revision", 9, U64), ("origin", 10, U32), ("recovery_state", 11, U32)],
}


SCHEMAS.update(sdk_protocol.SCHEMAS)

IMU_SAMPLE = [("sample_ts_ns", 1, U64), ("gyro", 2, F32, True), ("accel", 3, F32, True),
              ("euler", 4, F32, True), ("online", 5, U32)]
JOINT_SAMPLE = [("sample_ts_ns", 1, U64), ("position", 2, F32, True),
                ("velocity", 3, F32, True), ("online_mask", 4, U32)]
SENSOR_SAMPLES = (("body_imu", 3, IMU_SAMPLE), ("gimbal_imu", 4, IMU_SAMPLE), ("joints", 5, JOINT_SAMPLE))


def make_types():
    file = descriptor_pb2.FileDescriptorProto(name="beni_console.proto", package="console", syntax="proto2")
    header = file.message_type.add(name="Header")
    header.field.add(name="seq_num", number=1, type=U32, label=1)
    for name, fields in SCHEMAS.items():
        data = file.message_type.add(name=name + "Data")
        for spec in fields:
            field_name, number, field_type = spec[:3]
            field = data.field.add(name=field_name, number=number, type=field_type,
                label=3 if len(spec) > 3 and spec[3] else 1)
            if field.label == 3:
                field.options.packed = True
        if name == "TrackingTargets":
            target = data.nested_type.add(name="Target")
            for field_name, number, field_type in (
                ("id", 1, U32), ("center_pos_x", 2, F32), ("center_pos_y", 3, F32),
                ("width", 4, U32), ("height", 5, U32), ("target_state", 6, U32),
                ("reserved_state_flags", 7, U32),
            ):
                target.field.add(name=field_name, number=number, type=field_type, label=1)
            data.field.add(name="targets", number=2, type=11,
                           type_name=".console.TrackingTargetsData.Target", label=3)
        if name in sdk_protocol.NESTED:
            field_name, number, children = sdk_protocol.NESTED[name]
            entry = data.nested_type.add(name="Entry")
            for child_name, child_number, child_type in children:
                entry.field.add(name=child_name, number=child_number, type=child_type, label=1)
            data.field.add(name=field_name, number=number, type=11,
                           type_name=f".console.{name}Data.Entry", label=3)
        if name == "SensorBatch":
            for field_name, number, fields in SENSOR_SAMPLES:
                sample = data.nested_type.add(name=field_name.title().replace("_", ""))
                for spec in fields:
                    child, tag, kind = spec[:3]
                    field = sample.field.add(name=child, number=tag, type=kind, label=3 if len(spec) > 3 else 1)
                    if field.label == 3:
                        field.options.packed = True
                data.field.add(name=field_name, number=number, type=11,
                               type_name=f".console.SensorBatchData.{sample.name}", label=3)
        if name == "MissionRsp":
            handoff = data.nested_type.add(name="PitchHandoff")
            handoff.field.add(name="held_pitch_rad", number=1, type=F32, label=1)
            data.field.add(name="pitch_handoff", number=6, type=11, label=1,
                           type_name=".console.MissionRspData.PitchHandoff")
        envelope = file.message_type.add(name=name)
        envelope.field.add(name="header", number=1, type=11, type_name=".console.Header", label=1)
        envelope.field.add(name="data", number=2, type=11, type_name=".console." + name + "Data", label=1)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return {name: message_factory.GetMessageClass(pool.FindMessageTypeByName("console." + name)) for name in SCHEMAS}


TYPES = make_types()
SDK_SENSOR_TOPIC = "device/data/robot/sdk_sensor_batch"

TOPICS = {
    "device/status/pmu/osd_status": "Pmu",
    "device/status/robot/status": "Robot",
    "device/status/scheduler/status": "Scheduler",
    "device/status/storage/status": "Storage",
    "device/status/camera/status": "Camera",
    "device/status/tracking/status": "Tracking",
    "device/data/tracking/target_data": "TrackingTargets",
    "device/cmd/tracking/ctrl_cmd_ack": "TrackingCancelRsp",
    "device/cmd/common/get_version_rsp": "VersionRsp",
    "device/cmd/vt/sdk_preview_rsp": "PreviewRsp",
    SDK_SENSOR_TOPIC: "SensorBatch",
    "device/cmd/mission/request_ack": "MissionRsp",
    "device/cmd/audio/op_rsp": "AudioOpRsp",
    "device/status/audio/status": "AudioStatus",
    "device/status/mic/status": "MicStatus",
    "device/status/capability/voice_language": "VoiceLanguage",
    "device/cmd/speaker/play_rsp": "SpeakerPlayRsp",
    "device/cmd/parameter/query_rsp": "ParameterQueryRsp",
    "device/cmd/parameter/update_rsp": "ParameterUpdateRsp",
    "device/cmd/camera/record_rsp": "CameraRecordRsp",
    "device/status/hms/active_snapshot": "HmsSnapshot",
    "device/status/hms/event_broadcast": "HmsEvent",
}


TOPICS.update(sdk_protocol.TOPICS)


HEADERLESS_MESSAGES = frozenset({"Joystick", "HmsQuery", "AudioPlayback"})


def encode(name, values, seq=0):
    if name in HEADERLESS_MESSAGES and seq:
        raise ValueError(f"{name} 必须省略 header")
    message = TYPES[name]()
    if seq:
        message.header.seq_num = seq
    message.data.SetInParent()  # Empty data must still encode as 12 00.
    for key, value in values.items():
        if message.data.DESCRIPTOR.fields_by_name[key].is_repeated:
            getattr(message.data,key).extend(value)
        else:
            setattr(message.data,key,value)
    return message.SerializeToString()


def decode(name, payload):
    message = TYPES[name].FromString(payload)
    if not message.HasField("data"):
        raise ValueError("消息缺少 data")
    data = json_format.MessageToDict(message.data, preserving_proto_field_name=True)
    return message.header.seq_num, data
