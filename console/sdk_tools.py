"""Explicit, localhost-only SDK operations for the desktop console."""
import asyncio
import base64
from contextlib import suppress
import ipaddress
import math
from pathlib import Path
import re
import secrets
import time

from control import motion_power_safe
from family_bridge import dispatch, send_led_frame
from parameters import idle_guard, query, save
from protocol import SCHEMAS, SDK_SENSOR_TOPIC

OWNER = "parent:sdk-console"
PARAM_RANGES = {1:(0,8), 2:(30,250), 3:(1,3), 16:(0,1), 17:(.01,1), 18:(0,1)}
WIRE_TIMEOUTS = {"CameraRecordRsp":80, "CameraAdmissionRsp":80, "WifiScanRsp":15, "WifiCommitRsp":1, "PreviewQueryRsp":3}
RC_INDICES = (1, 17, 33, 49)


def number(data, key, lower, upper, *, integer=False):
    value = data.get(key)
    kinds = (int,) if integer else (int,float)
    if type(value) not in kinds or not lower <= value <= upper:
        raise ValueError(f"{key} 超出允许范围")
    return value


def choice(data, key, options):
    value = data.get(key)
    if type(value) not in (int,str) or value not in options:
        raise ValueError(f"{key} 不是支持的选项")
    return value


def raw(value):
    if not isinstance(value,str):
        return b""
    return base64.b64decode(value,validate=True)


def code(reply, key="ret_code"):
    result = reply.get(key,0)
    if result:
        raise ValueError(f"设备拒绝请求，返回码 {result}")


def snapshot(observer, name, max_age=2):
    value = observer.latest.get(name, {})
    if not 0 <= time.time()-value.get("received_at",0) <= max_age:
        raise ValueError(f"{name} 状态尚未上报或已过期")
    return value["data"]


async def wait_status(observer, name, after, matches, seconds=2.5):
    deadline = time.monotonic()+seconds
    while not observer.closing and time.monotonic() < deadline:
        packet = observer.latest.get(name, {})
        if packet.get("received_at",0) >= after and matches(packet["data"]):
            return packet["data"]
        await asyncio.sleep(.08)
    return None


async def exchange(observer, route, payload, name, reply):
    seq = await observer.publish("app/"+route,name,payload,reply)
    try:
        return await asyncio.wait_for(observer.request_waiters[seq],WIRE_TIMEOUTS.get(reply,5))
    finally:
        observer.request_waiters.pop(seq,None)
        observer.pending.pop(seq,None)


def idle(observer):
    if observer.control.armed or observer.arm_busy or observer.spotlight.owner:
        raise ValueError("请先结束遥控和跟拍")
    body = snapshot(observer,"Robot",.75)
    if body.get("robot_state") not in (0,3) or abs(body.get("velocity",999)) > 10 or body.get("abnormal_flags"):
        raise ValueError("请等设备停稳并确认机身状态正常")


async def camera_unified(observer, operation, **values):
    body = {name:0 for name, *_ in SCHEMAS["CameraUnified"]}
    body.update(cmd_type=operation,zoom_data=10,ev_index=9)
    body.update(values)
    await observer.publish("app/cmd/camera/unified_cmd","CameraUnified",body)


def camera_recording_state(status):
    return status.get("recording_state",status.get("rec_state"))


