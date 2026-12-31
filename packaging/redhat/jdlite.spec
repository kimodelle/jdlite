# Red Hat/Fedora RPM recipe for JDLite 1.7.0.
# Build with packaging/build-packages.sh, which supplies the source archive
# and reproducible-build environment.
%global use_source_date_epoch_as_buildtime 1
%global build_mtime_policy clamp_to_source_date_epoch
%global source_date_epoch 1798686014
%global _buildhost jdlite-build
%global _docdir_fmt %{name}
%global _binary_payload w19.zstdio

Name:           jdlite
Version:        1.7.0
Release:        1
Summary:        Native Qt download manager for Linux inspired by JDownloader
License:        Unspecified
URL:            https://github.com/kimodelle/jdlite
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch
Requires:       python3 >= 3.10
Requires:       python3-pyqt6
Requires:       python3-pyqt6-webengine
Recommends:     yt-dlp
Recommends:     ffmpeg
Recommends:     unzip
Recommends:     7zip
Recommends:     unrar-free

%description
JDLite is a Qt 6 Widgets download manager with a LinkGrabber, a package
based download list, multi-connection resumable HTTP downloads, yt-dlp
media support, archive extraction, a scheduler and a tray icon.

%prep
%autosetup -n %{name}-%{version}

%build

%install
install -d %{buildroot}/usr/lib/jdlite %{buildroot}/usr/bin
cp -a jdlite %{buildroot}/usr/lib/jdlite/jdlite
install -Dm755 packaging/launch.py %{buildroot}/usr/lib/jdlite/launch.py
install -Dm755 /dev/stdin %{buildroot}/usr/bin/jdlite <<'WRAPPER'
#!/bin/sh
exec /usr/bin/python3 -E /usr/lib/jdlite/launch.py "$@"
WRAPPER
install -Dm644 packaging/org.jdlite.JDLite.desktop \
  %{buildroot}%{_datadir}/applications/org.jdlite.JDLite.desktop
install -Dm644 assets/jdlite.svg \
  %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/org.jdlite.JDLite.svg
install -Dm644 docs/LLM.md %{buildroot}/usr/lib/jdlite/LLM.md
install -Dm644 requirements.txt %{buildroot}/usr/lib/jdlite/requirements.txt
find %{buildroot} -exec touch -h -d @%{source_date_epoch} {} +

%files
/usr/lib/jdlite
/usr/bin/jdlite
%{_datadir}/applications/org.jdlite.JDLite.desktop
%{_datadir}/icons/hicolor/scalable/apps/org.jdlite.JDLite.svg
%doc README.md docs/LLM.md requirements.txt

%changelog
* Thu Dec 31 2026 kimodelle <277880656+kimodelle@users.noreply.github.com> - 1.7.0-1
- Release JDLite 1.7.0.

* Wed Dec 30 2026 kimodelle <277880656+kimodelle@users.noreply.github.com> - 1.6.0-1
- Release JDLite 1.6.0.

* Sun Dec 20 2026 kimodelle <277880656+kimodelle@users.noreply.github.com> - 1.5.0-1
- Release JDLite 1.5.0.

* Sat Dec 19 2026 kimodelle <277880656+kimodelle@users.noreply.github.com> - 1.4.0-1
- Release JDLite 1.4.0.

* Fri Dec 18 2026 kimodelle <277880656+kimodelle@users.noreply.github.com> - 1.3.0-1
- Release JDLite 1.3.0.
