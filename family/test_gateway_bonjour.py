"""The Wi-Fi endpoint and TLS identity must survive a change of LAN address."""
import hashlib
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509

from gateway import configure, gateway_identity


class BonjourGatewayTests(unittest.TestCase):
    def test_address_independent_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DHCP-independent configuration")):
                first = configure("family-mac.local", root)
                second = configure("family-mac.local", root)
            self.assertEqual(first, second)
            cert = x509.load_pem_x509_certificate((root / "data/gateway-cert.pem").read_bytes())
            sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            self.assertEqual(list(sans), [gateway_identity("family-mac.local")])
            self.assertEqual(first["url"], "https://family-mac.local:8773")
            self.assertFalse(sans.get_values_for_type(x509.IPAddress))

    def test_migration_preserves_household_key_and_pairings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = configure("192.168.1.10", root)
            key = (root / "data/gateway-key.pem").read_bytes()
            clients = root / "data/clients.json"
            clients.write_text("{}")
            new = configure("family-mac.local", root, migrate=True)
            self.assertNotEqual(legacy["certificate_sha256"], new["certificate_sha256"])
            self.assertEqual(key, (root / "data/gateway-key.pem").read_bytes())
            self.assertEqual(clients.read_text(), "{}")
            pem = (root / "data/gateway-cert.pem").read_text()
            self.assertEqual(hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest(), new["certificate_sha256"])