async def camera(observer, action, data):
    fields = {"photo":(1,{"trigger_flags":1}),"raw_photo":(64,{"raw_record_enable":1}),
              "highlight":(256,{})}
    if action == "highlight" and camera_recording_state(snapshot(observer,"Camera"))!=1:
        raise ValueError("请在设备确认正在录像后添加高光标记")
    if action in fields:
        await camera_unified(observer,fields[action][0],**fields[action][1])
        return {"state":"sent"}
    if action == "zoom":
        zoom = number(data,"zoom",10,20,integer=True)
        sent = time.time()
        await camera_unified(observer,4,zoom_data=zoom)
        result = await wait_status(observer,"Camera",sent,lambda status: status.get("zoom_data")==zoom)
        return {"state":"confirmed" if result else "sent","zoom":zoom/10}
    if action == "eis":
        await camera_unified(observer,8,eis_enable=choice(data,"enabled",(0,1)),
                             eis_level=choice(data,"level",(0,1,2)))
        return {"state":"sent","note":"以相机防抖状态为准"}
    if action == "record_audio":
        enabled = choice(data,"enabled",(0,1))
        sent = time.time()
        await camera_unified(observer,2048,reserved=enabled)
        result = await wait_status(observer,"MicStatus",sent,lambda status: status.get("record_audio_enabled")==enabled)
        return {"state":"confirmed" if result else "sent","note":"下一次录像生效"}
    if action == "exposure":
        mask = 0
        values = {}
        if "pro" in data:
            values["is_pro_mode"] = bool(choice(data,"pro",(0,1)))
            mask |= 1
        for bit, key, unit, maximum in ((1,"shutter","shutter_ns",2**53-1),(2,"iso","iso",2**32-1),
                                         (3,"wb","wb_kelvin",2**32-1)):
            key_mode = key+"_mode"
            if key_mode in data:
                values[key_mode] = choice(data,key_mode,(1,2))
                if values[key_mode]==2:
                    values[unit]=number(data,unit,1,maximum,integer=True)
                mask |= 1<<bit
        if "ev_thirds" in data:
            values["ev_compensation"]=number(data,"ev_thirds",-9,9,integer=True)/3
            mask |= 16
        if not mask:
            raise ValueError("请选择至少一个更新项")
        if values.get("is_pro_mode") is False and mask & 30:
            raise ValueError("恢复自动模式时请单独提交模式")
        if values.get("shutter_mode")==values.get("iso_mode")==2 and mask&16:
            raise ValueError("快门和 ISO 均手动时不能设置 EV")
        reply=await exchange(observer,"cmd/camera/capture_controls_set_req",{"update_mask":mask,**values},
                             "CaptureSet","CaptureSetRsp")
        status = reply.get("result",0)
        if status!=5:
            code(reply,"result")
        applied, failed = reply.get("applied_mask", 0), reply.get("failed_mask", 0)
        if ((applied & failed) or (applied | failed) != mask
                or (status == 0 and failed) or (status == 5 and not (applied and failed))):
            raise ValueError("相机回执掩码与本次请求不一致，实际设置请查看相机快照")
        return {"state":"partial" if status==5 else "accepted","applied_mask":applied,
                "failed_mask":failed,"note":"实际参数由相机快照上报"}
    if action in ("record_start","record_stop"):
        state=snapshot(observer,"Camera")
        version=state.get("record_response_version",0)
        if version==2:
            result = await dispatch(observer,{"action":action,"owner":OWNER})
            return {"state":"confirmed","note":"机内录像已开始" if action=="record_start" else "机内录像已停止"}
        if version!=1:
            raise ValueError("当前固件还未声明受支持的录像响应版本")
        requested=1 if action=="record_start" else 2
        request_id=secrets.randbits(63)+1
        reply=await exchange(observer,"cmd/camera/record_req",{"action":requested,"request_id":request_id},
                             "CameraRecordReq","CameraAdmissionRsp")
        code(reply)
        if int(reply.get("request_id",0))!=request_id or reply.get("action")!=requested:
            raise ValueError("录像准入回复与请求不匹配")
        sent=time.time()
        await camera_unified(observer,2,trigger_flags=2 if requested==1 else 0)
        expected=1 if requested==1 else 0
        result=await wait_status(observer,"Camera",sent,lambda status: camera_recording_state(status)==expected,5)
        return {"state":"confirmed" if result else "sent"}


