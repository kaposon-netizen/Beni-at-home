"""Explicit local calibration preset and restoration of saved limits.

Device settings persist. Save all six original values before the first write,
match replies by session/route/sequence, and independently read back each value.
An uncertain update is queried once and is never automatically replayed.
"""
import asyncio
import json
import math
import os
from pathlib import Path
import re
import secrets
import time

from control import motion_power_safe

PARAMETERS=(1,2,3,16,17,18)
MOTION_PARAMETERS=(1,2,3)
BACKUP_NAME=re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.json")


def idle_guard(observer, *, confirmed_unplugged=False):
    control_lock = getattr(observer, "control_lock", None)
    if (observer.closing or observer.control.armed or observer.arm_busy
            or (control_lock is not None and control_lock.locked())):
        raise ValueError('请先停用遥控，等待机器人静止后再设置参数')
    if getattr(getattr(observer, "spotlight", None), "owner", None):
        raise ValueError('请先结束云台跟拍再设置参数')
    if reason:=observer.gate():raise ValueError(reason)
    robot=observer.latest.get('Robot',{}).get('data',{})
    power=observer.latest.get('Pmu',{}).get('data',{})
    if robot.get('velocity')!=0 or robot.get('robot_state') not in (0,3):
        raise ValueError('参数设置需要机器人静止且没有起身或收纳动作')
    bits=power.get('power_bits')
    if confirmed_unplugged:
        scheduler=observer.latest.get('Scheduler',{}).get('data',{})
        if (robot.get('robot_state')!=0 or scheduler.get('is_locked')!=1
                or observer.preview or observer.preview_pending is not None):
            raise ValueError('现场拔线确认仅用于已收纳锁定且图传关闭的参数设置')
        if type(bits) is not int or bits not in (0,1):
            raise ValueError('检测到正在充电、充电通路开启或电源状态未知')
    elif not motion_power_safe(bits):
        raise ValueError('请先断开外部供电并停止充电')
    if power.get('soc',0)<20:raise ValueError('电量不足，不开始低速标定设置')
    return bits


async def request(observer,key,name,values,response):
    seq=await observer.publish(key,name,values,response)
    try:return await asyncio.wait_for(observer.request_waiters[seq],5)
    finally:
        observer.request_waiters.pop(seq,None);observer.pending.pop(seq,None)


async def query(observer,pid):
    result=await request(observer,'app/cmd/parameter/query_req','ParameterQueryReq',
        {'mode_type':1,'param_id':pid,'reserved':b'\0\0'},'ParameterQueryRsp')
    value=result.get('param_value')
    if result.get('ret_code')!=0 or result.get('mode_type')!=1 or result.get('param_id')!=pid or type(value) not in (int,float) or not math.isfinite(value):
        raise ValueError('参数查询结果缺失或不匹配')
    return value


def save(path,record):
    # Exclusive creation protects originals; subsequent audit updates are atomic.
    temporary=path.with_suffix('.tmp')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as file:
        json.dump(record,file,ensure_ascii=False,indent=2);file.flush();os.fsync(file.fileno())
    os.replace(temporary,path)


async def apply_limit(observer, path, record, pid, target):
    update={'param_id':pid,'target':target,'ack':'unknown'}
    record['updates'].append(update)
    save(path,record)
    try:
        result=await request(observer,'app/cmd/parameter/update_req','ParameterUpdateReq',
            {'mode_type':1,'param_id':pid,'param_value':target,'reserved':b'\0\0'},'ParameterUpdateRsp')
        update['ack']=result.get('ret_code','missing')
    except TimeoutError:
        update['readback']=await query(observer,pid)
        raise ValueError('参数更新回执超时，已查询实际值；结果未完全确认，不重发') from None
    finally:
        save(path,record)
    update['readback']=await query(observer,pid)
    save(path,record)
    if update['ack']!=0 or not math.isclose(update['readback'],target,abs_tol=1e-5):
        raise ValueError('参数更新未同时通过回执和读回确认，停止设置')


