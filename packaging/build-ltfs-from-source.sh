#!/bin/sh
# Compile LTFS 2.4.9.0 and pack it for the Debian release this script is run on.
# It does not format a cartridge and does not install onto the host.
set -eu

TAG=${TAG:-v2.4.9.0-10523}
LTFS_VERSION=${LTFS_VERSION:-2.4.9.0}
ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)

if [ ! -r /etc/os-release ]; then
    echo "this build must run on Debian" >&2
    exit 1
fi
# shellcheck disable=SC1091
. /etc/os-release
SUITE=${VERSION_ID:?Debian VERSION_ID is required}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    build-essential autoconf automake libtool pkg-config \
    git ca-certificates python3 \
    libfuse-dev libicu-dev libxml2-dev uuid-dev libsnmp-dev zlib1g-dev \
    dpkg-dev file

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git clone --depth 1 --branch "$TAG" --recurse-submodules \
    https://github.com/LinearTapeFileSystem/ltfs.git "$work/ltfs"

cd "$work/ltfs"
./autogen.sh
./configure --prefix=/usr/local --enable-icu-6x --enable-snmp --enable-fast
make -j"$(nproc)"
dest=$work/dest
make install DESTDIR="$dest"

stage=$work/stage
mkdir -p "$stage/usr/local" "$stage/etc/ld.so.conf.d" "$stage/DEBIAN"
cp -a "$dest/usr/local/." "$stage/usr/local/"
printf '%s\n' /usr/local/lib > "$stage/etc/ld.so.conf.d/ltfs.conf"
cat > "$stage/DEBIAN/postinst" << 'EOF'
#!/bin/sh
set -e
ldconfig
exit 0
EOF
cat > "$stage/DEBIAN/postrm" << 'EOF'
#!/bin/sh
set -e
ldconfig || true
exit 0
EOF
chmod 755 "$stage/DEBIAN/postinst" "$stage/DEBIAN/postrm"
if [ -f "$stage/usr/local/etc/ltfs.conf" ]; then
    echo /usr/local/etc/ltfs.conf > "$stage/DEBIAN/conffiles"
fi

mkdir -p "$work/debian"
cat > "$work/debian/control" << EOF
Source: ltfs
Package: ltfs
Architecture: any
Description: placeholder so dpkg-shlibdeps can run
EOF
elfs=
for candidate in $(find "$stage/usr/local/bin" "$stage/usr/local/lib" -type f -print); do
    if file -b "$candidate" | grep -q ELF; then
        elfs="$elfs $candidate"
    fi
done
# shellcheck disable=SC2086
depends=$(cd "$work" && dpkg-shlibdeps -O --ignore-missing-info -l"$stage/usr/local/lib" $elfs | sed -n 's/^shlibs:Depends=//p')
if [ -z "$depends" ]; then
    echo "could not determine shared library dependencies" >&2
    exit 1
fi
case ", $depends," in
    *,\ fuse,*) ;;
    *) depends="$depends, fuse" ;;
esac
echo "Depends: $depends"

arch=$(dpkg --print-architecture)
size=$(du -sk "$stage" | cut -f1)
cat > "$stage/DEBIAN/control" << EOF
Package: ltfs
Version: ${LTFS_VERSION}-1
Section: utils
Priority: optional
Architecture: ${arch}
Depends: ${depends}
Maintainer: Peter C. <Pac1.mi@gmail.com>
Installed-Size: ${size}
Homepage: https://github.com/LinearTapeFileSystem/ltfs
Description: Linear Tape File System ${LTFS_VERSION} for Debian ${SUITE}
 ltfs, mkltfs, and ltfsck built from Linear Tape File System ${TAG}
 (format specification 2.4.0) and linked against Debian ${SUITE}.
 Installs under /usr/local and does not format a cartridge.
EOF

mkdir -p "$ROOT/dist"
name="ltfs_${LTFS_VERSION}-1_debian${SUITE}_${arch}.deb"
dpkg-deb --root-owner-group --build "$stage" "$ROOT/dist/$name"
echo "$ROOT/dist/$name"
