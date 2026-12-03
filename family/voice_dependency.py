"""Beni's read-only transport adapter for authenticated audio and preview."""
from nebi.transport.ucp import UcpClient
from nebi.transport.ucp_codec import UCP_CH_CONTROL
from nebi.transport.zenoh_tunnel import ZenohUcpClientTunnel


UCP_DEFAULT_PORT = 9007


class MediaTransport:
    def __init__(self, host, port, *, on_audio=None, on_video=None):
        self.client = UcpClient(host, port, on_audio_frame=on_audio,
                                on_video_frame=self._video_callback(on_video))
        self.tunnel = ZenohUcpClientTunnel(lambda: self.client.session)
        session = self.client.session
        session.on_zenoh_frame = self.tunnel.on_ucp_zenoh_frame

        def heartbeat(_liveview=None):
            # Control-channel joystick words are eight bytes. Media sessions
            # must send only the one-byte transport heartbeat.
            session.send_unreliable(UCP_CH_CONTROL, b"\x00")

        session.send_heartbeat_probe = heartbeat

    @staticmethod
    def _video_callback(callback):
        if callback is None:
            return None
        return lambda frame, _keyframe, _timestamp: callback(frame)

    @property
    def audio_packets(self):
        return self.client.session.audio_frames_rx

    async def start(self):
        await self.client.connect(timeout=5, retries=1)
        return await self.tunnel.start_link()

    async def wait_ready(self, timeout):
        await self.tunnel.complete_ready_barrier(timeout=timeout)

    async def close(self):
        try:
            await self.tunnel.close()
        finally:
            await self.client.close()