async def prepare_limits(observer,directory,*,confirmed_unplugged=False):
    if getattr(observer,'parameter_busy',False):raise ValueError('另一参数设置正在进行')
    initial_bits=idle_guard(observer,confirmed_unplugged=confirmed_unplugged)
    observer.parameter_busy=True
    record={'started_at':time.time(),'operation':'prepare','original':{},'updates':[],'verified':False,
            'physical_unplugged_confirmed':confirmed_unplugged,'initial_power_bits':initial_bits}
    path=None
    try:
        for pid in PARAMETERS:
            idle_guard(observer,confirmed_unplugged=confirmed_unplugged)
            record['original'][str(pid)]=await query(observer,pid)
        original=record['original']
        if not 0<original['1']<=8 or not 30<=original['2']<=250 or original['3'] not in (1,2,3):
            raise ValueError('设备原始运动参数不在文档范围，未写入')
        targets={1:min(original['1'],.08),2:30.,3:1.}
        record['targets']={str(pid):value for pid,value in targets.items()}
        directory=Path(directory);directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        path=directory/(time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+secrets.token_hex(4)+'.json')
        save(path,record)  # If the backup fails, no device setting is changed.
        for pid,target in targets.items():
            idle_guard(observer,confirmed_unplugged=confirmed_unplugged)
            current=await query(observer,pid)
            if not math.isclose(current,original[str(pid)],abs_tol=1e-5):
                raise ValueError('参数被其他控制端修改，停止设置')
            if math.isclose(current,target,abs_tol=1e-5):continue
            idle_guard(observer,confirmed_unplugged=confirmed_unplugged)
            await apply_limit(observer,path,record,pid,target)
        record['actual']={str(pid):await query(observer,pid) for pid in PARAMETERS}
        idle_guard(observer,confirmed_unplugged=confirmed_unplugged)
        if any(not math.isclose(record['actual'][str(pid)],target,abs_tol=1e-5) for pid,target in targets.items()):
            raise ValueError('低速参数复核未通过')
        if any(not math.isclose(record['actual'][str(pid)],original[str(pid)],abs_tol=1e-5) for pid in (16,17,18)):
            raise ValueError('其他运动参数发生变化，停止标定')
        record['verified']=True;save(path,record)
        return {'verified':True,'actual':record['actual'],'backup':str(path),'persistent':True}
    except Exception as error:
        record['error']=str(error)[:250]
        if path:save(path,record)
        raise
    finally:observer.parameter_busy=False


def read_restore_backup(directory, name):
    if not isinstance(name,str) or not BACKUP_NAME.fullmatch(name):
        raise ValueError('请选择本机保存的低速标定备份文件名')
    path=Path(directory)/name
    try:
        if path.is_symlink():
            raise ValueError('备份必须是本机标定目录里的文件')
        record=json.loads(path.read_text())
    except (OSError,UnicodeError,json.JSONDecodeError) as error:
        raise ValueError('无法读取低速标定备份') from error
    if (not isinstance(record,dict)
            or (record.get('verified') is not True and record.get('operation') != 'prepare')):
        raise ValueError('备份需要经过设备回执和读回核验')
    original=record.get('original')
    if (not isinstance(original,dict) or set(original)!={str(pid) for pid in PARAMETERS}
            or any(type(value) not in (int,float) or not math.isfinite(value) for value in original.values())
            or not (0<original['1']<=8 and 30<=original['2']<=250 and original['3'] in (1,2,3))):
        raise ValueError('备份中的原始运动参数缺失或超出范围')
    preset={'1':min(original['1'],.08),'2':30.,'3':1.}
    if record.get('targets') != preset:
        raise ValueError('备份缺少一致的低速标定目标')
    if record.get('verified') is not True:
        updates = record.get('updates')
        expected = [pid for pid in MOTION_PARAMETERS
                    if not math.isclose(original[str(pid)], preset[str(pid)], abs_tol=1e-5)]
        if (not isinstance(updates, list) or not 0 < len(updates) <= len(expected)
                or any(not isinstance(update, dict) or update.get('param_id') != pid
                       or update.get('target') != preset[str(pid)]
                       for update, pid in zip(updates, expected))):
            raise ValueError('未完成的备份缺少一致的参数写入记录')
        return original, {str(pid): preset[str(pid)] for pid in expected[:len(updates)]}
    actual=record.get('actual')
    if (not isinstance(actual,dict)
            or any(type(actual.get(key)) not in (int,float) or not math.isclose(actual[key],value,abs_tol=1e-5)
                   for key,value in (original|preset).items())):
        raise ValueError('备份缺少一致的原始读数和低速标定结果')
    return original,preset


