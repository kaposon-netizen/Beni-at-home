import unittest
from unittest.mock import Mock

try:
    from voice_dependency import MediaTransport, UCP_CH_CONTROL
except ModuleNotFoundError as error:
    if error.name != "nebi":
        raise
    MediaTransport = None


@unittest.skipUnless(MediaTransport, "optional voice dependencies unavailable")
class TransportTests(unittest.TestCase):
    def test_media_heartbeat_has_no_joystick_word(self):
        transport = MediaTransport("127.0.0.1", 9007)
        session = transport.client.session
        session.send_unreliable = Mock()
        session.send_heartbeat_probe()
        session.send_unreliable.assert_called_once_with(UCP_CH_CONTROL, b"\x00")
