#!/bin/sh
# Install the fixed Beni voice model alongside the local audio runtime.
set -eu
umask 077
family_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
data_dir="$family_dir/data"
mkdir -p "$data_dir"
chmod 700 "$data_dir"
if [ "${1:-}" = "--paraformer" ]; then
    destination="$data_dir/paraformer-small"
    [ ! -L "$destination" ] || { echo "复核模型安装目录不能是符号链接" >&2; exit 1; }
    model_digest=3ef6c19369b912f7caf3cef8e545c5ccd1a33d9d7ec792a46668dc41c4b229ec
    tokens_digest=4b2d964e18b9cf139b473003b6698fb2ed9a2a5ec55b93daa677b28f578897aa
    matches(){
        [ -f "$1" ] && checksum=$(shasum -a 256 < "$1") && [ "${checksum%% *}" = "$2" ]
    }
    if matches "$destination/model.int8.onnx" "$model_digest" &&
       matches "$destination/tokens.txt" "$tokens_digest"; then exit 0; fi
    stage=$(mktemp -d "$data_dir/.paraformer-install.XXXXXX")
    trap 'rm -rf "$stage"' EXIT
    for filename in model.int8.onnx tokens.txt; do
        if [ "$#" -eq 2 ]; then
            cp "$2/$filename" "$stage/$filename"
        else
            curl -fL --retry 2 --output "$stage/$filename" "https://huggingface.co/csukuangfj/sherpa-onnx-paraformer-zh-small-2024-03-09/resolve/main/$filename"
        fi
    done
    matches "$stage/model.int8.onnx" "$model_digest" && matches "$stage/tokens.txt" "$tokens_digest" ||
        { echo "Paraformer 动作复核模型校验失败" >&2; exit 1; }
    if [ -d "$destination" ]; then
        mv "$stage/model.int8.onnx" "$stage/tokens.txt" "$destination/"
    else
        mv "$stage" "$destination"
    fi
    exit 0
fi
if [ "${1:-}" = "--install" ]; then
    stage=$(mktemp -d "$data_dir/.voice-dependencies.XXXXXX")
    trap 'rm -rf "$stage"' EXIT

    export_revision(){
        dependency=$1 upstream=$2 revision=$3 path=$4
        checkout="$stage/$dependency"
        if ! git -C "$checkout" cat-file -e "$revision^{commit}" 2>/dev/null; then
            checkout="$stage/$dependency"
            git init --quiet "$checkout"
            git -C "$checkout" fetch --quiet --no-tags --depth=1 "$upstream" "$revision"
        fi
        git -C "$checkout" archive --output="$stage/$dependency.tar" "$revision" "$path"
        tar -xf "$stage/$dependency.tar" -C "$stage"
    }

    export_revision nebi https://github.com/lukaville/nebi.git \
        b0b73b3b39cc5d341e84e8f425763f9878428c97 nebi-lib
    sh "$family_dir/deploy_voice.sh" --wake
    sh "$family_dir/deploy_voice.sh" --paraformer
    uv pip install --python "$data_dir/ucp-venv/bin/python" --reinstall-package nebi-lib "$stage/nebi-lib"
    runtime="$data_dir/asr-venv"
    if [ ! -x "$runtime/bin/python" ]; then uv venv --python 3.12 "$runtime"; fi
    uv pip install --python "$runtime/bin/python" 'mlx-whisper==0.4.3'
    "$runtime/bin/python" - <<'PY'
from huggingface_hub import snapshot_download

snapshot_download("mlx-community/whisper-small-mlx",
                  revision="45f3915923c7a79a5a5b5a7d909d39aeb0e5630e",
                  ignore_patterns=["*.md", ".gitattributes"])
PY
    sh "$family_dir/deploy_voice.sh" --pet
    PYTHONPATH="$family_dir" "$data_dir/ucp-venv/bin/python" -c 'from voice_dependency import MediaTransport'
    PYTHONPATH="$family_dir" "$runtime/bin/python" -c 'import mlx_whisper; from voice_input import whisper_model; whisper_model()'
    printf '%s\n' '语音运行环境已准备好。首次机身通话需要独立授权，安装不会连接 Beni。'
    exit 0