async def accessories(observer, action, data):
    if action=="speaker":
        result=await dispatch(observer,{"action":"speaker_effect","owner":OWNER,"effect":choice(data,"effect",(0,1))})
        code(result)
        return {"state":"accepted"}
    if action=="lights":
        lights=data.get("lights")
        if not isinstance(lights,list) or len(lights)!=14 or any(type(x) is not int or not 0<=x<2**32 for x in lights):
            raise ValueError("需要 14 个有效的 RGBW 颜色")
        await send_led_frame(observer,lights)
        return {"state":"sent"}
    if action=="mic_saved":
        code(await exchange(observer,"cmd/mic/saved_list_req",{"reserved0":0},"MicSavedReq","MicSavedRsp"))
        return {"state":"accepted"}
    if action in ("mic_scan","mic_stop"):
        scanning=action=="mic_scan"
        code(await exchange(observer,"cmd/mic/scan_req",{"action":int(scanning),"duration_s":10 if scanning else 0},
                            "MicScanReq","MicScanRsp"))
        return {"state":"accepted"}
    if action=="mic_select":
        kind=choice(data,"kind",(0,1,2))
        mac=bytes(6)
        if kind==2:
            address=data.get("mac","")
            if not isinstance(address,str) or not re.fullmatch(r"[0-9A-Fa-f]{12}",address):
                raise ValueError("请选择麦克风列表中的设备")
            mac=bytes.fromhex(address)
            known=[item for group in ("MicSaved","MicScan") for item in
                   observer.latest.get(group,{}).get("data",{}).get("entries",[])[:32]]
            if not any(raw(item.get("mac"))==mac for item in known):
                raise ValueError("请先刷新兼容麦克风列表")
        sent=time.time()
        code(await exchange(observer,"cmd/mic/source_select_req",{"kind":kind,"mac":mac},"MicSelectReq","MicSelectRsp"))
        result=await wait_status(observer,"MicStatus",sent,lambda s: not s.get("switching",0)
                                 and s.get("active_kind",0)==kind and (kind!=2 or raw(s.get("active_mac"))==mac),16)
        return {"state":"confirmed" if result else "accepted"}
    if action=="rc_key":
        idle(observer)
        mode=number(data,"key_mode",0,255,integer=True)
        code(await exchange(observer,"cmd/rc/function_key_mode",{"camera_btn_mode":mode,"update_flag":1,"reserved":0},
                            "RcKeys","RcKeysRsp"))
        return {"state":"accepted"}
    address={"receiver_type":7,"receiver_index":choice(data,"index",RC_INDICES)}
    entries=snapshot(observer,"UwbRc",3).get("entries",[])
    if not any(entry.get("receiver_type")==7 and entry.get("receiver_index")==address["receiver_index"] for entry in entries):
        raise ValueError("该遥控器当前未上报在线状态")
    if action=="rc_vibration_get":
        reply=await exchange(observer,"cmd/rc/vibration_get_req",address,"RcVibrationGet","RcVibrationGetRsp")
        return {"state":"confirmed","level":choice(reply,"level",(1,2,3))}
    idle(observer)
    if action=="rc_vibration_set":
        target=choice(data,"level",(1,2,3))
        reply=await exchange(observer,"cmd/rc/vibration_set_req",{**address,"level":target},"RcVibrationSet","RcVibrationSetRsp")
        actual=choice(reply,"level",(1,2,3))
        return {"state":"confirmed","level":actual,"matched":actual==target}
    await observer.publish("app/cmd/rc/joystick_calib_req","RcCalibrate",
                           {**address,"action":1 if action=="rc_calibrate_start" else 2})
    return {"state":"sent","note":"校准进度以设备回报为准"}


