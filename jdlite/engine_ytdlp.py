"""Media-site downloads by delegating to yt-dlp.

yt-dlp is the same engine JDownloader-style tools use for YouTube-likes; it
handles signatures, DASH streams, playlists and merging (through ffmpeg).
"""
from __future__ import annotations

import glob
import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from .captcha import classify_error
from .engines import (JobBase, JobCancelled, JobChallenge, JobError, JobOptions,
                      JobStopped, Result)
from .net import STREAM_EXTENSIONS, same_content, unique_media_path
from .ytdlp_artifacts import partial_artifacts

log = logging.getLogger(__name__)

PROGRESS_TAG = "@@JDLITE@@"
_PROGRESS_RE = re.compile(r"^@@JDLITE@@(\S*)\|(\S*)\|(\S*)\|(\S*)")
#: Known yt-dlp post-processing lines emitted after the download has ended.
_NO_CONNECTION_PREFIXES = (
    "[ExtractAudio]", "[Merger]", "[VideoConvertor]", "[VideoRemuxer]",
)


def find_ytdlp(configured: str = "") -> str:
    if configured:
        return configured
    return shutil.which("yt-dlp") or shutil.which("youtube-dl") or ""


def _num(value: str | None) -> float | None:
    if not value or value in ("NA", "None", "none", ""):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _base_command(executable: str, options: JobOptions) -> list[str]:
    command = [executable, "--no-warnings", "--no-colors", "--newline", "--no-mtime"]
    if options.cookies_browser and not options.cookie_entries:
        command += ["--cookies-from-browser", options.cookies_browser]
    rule_agent = next((value for name, value in options.headers.items()
                       if name.lower() == "user-agent" and value), "")
    if rule_agent or options.user_agent:
        command += ["--user-agent", rule_agent or options.user_agent]
    for name, value in options.headers.items():
        if not value:
            continue
        if name.lower() == "referer":
            command += ["--referer", value]
        elif name.lower() == "user-agent":
            continue  # already passed above, without duplicating it
        else:
            # Includes the Cookie header learned during scraping. yt-dlp
            # applies --add-header to its subsequent media requests too.
            command += ["--add-header", f"{name}: {value}"]
    if options.proxy:
        command += ["--proxy", options.proxy]
    if options.username:
        command += ["--username", options.username]
    if options.password:
        command += ["--password", options.password]
    if options.speed_limit:
        command += ["--limit-rate", str(int(options.speed_limit))]
    return command


def _write_cookie_file(entries) -> Path | None:
    """Write a scoped Netscape cookie file for yt-dlp, or return None."""
    if not entries:
        return None
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="jdlite-cookies-", suffix=".txt",
        delete=False)
    path = Path(handle.name)
    try:
        handle.write("# Netscape HTTP Cookie File\n")
        for item in entries:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            value = str(item.get("value") or "")
            domain = str(item.get("domain") or "").lower().lstrip(".")
            if not name or not domain or "\t" in value or "\n" in value:
                continue
            cookie_path = str(item.get("path") or "/")
            if not cookie_path.startswith("/"):
                cookie_path = "/"
            host_only = bool(item.get("host_only", True))
            try:
                expires = int(float(item.get("expires") or 0))
            except (TypeError, ValueError):
                expires = 0
            row = [
                domain if host_only else "." + domain,
                "FALSE" if host_only else "TRUE",
                cookie_path,
                "TRUE" if item.get("secure") else "FALSE",
                str(max(0, expires)), name, value,
            ]
            handle.write("\t".join(row) + "\n")
    finally:
        handle.close()
    return path


def media_metadata(url: str, options: JobOptions, *, playlist: bool = False,
                   timeout: int = 90) -> dict[str, Any]:
    """Return yt-dlp's JSON info dict for one URL (or playlist)."""
    executable = find_ytdlp(options.ytdlp_path)
    if not executable:
        raise JobError("yt-dlp is not installed")
    cookie_file = _write_cookie_file(options.cookie_entries)
    command = _base_command(executable, options)
    if cookie_file is not None:
        command += ["--cookies", str(cookie_file)]
    command += ["-J"]
    if playlist:
        command += ["--flat-playlist"]
    else:
        command += ["--no-playlist"]
    command.append(url)
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise JobError("yt-dlp timed out") from exc
    except OSError as exc:
        raise JobError(f"could not run yt-dlp: {exc}") from exc
    finally:
        if cookie_file is not None:
            try:
                cookie_file.unlink(missing_ok=True)
            except OSError:
                pass
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = message[-1] if message else f"exit code {completed.returncode}"
        raise JobError(f"yt-dlp: {detail}")
    try:
        return json.loads(completed.stdout)
    except ValueError as exc:
        raise JobError("yt-dlp returned unreadable metadata") from exc


