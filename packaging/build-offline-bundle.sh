#!/usr/bin/env bash
# Build the offline Windows bundle on a machine WITH internet (macOS / Linux / WSL), then carry dist/ over.
# Needs: pixi. Check `pixi exec pixi-pack --help` once: flag names can change between pixi-pack versions.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${OUT:-dist/doc-archive-win64}   # OUT=dist/doc-archive-update: an update bundle (no llm folder: the installed AI stays)
rm -rf "$OUT" && mkdir -p "$OUT/wheels"

# 1) conda + PyPI wheels for win-64. Non-wheel PyPI items (this app = editable path, kiwipiepy_model = sdist)
#    are skipped here and built as wheels in step 2.
pixi exec pixi-pack --environment prod --platform win-64 --ignore-pypi-non-wheel --output-file "$OUT/environment.tar" pixi.toml
# the matching unpacker for Windows (same release as the pixi-pack just used). Put it in packaging/ to skip the download.
if [ -f packaging/pixi-unpack.exe ]; then
  cp packaging/pixi-unpack.exe "$OUT/pixi-unpack.exe"
else
  PV=$(pixi exec pixi-pack --version | awk '{print $2}')
  if ! curl -fL --retry 3 --remove-on-error -o "$OUT/pixi-unpack.exe.part" \
      "https://github.com/Quantco/pixi-pack/releases/download/v${PV}/pixi-unpack-x86_64-pc-windows-msvc.exe"; then
    rm -f "$OUT/pixi-unpack.exe.part"
    echo "pixi-unpack.exe를 받지 못함: 직접 받아 packaging/pixi-unpack.exe에 넣고 다시 실행" >&2
    exit 1
  fi
  mv "$OUT/pixi-unpack.exe.part" "$OUT/pixi-unpack.exe"
fi
SZ=$(wc -c < "$OUT/pixi-unpack.exe" | tr -d ' ')
if [ "$SZ" -lt 100000 ] || [ "$(head -c 2 "$OUT/pixi-unpack.exe")" != "MZ" ]; then  # a Windows .exe starts with MZ
  echo "pixi-unpack.exe가 올바른 실행 파일이 아님(${SZ}바이트)" >&2
  exit 1
fi

# 2) wheels pixi-pack cannot carry
pixi run -e prod python -m pip wheel . --no-deps -w "$OUT/wheels"
KM=$(pixi run -e prod python -c 'import importlib.metadata as m; print(m.version("kiwipiepy_model"))')
pixi run -e prod python -m pip wheel "kiwipiepy_model==$KM" --no-deps -w "$OUT/wheels"   # pure data, any OS

# 3) scripts, docs, example config
cp packaging/windows/install.ps1 packaging/windows/uninstall.ps1 packaging/windows/change-model.ps1 \
   packaging/windows/launch.pyw "$OUT/"
cp docs/사용설명서.md docs/AI-서버-운영.md "packaging/windows/설치 방법.txt" "$OUT/"
pixi run -e prod python -c "from docarchive.config import EXAMPLE; open('$OUT/config.example.toml','w',encoding='utf-8').write(EXAMPLE)"

# 4) optional: the local AI (llama.cpp CUDA 12 + Vulkan, Qwen3.5-4B, ~4GB) — run packaging/add-llm.sh after this

( cd "$OUT" && find . -type f ! -name SHA256SUMS.txt -print0 | sort -z | xargs -0 shasum -a 256 > SHA256SUMS.txt )
echo "done: $OUT"
