# Archive fixtures

Small binary archives used by `tests/test_core.py` to exercise the in-process
libarchive backend and the external unrar/7zip paths.

| File | Purpose | Source |
|---|---|---|
| `sample.7z` | 7z extraction through `extract_archive` (LZMA2) | Created with `bsdtar --format 7zip --options 7zip:compression=lzma2` from `hello.txt` and `sub/nested.txt` |
| `rar3-subdirs.rar` | RAR3 extraction: subdirectories, spaces, Unicode names | `rarfile` 4.5 test suite (`test/files/rar3-subdirs.rar`), ISC license |
| `rar5-crc.rar` | RAR5 extraction | `rarfile` 4.5 test suite (`test/files/rar5-crc.rar`), ISC license |
| `rar5-hlink.rar` | RAR5 hardlink extraction | `rarfile` 4.5 test suite (`test/files/rar5-hlink.rar`), ISC license |
| `rar3-solid.rar` | The solid-RAR limitation message | `rarfile` 4.5 test suite (`test/files/rar3-solid.rar`), ISC license |
| `rar3-vols.part1.rar` … `part3.rar` | A real three-volume RAR set, extracted through `unrar`/`7zip` | `rarfile` 4.5 test suite (`test/files/rar3-vols.part*.rar`), ISC license |
| `rar4-encrypted.rar` | RAR4 data encryption; password `12345678` | libarchive test suite (`libarchive/test/test_read_format_rar_encryption_data.rar.uu`), BSD-2-Clause |

The RAR files are unmodified test data from
<https://github.com/markokr/rarfile>, whose project is ISC-licensed (the
individual test-data files carry no separate licence statement); they contain
only generated text.
