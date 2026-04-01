#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

if [[ ! -f "pyproject.toml" || ! -d "src/myshopmadeeasy" ]]; then
  echo "[error] Run this script from the repository root (or keep tools/release_macos.sh in-place)." >&2
  exit 1
fi

PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
PYINSTALLER_BIN="${REPO_ROOT}/.venv/bin/pyinstaller"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "[error] Missing ${PYTHON_BIN}. Create .venv and install dependencies first." >&2
  exit 1
fi

if [[ ! -x "${PYINSTALLER_BIN}" ]]; then
  echo "[error] Missing ${PYINSTALLER_BIN}. Install pyinstaller in .venv first." >&2
  exit 1
fi

VERSION="$("${PYTHON_BIN}" tools/version.py show)"
if [[ -z "${VERSION}" ]]; then
  echo "[error] Could not read version from pyproject.toml" >&2
  exit 1
fi
BUILD_STAMP_LOCAL="$(date '+%Y%m%d-%H%M')"

BUILD_TS_UTC="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || true)"
if [[ -z "${GIT_SHA}" ]]; then
  GIT_SHA="unknown"
fi

cat > "src/myshopmadeeasy/_build_info.py" <<EOF
BUILD_VERSION = "${VERSION}"
BUILD_TIMESTAMP_UTC = "${BUILD_TS_UTC}"
BUILD_GIT_SHA = "${GIT_SHA}"
EOF

echo "[release] version: ${VERSION}"
echo "[release] timestamp (UTC): ${BUILD_TS_UTC}"
echo "[release] git sha: ${GIT_SHA}"

if "${PYTHON_BIN}" -c "import reportlab" >/dev/null 2>&1; then
  echo "[release] generating release guide PDF..."
  "${PYTHON_BIN}" tools/generate_release_guide.py
else
  echo "[release] reportlab not available; keeping existing PDF if present."
fi

rm -rf build dist release_stage

"${PYINSTALLER_BIN}" \
  --noconfirm \
  --clean \
  MyShopMadeEasy.spec

APP_PATH="dist/MyShopMadeEasy.app"
if [[ ! -d "${APP_PATH}" ]]; then
  echo "[error] Build failed; app not found: ${APP_PATH}" >&2
  exit 1
fi

mkdir -p releases
DMG_PATH="releases/MyShopMadeEasy-${VERSION}-${BUILD_STAMP_LOCAL}.dmg"
EXTRA_ARGS=()
if [[ -f "${REPO_ROOT}/MyShopMadeEasy_Complete_Release_Handleiding_macOS.pdf" ]]; then
  EXTRA_ARGS+=(--extra "${REPO_ROOT}/MyShopMadeEasy_Complete_Release_Handleiding_macOS.pdf")
fi

"${PYTHON_BIN}" src/myshopmadeeasy/tools/make_dmg.py \
  --app "${APP_PATH}" \
  --name "MyShopMadeEasy" \
  --out "${DMG_PATH}" \
  "${EXTRA_ARGS[@]}"

echo "[release] DMG created: ${DMG_PATH}"
ls -lh "${DMG_PATH}"
