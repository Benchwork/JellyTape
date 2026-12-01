#!/bin/sh
# Package an existing /usr/local LTFS 2.4.9 install into a Debian 12 .deb.
# This does not compile or format a tape. Run it on the machine that already
# has ltfs and mkltfs installed, then ship the .deb as its own release asset.
set -eu

PREFIX=${PREFIX:-/usr/local}
VERSION=${VERSION:-2.4.9.0}
ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "dpkg-deb is required" >&2
    exit 1
fi
if [ ! -x "$PREFIX/bin/ltfs" ] || [ ! -x "$PREFIX/bin/mkltfs" ]; then
    echo "ltfs and mkltfs must already be installed under $PREFIX" >&2
    exit 1
fi

ARCH=$(dpkg --print-architecture)
NAME="ltfs_${VERSION}-1_debian12_${ARCH}"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

copy_file() {
    src=$1
    dest=$STAGE$1
    if [ ! -e "$src" ]; then
        return 0
    fi
    mkdir -p "$(dirname "$dest")"
    cp -a "$src" "$dest"
}

for bin in ltfs mkltfs ltfsck ltfs_ordered_copy; do
    copy_file "$PREFIX/bin/$bin"
done
for lib in libltfs.so libltfs.so.0 libltfs.so.0.0.0; do
    copy_file "$PREFIX/lib/$lib"
done
if [ -d "$PREFIX/lib/ltfs" ]; then
    mkdir -p "$STAGE$PREFIX/lib/ltfs"
    cp -a "$PREFIX/lib/ltfs/." "$STAGE$PREFIX/lib/ltfs/"
fi
copy_file "$PREFIX/lib/pkgconfig/ltfs.pc"
copy_file "$PREFIX/etc/ltfs.conf"
if [ -d "$PREFIX/share/man" ]; then
    mkdir -p "$STAGE$PREFIX/share/man"
    find "$PREFIX/share/man" -type f \( -name 'ltfs*' -o -name 'mkltfs*' \) -print | while read -r man; do
        copy_file "$man"
    done
fi
if [ -d "$PREFIX/share/ltfs" ]; then
    mkdir -p "$STAGE$PREFIX/share/ltfs"
    cp -a "$PREFIX/share/ltfs/." "$STAGE$PREFIX/share/ltfs/"
fi
if [ -d "$PREFIX/share/snmp" ]; then
    mkdir -p "$STAGE$PREFIX/share/snmp"
    find "$PREFIX/share/snmp" -type f -name '*[Ll]tfs*' -print | while read -r mib; do
        copy_file "$mib"
    done
fi

mkdir -p "$STAGE/etc/ld.so.conf.d"
printf '%s\n' "$PREFIX/lib" > "$STAGE/etc/ld.so.conf.d/ltfs.conf"

mkdir -p "$STAGE/DEBIAN"
cat > "$STAGE/DEBIAN/postinst" << 'EOF'
#!/bin/sh
set -e
ldconfig
exit 0
EOF
cat > "$STAGE/DEBIAN/postrm" << 'EOF'
#!/bin/sh
set -e
ldconfig || true
exit 0
EOF
chmod 755 "$STAGE/DEBIAN/postinst" "$STAGE/DEBIAN/postrm"
if [ -f "$STAGE$PREFIX/etc/ltfs.conf" ]; then
    echo "$PREFIX/etc/ltfs.conf" > "$STAGE/DEBIAN/conffiles"
fi

SIZE=$(du -sk "$STAGE" | cut -f1)
cat > "$STAGE/DEBIAN/control" << EOF
Package: ltfs
Version: ${VERSION}-1
Section: utils
Priority: optional
Architecture: ${ARCH}
Depends: libc6, libfuse2, libsnmp40, libuuid1, libxml2, libicu72, libperl5.36, libssl3, zlib1g
Maintainer: Peter C. <Pac1.mi@gmail.com>
Installed-Size: ${SIZE}
Homepage: https://github.com/LinearTapeFileSystem/ltfs
Description: Linear Tape File System 2.4.9 for Debian 12
 ltfs, mkltfs, and ltfsck built from Linear Tape File System 2.4.9.0
 (format specification 2.4.0) and linked against Debian 12.
 Installs under /usr/local and does not format a cartridge.
EOF

mkdir -p "$ROOT/dist"
dpkg-deb --root-owner-group --build "$STAGE" "$ROOT/dist/${NAME}.deb"
echo "$ROOT/dist/${NAME}.deb"
