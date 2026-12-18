#!/usr/bin/env bash
# Build JDLite 1.3.0 packages for Artix, Debian and Red Hat.
# The source archive comes from tag v1.3.0. Output goes to dist/ by default.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/.." && pwd)
version=1.3.0
source_ref="v$version"
source_sha256="b4fc0d54984e5072de789971c4955bc45bf027570d202389b962b87e90a893b5"
source_date_epoch=1797585198
packager='kimodelle <277880656+kimodelle@users.noreply.github.com>'
out_dir=${1:-"$repo/dist"}
# A fixed path keeps makepkg's .BUILDINFO identical across rebuilds.
work_dir="/tmp/jdlite-package-build-$version"

export LC_ALL=C
export TZ=UTC
export SOURCE_DATE_EPOCH="$source_date_epoch"
export PACKAGER="$packager"
umask 022

for tool in git gzip sha256sum python3 makepkg dpkg-buildpackage dpkg-deb rpmbuild; do
  command -v "$tool" >/dev/null || { echo "Missing build tool: $tool" >&2; exit 1; }
done

rm -rf "$work_dir"
mkdir -p "$work_dir" "$out_dir"
trap 'rm -rf "$work_dir"' EXIT

echo "==> Creating source archive from $source_ref"
git -C "$repo" archive --format=tar --prefix="jdlite-$version/" "$source_ref" |
  gzip -n -9 > "$work_dir/jdlite-$version.tar.gz"
actual_sha256=$(sha256sum "$work_dir/jdlite-$version.tar.gz" | cut -d' ' -f1)
if [[ "$actual_sha256" != "$source_sha256" ]]; then
  echo "Source archive checksum mismatch: $actual_sha256" >&2
  exit 1
fi

echo "==> Building Artix package"
mkdir -p "$work_dir/artix"
cp "$here/artix/PKGBUILD" "$work_dir/artix/PKGBUILD"
cp "$work_dir/jdlite-$version.tar.gz" "$work_dir/artix/"
(
  cd "$work_dir/artix"
  PKGDEST="$out_dir" makepkg --force --nocolor
)
artix_pkg="jdlite-$version-1-any.pkg.tar.zst"

echo "==> Building Debian package"
mkdir -p "$work_dir/debian-src"
tar -xzf "$work_dir/jdlite-$version.tar.gz" -C "$work_dir/debian-src"
deb_src="$work_dir/debian-src/jdlite-$version"
cp -a "$here/debian" "$deb_src/debian"
(
  cd "$deb_src"
  dpkg-buildpackage -us -uc -b -d
)
cp "$work_dir/debian-src/jdlite_${version}_all.deb" "$out_dir/"
deb_pkg="jdlite_${version}_all.deb"

echo "==> Building Red Hat package"
rpm_top="$work_dir/rpmbuild"
mkdir -p "$rpm_top/BUILD" "$rpm_top/RPMS" "$rpm_top/SOURCES" "$rpm_top/SPECS" "$rpm_top/SRPMS"
cp "$work_dir/jdlite-$version.tar.gz" "$rpm_top/SOURCES/"
cp "$here/redhat/jdlite.spec" "$rpm_top/SPECS/jdlite.spec"
rpmbuild --define "_topdir $rpm_top" --define 'debug_package %{nil}' \
  -bb "$rpm_top/SPECS/jdlite.spec" >/dev/null
cp "$rpm_top/RPMS/noarch/jdlite-$version-1.noarch.rpm" "$out_dir/"
rpm_pkg="jdlite-$version-1.noarch.rpm"

(
  cd "$out_dir"
  sha256sum "$artix_pkg" "$deb_pkg" "$rpm_pkg" > SHA256SUMS
)

echo "==> Packages written to $out_dir"
cat "$out_dir/SHA256SUMS"
