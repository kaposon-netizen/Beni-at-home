"""Local, opt-in family identity templates and confidence-based matching."""
import asyncio
from array import array
import io
import json
import math
from pathlib import Path
import sys
import wave

ROOT = Path(__file__).resolve().parent
MODELS = ROOT / "data/biometrics"
RUNTIME = ROOT / "data/ucp-venv/bin/python"
CONSOLE_RUNTIME = ROOT.parent / "console/.venv/bin/python"
DIMENSIONS = {"face": 128, "voice": 192}
MODEL_FILES = {"face": ("yunet.onnx", "sface.onnx"), "voice": ("campplus.onnx",)}


def _runtime_for(kind):
    base = "face" if kind == "faces" else kind
    if RUNTIME.is_file():
        return RUNTIME
    if base == "face" and CONSOLE_RUNTIME.is_file():
        return CONSOLE_RUNTIME
    return RUNTIME


def match(templates, vector, minimum, margin):
    if vector is None:
        return None
    scores = sorted(((max(sum(x * y for x, y in zip(sample, vector)) for sample in samples), person)
                     for person, samples in templates.items() if samples), reverse=True)
    if not scores or scores[0][0] < minimum or len(scores) > 1 and scores[0][0] - scores[1][0] < margin:
        return None
    return scores[0][1]


def normalized(vector, kind):
    if len(vector) != DIMENSIONS[kind] or not all(math.isfinite(x) for x in vector):
        raise ValueError("本机身份特征格式不正确")
    norm = math.sqrt(sum(x * x for x in vector))
    if norm < 1e-9:
        raise ValueError("本机身份特征不足")
    return [float(x / norm) for x in vector]


def enrollment_pcm(data):
    try:
        with wave.open(io.BytesIO(data)) as source:
            rate = source.getframerate()
            if source.getsampwidth() != 2 or source.getnchannels() != 1 or rate not in (16000, 24000, 44100, 48000):
                raise ValueError()
            if not 2 * rate <= source.getnframes() <= 8 * rate:
                raise ValueError()
            pcm = source.readframes(source.getnframes())
    except (EOFError, wave.Error, ValueError):
        raise ValueError("请选择 2–8 秒的单声道 16 位 PCM WAV 录音") from None
    return pcm, rate


def model_available(kind):
    base = "face" if kind == "faces" else kind
    return _runtime_for(base).is_file() and all((MODELS / name).is_file() for name in MODEL_FILES[base])


