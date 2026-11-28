#!/bin/sh
# Build a self-contained JellyTape .deb on Debian or Ubuntu.
# Wheels are downloaded for this machine's Python, so install the package
# on a host with the same Python minor version and CPU architecture.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
cd "$ROOT"

if ! command -v dpkg-deb >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
    echo "dpkg-deb and python3 are required" >&2
    exit 1
fi
if ! python3 -m pip --version >/dev/null 2>&1; then
    echo "python3-pip is required to download wheels" >&2
    exit 1
fi

VERSION=$(python3 -c 'from jellytape import __version__; print(__version__)')
PY=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
PY_NEXT=$(python3 -c 'import sys; print("%d.%d" % (sys.version_info[0], sys.version_info[1] + 1))')
ARCH=$(dpkg --print-architecture)
NAME="jellytape_${VERSION}-1_${ARCH}"

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

mkdir -p \
    "$STAGE/opt/jellytape/wheels" \
    "$STAGE/usr/bin" \
    "$STAGE/lib/systemd/system" \
    "$STAGE/etc/jellytape" \
    "$STAGE/DEBIAN"

cp -a "$ROOT/jellytape" "$STAGE/opt/jellytape/jellytape"
find "$STAGE/opt/jellytape/jellytape" -depth -type d -name '__pycache__' -exec rm -rf {} +
find "$STAGE/opt/jellytape/jellytape" -type f -name '*.pyc' -delete
cp "$ROOT/requirements.txt" "$STAGE/opt/jellytape/requirements.txt"
cp "$ROOT/packaging/config.yaml.example" "$STAGE/etc/jellytape/config.yaml"
chmod 640 "$STAGE/etc/jellytape/config.yaml"
cp "$ROOT/deploy/jellytape.service" "$STAGE/lib/systemd/system/jellytape.service"

python3 -m pip download \
    --only-binary=:all: \
    -r "$ROOT/requirements.txt" \
    pip setuptools wheel \
    -d "$STAGE/opt/jellytape/wheels"

cat > "$STAGE/usr/bin/jellytape" << 'EOF'
#!/bin/sh
export PYTHONPATH=/opt/jellytape
exec /opt/jellytape/.venv/bin/python -m jellytape --config /etc/jellytape/config.yaml "$@"
EOF
chmod 755 "$STAGE/usr/bin/jellytape"

install -m 755 "$ROOT/packaging/debian/postinst" "$STAGE/DEBIAN/postinst"
install -m 755 "$ROOT/packaging/debian/prerm" "$STAGE/DEBIAN/prerm"
install -m 755 "$ROOT/packaging/debian/postrm" "$STAGE/DEBIAN/postrm"
echo /etc/jellytape/config.yaml > "$STAGE/DEBIAN/conffiles"

SIZE=$(du -sk "$STAGE" | cut -f1)
cat > "$STAGE/DEBIAN/control" << EOF
Package: jellytape
Version: ${VERSION}-1
Section: video
Priority: optional
Architecture: ${ARCH}
Depends: python3 (>= ${PY}), python3 (<< ${PY_NEXT}), python3-venv, adduser
Maintainer: Peter C. <Pac1.mi@gmail.com>
Installed-Size: ${SIZE}
Homepage: https://github.com/Benchwork/JellyTape
Description: Jellyfin LTO tape library HSM
 JellyTape copies a Jellyfin library onto LTFS cartridges, keeps a second
 mirror copy, and restores a video when playback starts. This package bundles
 wheels for Python ${PY} (${ARCH}) and creates /opt/jellytape/.venv on install.
EOF

mkdir -p "$ROOT/dist"
dpkg-deb --root-owner-group --build "$STAGE" "$ROOT/dist/${NAME}.deb"
echo "$ROOT/dist/${NAME}.deb"
