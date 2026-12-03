"""Credentials stay in this local process; authenticate with external PSK only."""
import base64
import ipaddress
import json
from pathlib import Path
import ssl

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def load_credentials(path: Path, ip_override=None):
    text = path.read_text(encoding="utf-8-sig").strip()
    try:
        credentials = json.loads(text)
    except json.JSONDecodeError:
        try:
            credentials = json.loads(text[text.index("{"):text.rindex("}") + 1])
        except (ValueError, json.JSONDecodeError):
            raise ValueError("凭据文件不是有效的 JSON") from None
    if not isinstance(credentials, dict):
        raise ValueError("凭据必须为 JSON 对象")
    sdk = credentials.get("sdk", credentials)
    if not isinstance(sdk, dict):
        raise ValueError("SDK 凭据格式无效")
    return validate_credentials(sdk, ip_override)


def validate_credentials(credentials, ip_override=None):
    try:
        ip = str(ipaddress.IPv4Address(ip_override or credentials.get("local_ip", "")))
    except (ValueError, TypeError):
        raise ValueError("SDK 凭据缺少有效的设备 IPv4 地址") from None

    def raw(name, size):
        try:
            value = base64.b64decode(credentials[name], validate=True)
            if len(value) != size:
                raise ValueError()
            return value
        except (KeyError, ValueError, TypeError):
            raise ValueError(f"凭据字段 {name} 缺失或编码/长度不正确") from None

    private = X25519PrivateKey.from_private_bytes(raw("private_key", 32))
    if private.public_key().public_bytes_raw() != raw("public_key", 32):
        raise ValueError("客户端公私钥不匹配")
    secret = private.exchange(X25519PublicKey.from_public_bytes(raw("device_public_key", 32)))
    psk = HKDF(algorithm=hashes.SHA256(), length=32, salt=raw("pair_id", 16),
        info=b"Beni LAN TLS 1.3 external PSK v1").derive(secret)
    return ip, psk


def tls_context(psk):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # Protocol uses PSK, not certificate auth.
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.set_psk_client_callback(lambda hint: ("Beni-SDK-v1", psk))
    return context


def check_tls(writer):
    connection = writer.get_extra_info("ssl_object")
    if (connection.version() != "TLSv1.3" or connection.getpeercert(binary_form=True)
            or connection.cipher()[0] != "TLS_AES_128_GCM_SHA256"):
        raise RuntimeError("机器人未使用规定的 TLS 1.3 PSK 认证")
