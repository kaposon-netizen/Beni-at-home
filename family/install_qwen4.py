"""Install the pinned, multimodal Qwen4 weights used by the household service."""
import hashlib
from pathlib import Path
import subprocess
import tempfile

from local_gguf import FILES, PROJECTOR, REVIEW

REVISION = "85a51187d937d87d799be9a10fa30732ee31432c"
BASE = f"https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/{REVISION}"
PART1, PART2 = FILES[REVIEW]
ASSETS = [
    (f"UD-IQ3_XXS/{PART1}", PART1, "5dd9d1b30830d9573649aa1d2d2e5a6533e2f6c8eba27bd6e042c6a2adb50ecb"),
    (f"UD-IQ3_XXS/{PART2}", PART2, "419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4"),
    ("mmproj-F16.gguf", PROJECTOR, "3805de49141d2695d7d399ec67766b9f9d9b5f7b00050c1f3e78b3793be77ac6"),
]


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install():
    root = Path(__file__).resolve().parent / "data" / "local-models"
    root.mkdir(parents=True, exist_ok=True)
    for remote, filename, digest in ASSETS:
        target = root / filename
        if target.is_file() and checksum(target) == digest:
            continue
        with tempfile.TemporaryDirectory(dir=root) as staging:
            part = Path(staging) / filename
            subprocess.run(["curl", "--fail", "--location", "--retry", "3", "--output", str(part),
                            f"{BASE}/{remote}"], check=True)
            if checksum(part) != digest:
                raise ValueError(f"Checksum mismatch for {filename}")
            part.replace(target)


if __name__ == "__main__":
    install()
