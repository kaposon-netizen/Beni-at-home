#!/bin/zsh
set -eu
umask 077

model_dir="${0:A:h}/data/navigation-model"
runtime="$model_dir/llama-b12623/llama-server"
weights="$model_dir/Qwen-Drive-1.0-4B-Q4_K_M.gguf"
projector="$model_dir/mmproj-Qwen-Drive-1.0-4B-F16.gguf"

if [[ ! -x "$runtime" || ! -r "$weights" || ! -r "$projector" ]]; then
  print -u2 'Qwen-Drive 本机运行时、视觉问答权重或视觉投影器尚未安装。'
  exit 1
fi

exec "$runtime" --offline --host 127.0.0.1 --port 11437 --alias qwen-drive-4b \
  --model "$weights" --mmproj "$projector" --ctx-size 4096 --parallel 1 \
  --reasoning off --sleep-idle-seconds 120
