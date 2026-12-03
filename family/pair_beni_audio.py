"""One-time, button-authorized BLE pairing for Beni's local audio session."""
import asyncio
import argparse
import json
from ipaddress import IPv4Address

from bleak import BleakClient
from nebi import ble
from nebi.exceptions import NebiError


def gatt_audio_pair(services):
    for service_id in (ble.NEBI_BLE_SERVICE_UUID, ble.NEBI_BLE_ALT_SERVICE_UUID):
        service = services.get_service(service_id)
        if service is None:
            continue
        prefix, suffix = service_id.split("fff0")
        write = service.get_characteristic(prefix + "fff1" + suffix)
        notify = service.get_characteristic(prefix + "fff3" + suffix)
        if write and notify and "write-without-response" in write.properties and "notify" in notify.properties:
            return write, notify
    return None


async def pair(on_wait, *, button_seconds=60):
    # FFF0 is also advertised by unrelated peripherals. Only pair with Beni's
    # named firmware advertisement and confirm the service layout before writing.
    devices = [device for device in await ble.NebiBleClient.scan(timeout=5)
               if device.name.startswith(ble.ROBOT_BLE_NAME_PREFIXES)]
    if len(devices) != 1:
        return "no_beni" if not devices else "multiple_beni"
    device = devices[0]
    client = ble.NebiBleClient(security_mode="md-ts")
    client.connected_address = device.address
    client.connected_name = device.name
    async with BleakClient(device.address, timeout=12) as adapter:
        channels = gatt_audio_pair(adapter.services)
        if not channels:
            return "missing_gatt"
        write, notify = channels

        async def send(cmd_id, payload=b"", *, flags=ble.BLE_FLAG_REQUEST):
            await adapter.write_gatt_char(write, ble.encode_ble_frame(cmd_id, payload, flags=flags), response=False)

        await adapter.start_notify(notify, lambda _, data: client._on_notify_bytes(data))
        try:
            client._write_raw_frame = send
            if await client.perform_md_ts_handshake(initial_probe_timeout=4, wait_for_button_sec=button_seconds,
                                                   on_awaiting_button=on_wait):
                return "paired"
            return "not_paired"
        finally:
            if adapter.is_connected:
                await adapter.stop_notify(notify)


async def ensure_authorized(host, on_wait):
    from ucp_listen import AudioAuthorizationRequired, paired_identity
    try:
        paired_identity(host)
    except AudioAuthorizationRequired:
        return await pair(on_wait)
    return "identity_available"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="授权 Mac 接收 Beni 的机身声音")
    parser.add_argument("--if-needed", type=IPv4Address, metavar="IP")
    args = parser.parse_args()

    def emit(status):
        print(json.dumps({"stage": status}), flush=True)

    try:
        def on_wait():
            emit("awaiting_button")

        work = ensure_authorized(str(args.if_needed), on_wait) if args.if_needed else pair(on_wait)
        stage = asyncio.run(asyncio.wait_for(work, 95))
    except NebiError as error:
        stage = error.code
    except TimeoutError:
        stage = "timeout"
    except Exception as error:
        stage = type(error).__name__
    emit(stage)
    raise SystemExit(0 if stage in {"paired", "identity_available"} else 1)
