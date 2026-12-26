#!/usr/bin/env bash
# Add the local AI to the Windows bundle made by build-offline-bundle.sh (run that first):
#   llm/          llama.cpp CUDA 12 build + CUDA runtime DLLs (GTX 10xx and newer; CUDA 13 builds dropped GTX 10xx)
#   llm/vulkan/   llama.cpp Vulkan build, fallback when CUDA does not start
#   llm/<model>   Qwen3.5-4B Q4_K_M (fits whole on a GPU from about 4-6 GB; runs partly on the CPU below that)
#   --big: also Qwen3.5-9B IQ4_XS (+4.9 GB) for PCs with a 6 GB or bigger GPU. setup picks the biggest model that
#          fits whole on that PC's GPU (llama-fit-params), else the 4B, so one bundle serves both kinds of PC.
# Versions and SHA-256 are pinned; to update, change names and hashes together.
#   --big-only: only the 9B (no 4B), for a bundle made for one PC known to have a 6 GB or bigger GPU.
# Usage: packaging/add-llm.sh [--big|--big-only] [cache_dir]   (downloads stay in cache_dir, default dist/cache, and are reused)
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=dist/doc-archive-win64
BIG=0
if [ "${1:-}" = "--big" ]; then BIG=1; shift; elif [ "${1:-}" = "--big-only" ]; then BIG=2; shift; fi
CACHE=${1:-dist/cache}
[ -f "$OUT/install.ps1" ] || { echo "먼저 packaging/build-offline-bundle.sh를 실행하세요" >&2; exit 1; }
mkdir -p "$CACHE"

TAG=b13710
GH=https://github.com/ggml-org/llama.cpp/releases/download/$TAG
CUDA=llama-$TAG-bin-win-cuda-12.4-x64.zip
CUDART=cudart-llama-bin-win-cuda-12.4-x64.zip
VULKAN=llama-$TAG-bin-win-vulkan-x64.zip
MODEL=Qwen3.5-4B-Q4_K_M.gguf
MODEL_BIG=Qwen3.5-9B-IQ4_XS.gguf

fetch() {  # name sha256 url
  local f="$CACHE/$1"
  if [ -f "$f" ] && [ "$(shasum -a 256 "$f" | awk '{print $1}')" = "$2" ]; then return 0; fi
  curl -fL --retry 3 -o "$f.part" "$3"
  if [ "$(shasum -a 256 "$f.part" | awk '{print $1}')" != "$2" ]; then
    rm -f "$f.part"; echo "해시가 맞지 않음: $1" >&2; exit 1
  fi
  mv "$f.part" "$f"
}
fetch "$CUDA"   97bdaa66c17187efb644b7b517676edbca0a5f364fa2e70edc69fe622f33b727 "$GH/$CUDA"
fetch "$CUDART" 8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6 "$GH/$CUDART"
fetch "$VULKAN" 0fc304dd213c509effb10065311497023d1e708f69e0a7aee3a666812d4fd0e4 "$GH/$VULKAN"
if [ "$BIG" != 2 ]; then
  fetch "$MODEL"  00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4 \
    "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/main/$MODEL"
fi
if [ "$BIG" != 0 ]; then
  fetch "$MODEL_BIG" 7e918aeca06c52bcb528ea6b04b4ec957e75ee8c0a73138854c0dfcf371ea429 \
    "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/$MODEL_BIG"
fi

L="$OUT/llm"
rm -rf "$L" && mkdir -p "$L/vulkan"
unzip -q -o "$CACHE/$CUDA" -d "$L"
unzip -q -o "$CACHE/$CUDART" -d "$L"
unzip -q -o "$CACHE/$VULKAN" -d "$L/vulkan"
for d in "$L" "$L/vulkan"; do
  for exe in llama-server.exe llama-bench.exe llama-fit-params.exe; do
    [ -f "$d/$exe" ] || { echo "$d/$exe 없음: 압축 구조가 바뀌었는지 확인" >&2; exit 1; }
  done
  cp packaging/windows/gpu-test.bat "$d/"
done
if [ "$BIG" != 2 ]; then cp "$CACHE/$MODEL" "$L/"; fi
if [ "$BIG" != 0 ]; then cp "$CACHE/$MODEL_BIG" "$L/"; fi
cp "packaging/windows/시험 순서.txt" "$OUT/"

# install.ps1 checks every file in this list, so a broken USB copy is caught before anything changes
( cd "$OUT" && find . -type f ! -name SHA256SUMS.txt -print0 | sort -z | xargs -0 shasum -a 256 > SHA256SUMS.txt )
du -sh "$OUT"
echo "done: $OUT (AI 포함)"