async def movement(observer, action, data):
    if action=="track_stop":
        if observer.spotlight.owner==OWNER:
            stopped=await observer.spotlight.stop(OWNER)
            return {"state":"confirmed" if stopped else "unknown"}
        result=await dispatch(observer,{"action":"cancel_tracking","owner":"parent:tracking",
                                        "connection":observer.bridge_connection})
        if result.get("already_idle"):
            return {"state":"confirmed"}
        return {"state":"accepted","note":"取消请求已受理，请核对跟踪状态"}
    if action in ("spotlight","follow","follow_parallel"):
        if action!="spotlight" and data.get("area_clear") is not True:
            raise ValueError("机身跟随会移动，请确认通行区已清空")
        result=await observer.spotlight.start(OWNER,number(data,"target",0,254,integer=True),
            submode=1 if action=="spotlight" else 2,parallel=action=="follow_parallel")
        return {**result,"state":"confirmed" if result.get("tracking") else "unknown"}
    if action=="mission":
        idle(observer)
        name=choice(data,"mode",("manual","standby","dock"))
        if name=="dock" and data.get("area_clear") is not True:
            raise ValueError("回基站会移动，请确认通道已清空")
        mission=1 if name=="manual" else 3
        submode=2 if name=="dock" else 0
        mode_params=bytes(9)
        if name=="manual":
            drive=choice(data,"drive",(0,1))
            orientation=choice(data,"orientation",(0,1,2))
            if drive and orientation!=2:
                raise ValueError("底盘随云台模式需要选择横屏")
            mode_params=bytes((drive,0,choice(data,"turn_slow",(0,1)),0,orientation,0,0,0,0))
        if name=="dock":
            if reason:=observer.gate(active=True,stand=True,require_manual=False):
                raise ValueError(reason)
            power=snapshot(observer,"Pmu",5)
            if not motion_power_safe(power.get("power_bits")) or power.get("soc",0)<20:
                raise ValueError("断开充电并确认电量足够后再回基站")
        sent=time.time()
        reply=await exchange(observer,"cmd/mission/request",{"version":1,"mission_id":mission,
                               "sub_mode":submode,"mode_params":mode_params},"MissionReq","MissionRsp")
        code(reply,"result_code")
        def matches(status):
            if status.get("current_mode")!=mission or status.get("sub_mode")!=submode:
                return False
            if name!="manual":
                return True
            current=raw(status.get("sub_mode_state"))
            return len(current)>=5 and all(current[i]==mode_params[i] for i in (0,2,4))
        actual=await wait_status(observer,"Scheduler",sent,matches)
        if name=="manual" and actual:
            observer.desktop_manual_params=mode_params
        pitch=reply.get("pitch_handoff",{}).get("held_pitch_rad")
        return {"state":"confirmed" if actual else "accepted","pitch_rad":pitch,
                "note":"回站成功要看设备实际对接" if name=="dock" else "任务模式"}
    if action.startswith("tracking_"):
        pid=choice(data,"param_id",(1,2))
        async def read_tracking():
            value=await exchange(observer,"cmd/tracking/param_query_req",{"param_id":pid,"reserved":bytes(3)},
                                 "TrackingQuery","TrackingQueryRsp")
            code(value)
            if value.get("param_id")!=pid:
                raise ValueError("跟踪参数回复不匹配")
            return value.get("param_value",0.)
        if action=="tracking_set":
            idle(observer)
            value=number(data,"value",.1,3) if pid==1 else choice(data,"value",(0,1))
            code(await exchange(observer,"cmd/tracking/param_update_req",
                                {"param_id":pid,"param_value":value,"reserved":bytes(3)},
                                "TrackingUpdate","TrackingUpdateRsp"))
        actual=await read_tracking()
        return {"state":"confirmed","value":actual}
    pid=choice(data,"param_id",PARAM_RANGES)
    if action=="parameter_get":
        return {"state":"confirmed","value":await query(observer,pid)}
    idle(observer)
    requested=number(data,"value",*PARAM_RANGES[pid],integer=pid in (3,18))
    confirmed=data.get("unplugged") is True
    idle_guard(observer,confirmed_unplugged=confirmed)
    original=await query(observer,pid)
    directory=Path(__file__).resolve().parent.parent/"family/data/parameter-history"
    directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=directory/(time.strftime("%Y%m%dT%H%M%SZ",time.gmtime())+"-desktop-"+secrets.token_hex(4)+".json")
    audit={"param_id":pid,"original":original,"target":requested,"ack":"unknown","verified":False}
    save(path,audit)
    idle(observer)
    idle_guard(observer,confirmed_unplugged=confirmed)
    try:
        reply=await exchange(observer,"cmd/parameter/update_req",{"mode_type":1,"param_id":pid,"param_value":requested,
                                                                  "reserved":bytes(2)},"ParameterUpdateReq","ParameterUpdateRsp")
        audit["ack"]=reply.get("ret_code",0)
        audit["actual"]=await query(observer,pid)
        audit["verified"]=audit["ack"]==0 and math.isclose(audit["actual"],requested,abs_tol=1e-5)
    finally:
        save(path,audit)
    return {"state":"confirmed" if audit["verified"] else "unknown","value":audit["actual"],"previous":original,
            "code":audit["ack"]}


