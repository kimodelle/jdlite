# Packaging recipes

These recipes rebuild the JDLite 1.3.0 release packages from tag `v1.3.0`.

## Build all packages

Run from the repository root:

```sh
./packaging/build-packages.sh
```

The script writes the packages and `SHA256SUMS` to `dist/`.

Requirements on the build machine:

- `git`, `gzip`, `sha256sum`, `python3`
- `makepkg` and `bash` for the Artix package
- `dpkg-buildpackage` and `dpkg-deb` for the Debian package
- `rpmbuild` for the Red Hat/Fedora package

The script creates a deterministic source archive from tag `v1.3.0`, checks
its pinned SHA-256 sum, and sets `SOURCE_DATE_EPOCH=1797585198` (the tag
commit time). It also uses the fixed work directory
`/tmp/jdlite-package-build-1.3.0`, which keeps makepkg's embedded build path
stable across rebuilds.

## Recipes

- `artix/PKGBUILD` — Artix/Arch package, installed with `pacman -U`.
- `debian/` — Debian source package metadata and `rules`, built with
  `dpkg-buildpackage`.
- `redhat/jdlite.spec` — Red Hat/Fedora RPM spec, built with `rpmbuild`.

The Artix `.BUILDINFO` file records the installed package set and tool
versions from the build host. A byte-identical Artix package therefore needs
the same toolchain and package set. Debian and Red Hat use the fixed epoch,
fixed ownership, fixed permissions and deterministic compression.