def _trim_voice_pcm(data, sample_rate=48000):
    """Bound long spoken turns (>8 s) to the highest-energy 8-second PCM16 window (<=900 KB)."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return data
    rate = max(8000, int(sample_rate))
    max_bytes = (min(900_000, 8 * rate * 2) // 2) * 2
    if len(data) <= max_bytes:
        return bytes(data)
    even = memoryview(data)[: (len(data) // 2) * 2]
    if len(even) <= max_bytes:
        return bytes(even)
    chunk_bytes = max(2, (rate * 2 // 2) * 2)
    window_chunks = max(1, max_bytes // chunk_bytes)
    energies = []
    for off in range(0, len(even) - chunk_bytes + 1, chunk_bytes):
        samples = array("h")
        samples.frombytes(even[off : off + chunk_bytes])
        # Stride by 8 samples for <0.2 ms energy scan across multi-second turns
        sub = samples[::8]
        energies.append(sum(s * s for s in sub) / max(1, len(sub)))
    if len(energies) <= window_chunks:
        return bytes(even[:max_bytes])
    best_idx = max(
        range(len(energies) - window_chunks + 1),
        key=lambda idx: sum(energies[idx : idx + window_chunks]),
    )
    start = best_idx * chunk_bytes
    return bytes(even[start : start + max_bytes])


async def _run_biometric_worker(kind, data, sample_rate=48000):
    base = "face" if kind == "faces" else kind
    if not model_available(base):
        raise ValueError("Mac 尚未安装本机身份识别模型")
    if kind == "voice":
        data = _trim_voice_pcm(data, sample_rate)
    runtime = _runtime_for(kind)
    process = await asyncio.create_subprocess_exec(str(runtime), __file__, kind, str(sample_rate),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(data), 5)
        try:
            result = json.loads(output)
        except ValueError:
            raise ValueError("本机身份识别失败") from None
        if not isinstance(result, dict) or process.returncode or "error" in result:
            raise ValueError(result.get("error", "本机身份识别失败") if isinstance(result, dict) else "本机身份识别失败")
        return result
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def embed(kind, data, sample_rate=48000):
    result = await _run_biometric_worker(kind, data, sample_rate)
    return normalized(result["vector"], kind)


async def embed_faces(data):
    result = await _run_biometric_worker("faces", data)
    return [normalized(vec, "face") for vec in result.get("vectors", [])]


def _decode_face_image(data):
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("请提供有效的 JPEG")
    height, width = image.shape[:2]
    if max(height, width) > 960:
        scale = 960 / max(height, width)
        image = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
    return image


def face_features(data):
    import cv2

    image = _decode_face_image(data)
    height, width = image.shape[:2]
    detector = cv2.FaceDetectorYN.create(str(MODELS / "yunet.onnx"), "", (width, height), 0.86)
    _, faces = detector.detect(image)
    if faces is None or len(faces) != 1 or min(faces[0][2:4]) < 56:
        raise ValueError("画面需要有且只有一张清晰、正面的人脸")
    model = cv2.FaceRecognizerSF.create(str(MODELS / "sface.onnx"), "")
    return model.feature(model.alignCrop(image, faces[0])).reshape(-1).tolist()


def multi_face_features(data):
    import cv2

    image = _decode_face_image(data)
    height, width = image.shape[:2]
    detector = cv2.FaceDetectorYN.create(str(MODELS / "yunet.onnx"), "", (width, height), 0.82)
    _, faces = detector.detect(image)
    if faces is None or len(faces) == 0:
        return []
    valid = sorted((face for face in faces if min(face[2:4]) >= 48), key=lambda f: float(f[2] * f[3]), reverse=True)[:6]
    if not valid:
        return []
    model = cv2.FaceRecognizerSF.create(str(MODELS / "sface.onnx"), "")
    return [model.feature(model.alignCrop(image, face)).reshape(-1).tolist() for face in valid]


def voice_features(data, rate):
    import numpy as np
    import sherpa_onnx

    samples = array("h")
    samples.frombytes(data)
    audio = np.asarray(samples, dtype=np.float32) / 32768
    # Avoid matching whispers, brief responses or the tail of an empty turn.
    window = rate // 50
    frames = audio[:len(audio) // window * window].reshape(-1, window)
    if np.count_nonzero(np.sqrt(np.mean(frames * frames, axis=1)) >= 0.008) < 65:
        raise ValueError("可用的说话声太短，请在安静处多说几个字")
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(MODELS / "campplus.onnx"), num_threads=2, provider="cpu"))
    stream = extractor.create_stream()
    stream.accept_waveform(rate, audio)
    stream.input_finished()
    if not extractor.is_ready(stream):
        raise ValueError("声纹样本长度不足")
    return list(extractor.compute(stream))


if __name__ == "__main__":
    kind, rate = sys.argv[1], int(sys.argv[2])
    try:
        data = sys.stdin.buffer.read(900_001)
        if not 0 < len(data) <= 900_000:
            raise ValueError("身份样本大小超限")
        if kind == "faces":
            vectors = [normalized(vec, "face") for vec in multi_face_features(data)]
            print(json.dumps({"vectors": vectors}))
        else:
            vector = face_features(data) if kind == "face" else voice_features(data, rate)
            print(json.dumps({"vector": normalized(vector, kind)}))
    except ValueError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        sys.exit(1)
    except Exception:
        print(json.dumps({"error": "本机身份模型无法处理此样本"}, ensure_ascii=False))
        sys.exit(1)
