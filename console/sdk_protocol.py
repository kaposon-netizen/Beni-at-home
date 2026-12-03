"""Additional fields from Mondo's public SDK protocol reference."""
U32, U64, I32, F32, BYTES, BOOL = 13, 4, 17, 2, 12, 8


def fields(*items):
    return [(item[0], index, *item[1:]) if isinstance(item, tuple) else (item, index, U32)
            for index, item in enumerate(items, 1)]


SCHEMAS = {
    "CaptureSet": fields("update_mask", ("is_pro_mode",BOOL), "shutter_mode", ("shutter_ns",U64),
                         "iso_mode", "iso", "wb_mode", "wb_kelvin", ("ev_compensation",F32)),
    "CaptureSetRsp": fields("result", "applied_mask", "failed_mask"),
    "CaptureStatus": fields(("is_pro_mode",BOOL), "shutter_mode", "iso_mode", "wb_mode", "ev_mode",
                            ("shutter_ns",U64), "iso", "wb_kelvin", ("ev_compensation",F32)),
    "PingReq": fields(("ping_data",BYTES)),
    "PingRsp": fields("ret_code", ("ping_data",BYTES)),
    "LedFrame": fields("seq", ("timestamp_us",U64), ("rgbw_data",U32,True)),
    "MediaChanged": fields(("revision",U64), "storage_kind", "change_reason", "reserved", ("mount_generation",U64)),
    "MicSavedReq": fields("reserved0"),
    "MicSavedRsp": fields("ret_code"),
    "MicSaved": [],
    "MicScanReq": fields("action", "duration_s"),
    "MicScanRsp": fields("ret_code"),
    "MicScan": fields("scanning"),
    "MicSelectReq": fields("kind", ("mac",BYTES)),
    "MicSelectRsp": fields("ret_code"),
    "MicStatus": fields("active_kind", ("active_mac",BYTES), "switching", ("target_mac",BYTES),
                        "last_event_kind", "last_event_reason", "result_seq", "input_valid", "input_level",
                        "record_audio_enabled"),
    "RcCalibrate": fields("action", "receiver_type", "receiver_index"),
    "RcKeys": [("camera_btn_mode",1,U32),("update_flag",3,U32),("reserved",4,U32)],
    "RcKeysRsp": fields("ret_code", ("reserved",BYTES)),
    "RcVibrationGet": fields("receiver_type", "receiver_index"),
    "RcVibrationSet": fields("level", "receiver_type", "receiver_index"),
    "RcVibrationGetRsp": fields("level"),
    "RcVibrationSetRsp": fields("level"),
    "RcState": fields("timestamp_ms", "prev_state", "prev_sub", "key_id", "event_type", "next_state", "next_sub"),
    "RcCalibrateStatus": fields("status", "progress"),
    "RcStick": fields("x", "y"),
    "UwbRc": [],
    "DeviceSnReq": fields("sn_type"),
    "DeviceSnRsp": fields("sn_type", "lens", ("sn",BYTES)),
    "ClockReq": fields(("timestamp",U64), "offset"),
    "ClockRsp": fields("ret_code"),
    "TrackingQuery": fields("param_id", ("reserved",BYTES)),
    "TrackingQueryRsp": fields("param_id", "ret_code", "reserved", ("param_value",F32)),
    "TrackingUpdate": fields("param_id", ("param_value",F32), ("reserved",BYTES)),
    "TrackingUpdateRsp": fields("ret_code", ("reserved",BYTES)),
    "WifiScanReq": fields("force_scan", "max_count", ("resv",BYTES)),
    # The response can contain the previous network password at tags 8/9. Do not decode or expose those fields.
    "WifiScanRsp": fields("result", "ap_count", "total_found", ("resv",BYTES)),
    "WifiCredReq": fields("ssid_len", ("ssid",BYTES), "psk_len", ("psk",BYTES), "security",
                          "timeout_sec", ("uuid",BYTES), ("resv",BYTES)),
    "WifiCredRsp": fields("result", "ssid_len", ("ssid",BYTES), ("resv",BYTES)),
    "WifiStageReq": fields("trigger_source", ("resv",BYTES), ("uuid",BYTES), "mqtt_endpoint_len",
                           ("mqtt_endpoint",BYTES), ("mqtt_resv",BYTES)),
    "WifiStageRsp": fields("result", "timeout_sec", ("resv",BYTES), "total_timeout_sec", ("uuid",BYTES)),
    "WifiCommitReq": fields("trigger_source", ("resv",BYTES), ("uuid",BYTES)),
    "WifiCommitRsp": fields("result", "timeout_sec", ("resv",BYTES), "total_timeout_sec", ("uuid",BYTES)),
    "WifiResultReq": fields(("uuid",BYTES), ("resv",BYTES)),
    "WifiResultRsp": fields("result", "uuid_match", "state", "fail_reason", ("uuid",BYTES), "ssid_len",
                            ("ssid",BYTES), ("ipv4",BYTES), "channel", ("rssi",I32), ("resv",BYTES)),
    "WifiStationReq": fields("trigger_source", "watchdog_sec", ("resv",BYTES)),
    "WifiStationRsp": fields("result", "current_mode", ("resv",BYTES)),
    "WifiStationStatusReq": fields(("resv",BYTES)),
    "WifiStationStatusRsp": fields("valid", "pending", "result", "current_mode", ("resv",BYTES)),
}

