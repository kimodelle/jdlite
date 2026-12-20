"""Multi-connection, resumable HTTP download engine.

The engine splits a file into byte ranges, downloads them in parallel, writes
each block at its absolute offset with ``os.pwrite`` and keeps a small JSON side
car so an interrupted download resumes exactly where it stopped.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .captcha import INSPECT_LIMIT, classify_document, classify_headers
from .engines import (JobBase, JobCancelled, JobChallenge, JobError, JobOptions,
                      JobStopped, Result)
from .hosters import hoster_for, hoster_named, resolve_link
from .net import (
    BLOCK,
    CookieStore,
    HttpError,
    RateLimiter,
    format_size,
    http_open,
    name_from_url,
    same_content,
    sanitize_filename,
    strip_cross_origin_headers,
    unique_path,
)

log = logging.getLogger(__name__)

MIN_SEGMENT = 1024 * 1024  # never split below 1 MiB per connection


@dataclass
class Segment:
    start: int
    end: int  # inclusive
    done: int = 0
    #: SHA-256 of the first ``done`` bytes, used to verify a resumed part.
    hasher: Any = field(default_factory=hashlib.sha256, repr=False, compare=False)

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return max(0, self.length - self.done)


@dataclass
class ProbeInfo:
    size: int | None
    ranges: bool
    etag: str = ""
    last_modified: str = ""
    filename: str = ""


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(fd, view[written:], offset + written)


class HttpJob(JobBase):
    """One file, many connections."""

    def __init__(
        self,
        url: str,
        options: JobOptions,
        *,
        limiter: RateLimiter | None = None,
        cookies: CookieStore | None = None,
        emit: Callable[..., None] | None = None,
        known_name: str = "",
    ) -> None:
        super().__init__()
        self.url = url
        #: A hoster page URL stays stable across direct-URL regenerations, so
        #: it is the key a resumed partial download is compared against.
        self.resume_url = url
        self.options = options
        self.limiter = limiter or RateLimiter(0)
        self.cookies = cookies or CookieStore()
        self._emit_cb = emit or (lambda *args, **kwargs: None)
        self.known_name = known_name

        self.dest = Path(options.dest)
        self.part = self.dest.with_name(self.dest.name + ".part")
        self.meta_path = self.dest.with_name(self.dest.name + ".part.json")
        self.meta_tmp = self.meta_path.with_name(self.meta_path.name + ".tmp")

        self._size: int | None = None
        self._etag = ""
        self._last_modified = ""
        self._segments: list[Segment] = []
        self._done = 0
        self._lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._speed = 0.0
        self._speed_bytes = 0
        self._speed_time = time.monotonic()
        self._last_progress = 0.0
        self._last_meta = 0.0
        self._meta_lock = threading.Lock()
        self._error = ""
        self._challenge: JobChallenge | None = None
        self._no_ranges = threading.Event()
        self.connections = 0

    # ------------------------------------------------------------------ public
    def run(self) -> Result:
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        # A previous interrupted or full-disk metadata write can leave this
        # temp file behind; it is never valid resume data.
        self._unlink_quietly(self.meta_tmp)
        try:
            # A takefile/ex-load page must become a direct URL first, exactly
            # where JDownloader's host plugin would run: at download start.
            self._resolve_hoster()
            info = self._probe()
            self._size = info.size
            self._etag = info.etag
            self._last_modified = info.last_modified
            name = info.filename or self.known_name or self.dest.name
            self._emit("meta", size=info.size, name=sanitize_filename(name, self.dest.name))

            if info.ranges and info.size is not None:
                segments = self._plan(info.size)
                segments = self._restore(segments, info)
                self._segments = segments
                self._download_segments(info.size)
            else:
                if info.size is not None and self.part.exists():
                    log.info("server does not support resume; restarting %s", self.dest.name)
                self._download_stream(info.size)
            # Bytes are complete before _finalise is entered. Publish that
            # fact there too: a pause during the call itself must not demote
            # the link, even before the rename starts.
            self.finalising = True
            try:
                return self._finalise(info.size)
            finally:
                self.finalising = False
        except JobStopped:
            self._save_meta()
            raise
        except JobCancelled:
            self._cleanup_partials()
            raise
        except JobError:
            self._save_meta()
            raise
        except (OSError, HttpError, http.client.HTTPException) as exc:
            self._save_meta()
            raise JobError(str(exc) or exc.__class__.__name__) from exc

    # ------------------------------------------------------------------ hoster
    def _resolve_hoster(self) -> None:
        original_url = self.url
        hoster = hoster_named(self.options.hoster) if self.options.hoster else None
        if hoster is None:
            # Stale or unknown metadata must not stop a URL the plugins know.
            hoster = hoster_for(self.url)
        if hoster is None:
            return
        self._emit("log", level="info",
                   message=f"{hoster.label}: resolving the download page")
        resolved = resolve_link(
            hoster, self.url,
            headers=dict(self.options.headers),
            timeout=self.options.timeout,
            proxy=self.options.proxy,
            cookies=self.cookies,
            password=self.options.link_password,
            captcha_token=self.options.captcha_token,
            stop=self.stop,
            cancelled=self.cancelled,
            paused=lambda: self.pause_intent,
            emit=self._emit,
        )
        # The direct URL may live on another host; never carry the page
        # host's credentials or custom headers to it.
        strip_cross_origin_headers(self.options.headers, original_url,
                                   resolved.url)
        if resolved.name and not self.known_name:
            self.known_name = resolved.name
        if resolved.name or resolved.size is not None:
            self._emit("meta", size=resolved.size,
                       name=sanitize_filename(
                           self.known_name or resolved.name or self.dest.name,
                           self.dest.name))
        if resolved.referer:
            # The direct URL is normally tied to the page that generated it.
            self.options.headers.setdefault("Referer", resolved.referer)
        self.url = resolved.url
        self._emit("log", level="info",
                   message=f"{hoster.label}: download link ready")

    # ------------------------------------------------------------------ probe
    def _probe(self) -> ProbeInfo:
        headers = dict(self.options.headers)
        headers["Range"] = "bytes=0-0"
        try:
            with http_open(
                self.url,
                headers=headers,
                timeout=self.options.timeout,
                proxy=self.options.proxy,
                cookies=self.cookies,
            ) as response:
                status = response.status
                content_type = self._content_type(response)
                header_challenge = classify_headers(response.headers)
                if header_challenge is not None:
                    raise JobChallenge(header_challenge.reason,
                                       header_challenge.provider, status,
                                       url=response.url)
                if status == 206:
                    if "html" in content_type:
                        # A range-honouring server answered an HTML page.  Ask
                        # for the page itself once, so a captcha interstitial
                        # is not saved as a one-byte "download".
                        challenge = self._page_challenge()
                        if challenge is not None:
                            raise challenge
                    from .net import _size_from_content_range

                    total = _size_from_content_range(response.getheader("Content-Range"))
                    return ProbeInfo(
                        size=total,
                        ranges=True,
                        etag=response.getheader("ETag") or "",
                        last_modified=response.getheader("Last-Modified") or "",
                        filename=self._filename(response),
                    )
                if status == 200:
                    if "html" in content_type:
                        challenge = self._challenge_body(response, status)
                        if challenge is not None:
                            raise challenge
                    length = response.getheader("Content-Length")
                    size = int(length) if length and str(length).isdigit() else None
                    ranges = (response.getheader("Accept-Ranges") or "").lower() == "bytes"
                    return ProbeInfo(
                        size=size,
                        ranges=bool(ranges and size),
                        etag=response.getheader("ETag") or "",
                        last_modified=response.getheader("Last-Modified") or "",
                        filename=self._filename(response),
                    )
                if status == 416:
                    # bytes=0-0 on an empty file is answered with 416 and a
                    # zero total. Treat that as an empty file, not an error.
                    from .net import _size_from_content_range

                    total = _size_from_content_range(
                        response.getheader("Content-Range"))
                    if total == 0:
                        return ProbeInfo(
                            size=0,
                            ranges=False,
                            etag=response.getheader("ETag") or "",
                            last_modified=response.getheader("Last-Modified") or "",
                            filename=self._filename(response),
                        )
                if status in (403, 429, 503):
                    challenge = self._challenge_body(response, status)
                    if challenge is not None:
                        raise challenge
                if status in (401, 407):
                    raise JobError(f"HTTP {status} - authentication required")
                if status in (403, 404, 410):
                    raise JobError(f"HTTP {status} - file is not available")
                raise JobError(f"HTTP {status} {response.reason}".strip())
        except HttpError as exc:
            raise JobError(f"connection failed: {exc}") from exc

    @staticmethod
    def _content_type(response) -> str:
        return ((response.getheader("Content-Type") or "")
                .split(";")[0].strip().lower())

    def _challenge_body(self, response, status: int) -> JobChallenge | None:
        """Check challenge headers, then read a bounded body of the response."""
        header = classify_headers(response.headers)
        if header is not None:
            return JobChallenge(header.reason, header.provider, status,
                                url=response.url)
        try:
            body = response.read(INSPECT_LIMIT)
        except (OSError, http.client.HTTPException):
            return None
        found = classify_document(body, status=status,
                                  content_type=self._content_type(response))
        if found is None:
            return None
        return JobChallenge(found.reason, found.provider, status,
                            url=response.url)

    def _html_challenge(self, response, status: int) -> JobChallenge | None:
        """Classify an unexpected HTML response as a possible challenge page.

        The page is fetched once without a Range header, so the response body
        that will be streamed or written is never consumed by inspection.
        """
        if status not in (200, 206) or "html" not in self._content_type(response):
            return None
        return self._page_challenge()

    def _page_challenge(self) -> JobChallenge | None:
        """Inspect an HTML page without a Range header (bounded, one request)."""
        headers = dict(self.options.headers)
        headers.pop("Range", None)
        try:
            with http_open(
                self.url,
                headers=headers,
                timeout=self.options.timeout,
                proxy=self.options.proxy,
                cookies=self.cookies,
            ) as response:
                status = response.status
                content_type = self._content_type(response)
                header = classify_headers(response.headers)
                if header is not None:
                    return JobChallenge(header.reason, header.provider, status,
                                        url=response.url)
                if status not in (200, 206, 403, 429, 503):
                    return None
                body = response.read(INSPECT_LIMIT)
                found = classify_document(body, status=status,
                                          content_type=content_type)
                if found is None:
                    return None
                return JobChallenge(found.reason, found.provider, status,
                                    url=response.url)
        except (OSError, HttpError, http.client.HTTPException):
            return None

    @staticmethod
    def _filename(response) -> str:
        from .net import filename_from_headers

        return filename_from_headers(response.headers, response.url)

    # ------------------------------------------------------------------ planning
    def _plan(self, size: int) -> list[Segment]:
        chunks = max(1, int(self.options.chunks or 1))
        chunks = min(chunks, max(1, size // MIN_SEGMENT))
        if chunks <= 1:
            return [Segment(0, size - 1)]
        seg_size = (size + chunks - 1) // chunks
        segments: list[Segment] = []
        start = 0
        while start < size:
            end = min(start + seg_size, size) - 1
            segments.append(Segment(start, end))
            start = end + 1
        return segments

    def _restore(self, planned: list[Segment], info: ProbeInfo) -> list[Segment]:
        meta = self._load_meta()
        if not meta:
            self._unlink_quietly(self.part, self.meta_tmp)
            return planned
        if meta.get("version") != 2:
            # Older maps have no digests, so their prefixes cannot be trusted.
            log.info("discarding unverifiable resume data for %s", self.dest.name)
            return self._reset(planned)
        if meta.get("size") != info.size or meta.get("url") != self.resume_url:
            return self._reset(planned)
        stored_etag, new_etag = str(meta.get("etag") or ""), info.etag or ""
        stored_lm, new_lm = str(meta.get("last_modified") or ""), info.last_modified or ""
        if stored_etag or new_etag:
            changed = stored_etag != new_etag
        elif stored_lm or new_lm:
            # A server without ETag can still replace the file in place: the
            # old prefix would hash fine and get stitched to new bytes.
            changed = stored_lm != new_lm
        else:
            changed = False  # no validators; the segment digests are the proof
        if changed:
            log.info("remote file changed, restarting %s", self.dest.name)
            return self._reset(planned)
        stored = meta.get("segments") or []
        try:
            segments = [Segment(int(raw["start"]), int(raw["end"]), int(raw["done"]))
                        for raw in stored]
            digests = {int(raw["start"]): str(raw.get("digest") or "") for raw in stored}
        except (KeyError, TypeError, ValueError, AttributeError):
            return self._reset(planned)
        if not segments or not self.part.exists():
            return self._reset(planned)
        segments.sort(key=lambda segment: segment.start)
        if (segments[0].start != 0 or segments[-1].end != info.size - 1
                or sum(s.length for s in segments) != info.size):
            return self._reset(planned)
        for previous, current in zip(segments, segments[1:]):
            if current.start != previous.end + 1:
                return self._reset(planned)
        if any(s.done < 0 or s.done > s.length for s in segments):
            return self._reset(planned)
        try:
            part_size = self.part.stat().st_size
        except OSError:
            return self._reset(planned)
        if part_size < max(s.start + s.done for s in segments):
            log.info("partial file is shorter than its map, restarting %s", self.dest.name)
            return self._reset(planned)
        # Read every completed prefix once and compare it with the digest the
        # map recorded. A truncated, torn or zero-filled part must never be
        # extended to full size and finalised as a successful download.
        claimed = sum(s.done for s in segments)
        if claimed:
            self._emit("log", level="info",
                       message=f"{self.dest.name}: verifying "
                               f"{format_size(claimed)} of resume data")
        try:
            with open(self.part, "rb") as handle:
                for segment in segments:
                    if segment.done == 0:
                        continue
                    expected = digests.get(segment.start, "")
                    if not expected:
                        return self._reset(planned)
                    segment.hasher = hashlib.sha256()
                    handle.seek(segment.start)
                    remaining = segment.done
                    while remaining > 0:
                        if self.cancelled.is_set():
                            raise JobCancelled("cancelled")
                        if self.stop.is_set():
                            raise JobStopped(self.pause_intent)
                        block = handle.read(min(BLOCK, remaining))
                        if not block:
                            return self._reset(planned)
                        segment.hasher.update(block)
                        remaining -= len(block)
                    if segment.hasher.hexdigest() != expected:
                        log.warning("resume data does not match the partial file for "
                                    "%s; downloading it again", self.dest.name)
                        return self._reset(planned)
        except OSError:
            return self._reset(planned)
        with self._lock:
            self._done = claimed
        if self._done:
            log.info("resuming %s at %s of %s", self.dest.name,
                     format_size(self._done), format_size(info.size))
        return segments

    def _reset(self, planned: list[Segment]) -> list[Segment]:
        self._unlink_quietly(self.part, self.meta_path, self.meta_tmp)
        with self._lock:
            self._done = 0
        return planned

    # ------------------------------------------------------------------ segmented
    def _download_segments(self, size: int) -> None:
        fd = os.open(self.part, os.O_RDWR | os.O_CREAT, 0o644)
        workers: list[threading.Thread] = []
        try:
            os.ftruncate(fd, size)
            for segment in self._segments:
                if segment.remaining <= 0:
                    continue
                thread = threading.Thread(
                    target=self._segment_loop, args=(fd, segment), daemon=True,
                    name=f"http-seg-{segment.start}",
                )
                workers.append(thread)
                thread.start()
            self._set_connections(len(workers))

            while True:
                live = sum(1 for thread in workers if thread.is_alive())
                self._set_connections(live)
                if not live:
                    break
                if self.stop.wait(0.2):
                    break
                if self._no_ranges.is_set():
                    break
                self._maybe_emit_progress(size)
            for thread in workers:
                thread.join(timeout=5)
            self._set_connections(0)

            if self.cancelled.is_set():
                raise JobCancelled("cancelled")
            if self._challenge is not None:
                # A worker hit a captcha; the hand-off outranks the generic
                # error the same worker recorded for it.
                raise self._challenge
            if self._error:
                raise JobError(self._error)
            if self._no_ranges.is_set():
                log.info("range requests unsupported; falling back to a single stream")
                for segment in self._segments:
                    segment.done = 0
                    segment.hasher = hashlib.sha256()
                self._done = 0
                self._download_stream(size)
                return
            # The workers have stopped without error. Publish a tentative
            # completion before the final integrity check so a pause cannot
            # demote a link whose last byte has already arrived; if bytes are
            # actually missing, withdraw it and stop as before.
            self.finalising = True
            missing = sum(segment.remaining for segment in self._segments)
            if missing:
                self.finalising = False
                if self.stop.is_set():
                    raise JobStopped(self.pause_intent)
                raise JobError(f"incomplete download ({format_size(missing)} missing)")
        finally:
            self._set_connections(0)
            try:
                os.close(fd)
            except OSError:
                pass

    def _segment_loop(self, fd: int, segment: Segment) -> None:
        attempts = 0
        try:
            while segment.remaining > 0:
                if self.stop.is_set():
                    return
                position = segment.start + segment.done
                headers = dict(self.options.headers)
                headers["Range"] = f"bytes={position}-{segment.end}"
                try:
                    with http_open(
                        self.url,
                        headers=headers,
                        timeout=self.options.timeout,
                        proxy=self.options.proxy,
                        cookies=self.cookies,
                    ) as response:
                        status = response.status
                        header = classify_headers(response.headers)
                        if header is not None:
                            challenge = JobChallenge(
                                header.reason, header.provider, status,
                                url=response.url)
                            self._challenge = challenge
                            self._fail(str(challenge))
                            return
                        if status == 200:
                            # A range-capable probe now gets a full response.
                            # Inspect an HTML page before abandoning the range
                            # work: a mid-download captcha would otherwise be
                            # written into the partial file and fail as a size
                            # mismatch instead of entering the queue.
                            challenge = self._html_challenge(response, status)
                            if challenge is not None:
                                self._challenge = challenge
                                self._fail(str(challenge))
                                return
                            # Server ignored the range; one reader must take over.
                            self._no_ranges.set()
                            return
                        if status == 416:
                            # Never pretend the range is complete: the bytes
                            # were not received and finalising would corrupt.
                            raise JobError("HTTP 416 - the server rejected the range")
                        if status in (403, 429, 503):
                            challenge = self._challenge_body(response, status)
                            if challenge is not None:
                                self._challenge = challenge
                                self._fail(str(challenge))
                                return
                        if status in (401, 403, 404, 410):
                            raise JobError(f"HTTP {status} - file is not available")
                        if status != 206:
                            raise JobError(f"HTTP {status} {response.reason}".strip())
                        # A 206 can still be an HTML interstitial (some sites
                        # return the challenge with the requested status).
                        # Classify it before writing any bytes into the part.
                        challenge = self._html_challenge(response, status)
                        if challenge is not None:
                            self._challenge = challenge
                            self._fail(str(challenge))
                            return
                        while segment.remaining > 0:
                            if self.stop.is_set():
                                return
                            block = response.read(min(BLOCK, segment.remaining))
                            if not block:
                                break
                            _pwrite_all(fd, block, position)
                            position += len(block)
                            with self._lock:
                                segment.done += len(block)
                                self._done += len(block)
                                segment.hasher.update(block)
                            if not self.limiter.consume(len(block), self.stop):
                                return
                            self._maybe_emit_progress(self._size or 0)
                except JobError as exc:
                    self._fail(str(exc))
                    return
                except (OSError, HttpError, http.client.HTTPException, socket.timeout) as exc:
                    attempts += 1
                    if attempts > self.options.retries:
                        self._fail(f"connection failed: {exc}")
                        return
                    log.warning("retry %s/%s for %s: %s", attempts,
                                self.options.retries, self.dest.name, exc)
                    self._emit("log", level="warning",
                               message=f"{self.dest.name}: retrying ({exc})")
                    if self.stop.wait(min(20, 2 ** attempts)):
                        return
                if not self.stop.is_set() and segment.remaining > 0:
                    # The connection ended before the range was complete.
                    attempts += 1
                    if attempts > self.options.retries:
                        self._fail("connection closed before the download completed")
                        return
                    if self.stop.wait(min(10, 2 ** attempts)):
                        return
        except Exception as exc:  # defensive: never leave a silent dead thread
            self._fail(str(exc) or exc.__class__.__name__)

    def _fail(self, message: str) -> None:
        with self._lock:
            if not self._error:
                self._error = message
        self.stop.set()

    # ------------------------------------------------------------------ single stream
    def _download_stream(self, size: int | None) -> None:
        self._set_connections(1)
        try:
            self._download_stream_once(size)
        finally:
            self._set_connections(0)

    def _download_stream_once(self, size: int | None) -> None:
        try:
            self.part.unlink(missing_ok=True)
        except OSError:
            pass
        attempts = 0
        position = 0
        while True:
            if self.stop.is_set():
                raise JobStopped(self.pause_intent)
            headers = dict(self.options.headers)
            try:
                with http_open(
                    self.url,
                    headers=headers,
                    timeout=self.options.timeout,
                    proxy=self.options.proxy,
                    cookies=self.cookies,
                ) as response:
                    status = response.status
                    header = classify_headers(response.headers)
                    if header is not None:
                        raise JobChallenge(header.reason, header.provider, status,
                                           url=response.url)
                    if status in (403, 429, 503):
                        challenge = self._challenge_body(response, status)
                        if challenge is not None:
                            raise challenge
                    if status in (200, 206) and "html" in self._content_type(response):
                        # The probe may have seen a binary file, then the site
                        # switched to an HTML captcha page. Check it on a
                        # separate no-Range request before any bytes reach the
                        # partial file.
                        challenge = self._page_challenge()
                        if challenge is not None:
                            raise challenge
                    if status >= 400:
                        raise JobError(f"HTTP {status} {response.reason}".strip())
                    length = response.getheader("Content-Length")
                    total = int(length) if length and str(length).isdigit() else size
                    if total:
                        self._size = total
                    with open(self.part, "ab" if position else "wb") as handle:
                        while True:
                            if self.stop.is_set():
                                raise JobStopped(self.pause_intent)
                            block = response.read(BLOCK)
                            if not block:
                                self.finalising = True
                                break
                            handle.write(block)
                            position += len(block)
                            with self._lock:
                                self._done = position
                            if total and position >= total:
                                # All expected bytes arrived; a later pause must
                                # not turn a complete stream into Paused.
                                self.finalising = True
                                break
                            if not self.limiter.consume(len(block), self.stop):
                                raise JobStopped(self.pause_intent)
                            self._maybe_emit_progress(self._size or 0)
                # Complete stream: keep it non-pausable while run() finalises.
                self.finalising = True
                return
            except JobError:
                raise
            except (OSError, HttpError, http.client.HTTPException, socket.timeout) as exc:
                attempts += 1
                if attempts > self.options.retries:
                    raise JobError(f"connection failed: {exc}") from exc
                self._emit("log", level="warning",
                           message=f"{self.dest.name}: retrying ({exc})")
                if self.stop.wait(min(20, 2 ** attempts)):
                    raise JobStopped(self.pause_intent) from exc

    # ------------------------------------------------------------------ finishing
    def _finalise(self, expected: int | None) -> Result:
        if not self.part.exists():
            raise JobError("download produced no data")
        actual = self.part.stat().st_size
        if expected is not None and actual != expected:
            raise JobError(f"size mismatch: got {format_size(actual)} of {format_size(expected)}")
        self.finalising = True
        try:
            if self.dest.exists():
                try:
                    same = (self.dest.stat().st_size == actual
                            and same_content(self.part, self.dest))
                except OSError:
                    same = False  # it vanished or cannot be inspected: keep the new file
                if same:
                    # Same name, same bytes: keep one copy instead of a duplicate.
                    log.info("%s is already complete", self.dest.name)
                    self._unlink_quietly(self.part, self.meta_path, self.meta_tmp)
                    result = Result(path=str(self.dest), size=actual)
                    self.completed = result
                    return result
                # A different file owns the name: never delete the fresh download
                # and report the old file as if it were the requested one.
                new_dest = unique_path(self.dest)
                log.info("target exists, saving as %s", new_dest.name)
                self.dest = new_dest
            os.replace(self.part, self.dest)
            # Publish before returning or emitting: bytes are final now, and a
            # pause may arrive while finalisation is unwinding.
            result = Result(path=str(self.dest), size=actual)
            self.completed = result
            self._unlink_quietly(self.meta_path, self.meta_tmp)
            self._emit("meta", size=actual, name=self.dest.name)
            return result
        finally:
            self.finalising = False

    @staticmethod
    def _unlink_quietly(*paths: Path) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _cleanup_partials(self) -> None:
        self._unlink_quietly(self.part, self.meta_path, self.meta_tmp)

    # ------------------------------------------------------------------ meta file
    def _load_meta(self) -> dict[str, Any] | None:
        try:
            with open(self.meta_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _save_meta(self) -> None:
        # Written while the transfer runs too, so an unclean shutdown (or a
        # crash) loses at most a couple of seconds of segment bookkeeping.
        if not self._segments or not self.part.exists() or self._size is None:
            return
        with self._lock:
            segments = [
                {"start": segment.start, "end": segment.end, "done": segment.done,
                 "digest": segment.hasher.hexdigest()}
                for segment in self._segments
            ]
        data = {
            "version": 2,
            "url": self.resume_url,
            "size": self._size,
            "etag": self._etag,
            "last_modified": self._last_modified,
            "segments": segments,
        }
        with self._meta_lock:
            tmp = self.meta_tmp
            try:
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                os.replace(tmp, self.meta_path)
            except OSError:
                self._unlink_quietly(tmp)

    # ------------------------------------------------------------------ progress
    def _maybe_emit_progress(self, size: int) -> None:
        now = time.monotonic()
        if now - self._last_progress < 0.2:
            return
        self._last_progress = now
        with self._lock:
            done = self._done
        elapsed = now - self._speed_time
        if elapsed >= 0.4:
            self._speed = max(0.0, (done - self._speed_bytes) / elapsed)
            self._speed_bytes = done
            self._speed_time = now
        if self._size and self._segments and now - self._last_meta >= 2.0:
            self._last_meta = now
            self._save_meta()
        self._emit("progress", downloaded=done, size=size or self._size,
                   speed=self._speed, connections=self.connections)

    def _set_connections(self, count: int) -> None:
        """Publish the number of live worker connections."""
        count = max(0, int(count))
        if count == self.connections:
            return
        self.connections = count
        self._emit("connections", connections=count)

    def _emit(self, kind: str, **payload: Any) -> None:
        with self._emit_lock:
            try:
                self._emit_cb(kind, **payload)
            except Exception:  # never let a UI callback kill the download
                log.debug("emit failed", exc_info=True)


__all__ = ["HttpJob", "Segment", "ProbeInfo", "name_from_url"]
