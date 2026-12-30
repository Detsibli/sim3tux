#!/bin/sh
# Builds packages into dist/.
#   sh build.sh          the .deb, for Debian, Ubuntu, Mint and Pop!_OS (needs dpkg-deb)
#   sh build.sh fedora   an .rpm for Fedora and Nobara
#   sh build.sh opensuse an .rpm for openSUSE
#   sh build.sh arch     a .pkg.tar.zst for Arch, Manjaro, EndeavourOS and CachyOS
#   sh build.sh all      every one of them
# All but the .deb need nfpm: https://nfpm.goreleaser.com/docs/install/
set -e
cd "$(dirname "$0")"
id=io.github.detsibli.sim3tux
VERSION=$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' sim3tux.py)
export VERSION
root=build/root

# The installed files, the same for every distro.
rm -rf build
mkdir -p "$root/usr/bin" "$root/usr/share/applications" "$root/usr/share/metainfo" \
    "$root/usr/share/doc/sim3tux" dist
sed '1s|.*|#!/usr/bin/python3|' sim3tux.py > "$root/usr/bin/sim3tux"
cp "data/$id.desktop" "$root/usr/share/applications/"
cp "data/$id.metainfo.xml" "$root/usr/share/metainfo/"
cp packaging/copyright LICENSE "$root/usr/share/doc/sim3tux/"
for icon in data/icons/*.png; do
    size=$(basename "$icon" .png)
    mkdir -p "$root/usr/share/icons/hicolor/${size}x$size/apps"
    cp "$icon" "$root/usr/share/icons/hicolor/${size}x$size/apps/$id.png"
done
find "$root" -type d -exec chmod 755 {} +
find "$root" -type f -exec chmod 644 {} +
chmod 755 "$root/usr/bin/sim3tux"

deb() {
    cp -r "$root" build/deb
    mkdir -m 755 build/deb/DEBIAN
    sed "s/@VERSION@/$VERSION/" packaging/control > build/deb/DEBIAN/control
    dpkg-deb --root-owner-group --build build/deb "dist/sim3tux_${VERSION}_all.deb"
}

other() { # distro, nfpm packager, file name
    command -v nfpm > /dev/null || { echo "Install nfpm to build for $1." >&2; exit 1; }
    cat packaging/common.yaml "packaging/$1.yaml" > "build/$1.yaml"
    nfpm package --config "build/$1.yaml" --packager "$2" --target "dist/$3"
}

for target in ${1:-deb}; do
    case $target in
        deb) deb ;;
        fedora | opensuse) other "$target" rpm "sim3tux-$VERSION-1.$target.noarch.rpm" ;;
        arch) other arch archlinux "sim3tux-$VERSION-1-any.pkg.tar.zst" ;;
        all)
            deb
            other fedora rpm "sim3tux-$VERSION-1.fedora.noarch.rpm"
            other opensuse rpm "sim3tux-$VERSION-1.opensuse.noarch.rpm"
            other arch archlinux "sim3tux-$VERSION-1-any.pkg.tar.zst"
            ;;
        *) echo "Unknown target: $target" >&2; exit 1 ;;
    esac
done
