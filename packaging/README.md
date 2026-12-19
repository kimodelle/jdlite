# Packaging recipes

These recipes rebuild the JDLite 1.4.0 packages from the current working tree.
The source archive includes tracked files, untracked non-ignored files and
uncommitted changes. The recipe files themselves are applied from the working
tree, not from the source archive. The recipe files excluded from the archive
are `packaging/README.md`, `packaging/build-packages.sh`, `packaging/common.sh`
and everything under `packaging/artix/`, `packaging/debian/` and
`packaging/redhat/`. `packaging/launch.py` and the desktop file are included in
the archive for the recipes to install.

## Build all packages

Run from the repository root:

```sh
./packaging/build-packages.sh
```

Pass an output directory as the first argument to write elsewhere:

```sh
./packaging/build-packages.sh /path/to/output
```

The script writes the packages and `SHA256SUMS` to `dist/` by default. It
checks that the native recipes match `common.sh`, creates a deterministic
source archive, verifies its pinned SHA-256 sum, and sets
`SOURCE_DATE_EPOCH=1797667601`. It uses the fixed work directory
`/tmp/jdlite-package-build-1.4.0` with a lock, which keeps makepkg's embedded
build path stable and stops concurrent builds.

If application source files change, update `SOURCE_SHA256` in `common.sh` and
`packaging/artix/PKGBUILD` with the checksum reported by the build script.
Recipe-only edits do not change the source archive checksum.

Requirements on the build machine:

- `git`, `gzip`, `sha256sum`, `tar`, `bsdtar`, `make`
- `makepkg` for the Artix package
- `dpkg-buildpackage`, `dpkg-deb`, `dpkg-gencontrol` and
  `dpkg-parsechangelog` for the Debian package
- `rpmbuild` for the Red Hat/Fedora RPM spec

## Recipes and shared values

- `common.sh` — version, epoch, source archive checksum and packager identity.
- `artix/PKGBUILD` — Artix/Arch package, installed with `pacman -U`.
- `debian/` — Debian source package metadata and `rules`, built with
  `dpkg-buildpackage`.
- `redhat/jdlite.spec` — Red Hat/Fedora RPM spec, built with `rpmbuild`.

To run one native recipe by hand, repeat the source archive steps from
`build-packages.sh` in your own temporary directory, or use the packages the
script builds before it removes its work directory. Copy the archive and the
recipe into a work directory, export `SOURCE_DATE_EPOCH` and `PACKAGER`, and
run the recipe. The recipe files assume the archive unpacks to
`jdlite-1.4.0/`.

## Reproducibility

The release packages use fixed timestamps, fixed ownership, fixed permissions
and deterministic compression. The source archive is sorted and uses fixed
timestamps, ownership and modes taken from the git index (untracked files use
0644, directories use 0755), so repeated builds from the same working tree
produce the same checksums.

Byte-identical rebuilds on another machine need the same tool versions and
input set: Artix `.BUILDINFO` records the installed package database and
toolchain, Debian `Installed-Size` and compression depend on the package
tools, and the pinned source archive checksum depends on the archive contents
and `gzip -n -9`.