async def maintenance(observer, action, data):
    if action=="ping":
        challenge=secrets.token_bytes(16)
        started=time.monotonic()
        reply=await exchange(observer,"cmd/common/ping_req",{"ping_data":challenge},"PingReq","PingRsp")
        code(reply)
        if raw(reply.get("ping_data"))!=challenge:
            raise ValueError("设备探测回显不匹配")
        return {"state":"confirmed","elapsed_ms":round((time.monotonic()-started)*1000,1)}
    if action=="version":
        reply=await exchange(observer,"cmd/common/get_version_req",{},"VersionReq","SdkVersionRsp")
        code(reply)
        return {"state":"confirmed","version":reply}
    if action=="serial":
        reply=await exchange(observer,"cmd/robot/sn_req",{"sn_type":0},"DeviceSnReq","DeviceSnRsp")
        value=raw(reply.get("sn"))
        length=reply.get("lens",0)
        if reply.get("sn_type",0)!=0 or not 0<length<=len(value)<=128:
            raise ValueError("设备未返回有效序列号")
        serial=value[:length].decode("ascii",errors="replace")
        if not serial.isprintable():
            raise ValueError("设备未返回可显示的序列号")
        return {"state":"confirmed","serial":serial}
    if action=="clock":
        code(await exchange(observer,"cmd/time/correction_req",{"timestamp":time.time_ns()//1_000_000,"offset":0},
                            "ClockReq","ClockRsp"))
        return {"state":"accepted","note":"已接受 Mac 时间，时钟精度未测量"}
    if action=="preview_get":
        reply=await exchange(observer,"cmd/vt/sdk_preview_req",
            {"version":1,"operation":0,"enabled":0,"session_id":observer.session_id},"PreviewReq","PreviewQueryRsp")
        code(reply)
        return {"state":"confirmed","enabled":bool(choice(reply,"enabled",(0,1)))}
    started=time.time()
    await observer.query_faults()
    status=await wait_status(observer,"HmsSnapshot",started,lambda _:not observer.faults_pending)
    return {"state":"confirmed","fault_count":len(status.get("faults",[]))} if status is not None else {"state":"unknown"}


async def stereo_probe(observer):
    """Compare preview query versions and listen for telemetry without toggling video."""
    if observer.stereo_probe_lock.locked():
        raise ValueError("设备能力探测正在进行")
    async with observer.stereo_probe_lock:
        fields = ("received", "accepted", "decode_errors", "body_imu", "gimbal_imu", "joints")
        before = {key: observer.sensor_diagnostic[key] for key in fields}
        started_at = time.time()
        start = time.monotonic()
        subscription = None
        if not observer.stereo:
            subscription = observer.session.declare_subscriber(SDK_SENSOR_TOPIC, observer.sample_callback)
        try:
            queries = {}
            for version in (1, 2):
                body = {"version": version, "operation": 0, "enabled": 0, "session_id": observer.session_id}
                try:
                    reply = await exchange(observer, "cmd/vt/sdk_preview_req", body, "PreviewReq", "PreviewQueryRsp")
                except TimeoutError:
                    queries[str(version)] = {"timed_out": True}
                    continue
                ret = reply.get("ret_code", 0)
                queries[str(version)] = {"ret_code": ret}
                if ret == 0:
                    queries[str(version)].update(enabled=bool(reply.get("enabled", 0)),
                                                 stream_mask=reply.get("stream_mask", 0))
            await asyncio.sleep(max(0, 4 - (time.monotonic() - start)))
            if observer.closing:
                raise ValueError("探测期间 SDK 会话已结束")
            robot_during_window = observer.latest.get("Robot", {}).get("received_at", 0) >= started_at
            return {"preview_queries": queries, "ordinary_robot_status": robot_during_window,
                    "duration_ms": round((time.monotonic() - start) * 1000),
                    "sensor_batch": {key: observer.sensor_diagnostic[key] - before[key] for key in fields},
                    "video_sections": observer.signal_diagnostic.get("video_sections", {}),
                    "preview": observer.preview}
        finally:
            if subscription is not None:
                with suppress(Exception):
                    subscription.undeclare()


def ssid_bytes(data):
    length=data.get("ssid_len",0)
    value=raw(data.get("ssid"))
    return value[:length] if 1<=length<=32 and length<=len(value) else b""


async def network(observer, action, data):
    if action=="wifi_scan":
        reply=await exchange(observer,"cmd/nm/wifi_scan_req",
            {"force_scan":int(data.get("force") is True),"max_count":20,"resv":bytes(6)},"WifiScanReq","WifiScanRsp")
        code(reply,"result")
        aps=[{"ssid":ssid_bytes(ap).decode("utf-8",errors="replace"),"channel":ap.get("channel",0),
              "security":ap.get("security",0),"rssi":ap.get("rssi",0)} for ap in
             reply.get("aps",[])[:min(20,reply.get("ap_count",0))] if ssid_bytes(ap)]
        return {"state":"confirmed","networks":aps,"total_found":reply.get("total_found",0)}
    if action=="wifi_result":
        identifier=observer.app["state"].get("wifi_last_uuid",bytes(16))
        reply=await exchange(observer,"cmd/nm/wifi_provision_result_req",{"uuid":identifier,"resv":bytes(8)},
                             "WifiResultReq","WifiResultRsp")
        if reply.get("result")==1:
            return {"state":"unknown","note":"设备没有配网记录"}
        code(reply,"result")
        if reply.get("uuid_match")!=1:
            return {"state":"unknown","note":"最新记录属于其他配网请求"}
        address=raw(reply.get("ipv4"))
        return {"state":"confirmed","wifi_state":reply.get("state",0),"reason":reply.get("fail_reason",0),
                "ssid":ssid_bytes(reply).decode("utf-8",errors="replace"),
                "ipv4":str(ipaddress.IPv4Address(address)) if len(address)==4 and any(address) else None}
    if action=="wifi_station_result":
        reply=await exchange(observer,"cmd/nm/wifi_switch_to_station_result_req",{"resv":bytes(8)},
                             "WifiStationStatusReq","WifiStationStatusRsp")
        return {"state":"confirmed" if reply.get("valid") and not reply.get("pending") else "unknown",
                "pending":bool(reply.get("pending")),"code":reply.get("result") if reply.get("valid") else None,
                "network_mode":reply.get("current_mode") if reply.get("valid") else None}
    idle(observer)
    if observer.preview or observer.preview_pending is not None:
        raise ValueError("请先关闭预览")
    if action=="wifi_prepare":
        values=[data.get(key,"") for key in ("ssid","psk","endpoint")]
        if not all(isinstance(value,str) for value in values):
            raise ValueError("请填写有效的网络参数")
        ssid,psk,endpoint=(value.encode("utf-8") for value in values)
        security=choice(data,"security",range(6))
        psk_ok=(not psk if security==0 else 1<=len(psk)<=64 if security==1 else
                8<=len(psk)<=63 or (len(psk)==64 and re.fullmatch(rb"[A-Fa-f0-9]{64}",psk)))
        if not 1<=len(ssid)<=32 or b"\0" in ssid or b"\0" in psk or not psk_ok or not re.fullmatch(rb"[A-Za-z0-9.-]{1,127}",endpoint):
            raise ValueError("请核对网络名称、加密方式、密码长度和原厂 MQTT 域名")
        identifier=secrets.token_bytes(16)
        observer.wifi_prepared=None
        reply=await exchange(observer,"cmd/nm/wifi_connect_req",
            {"ssid_len":len(ssid),"ssid":ssid.ljust(32,b"\0"),"psk_len":len(psk),"psk":psk.ljust(64,b"\0"),
             "security":security,"timeout_sec":0,"uuid":identifier,"resv":bytes(4)},"WifiCredReq","WifiCredRsp")
        code(reply,"result")
        if ssid_bytes(reply)!=ssid:
            raise ValueError("设备返回的网络名称与请求不一致")
        reply=await exchange(observer,"cmd/nm/wifi_provision_start_req",
            {"trigger_source":2,"resv":bytes(7),"uuid":identifier,"mqtt_endpoint_len":len(endpoint),
             "mqtt_endpoint":endpoint.ljust(128,b"\0"),"mqtt_resv":bytes(7)},"WifiStageReq","WifiStageRsp")
        code(reply,"result")
        if raw(reply.get("uuid"))!=identifier:
            raise ValueError("配网准备响应不匹配")
        observer.wifi_prepared=identifier
        return {"state":"accepted","prepared":True,"note":"准备完成，等待手动确认切换网络"}
    if data.get("confirm") is not True:
        raise ValueError("请确认切换网络会使当前连接断开")
    if action=="wifi_station":
        reply=await exchange(observer,"cmd/nm/wifi_switch_to_station_req",
            {"trigger_source":2,"watchdog_sec":25,"resv":bytes(6)},"WifiStationReq","WifiStationRsp")
        code(reply,"result")
        return {"state":"accepted","network_mode":reply.get("current_mode"),"note":"通过查询确认最终结果"}
    identifier=observer.wifi_prepared
    if not identifier:
        raise ValueError("请在当前连接先完成配网准备")
    observer.wifi_prepared=None
    observer.app["state"]["wifi_last_uuid"]=identifier
    try:
        reply=await exchange(observer,"cmd/nm/wifi_provision_commit_req",
            {"trigger_source":2,"resv":bytes(7),"uuid":identifier},"WifiCommitReq","WifiCommitRsp")
        if raw(reply.get("uuid"))!=identifier:
            raise ValueError("配网提交响应不匹配")
        code(reply,"result")
    except TimeoutError:
        return {"state":"unknown","note":"设备可能已开始切换网络，重连后查询结果"}
    return {"state":"accepted","note":"切换网络后重新连接，再查询配网结果"}


HANDLERS = {action:handler for handler,actions in (
    (camera,"photo raw_photo highlight zoom eis record_audio exposure record_start record_stop"),
    (accessories,"speaker lights mic_saved mic_scan mic_stop mic_select rc_key rc_vibration_get rc_vibration_set rc_calibrate_start rc_calibrate_stop"),
    (movement,"track_stop spotlight follow follow_parallel mission tracking_get tracking_set parameter_get parameter_set"),
    (maintenance,"ping version serial clock hms preview_get"),
    (network,"wifi_scan wifi_prepare wifi_commit wifi_result wifi_station wifi_station_result"),
) for action in actions.split()}
EXCLUSIVE = {"parameter_set","mission","tracking_set","wifi_prepare","wifi_commit","wifi_station"}


async def run(observer, command):
    request=command.get("id")
    action=command.get("action")
    if type(request) is not int or not isinstance(action,str) or action not in HANDLERS:
        return
    data=command.get("data",{})
    async def reply(**body):
        if audit := getattr(observer, "audit", None):
            result = body.get("result")
            detail = {key: result[key] for key in ("confirmed", "accepted", "ret_code", "sent")
                      if isinstance(result, dict) and type(result.get(key)) in (bool, int)}
            audit("device", action, "completed" if body.get("ok") else "failed", **detail)
        await observer.send("sdk_result",id=request,action=action,**body)
    if not isinstance(data,dict) or not observer.session_id or observer.closing or observer.power_only:
        await reply(ok=False,message="请先建立网页控制台的业务连接")
        return
    if (observer.sdk_tool_busy and action!="track_stop") or (action in EXCLUSIVE and observer.parameter_busy):
        await reply(ok=False,message="另一个设备操作正在进行")
        return
    if action!="track_stop":
        observer.sdk_tool_busy=True
    exclusive=action in EXCLUSIVE
    if exclusive:
        observer.parameter_busy=True
    try:
        result=await HANDLERS[action](observer,action,data)
        await reply(ok=True,result=result)
    except TimeoutError:
        await reply(ok=False,message="设备响应超时，执行结果未知")
    except ValueError as error:
        await reply(ok=False,message=str(error))
    except Exception:
        await reply(ok=False,message="操作中断，执行结果未知")
    finally:
        if exclusive:
            observer.parameter_busy=False
        if action!="track_stop":
            observer.sdk_tool_busy=False
