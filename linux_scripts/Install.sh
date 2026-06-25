#!/usr/bin/env bash
set -euo pipefail

LIBRAW_VERSION="0.22.0"
LIBRAW_TAR="${LIBRAW_TAR:-}"
BUILD_DIR="${HOME}/tools_build"
SRC_DIR="${BUILD_DIR}/LibRaw-${LIBRAW_VERSION}"
JOBS="$(nproc 2>/dev/null || echo 4)"

echo "[INFO] Checking prerequisites..."

if [[ -z "${LIBRAW_TAR}" || ! -f "${LIBRAW_TAR}" ]]; then
    echo "[ERROR] LibRaw archive not found."
    echo "        Set LIBRAW_TAR to a local LibRaw-${LIBRAW_VERSION}.tar.gz archive and re-run:"
    echo "        LIBRAW_TAR=/path/to/LibRaw-${LIBRAW_VERSION}.tar.gz $0"
    exit 1
fi

# lcms2 development package is required before build.
# - RHEL/CentOS/Rocky/Fedora: lcms2-devel
if ! pkg-config --exists lcms2; then
    echo "[ERROR] lcms2 development library is missing."
    echo "        Install lcms2-devel first, then re-run this script."
    exit 1
fi

mkdir -p "${BUILD_DIR}"

if [[ ! -d "${SRC_DIR}" ]]; then
    echo "[INFO] Extracting LibRaw ${LIBRAW_VERSION}..."
    tar -xzf "${LIBRAW_TAR}" -C "${BUILD_DIR}"
else
    echo "[INFO] Using existing source directory: ${SRC_DIR}"
fi

echo "[INFO] Building LibRaw ${LIBRAW_VERSION} (jobs=${JOBS})..."
pushd "${SRC_DIR}" >/dev/null
./configure
make -j"${JOBS}"
sudo make install
popd >/dev/null

echo "[INFO] LibRaw ${LIBRAW_VERSION} installation completed."