#: Extensions that always mean an audio-only download; they are never
#: forced into the MP4 video container.
_AUDIO_EXTENSIONS = {"m4a", "mp3", "opus", "ogg", "oga", "flac", "aac",
                     "wav", "mka", "weba", "wma"}
#: Source containers that are re-encoded into the MP4 default.
_VIDEO_EXTENSIONS = {"mp4", "m4v", "mkv", "webm", "avi", "mov", "flv",
                     "ts", "mpg", "mpeg"}
#: yt-dlp/ffmpeg errors that mean the chosen container cannot hold a stream's
#: codec (MP4 and Vorbis, for example), so MKV is worth one retry.
_CONTAINER_ERROR_HINTS = (
    "codec not currently supported in container",
    "could not find tag for codec",
    "muxer does not support",
    "not supported in container",
    "incompatible with the output container",
    "could not write header",
    "error opening output file",
    "unsupported codec",
)


def _has_video(info: dict[str, Any]) -> bool:
    """True when this metadata describes something with a picture."""
    if info.get("vcodec") not in (None, "none"):
        return True
    if info.get("height") or info.get("width"):
        return True
    for fmt in info.get("formats") or []:
        if isinstance(fmt, dict) and fmt.get("vcodec") not in (None, "none"):
            return True
    return False


def _pick_extension(info: dict[str, Any]) -> str:
    """Output extension for a media download.

    Every video defaults to one MP4 file (separate video/audio streams and
    split HLS/DASH parts are merged or remuxed); audio-only media keeps its
    own format.
    """
    requested = info.get("requested_formats") or []
    video = False
    audio_ext = ""
    for item in requested:
        if item.get("vcodec") not in (None, "none"):
            video = True
        elif item.get("acodec") not in (None, "none"):
            audio_ext = (item.get("ext") or "").lower()
    if video or (not requested and _has_video(info)):
        return "mp4"
    if audio_ext:
        return audio_ext
    ext = (info.get("ext") or "").lower()
    return ext or "mp4"


def _guess_size(info: dict[str, Any]) -> int | None:
    for key in ("filesize", "filesize_approx"):
        value = info.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    requested = info.get("requested_formats") or []
    total = 0
    for item in requested:
        size = item.get("filesize") or item.get("filesize_approx")
        if isinstance(size, (int, float)) and size > 0:
            total += int(size)
    return total or None


#: Storyboard/thumbnail pseudo-formats and image manifests are not media a
#: download could produce, so they never appear in the quality picker.
_SKIP_FORMAT_PROTOCOLS = {"mhtml", "images"}