def restore_guard(observer):
    power = observer.latest.get('Pmu', {}).get('data', {})
    confirmed_unplugged = (type(power.get('power_bits')) is int and power['power_bits'] == 1
                           and observer.manual_unplugged_allowed())
    bits=idle_guard(observer, confirmed_unplugged=confirmed_unplugged)
    robot=observer.latest['Robot']['data']
    scheduler=observer.latest['Scheduler']['data']
    if (robot['robot_state']!=0 or scheduler.get('is_locked')!=1 or observer.preview
            or observer.preview_pending is not None or getattr(getattr(observer,'spotlight',None),'owner',None)):
        raise ValueError('恢复限速需要机身已收纳、停稳、锁定，并关闭图传和跟拍')
    return bits


async def restore_limits(observer,directory,backup_name,*,confirmed=False):
    """Restore only the limits recorded by an explicitly selected calibration."""
    if confirmed is not True:
        raise ValueError('请确认所选备份来自当前这台 Beni 后再恢复限速')
    if getattr(observer,'parameter_busy',False):
        raise ValueError('另一参数设置正在进行')
    initial_bits=restore_guard(observer)
    originals,preset=read_restore_backup(directory,backup_name)
    observer.parameter_busy=True
    path=None
    record={'started_at':time.time(),'operation':'restore','restore_from':backup_name,
            'original':{},'targets':{str(pid):originals[str(pid)] for pid in MOTION_PARAMETERS},
            'initial_power_bits':initial_bits,'physical_unplugged_confirmed':initial_bits==1,
            'updates':[],'actual':{},'verified':False}
    try:
        for pid in PARAMETERS:
            restore_guard(observer)
            key=str(pid)
            current=await query(observer,pid)
            if not any(math.isclose(current,value,abs_tol=1e-5) for value in
                       (originals[key],preset.get(key,originals[key]))):
                raise ValueError(f'参数 {pid} 与备份不符，停止恢复')
            record['original'][key]=current
        path=Path(directory)/(time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-restore-'+secrets.token_hex(4)+'.json')
        save(path,record)
        for pid in MOTION_PARAMETERS:
            restore_guard(observer)
            key=str(pid)
            current=await query(observer,pid)
            if not math.isclose(current,record['original'][key],abs_tol=1e-5):
                raise ValueError(f'参数 {pid} 已被其他控制端修改，停止恢复')
            if not math.isclose(current,originals[key],abs_tol=1e-5):
                restore_guard(observer)
                await apply_limit(observer,path,record,pid,originals[key])
        for pid in PARAMETERS:
            restore_guard(observer)
            record['actual'][str(pid)]=await query(observer,pid)
        restore_guard(observer)
        if any(not math.isclose(record['actual'][key],value,abs_tol=1e-5) for key,value in originals.items()):
            raise ValueError('恢复后的运动参数读回与备份不一致')
        record['verified']=True
        save(path,record)
        return {'verified':True,'actual':record['actual'],'backup':str(path),'persistent':True}
    except Exception as error:
        record['error']=str(error)[:250]
        if path:
            save(path,record)
        raise
    finally:
        observer.parameter_busy=False
