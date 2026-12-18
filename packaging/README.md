# Packaging recipes

These recipes rebuild the JDLite 1.3.0 release packages. The recipes live on
`main`; the application source comes from tag `v1.3.0`. Clone with tags
enabled (a normal clone does this; for a shallow clone run
`git fetch --tags`).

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
source archive from tag `v1.3.0`, verifies its pinned SHA-256 sum, and sets
`SOURCE_DATE_EPOCH=1797585198` (the tag commit time). It uses the fixed work
directory `/tmp/jdlite-package-build-1.3.0` with a lock, which keeps
makepkg's embedded build path stable and stops concurrent builds.

Requirements on the build machine:

- `git`, `gzip`, `sha256sum`, `tar`, `bsdtar`, `make`
- `makepkg` for the Artix package
- `dpkg-buildpackage`, `dpkg-deb`, `dpkg-gencontrol` and
  `dpkg-parsechangelog` for the Debian package
- `rpmbuild` for the Red Hat/Fedora package

## Recipes and shared values

- `common.sh` — version, epoch, source archive checksum and packager identity.
- `artix/PKGBUILD` — Artix/Arch package, installed with `pacman -U`.
- `debian/` — Debian source package metadata and `rules`, built with
  `dpkg-buildpackage`.
- `redhat/jdlite.spec` — Red Hat/Fedora RPM spec, built with `rpmbuild`.

To run one native recipe by hand, first create and check the source archive:

```sh
git archive --format=tar --prefix=jdlite-1.3.0/ v1.3.0 |
  gzip -n -9 > jdlite-1.3.0.tar.gz
sha256sum jdlite-1.3.0.tar.gz
```

Then use the archive as usual: copy `artix/PKGBUILD` and the archive into a
directory and run `makepkg` with `SOURCE_DATE_EPOCH=1797585198` and `PACKAGER`
set; extract the archive, copy `debian/` to `debian/` and run
`dpkg-buildpackage -us -uc -b -d`; or copy the archive into `SOURCES/`, copy
`redhat/jdlite.spec` into `SPECS/` and run
`rpmbuild --define "_topdir <topdir>" --define 'debug_package %{nil}' -bb <spec>`.

## Reproducibility

Repeated builds on this Artix host, including from a fresh clone, produced
the exact checksums in the release `SHA256SUMS`. The release packages use
fixed timestamps, fixed ownership, fixed permissions and deterministic
compression.

Byte-identical rebuilds on another machine need the same tool versions and
input set: Artix `.BUILDINFO` records the installed package database and
toolchain, Debian `Installed-Size` and compression depend on the package
tools, and the pinned source archive checksum depends on `gzip -n -9`.
Package file contents and metadata stay the same when only those tool
details differ.