def quality_formats(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact video/audio stream rows for the quality picker.

    yt-dlp's ``formats`` list is large and mostly internal; keep the fields a
    chooser needs (id, resolution, codecs, size) and drop storyboards and
    metadata-only entries.  ``audio_only`` marks the audio renditions that can
    be paired with a video-only stream.
    """
    rows: list[dict[str, Any]] = []
    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        fid = str(fmt.get("format_id") or "").strip()
        if not fid or fid.startswith("sb"):
            continue
        if str(fmt.get("protocol") or "").lower() in _SKIP_FORMAT_PROTOCOLS:
            continue
        vcodec = str(fmt.get("vcodec") or "none").lower()
        acodec = str(fmt.get("acodec") or "none").lower()
        if vcodec == "none" and acodec == "none":
            continue
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        row: dict[str, Any] = {
            "id": fid,
            "ext": str(fmt.get("ext") or ""),
            "vcodec": "" if vcodec == "none" else vcodec,
            "acodec": "" if acodec == "none" else acodec,
            "size": int(size) if isinstance(size, (int, float)) else 0,
            "tbr": float(fmt.get("tbr") or 0),
            "audio_only": vcodec == "none",
        }
        if vcodec != "none":
            row.update({
                "height": int(fmt.get("height") or 0),
                "width": int(fmt.get("width") or 0),
                "fps": float(fmt.get("fps") or 0),
                "hdr": str(fmt.get("dynamic_range") or "").upper(),
                "note": str(fmt.get("format_note") or ""),
            })
        else:
            row["abr"] = float(fmt.get("abr") or 0)
        rows.append(row)
    return rows


def quality_selector(video_id: str = "", audio: str = "") -> str:
    """Build the yt-dlp ``-f`` expression for a picked stream pair.

    ``audio`` is ``best-m4a``/``best``, an explicit audio format id, or
    ``muxed`` for a picked video that already carries its own audio.
    """
    video = (video_id or "").strip()
    if not video:
        return "bv*+ba/b"
    if not audio or audio == "muxed":
        return video
    if audio == "best-m4a":
        # M4A keeps the merged file closest to a plain MP4.
        return f"{video}+ba[ext=m4a]/ba/{video}"
    if audio == "best":
        return f"{video}+ba/{video}"
    return f"{video}+{audio}/{video}"


def describe_media(info: dict[str, Any]) -> dict[str, Any]:
    title = info.get("title") or info.get("id") or "media"
    ext = _pick_extension(info)
    return {
        "name": f"{title}.{ext}",
        "title": title,
        "size": _guess_size(info),
        "ext": ext,
        "duration": info.get("duration"),
        "uploader": info.get("uploader") or "",
        "is_live": bool(info.get("is_live")),
        "webpage_url": info.get("webpage_url") or "",
        "format_id": info.get("format_id") or "",
        "formats": quality_formats(info),
    }


class YtdlpJob(JobBase):
    """Runs the yt-dlp CLI and translates its progress into job events."""

    def __init__(
        self,
        url: str,
        options: JobOptions,
        *,
        emit: Callable[..., None] | None = None,
        expected_size: int | None = None,
        known_name: str = "",
        media: dict[str, Any] | None = None,
    ) -> None:
        super().__init__()
        self.url = url
        self.options = options
        self.dest = Path(options.dest)
        self._emit_cb = emit or (lambda *args, **kwargs: None)
        self.expected_size = expected_size
        self.known_name = known_name
        self.media = media or {}
        self.connections = 0
        self._process: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ run
    def run(self) -> Result:
        executable = find_ytdlp(self.options.ytdlp_path)
        if not executable:
            raise JobError("yt-dlp is not installed")
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        requested = self.dest
        existing = requested.exists()
        # yt-dlp reports a same-name file as "already downloaded" and exits 0
        # without writing. That also applies to name.%(ext)s: an old watch.mp4
        # makes a new "watch" download a no-op. Avoid every old output and
        # every path reserved for another queued link.
        if self.dest.suffix.lower() in STREAM_EXTENSIONS:
            # A direct manifest URL must not become the output filename: that
            # would save playlist text. Let yt-dlp append the real extension.
            requested = self.dest.with_suffix("")
            self.dest = requested
            existing = requested.exists()
        self.dest = unique_media_path(requested, self.options.reserved_paths,
                                      ignore=str(requested))
        # ``auto`` keeps whatever container the source streams merge into;
        # anything else (including no pick at all) makes every video end up as
        # a single MP4 file.
        requested_container = (self.options.container or "").lstrip(".").lower()
        source_ext = (self.media.get("ext") or (
            self.dest.suffix.lstrip(".") if self.dest.suffix else "")).lower()
        formats = self.media.get("formats")
        if isinstance(formats, list) and formats:
            has_video = any(not row.get("audio_only") for row in formats
                            if isinstance(row, dict))
        else:
            has_video = bool(source_ext) and source_ext not in _AUDIO_EXTENSIONS
        if source_ext in {item.lstrip(".") for item in STREAM_EXTENSIONS}:
            source_ext = "mp4"
            has_video = True
        ext = source_ext
        if has_video and requested_container != "auto":
            ext = (requested_container if requested_container in ("mp4", "mkv", "webm")
                   else "mp4")
        cookie_file = _write_cookie_file(self.options.cookie_entries)
        # A codec MP4 cannot hold (Vorbis audio, for example) makes ffmpeg fail
        # the merge/remux. Retry the same download once in MKV instead of
        # failing the link; yt-dlp reuses the stream files it already fetched.
        attempts = [ext]
        if has_video and ext == "mp4" and requested_container != "auto":
            attempts.append("mkv")
        base_dest = self.dest
        before: dict[Path, tuple[int, int]] = {}
        return_code = 1
        last_error = ""
        try:
            for index, attempt in enumerate(attempts):
                if index:
                    failed = self.dest
                    failed_paths = [failed]
                    if not failed.suffix:
                        failed_paths.append(
                            failed.with_suffix(f".{attempts[index - 1]}"))
                    self.dest = base_dest.with_suffix(f".{attempt}")
                    self._discard_failed_container(failed_paths)
                    log.warning("%s: MP4 cannot hold these codecs; retrying as MKV",
                                base_dest.stem)
                    self._emit("log", level="warning",
                               message="MP4 cannot hold these codecs; retrying as MKV")
                before = self._output_snapshot()
                command = self._command(executable, attempt, cookie_file,
                                        has_video=has_video,
                                        requested_container=requested_container)
                log.debug("running: %s", " ".join(redacted_command(command)))
                return_code, last_error, container_error = self._transfer(command)
                if self.cancelled.is_set():
                    self._cleanup_partials()
                    raise JobCancelled("cancelled")
                if self.stop.is_set():
                    raise JobStopped(self.pause_intent)
                if return_code == 0:
                    break
                if index + 1 >= len(attempts) or not container_error:
                    break
        finally:
            if cookie_file is not None:
                try:
                    cookie_file.unlink(missing_ok=True)
                except OSError:
                    pass
        if return_code != 0:
            detail = last_error or f"yt-dlp exited with code {return_code}"
            challenge = classify_error(detail)
            if challenge is not None:
                raise JobChallenge(challenge.reason, challenge.provider)
            raise JobError(detail)
        # The media is on disk; keep the post-processing/dedupe phase
        # non-pausable until its result is published.
        self.finalising = True
        try:
            if not self.dest.exists():
                produced = self._find_output(before)
                if produced is None:
                    raise JobError("yt-dlp finished but produced no file")
                self.dest = produced
            size_on_disk = self.dest.stat().st_size
            if existing:
                if same_content(self.dest, requested):
                    try:
                        self.dest.unlink()
                    except OSError:
                        log.warning("could not remove the duplicate %s", self.dest.name)
                    else:
                        self.dest = requested
                        size_on_disk = requested.stat().st_size
                        log.info("%s was already identical; kept one copy", requested.name)
                else:
                    log.info("target exists, saving the new media as %s", self.dest.name)
            self._emit("meta", size=size_on_disk, name=self.dest.name)
            result = Result(path=str(self.dest), size=size_on_disk, meta={"engine": "ytdlp"})
            self.completed = result
            return result
        finally:
            self.finalising = False

    # ------------------------------------------------------------------ helpers
    def _command(self, executable: str, ext: str, cookie_file: Path | None, *,
                 has_video: bool, requested_container: str) -> list[str]:
        """One yt-dlp invocation for this job and output container."""
        command = _base_command(executable, self.options)
        if cookie_file is not None:
            command += ["--cookies", str(cookie_file)]
        if self.options.format_selector:
            # An explicit pick (video+audio pair, or best) outranks the format
            # yt-dlp resolved during analysis.
            command += ["-f", self.options.format_selector]
        elif self.media.get("format_id"):
            command += ["-f", str(self.media["format_id"])]
        else:
            # ``bestaudio`` recognizes audio-only HLS renditions whose codec
            # is not advertised; the older ``ba`` selector skips them and
            # leaves a video-only file on some HLS manifests.
            command += ["-f", "bestvideo*+bestaudio/best"]
        if has_video and ext in ("mp4", "mkv", "webm"):
            command += ["--merge-output-format", ext]
            if requested_container != "auto":
                # A single muxed pick is not "merged", so remux it into the
                # chosen container instead of keeping the source extension.
                command += ["--remux-video", ext]
        output = str(self.dest)
        if not self.dest.suffix:
            # A candidate found on a page (e.g. /watch/123) has no filename;
            # let yt-dlp append the real extension instead of writing an
            # extensionless file that _find_output cannot recognise.
            output += ".%(ext)s"
        command += [
            "--part",
            "--progress",
            "--progress-template",
            f"download:{PROGRESS_TAG}%(progress.downloaded_bytes)s|"
            "%(progress.total_bytes)s|%(progress.speed)s|%(progress.eta)s",
            "-o", output,
            "--no-playlist",
            self.url,
        ]
        return command

    def _transfer(self, command: list[str]) -> tuple[int, str, bool]:
        """Run one yt-dlp attempt and report its progress.

        Returns ``(exit code, last error line, container refused a codec)``;
        stopping is the caller's decision so a container fallback can reuse
        the same control flags.  The container flag looks at every error line,
        because yt-dlp can follow the codec detail with a generic one.
        """
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            raise JobError(f"could not start yt-dlp: {exc}") from exc
        self._process = process
        size = self.expected_size or 0
        errors: list[str] = []
        assert process.stdout is not None
        try:
            for line in process.stdout:
                if self.stop.is_set():
                    self._terminate()
                    break
                line = line.rstrip("\n")
                if not line:
                    continue
                match = _PROGRESS_RE.match(line)
                if match:
                    downloaded = _num(match.group(1)) or 0.0
                    total = _num(match.group(2)) or size
                    speed = _num(match.group(3)) or 0.0
                    eta = _num(match.group(4))
                    if total:
                        size = int(total)
                    self._set_connections(1)
                    self._emit(
                        "progress",
                        downloaded=int(downloaded),
                        size=int(size) if size else None,
                        speed=speed,
                        eta=eta,
                    )
                    continue
                if line.startswith("[download]") and "%" in line:
                    parsed = self._parse_classic_progress(line)
                    if parsed:
                        self._set_connections(1)
                        self._emit("progress", **parsed)
                    continue
                if line.startswith("ERROR"):
                    errors.append(line.replace("ERROR:", "").strip())
                if line.startswith(_NO_CONNECTION_PREFIXES):
                    # Downloading has ended; merge/remux work uses no network
                    # connection even while the yt-dlp process is still alive.
                    self._set_connections(0)
                    self._emit("log", level="info", message=line)
        finally:
            try:
                process.stdout.close()
            except OSError:
                pass
        return_code = process.wait()
        self._process = None
        # The transfer is over; any merge/remux or container retry now runs
        # without a network connection.
        self._set_connections(0)
        last_error = errors[-1] if errors else ""
        refused = any(self._container_error(error) for error in errors)
        return return_code, last_error, refused

    @staticmethod
    def _container_error(message: str) -> bool:
        """True when a failure is the container refusing a stream's codec."""
        lowered = (message or "").lower()
        return any(hint in lowered for hint in _CONTAINER_ERROR_HINTS)

    @staticmethod
    def _discard_failed_container(paths: list[Path]) -> None:
        """Remove a broken merged file from a failed attempt.

        Downloaded stream files are deliberately kept: yt-dlp can reuse them
        for the MKV retry instead of fetching everything again.
        """
        for path in paths:
            for suffix in ("", ".part", ".ytdl", ".temp"):
                try:
                    Path(str(path) + suffix).unlink(missing_ok=True)
                except OSError:
                    log.debug("could not remove %s", path, exc_info=True)

    def _output_snapshot(self) -> dict[Path, tuple[int, int]]:
        """Files that exist before the run, so old output cannot be adopted."""
        snapshot: dict[Path, tuple[int, int]] = {}
        try:
            candidates = self.dest.parent.glob(glob.escape(self.dest.stem) + ".*")
        except OSError:
            return snapshot
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[path] = (stat.st_mtime_ns, stat.st_size)
        return snapshot

    def _find_output(self, before: dict[Path, tuple[int, int]] | None = None) -> Path | None:
        candidates = sorted(
            self.dest.parent.glob(glob.escape(self.dest.stem) + ".*"),
            key=lambda path: path.stat().st_mtime if path.exists() else 0,
            reverse=True,
        )
        skip = {".part", ".ytdl", ".json", ".temp"}
        for candidate in candidates:
            if candidate.suffix.lower() in skip or candidate.name.endswith(".part"):
                continue
            try:
                stat = candidate.stat()
            except OSError:
                continue
            if not candidate.is_file() or stat.st_size <= 0:
                continue
            if before is not None and before.get(candidate) == (stat.st_mtime_ns, stat.st_size):
                continue
            return candidate
        return None

    def _parse_classic_progress(self, line: str) -> dict[str, Any] | None:
        match = re.search(
            r"(?:\[download\]\s+|\[\s*)(\d+(?:\.\d+)?)%\]?\s+of\s+~?\s*"
            r"([\d.]+)([KMG]i?B)"
            r"(?:\s+at\s+([\d.]+)([KMG]i?B)/s)?(?:\s+ETA\s+([\d:]+))?",
            line,
        )
        if not match:
            return None
        factors = {"B": 1, "KB": 1000, "KiB": 1024, "MB": 1000 ** 2,
                   "MiB": 1024 ** 2, "GB": 1000 ** 3, "GiB": 1024 ** 3}
        total = float(match.group(2)) * factors.get(match.group(3), 1)
        speed = float(match.group(4)) * factors.get(match.group(5), 1) if match.group(4) else 0.0
        percent = float(match.group(1)) / 100.0
        return {
            "downloaded": int(total * percent),
            "size": int(total),
            "speed": speed,
            "eta": None,
        }

    def _terminate(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            process.terminate()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        except OSError:
            pass

    def _cleanup_partials(self) -> None:
        paths = [self.dest]
        paths += partial_artifacts(str(self.dest), "ytdlp")
        for path in paths:
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                pass

    def _set_connections(self, count: int) -> None:
        """Publish the number of live network connections."""
        count = max(0, int(count))
        if count == self.connections:
            return
        self.connections = count
        self._emit("connections", connections=count)

    def _emit(self, kind: str, **payload: Any) -> None:
        with self._lock:
            try:
                self._emit_cb(kind, **payload)
            except Exception:
                log.debug("emit failed", exc_info=True)


SECRET_FLAGS = ("--password", "--video-password", "--add-header", "--referer")
_CREDENTIAL_URL_RE = re.compile(r"^([a-zA-Z][\w+.-]*://)[^/@\s]+@")


def redacted_command(command: list[str]) -> list[str]:
    """Copy of a yt-dlp command with password values replaced by ``***``."""
    result: list[str] = []
    hide_next = False
    for item in command:
        if hide_next:
            result.append("***")
            hide_next = False
        elif item in SECRET_FLAGS:
            result.append(item)
            hide_next = True
        elif item.startswith(tuple(flag + "=" for flag in SECRET_FLAGS)):
            result.append(item.split("=", 1)[0] + "=***")
        else:
            # Proxy URLs (http://user:secret@host:port) are credentials too.
            result.append(_CREDENTIAL_URL_RE.sub(r"\1***@", item))
    return result


def playlist_entries(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Build candidate dicts from a flat-playlist info dict."""
    entries: list[dict[str, Any]] = []
    for entry in info.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url") or entry.get("webpage_url")
        if not url and entry.get("id"):
            extractor = (entry.get("extractor_key") or entry.get("ie_key") or "").lower()
            if "youtube" in extractor:
                url = f"https://www.youtube.com/watch?v={entry['id']}"
        if not url:
            continue
        title = entry.get("title") or entry.get("id") or url
        source_ext = str(entry.get("ext") or "").strip().lstrip(".").lower()
        if source_ext and title.lower().endswith(f".{source_ext}"):
            title = title[:-(len(source_ext) + 1)]
        if source_ext and f".{source_ext}" in STREAM_EXTENSIONS:
            # Manifest entries get no suffix so YtdlpJob can append the real
            # downloaded extension.
            ext = ""
        elif source_ext in _VIDEO_EXTENSIONS:
            # Every video is saved as one MP4; the flat entry's container is
            # only the site's source format.
            ext = "mp4"
        else:
            # Audio-only entries (SoundCloud, podcasts) keep their format.
            ext = source_ext
        entries.append({
            "url": url,
            "name": f"{title}.{ext}" if ext else title,
            "title": title,
            "ext": ext,
            "size": entry.get("filesize") or None,
            "duration": entry.get("duration"),
        })
    return entries


__all__ = ["YtdlpJob", "find_ytdlp", "media_metadata", "describe_media",
           "playlist_entries", "redacted_command", "PROGRESS_TAG"]
