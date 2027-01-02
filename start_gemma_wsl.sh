#!/usr/bin/env bash
set -euo pipefail

cache_dir="${HOME:?HOME must be set}/.cache/llama-slot-cache"
umask 077

if [[ -L "$cache_dir" ]]; then
  printf 'Refusing symlink slot cache path: %s\n' "$cache_dir" >&2
  exit 1
fi

if ! mkdir -p -- "$cache_dir"; then
  printf 'Could not create slot cache directory: %s\n' "$cache_dir" >&2
  exit 1
fi
if [[ ! -d "$cache_dir" || -L "$cache_dir" ]]; then
  printf 'Slot cache path is not a directory: %s\n' "$cache_dir" >&2
  exit 1
fi
if ! chmod 700 -- "$cache_dir"; then
  printf 'Could not restrict slot cache directory permissions: %s\n' "$cache_dir" >&2
  exit 1
fi

exec llama serve \
  -hf ggml-org/gemma-4-12B-it-GGUF:Q4_0 \
  -c 4096 \
  --port 8080 \
  --parallel 1 \
  --cache-ram 0 \
  --slot-save-path "$cache_dir"
