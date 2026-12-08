#!/bin/sh
# t391u: (re)fetch the SD-Turbo image model + TAESD from Hugging Face, resumable (curl -C -), pinned revisions,
# sha256-verified. Usage: fetch-model.sh [models_dir=/opt/llama/models/image]
set -eu
D=${1:-/opt/llama/models/image}
get() { # repo rev file sha dest
  url="https://huggingface.co/$1/resolve/$2/$3"
  mkdir -p "$(dirname "$5")"
  if [ -f "$5" ] && echo "$4  $5" | sha256sum -c --status; then echo "ok (already verified) $5"; return; fi
  curl -fL --retry 5 -C - -o "$5.part" "$url"
  echo "$4  $5.part" | sha256sum -c - && mv -f "$5.part" "$5"
}
get Green-Sky/SD-Turbo-GGUF 19a31586d02d64a73b4419bc193b3ecfaf38e1f0 sd_turbo-f16-q8_0.gguf \
  d50be7655f0a554cf8041c145d88b210bd5f3c545423119dee62ae08cae51580 "$D/sd_turbo-f16-q8_0.gguf"
get madebyollin/taesd 614f76814bbe30edbe2e627ace1c2234c81a2c0e diffusion_pytorch_model.safetensors \
  db169d69145ec4ff064e49d99c95fa05d3eb04ee453de35824a6d0f325513549 "$D/taesd/diffusion_pytorch_model.safetensors"