fi
if [ "${1:-}" = "--wake" ] || [ "${1:-}" = "--vad" ]; then
    runtime="$data_dir/ucp-venv"
    if [ ! -x "$runtime/bin/python" ]; then
        uv venv --python 3.12 "$runtime"
    fi
    if ! "$runtime/bin/python" -c 'import av, cv2, numpy, sherpa_onnx' 2>/dev/null; then
        uv pip install --python "$runtime/bin/python" 'sherpa-onnx==2.0.3' 'av>=13' 'opencv-python-headless>=4.9' numpy
    fi
    vad="$data_dir/silero_vad.onnx"
    vad_digest=9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6
    checksum=""
    if [ -s "$vad" ]; then checksum=$(shasum -a 256 < "$vad"); fi
    if [ "${checksum%% *}" != "$vad_digest" ]; then
        staged_vad=$(mktemp "$data_dir/.silero-vad.XXXXXX")
        trap 'rm -f "$staged_vad"' EXIT
        if [ "$1" = "--vad" ] && [ "$#" -eq 2 ]; then
            cp "$2" "$staged_vad"
        else
            curl -fL --retry 2 --output "$staged_vad" https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx
        fi
        checksum=$(shasum -a 256 < "$staged_vad")
        [ "${checksum%% *}" = "$vad_digest" ] || { echo "人声检测模型校验失败" >&2; exit 1; }
        mv "$staged_vad" "$vad"
        trap - EXIT
    fi
    if [ "$1" = "--vad" ]; then exit 0; fi
fi
if [ "${1:-}" = "--pet" ]; then
    runtime="$data_dir/pet-tts-venv"
    if [ ! -x "$runtime/bin/python" ]; then
        uv venv --python /opt/homebrew/bin/python3.12 "$runtime"
    fi
    uv pip install --python "$runtime/bin/python" 'mlx-audio==0.6.8'
    "$runtime/bin/python" - "$data_dir/pet-tts-model" <<'PY'
from huggingface_hub import snapshot_download
import sys

snapshot_download("mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit",
                  revision="5c390979e4b93af5f2932f90742ca99c7dd04687",
                  local_dir=sys.argv[1], max_workers=4, ignore_patterns=["*.md", ".gitattributes"])
PY
    exit 0
fi
model=kokoro-int8-multi-lang-v1_0
digest=72c347230107ef8a31098ec4d468a605244beef5f1ed00db97efa13518800653
release=tts-models
destination=$model
if [ "${1:-}" = "--wake" ]; then
    shift
    model=sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01
    digest=b2f7c89690dc8ce4c6ed6afeab7cd800c36ad1421fb6b6302b4a4b194cf7f35f
    release=kws-models
    destination=wake-zh
fi
if [ "$destination" = "wake-zh" ]; then
    complete=true
    for file in tokens.txt encoder.onnx decoder.onnx joiner.onnx; do
        [ -s "$data_dir/$destination/$file" ] || complete=false
    done
    if [ "$complete" = true ]; then exit 0; fi
elif [ -s "$data_dir/$model/model.int8.onnx" ] && [ -s "$data_dir/$model/voices.bin" ]; then
    echo "Beni 音色目录已存在：$data_dir/$model"
    exit 0
fi
stage=$(mktemp -d "$data_dir/.voice-install.XXXXXX")
trap 'rm -rf "$stage"' EXIT
if [ "$#" -eq 1 ]; then
    archive=$1
else
    archive="$stage/model.tar.bz2"
    curl -fL --retry 2 --output "$archive" "https://github.com/k2-fsa/sherpa-onnx/releases/download/$release/$model.tar.bz2"
fi
actual=$(shasum -a 256 < "$archive")
[ "${actual%% *}" = "$digest" ] || { echo "Beni 语音模型校验失败" >&2; exit 1; }
tar -xjf "$archive" -C "$stage"
if [ "$destination" = "wake-zh" ]; then
    mkdir -p "$data_dir/$destination"
    for part in encoder decoder joiner; do
        suffix=.int8
        if [ "$part" = decoder ]; then suffix=""; fi
        mv "$stage/$model/$part-epoch-12-avg-2-chunk-16-left-64$suffix.onnx" "$data_dir/$destination/$part.onnx"
    done
    mv "$stage/$model/tokens.txt" "$data_dir/$destination/tokens.txt"
else
    python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$stage/$model" "$data_dir/$model"
fi
