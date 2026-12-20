#!/usr/bin/env bash
# Build JDLite 1.5.0 packages for Artix, Debian and Red Hat.
# The source archive comes from the current working tree. Output goes to dist/
# by default; pass another output directory as the first argument.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/.." && pwd)
# shellcheck source=common.sh
. "$here/common.sh"

version=$PACKAGE_VERSION
source_date_epoch=$SOURCE_DATE_EPOCH
packager=$PACKAGER
out_arg=${1:-"$repo/dist"}
# A fixed path keeps makepkg's .BUILDINFO identical across rebuilds.
work_dir="/tmp/jdlite-package-build-$version"

export LC_ALL=C
export TZ=UTC
export SOURCE_DATE_EPOCH="$source_date_epoch"
export PACKAGER="$packager"
umask 022

for tool in git gzip sha256sum tar bsdtar make makepkg dpkg-buildpackage \
  dpkg-deb dpkg-gencontrol dpkg-parsechangelog rpmbuild; do
  command -v "$tool" >/dev/null || { echo "Missing build tool: $tool" >&2; exit 1; }
done

# Keep version, epoch and source checksum in sync with the app and native recipes.
check_line() {
  grep -Eq -- "$2" "$1" || {
    echo "Recipe metadata mismatch in $1: expected $2" >&2
    exit 1
  }
}
check_line "$repo/jdlite/config.py" "^APP_VERSION = \"$version\"$"
check_line "$here/org.jdlite.JDLite.desktop" "^X-JDLite-Version=$version$"
check_line "$here/artix/PKGBUILD" "^pkgver=$version$"
check_line "$here/artix/PKGBUILD" "sha256sums=\('$SOURCE_SHA256'\)$"
check_line "$here/debian/changelog" "^jdlite \($version\) "
check_line "$here/debian/rules" "^SOURCE_DATE_EPOCH \?= $source_date_epoch$"
check_line "$here/redhat/jdlite.spec" "^Version:[[:space:]]+$version$"
check_line "$here/redhat/jdlite.spec" "^%global source_date_epoch $source_date_epoch$"

mkdir -p -- "$out_arg"
out_dir=$(cd -- "$out_arg" && pwd -P)

if command -v flock >/dev/null 2>&1; then
  exec 9>"/tmp/jdlite-package-build-$version.lock"
  flock -n 9 || { echo "Another JDLite package build is already running." >&2; exit 1; }
fi
if [[ -L "$work_dir" || ( -e "$work_dir" && ! -O "$work_dir" ) ]]; then
  echo "Refusing unsafe work directory: $work_dir" >&2
  exit 1
fi
rm -rf -- "$work_dir"
mkdir -p -- "$work_dir"
trap 'rm -rf -- "$work_dir"' EXIT

echo "==> Creating source archive from the working tree"
stage="$work_dir/stage"
prefix="jdlite-$version"
mkdir -p "$stage/$prefix"
# Recipe files are applied from this working tree, not from the source
# archive. Their pinned checksum lives outside the archive, so edits to the
# recipes do not change the source archive hash. Keep this exclusion list in
# sync with packaging/README.md.
declare -A git_modes=()
while IFS= read -r -d '' entry; do
  mode=${entry%% *}
  rest=${entry#* }
  entry_path=${rest#*$'\t'}
  git_modes["$entry_path"]=$mode
done < <(git -C "$repo" ls-files -s -z)
mapfile -d '' -t source_files < <(
  git -C "$repo" ls-files -z --cached --others --exclude-standard
)
for path in "${source_files[@]}"; do
  case "$path" in
    packaging/README.md|packaging/build-packages.sh|packaging/common.sh|packaging/artix/*|packaging/debian/*|packaging/redhat/*)
      continue
      ;;
  esac
  if [ ! -e "$repo/$path" ] && [ ! -L "$repo/$path" ]; then
    continue
  fi
  dir=$(dirname -- "$path")
  mkdir -p "$stage/$prefix/$dir"
  if [ -L "$repo/$path" ]; then
    ln -s -- "$(readlink -- "$repo/$path")" "$stage/$prefix/$path"
  elif [ "${git_modes[$path]:-100644}" = "100755" ]; then
    install -m 755 -- "$repo/$path" "$stage/$prefix/$path"
  else
    install -m 644 -- "$repo/$path" "$stage/$prefix/$path"
  fi
done
tar --sort=name --format=gnu --mtime="@$source_date_epoch" \
  --owner=0 --group=0 --numeric-owner \
  -C "$stage" -cf - "$prefix" |
  gzip -n -9 > "$work_dir/$prefix.tar.gz"
actual_sha256=$(sha256sum "$work_dir/$prefix.tar.gz" | cut -d' ' -f1)
if [[ "$actual_sha256" != "$SOURCE_SHA256" ]]; then
  echo "Source archive checksum mismatch: $actual_sha256 (expected $SOURCE_SHA256)" >&2
  echo "Update SOURCE_SHA256 in packaging/common.sh and packaging/artix/PKGBUILD." >&2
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
if ! rpmbuild --define "_topdir $rpm_top" --define 'debug_package %{nil}' \
  -bb "$rpm_top/SPECS/jdlite.spec" >"$work_dir/rpmbuild.log" 2>&1; then
  cat "$work_dir/rpmbuild.log" >&2
  exit 1
fi
cp "$rpm_top/RPMS/noarch/jdlite-$version-1.noarch.rpm" "$out_dir/"
rpm_pkg="jdlite-$version-1.noarch.rpm"

(
  cd "$out_dir"
  sha256sum "$artix_pkg" "$deb_pkg" "$rpm_pkg" > SHA256SUMS
)

echo "==> Packages written to $out_dir"
cat "$out_dir/SHA256SUMS"
