"""Atomic owner-only configuration shared by the two local services."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile

FAMILY = Path(__file__).resolve().parent
SDK_FIELDS = ("local_ip", "pair_id", "private_key", "public_key", "device_public_key")


def config_path(data_dir):
    data_dir = Path(data_dir).resolve()
    if data_dir == FAMILY / "data":
        return Path.home() / "Library" / "Application Support" / "Beni@home" / "config.json"
    return data_dir / "config.json"


def read_document(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return {}
    try:
        if path.suffix.lower() == ".md" and not text.startswith("{"):
            text = text[text.index("{"):text.rindex("}") + 1]
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except ValueError:
        raise ValueError("配置文件需要有效的 JSON 对象") from None


def conversation_language(path=None):
    value = read_document(path or config_path(FAMILY / "data")).get("language")
    return "en" if value == "en" else "zh-CN"


def ensure_config(data_dir, *, destination=None, legacy_sdk=None):
    """First use imports only recognized Beni settings; subsequent starts trust the new file."""
    data_dir = Path(data_dir).resolve()
    path = Path(destination) if destination is not None else config_path(data_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked_update(path) as document:
        if path.exists():
            if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
                raise ValueError("配置文件版本无效，需要 schema_version 1")
            if any(not isinstance(document.get(section, {}), dict)
                   for section in ("sdk", "models", "cloud_defaults", "guardian", "clawbot")):
                raise ValueError("配置分区需要 JSON 对象")
            if path.stat().st_mode & 0o077:
                path.chmod(0o600)
        else:
            template = read_document(FAMILY.parent / "beni-config.example.json")
            if template.get("schema_version") != 1:
                raise ValueError("缺少有效的默认配置模板")
            if legacy_sdk is None:
                env_legacy = os.environ.get("BENI_LEGACY_SDK_PATH", "").strip()
                legacy_sdk = Path(env_legacy) if env_legacy else (data_dir / "beni-private.json")
            old = read_document(legacy_sdk)
            sdk = old.get("sdk", old)
            template["sdk"].update({k: sdk[k] for k in SDK_FIELDS if k in sdk})
            studio = read_document(data_dir / "studio.json")
            for section in ("models", "guardian", "clawbot"):
                saved = old.get(section, studio.get(section, {}))
                if not isinstance(saved, dict):
                    raise ValueError("旧配置分区格式无效")
                if section == "models":
                    template[section].update({k:v for k,v in saved.items() if k in template[section]})
                elif saved:
                    template[section] = saved
            cloud = old.get("cloud_defaults")
            if cloud is None:
                legacy_cloud = read_document(data_dir / "cloud-chat.json")
                # Historical external-project pointers are not Beni credentials.
                cloud = legacy_cloud if legacy_cloud.get("model") else {}
            template["cloud_defaults"].update({k:v for k,v in cloud.items()
                                                if k in template["cloud_defaults"]})
            document.update(template)
    return path


@contextmanager
def locked_update(path):
    path = Path(path)
    lock = path.with_name("." + path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("请选择普通配置文件")
        original = read_document(path)
        data = dict(original)
        yield data
        if original == data and path.exists():
            return
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".beni-private-",
                                         encoding="utf-8", delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