# Map envelope -> (field name, number, child fields).
NESTED = {
    "MicSaved": ("entries", 1, fields(("mac",BYTES), ("name",BYTES), "state", "battery_valid",
                 "battery_pct", "last_success_seq", ("last_success_ms",U64), "supported")),
    "MicScan": ("entries", 2, fields(("mac",BYTES), ("name",BYTES), ("rssi",I32), "model_id", "saved")),
    "UwbRc": ("entries", 1, fields("battery", "is_charging", ("rssi",I32), "receiver_type", "receiver_index", ("sn_suffix",BYTES))),
    "WifiScanRsp": ("aps", 5, fields("ssid_len", ("ssid",BYTES), ("bssid",BYTES), "channel",
                                     ("rssi",I32), "security", "resv")),
}

REPLIES = {
    "cmd/camera/capture_controls_set_rsp":"CaptureSetRsp",
    "cmd/common/ping_rsp":"PingRsp",
    "cmd/mic/saved_list_rsp":"MicSavedRsp", "cmd/mic/scan_rsp":"MicScanRsp", "cmd/mic/source_select_rsp":"MicSelectRsp",
    "cmd/rc/function_key_mode_ack":"RcKeysRsp",
    "cmd/rc/vibration_get_rsp":"RcVibrationGetRsp", "cmd/rc/vibration_set_rsp":"RcVibrationSetRsp",
    "cmd/robot/sn_rsp":"DeviceSnRsp", "cmd/time/correction_rsp":"ClockRsp",
    "cmd/tracking/param_query_rsp":"TrackingQueryRsp", "cmd/tracking/param_update_rsp":"TrackingUpdateRsp",
    "cmd/nm/wifi_scan_rsp":"WifiScanRsp", "cmd/nm/wifi_connect_rsp":"WifiCredRsp",
    "cmd/nm/wifi_provision_start_rsp":"WifiStageRsp", "cmd/nm/wifi_provision_commit_rsp":"WifiCommitRsp",
    "cmd/nm/wifi_provision_result_rsp":"WifiResultRsp", "cmd/nm/wifi_switch_to_station_rsp":"WifiStationRsp",
    "cmd/nm/wifi_switch_to_station_result_rsp":"WifiStationStatusRsp",
}
TOPICS = {"device/"+route:name for route,name in REPLIES.items()}
TOPICS.update({"device/status/"+route:name for route,name in {
    "camera/capture_controls":"CaptureStatus", "media/catalog_changed":"MediaChanged",
    "mic/saved_list":"MicSaved", "mic/scan_result":"MicScan",
    "rc/fsm_state":"RcState", "rc/joystick_calib_progress":"RcCalibrateStatus", "rc/joystick_raw":"RcStick",
    "uwb/rc_status_list":"UwbRc",
}.items()})
