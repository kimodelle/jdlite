# JDLite — a native Qt download manager for Linux

JDLite is a Qt 6 Widgets download manager that reproduces the parts of
**JDownloader** people use every day: paste links into a **LinkGrabber**, let it
analyse them, then move them to a package-based **download list** with
multi-connection, resumable transfers.

It is a real Qt application (PyQt6), so it uses the desktop palette — Breeze
Dark on Plasma — needs no JVM, and starts in well under a second.

Current release: **1.7.0**. Run `jdlite --version` (or `./install.sh --version`)
to print the installed version.

For a short guide made for LLM agents, see [`docs/LLM.md`](docs/LLM.md).
`install.sh` installs it as `LLM.md` beside the installed app.

![JDLite download list](docs/screenshot.png)

![JDLite LinkGrabber](docs/linkgrabber.png)

## Release notes — 1.7.0

- **Toolbar layout.** The simultaneous downloads, speed limit and threads
  selectors now sit between **Statistics** and **Clipboard**, each with its
  icon and a small gap. In a narrow window the toolbar overflow button opens
  the controls that do not fit in a second row, and the window keeps a 920 px
  minimum width.
- **Change download location in the agent API.** `change_download_location`
  (alias `change_location`) moves unfinished links with their partial files,
  pins the chosen folder and returns `moved`, `pending`, `unchanged`, `failed`
  and `skipped` outcomes. Deferred move failures and abandoned moves go to the
  failure log with code `location_move_failed`. `downloads_list` reports each
  link's pinned `folder`.

### 1.6.0

- **Simultaneous downloads selector.** The main toolbar has a 1–16 simultaneous
  downloads selector next to the speed limit selector. It saves the setting
  and stays in sync with the Settings dialog and the headless agent API.
- **Threads per download selector.** The toolbar and Settings offer 1–99
  threads per HTTP download. The headless agent API accepts the same range.
- **Auto-retry failed.** The Downloads page has an **Auto-retry failed**
  toggle. While it is on, failed and errored links queue again with a growing
  delay up to 5 minutes and keep their partial data. Turning it off cancels
  links that wait to retry.
- **Change download location and pinned folders.** Right-click an unfinished
  download and choose **Change download location…** to move its destination,
  `.part` file and temp files. An active download pauses, moves after its job
  stops and resumes in the new folder. Each link keeps its chosen folder when
  the global download folder changes later. Collision-safe naming avoids
  clashes with orphan temp files, names reserved by other links, broken
  symlinks and symlink aliases of the same folder.

### 1.5.0

- **Live connection counts.** The Downloads list has a sortable **Connections**
  column for running links and packages. The details strip and status bar show
  the selected link count and the total active connections. Counts come only
  from engine events; yt-dlp clears its count while it remuxes streams.
- **Stopped links wait for Start.** **Stop** and **Stop All** hold links until
  an explicit **Start**. Late events from a stopped job cannot change a
  restarted link, and Start during a finishing Stop starts the link.
- **Saved layout migration.** Older 9-column layouts no longer hide the new
  **Connections** column. The window still restores the other saved layout
  state.

### 1.4.0

- **Headless agent API and failure log.** `jdlite agent` runs the queue and
  LinkGrabber without a window over an owner-only local Unix socket. A rotating
  JSONL log records tool, plugin and download failures; agents can report and
  query it, and secrets in details are redacted.
- **Optional window during headless runs.** The Settings checkbox **Show the
  window while the headless agent runs** opens the normal JDLite window on the
  agent's queue so you can watch links arrive and downloads run. Turn it off to
  run with no window. If the agent window is hidden in the tray while the box is
  on, running `jdlite` brings it back, including while the agent is in a long
  `wait`. A daemon on a custom `--socket` path is found too.
- **LLM quick-start guide.** `docs/LLM.md` gives a compact walkthrough of the
  headless API, window reveal, logs and common error codes. `install.sh`
  installs it as `LLM.md` beside the app.
- **Ex-load hCaptcha hand-off without a solver.** hCaptcha pages open in an
  embedded Qt WebEngine window inside JDLite. Tick the checkbox; JDLite
  captures the `h-captcha-response` token and session cookies, waits the
  ex-load countdown, submits the form and downloads the file. The embedded
  browser uses the configured JDLite proxy, including proxy authentication.
  If PyQt6-WebEngine cannot be used, JDLite falls back to the system browser
  and the existing paste/token prompt. No solver service is configured.
- **LinkCrawler and hoster updates.** Built-in site scripts, ex-load detection
  rules and captcha hand-off improvements keep current file-host pages working.

### 1.3.0

- **LinkCrawler rules and rule files.** URL rewrite and header rules include a
  per-rule Configure… button, an enabled toggle and validated JSON import and
  export. Exports are atomic and owner-only.
- **Takefile, Filecheck and Ex-Load hosters.** Built-in XFileSharingPro plugins
  handle link checks, free download forms, countdowns, plaintext captchas,
  password prompts and direct URLs. Passwords and captcha sessions use the
  hand-off dock and are kept in memory only.
- **Per-link download folders and folder changes.** Right-click links or
  packages in the LinkGrabber to set or clear a download folder. Moving a
  package splits links by their effective folder. Changing the download folder
  moves unfinished links and their partial files to the new folder.
- **Temporary file cleanup and safe deletes.** Successful and removed links
  delete their own `.part`, `.part.json`, `.ytdl` and yt-dlp temp files. Failed
  links keep resumable data. **Clean errors** removes failed links and orphaned
  temp files, with protection for finished files and unmounted drives.
- **LinkGrabber and clipboard.** Grabbed packages persist across restarts.
  FolderWatch watches a folder for container files, auto-move supports an
  extension allowlist, the KDE Klipper bridge works when Klipper starts late,
  and clearing the LinkGrabber allows copying the same link again. Hugging Face
  package names and file links are corrected.
- **Archives and containers.** Add ordered archive password lists, configurable
  extraction targets and **Extract now**. Container imports and empty or
  malformed input are handled without a password prompt.
- **Downloads and desktop behavior.** Forwarded single-instance links stay
  whole, browser failures are shown, and queued yt-dlp jobs keep their
  reserved output names when the queue changes. Global and per-host scheduler
  limits work independently.

### 1.2.0

- **Per-link quality picker.** A **Quality…** action on LinkGrabber links and on
  queued links in the Downloads list lets you choose the video stream, its audio
  stream and the container before the download starts.
- **MP4 by default.** By default, every video downloads as one MP4 file:
  separate video and audio streams, and split HLS/DASH parts, are merged or
  remuxed automatically.
- **MKV fallback.** If MP4 cannot hold a stream's codec, the download retries
  once as MKV instead of failing.

## JDownloader parity list

This table is the single source of truth for feature status. Sections below
explain mechanism and evidence; they do not add or upgrade a status. It compares
application features only; platform independence, Java and 24-hour support are
not application features for this Linux-only project and are not compared.

- **Implemented** — the code does the feature in the scope described.
- **Partial** — the code does part of it; the row names the limit.
- **Not implemented** — no code in this repository does it.

| JDownloader feature area | Status | JDLite behavior and limits |
|---|---|---|
| Link collection / LinkGrabber | Implemented | Paste, drag & drop, command-line URLs and plain-text containers feed the LinkGrabber. Pages list media and archive links and packages; sizes and availability appear when link checking is enabled. |
| LinkCrawler rules | Partial | The LinkCrawler rules dialog stores website scraping configurations: ordered URL regex rules with a per-row Configure… settings button, an enabled toggle and JSON import/export. Rules rewrite matching links with capture groups, add request headers and can run a built-in site script; the first enabled match wins. **Add script…** adds a ready-to-use Ex-Load rule, and the rule editor can assign the built-in script to a custom pattern. Imported rules append after existing rules, and invalid entries are skipped; exports are atomic, owner-only files that include header values in plain text. Headers reach page checks, yt-dlp metadata and HTTP downloads, and are dropped on cross-origin HTTP redirects. No DEEPDECRYPT or arbitrary JavaScript rule actions; the built-in script runs the Ex-Load hoster flow. |
| Packagizer | Partial | Ordered URL and file-name regex rules run when links move to Downloads: rename, package name, folder, comment and stop. Local rules only; not the full JDownloader condition set. |
| LinkGrabber filters and views | Partial | Permanent text or regex hide filters with **Show filtered**; saved text or regex views show or hide matches. A local subset of JDownloader's filter fields. |
| Automatic LinkGrabber move | Partial | Automatic move after a grab, optionally restricted to a case-insensitive extension allowlist; permanent filters still apply and non-matching links stay in the LinkGrabber. This fixed rule is not JDownloader's auto-confirm condition set. |
| Package merge, folder and rename | Partial | Merge selected packages when their effective folders agree; conflicts are refused. Right-click any package or link for the **Download folder** submenu (**Set download folder…** / **Clear download folder**); multi-selected packages apply to whole packages, and multi-selected links apply to those links only. Clearing a link folder returns the link to its package folder. Rename a queued file before data is written. Merge and rename have those limits. |
| Download list | Implemented | Packages and links tree with per-row progress, speed, ETA, status, active connection count, sortable columns and context actions. The **Connections** column shows each running link and package; the details strip shows the selected link's count. Successful downloads remove their temp files, including `.part`, `.part.json`, `.part.json.tmp`, `.ytdl`, `.temp` and yt-dlp format streams. A failed download keeps its resumable temp files and stays in the list; remove it manually, or press **Clean errors** next to **Clean finished**, to remove all failed links, their temp files and orphaned temp sidecars (`.part`, `.part.json`, `.part.json.tmp`, `.ytdl`, `.temp`, `.part-FragN`) left in the configured download folder, remembered previous download folders or absolute package folders. JDLite records up to 32 download roots in `downloads.json`, so old download folders stay in scope after a folder change or restart. The sweep keeps final files (including finished payload paths recorded after their rows are removed or the app restarts) and files owned by remaining links. A saved payload also stays recorded when its folder is no longer the one recorded when the payload finished, such as an unmounted drive whose mount-point folder still exists. The sweep does not follow symlinks or leave the recorded roots. **Clean finished** removes completed rows only. **Remove and delete files** also deletes the finished payload. If that drive is unmounted, JDLite saves the pending delete in `downloads.json` and removes the payload when the same drive folder returns; a different folder at the same path is not touched. A pending delete without a saved folder id is cancelled and its path stays protected. An older saved pending-delete format is never run; its paths stay protected. Right-click an unfinished download and choose **Change download location…** to move the file's destination, `.part` file and temp files to the selected folder. An active download pauses, moves its partial files after the job stops and resumes in the new folder. The chosen folder stays pinned to each link, even if the current folder is chosen again, and stays when the global download folder changes later. Finished and unverified links stay in place. The Downloads page has an **Auto-retry failed** toggle that queues failed links and keeps retrying errored downloads (including provider wait limits and HTTP errors) with a growing delay up to 5 minutes while it is on. Automatic retries resume from kept partial data; unsupported URLs and missing tools still fail. Turning the toggle off cancels links that are waiting to retry. |
| Download list and LinkGrabber persistence | Implemented | Packages, links, states and partial progress persist in `downloads.json`; grabbed links persist in `grabber.json`; both restore on launch. |
| Queueing and download control | Implemented | Pending links are scheduled by priority then age; simultaneous download limit, per-host limit, force start, start, pause and stop. The main toolbar has a simultaneous downloads selector, a speed limit selector and a threads per download selector (1–99) between the Statistics and Clipboard buttons; in a narrow window the overflow extension button opens a second toolbar row for the controls that do not fit. The Downloads page has an **Auto-retry failed** button for failed and errored downloads. |
| Multi-connection / chunked downloads | Implemented | Split one HTTP file into up to 99 parallel range connections when the server advertises byte ranges (capped by file size); otherwise download it as one stream. A shared token bucket limits HTTP bandwidth. The GUI shows live connection counts in the **Connections** column, the details strip and the status bar total. |
| Resume | Implemented | HTTP range downloads keep a `.part` plus `.part.json` segment map; per-segment SHA-256 verified on resume; damaged or truncated data is fetched again; survives restart and crash. Temp files live beside the final file inside the download folder (or the package's custom folder); changing the download folder moves pending downloads and their partial data to the new folder. Servers without byte ranges restart from zero. |
| Global speed limit | Partial | HTTP downloads share a live KiB/s token bucket. yt-dlp jobs get the rate only at start as `--limit-rate`; a change does not affect a running job, and concurrent yt-dlp jobs are not one global cap. |
| Scheduler | Partial | Timed start, stop, pause, speed-limit on/off, clipboard on/off and quit at a set time, on daily, weekday or weekend schedules. This action set only. |
| Auto-extract / Extract now | Partial | RAR3/RAR5, 7z, ZIPX, ZIP, tar, gz, bz2 and xz; external `unrar`, `7zip`, `unzip` and `tar` first, libarchive fallback; optional subfolder, ordered passwords, delete-after-extract. **Extract now** on finished or imported archives and multi-selections. Solid RAR and split volumes need an external tool; not JDownloader's full archive format set. |
| Clipboard monitor | Partial | KDE Klipper D-Bus bridge reads asynchronously and recovers when Klipper starts late or restarts; it works while JDLite is unfocused on KDE Wayland. Other desktops use a focus-bound Qt signal. Explicit **Paste** and **Analyze clipboard** work everywhere; hidden startup never reads Qt without a bridge. After **Clear LinkGrabber**, copying the same links again grabs them again; an untouched clipboard is not re-read as new. |
| Plain container import | Implemented | Import `.txt`, `.html`, `.htm`, `.m3u`, `.m3u8`, `.url`, `.webloc`, `.pls` and `.json` files. |
| yt-dlp / site-video support | Implemented | Uses the installed yt-dlp release's extractor set to recognise and download media sites and playlists. Matching roots and container links go straight to yt-dlp; crawled page links get a cached metadata check and otherwise fall back to the page crawler; an opt-in cached probe covers pages no extractor owns. Video defaults to MP4; MKV retry; ffmpeg merges separate streams. DRM is out of scope. File-host pages are handled separately by the hoster plugins (takefile, ex-load). |
| Media quality picker | Partial | **Quality…** on LinkGrabber links and queued downloads: choose the video stream, audio stream and output container before download. Only yt-dlp links that expose separate formats; quality cannot change after download data starts. |
| Account / hoster credentials | Partial | Store host, username, password, enabled and premium flags and a comment; keyring through `secret-tool`, obfuscated otherwise; HTTP Basic auth headers. No hoster-specific login, cookie refresh or premium API; the premium flag is stored and shown but no hoster plugin consumes it. |
| Hoster / decrypt plugins | Partial | Built-in XFileSharingPro plugins for takefile.link (with its subdomains), filecheck.link and ex-load.com copy JDownloader's free-download page flow: link check, free form, countdown, ex-load plaintext captcha, password-protected files, a second download1 pass, the current ex-load download2-only page, and direct-URL extraction. Page detection reports file not found, invalid file, premium-only files, expired download sessions, skipped countdowns, wait limits, wrong captcha and server errors. No generic plugin loader or decrypters; MEGA/1fichier/Rapidgator and premium hoster logins get no special handling. |
| Captcha hand-off | Partial | Recognises Cloudflare managed-challenge/Turnstile, reCAPTCHA, hCaptcha and generic forms; pauses the link and opens the oldest challenge. For hCaptcha (ex-load), opens the page in an embedded Qt WebEngine window, lets the user tick the checkbox, captures the `h-captcha-response` token and session cookies, then resumes automatically. Without PyQt6-WebEngine it falls back to the system browser and the dock's cookie/token paste or Netscape import. Also asks for a file password in the same dock. Other providers use browser-plus-paste. No OCR, recogniser farm or solver service; a site can still reject the session. |
| Proxy | Implemented | One HTTP/HTTPS proxy URL with optional user and password; used by the HTTP engine, passed to yt-dlp as `--proxy`, and used by the embedded hCaptcha WebEngine dialog (including proxy authentication). One static proxy only; no pool or rotation. The embedded browser reads a changed proxy only after an application restart; when the field is empty Chromium uses the system proxy. |
| Multiple IP addresses | Not implemented | No pool of outbound IP addresses. The objective is several outbound addresses (proxy URLs or local source addresses) assigned by website, with IP rotation from the per-website request rules. |
| IPv6 toggle | Not implemented | No setting enables or disables IPv6. Connections use the system resolver's default address family. The objective is an application toggle that turns IPv6 off or on for link checks, page scraping, downloads and yt-dlp. |
| Browser fingerprints | Partial | One application-wide User-Agent setting is sent by HTTP checks, HTTP downloads and yt-dlp; LinkCrawler rules can add request headers. No named browser profiles, per-website fingerprint sets or rotation. |
| Per-website rate limiting | Not implemented | No request-rate limit per website. Existing limits are the shared bandwidth cap and per-host download slots. The objective is a per-website minimum gap between requests and/or request cap per time window. |
| Per-website request rules | Not implemented | No rules keyed by website for an IP pool, fingerprint set, rate limit or rotation. The objective is a rule per website that sets IP rotation and fingerprint rotation independently to a timer, once per new link, or twice per new link. See the section below. |
| UI themes | Implemented | Auto follows the desktop palette; dark and light are built in; change live in Settings or override with `--theme`. |
| Reconnect script hook | Implemented | Runs a user reconnect script after a configured number of consecutive errors, in a background thread with a 60 s timeout, and logs the result. The hook only; JDLite does not control the router itself. |
| Click'n'Load local endpoint | Not implemented | No local HTTP server or Click'n'Load endpoint. Add links by paste, drag & drop, command line or container file. |
| FolderWatch | Partial | Watches one configured folder for `.txt`, `.html`, `.m3u`, `.url` and `.json` files. It waits for each file to stop changing, adds only links not already in the LinkGrabber or queue, and moves the file to `processed/` after the LinkGrabber finishes analysing its links, or to `error/` for a bad file. A queued file stays in the watched folder until then; if it changes, the new contents are processed instead of the edited file being moved. Files are limited to 8 MiB. Not recursive; no other container types. |
| Event Scripter | Not implemented | No event hooks or user scripts on grab or download events. |
| UI translations / localization | Not implemented | UI strings are English; no translation catalogs, locale switch or right-to-left layout. |
| DLC / CCF / RSDF containers | Not implemented | No parser for DLC, CCF or RSDF containers; only plain-text containers. |
| In-app update / WebUpdate | Not implemented | No in-app update check or WebUpdate; install and upgrade by running `install.sh` from a source tree. |
| Module / extension manager | Not implemented | No module or extension manager; all features are built into the application. |
| MyJDownloader remote control | Not implemented | No MyJDownloader account link, remote API or web control. The local headless agent API is separate. |
| Headless control API and failure log | Implemented | `jdlite agent` runs the queue and LinkGrabber without a window through a local owner-only Unix socket (`serve`, `call`, `methods`, `report`, `logs`), with a rotating JSONL failure log and Python helpers for tools and plugins. The **Show the window while the headless agent runs** Settings checkbox opens the normal window on the agent's queue so the user can watch it work. Local user socket only: no network listener, web UI or MyJDownloader account; no third-party plugin loading (hoster plugins are built in). |
| Browser extension | Not implemented | No browser extension or native messaging host. |
| Tray / notifications | Implemented | Tray icon with show, start, pause, clipboard toggle, settings and quit, plus notifications. |
| Statistics | Implemented | Session totals, per-host traffic and a live speed graph. |
| Single instance | Implemented | `QLocalServer` single instance; `jdlite URL…` forwards links to the running window. A per-configuration lock keeps separate window and headless processes from using the same queue files at once; the headless agent can open its own window on its queue through the Settings checkbox. |

### Per-website request rules (objective)

This section records intended behavior. It does not change the status in the
table above. Today JDLite has one static proxy, one application-wide
User-Agent and one global bandwidth cap.

A website rule applies only to requests for that website. It selects:

- **Outbound IP pool** — outbound addresses used for the website, as proxy
  URLs or local source addresses.
- **Browser fingerprint set** — named browser profiles made of request headers,
  such as `User-Agent`, `Accept`, `Accept-Language` and client hints.
- **Request rate limit** — the minimum gap between requests and/or the maximum
  number of requests per time window for the website.
- **Rotation mode** for IP addresses and for browser fingerprints. Each has its
  own mode:

| Rotation mode | When the active entry changes |
|---|---|
| On a timer | After the configured interval, for example every 30 seconds or 10 minutes. |
| Once per new link | Once for each new link for that website. |
| Twice per new link | Twice while handling each new link for that website. |

Changing the IP pool, fingerprint set, rate limit or rotation choice for one
website does not change another website's rule. The existing global settings
remain separate: the single proxy, the global User-Agent, the bandwidth cap
and the per-host download slot limit.

### Media link handling

yt-dlp's installed extractor set is used for link recognition. With the
yt-dlp Python package installed (the normal distro package), JDLite asks every
extractor in that release which URLs it owns. Matching roots and container
links go straight to the yt-dlp engine. A matching
page link is first checked with one cached, per-grab-bounded metadata probe:
when it confirms media, that same result becomes the yt-dlp job (no second
process); when it finds none, the page's ordinary links are crawled once so
real media can still be discovered instead of turning an article into a failed
download. If the bounded check was skipped, one final bounded metadata check
may still prove the page itself is a player, even when the page also contains
logo/footer/navigation links. Page scraping also reads video/audio elements,
`og:video` and inline JSON/JS player configs (including escaped and relative
URLs), follows nested unknown iframe/player pages with the immediate page as
Referer while the bounds allow it (up to 8 per page and 32 per grab; there is
no separate depth cap), and sends discovered HLS/DASH manifests through yt-dlp
instead of saving the manifest as a file. Login and
unsupported-URL failures on media domains get one bounded page fallback; if it
finds nothing, the original yt-dlp error remains. A URL that appears both as a
root and on a crawled page shares
one metadata result instead of probing twice. A matched extractor that cannot
read a page therefore falls back to the generic crawler instead of losing the
page. When only the standalone binary
is available, the built-in media-host list and the opt-in "Ask yt-dlp about
unrecognized pages" probe still apply. Successful probe results are cached for
the session. A failed probe is remembered for 60 s only for the same
referer/cookie context; it is retried when newly learned scraping context could
unblock it. It never probes every link on a page.

### Hoster plugins: takefile and ex-load

These two file hosts use the same XFileSharingPro page flow as JDownloader's
`TakefileLink` and `ExLoadCom` plugins. JDLite recognises `takefile.link`
(including every `*.takefile.link` subdomain), `filecheck.link` and
`ex-load.com` page URLs: `/<12-char id>[/name]`, `/d/<id>`, `/e/<id>`,
`/embed-<id>.html`, and ex-load's old `/dl?op=download1&id=<id>` link. Embed
and short forms open the page JDownloader's `getContentURL()` uses
(`/d/<id>` for `/e/`, `/<id>` for `embed-…html`).

Grabbing one does a single page GET, as the LinkGrabber check does: it reads
the file name and size (current `<h1>` headings and `small-mono` size span, plus
`fname`, `dfilename`, `File Size`, `filesize` fields and older download
headings), applies the page detection rules, and adds the link as a normal
HTTP job. No countdown runs at grab time.

The detection rules cover the current ex-load page layout and older XFS pages:

- **File not found:** HTTP 404/410, an XFS `/upgrade` redirect, `File Not
  Found`, deleted/expired text, or an error card such as `Error` / `No such
  file` marks the link offline with `file not found`.
- **File not valid:** `File not valid` (an error-card message) marks the link
  offline with `file not valid`.
- **Premium only:** a `Premium Only` badge or `This file is available for
  Premium Users only` message (even when a `<span>` splits the words) marks the
  link **premium only**. Download start fails with `this file is for premium
  users only`.
- **Countdown:** the timer is read from `#seconds`, `#countdown`, `Wait N
  seconds` text with nested tags, and older countdown markups. A free page
  shows `countdown 30 s` in its grab comment.
- **Captcha:** an hCaptcha widget on the form adds `hCaptcha required` to the
  comment. Download start opens the page in JDLite's embedded Qt WebEngine
  hand-off instead of posting the form without a token, because the site
  answers such a POST with a redirect to its premium page. The dialog clicks
  the page's Free Download button to render the template's widget; after the
  checkbox is ticked, JDLite captures the `h-captcha-response` token and the
  site cookies, refreshes the form, waits its countdown, and sends the token as
  `h-captcha-response` in the `download2` POST. Without PyQt6-WebEngine the
  system browser opens and the token/cookies are pasted into the hand-off dock.
- **Expired session:** `Expired download session` makes download start reload
  the file page for a fresh `rand` token and retry, up to two reloads.
- **Retry/limit errors:** `Skipped countdown`, wait-limit messages such as
  `You have to wait 24 hours`, wrong-captcha responses and download-link
  server errors fail with a clear message instead of looping. A grab-time
  check reports these pages with unknown availability, not as online files.

Download start runs the free flow in the engine, where the host plugin runs in
JDownloader. Current ex-load pages start directly with the `op=download2`/`F1`
form: detect the page situation, reject offline/invalid/premium pages, open the
hand-off for an image/hCaptcha/reCAPTCHA challenge unless the hand-off
supplied a widget token, wait the parsed countdown, then submit the token in
its form field. The older flow is still supported: submit the
`op=download1` form (drop `method_premium`, always add `method_free`), then find
the `op=download2`/`F1` confirm form, fill ex-load's plaintext captcha by
sorting its positioned letters exactly as the plugin does, wait the countdown,
and submit. A short page's JavaScript or meta-refresh redirect is followed for
two hops. The direct URL is read from the final non-HTML redirect, or from an
XFS `/files`/`/d`/`/dl` path in an anchor or a `location.href` assignment; an
unrelated `.rar` link, an image `src` or a favicon is never taken as the
download. The page URL is kept as Referer and the session cookies the page set
are used for the direct request. The plugin uses one connection, and one free
download per host runs at a time, matching JDownloader's XFS limits. A Pause or
Stop interrupts the countdown at once, and a countdown longer than 300 s is
refused.

A password input (`password`, `pass` or `passwd`) on the free form marks the
file as **password protected** at grab time. The form is not submitted until
the password arrives from the hand-off dock; the flow then starts again with
the password filled in. A page that still shows the password form, or says
"wrong password", fails with a clear **wrong password** error instead of
repeating the rejected value or dead-ending. When step one answers with the
`op=download1` form again (JDownloader's `download1max`), JDLite waits that
page's countdown and submits step one once more before the download2 loop.

When the page needs an image captcha or a widget (reCAPTCHA, hCaptcha,
Cloudflare Turnstile) without a supplied response token, the link enters the
normal **Captcha and password hand-off** queue instead of guessing.
Premium accounts are not logged in: only the anonymous free flow is copied. A
resumed partial download is matched by the file page URL, so a newly generated
direct URL does not discard verified range data.

### Captcha and password hand-off

A challenge is recognised while probing (an
HTML response with status 403, 429 or 503, or an HTML 200 interstitial)
when it carries a Cloudflare managed-challenge/Turnstile, reCAPTCHA, hCaptcha
or a generic captcha form. A bodyless challenge is still recognised from
`cf-mitigated: challenge` (Cloudflare) or `x-amzn-waf-action` (AWS WAF); after
a redirect the browser opens the final challenge URL, not the redirecting
link. Only the first 64 KiB of the page is inspected, and an ordinary 403 page
without those markers stays an ordinary **Error** rather than a captcha.
yt-dlp's bot-check and captcha errors use the same path. The challenged link
becomes **Captcha required**, is not retried, stays pending (so the queue never
reports that everything finished) and is not touched by Pause/Stop/Start. For an hCaptcha challenge (including ex-load) JDLite opens the page in an
embedded Qt WebEngine window inside the app. The embedded page uses the
configured JDLite proxy when one is set (a changed proxy needs a restart).
Ex-load hides its widget in a template, so the dialog clicks the page's Free
Download button to clone the checkbox into the page. Tick the hCaptcha checkbox (and solve any follow-up
challenge it shows); the dialog reads the `h-captcha-response` value and the
session cookies from its isolated browser profile, then resumes the link
automatically. JDLite fetches the ex-load form again, sends the captured token
and cookies, waits the form's countdown, and downloads the returned link. No
solver service, OCR or third-party captcha service is used or configured.

The oldest challenge opens automatically once when it is added while downloads
are running; additional challenges wait in the **Captcha and password
hand-off** dock. While the queue is running, resolving, skipping or removing
the head opens the next one. A restored or paused queue does not open a browser
on its own; press **Open in browser** to start a hand-off. If PyQt6-WebEngine
is not installed or cannot start, the system browser opens instead and the dock
asks for the token and cookies.

For other providers and for the system-browser fallback, solve the page, then
press **Import & resume**. Paste cookies as
`name=value; …` or load a Netscape `cookies.txt` when the site needs them;
entries for other domains are ignored, and a cookie-only session with no
cookie for the challenged host is refused instead of resuming. For a supported
widget (hCaptcha, reCAPTCHA or Cloudflare Turnstile), paste the widget's
response value into the **Captcha token** field: use the
`h-captcha-response`, `g-recaptcha-response` or `cf-turnstile-response` value
from the solved page. JDLite sends that token in the hoster's download form.
Cookies, a token, or both together are accepted. The cookies and token are
scoped to that link, handed to its HTTP or yt-dlp retry, and kept in memory
only: they are never written to `downloads.json` and a new challenge clears an
old token. There is no captcha solving or OCR, and a site can still reject an
imported session or token: a new challenge returns the link to the queue,
while a plain rejection becomes an ordinary **Error** (and is not retried
forever).

A password-protected file uses the same dock. Its row says that a file
password is required, and the cookie box is replaced by a masked password
field and **Send password**. The password stays in memory for that link, is
used only by its hoster resolver, and is never written to `downloads.json`. A
wrong password marks the link **Error** with a wrong-password message; Start
asks for the password again. A password entry does not open a browser.

Referer and cookies learned while scraping are passed into the actual HTTP or
yt-dlp job with their domain, path and Secure attributes intact (cookies are
held in memory, and yt-dlp gets a temporary scoped Netscape cookie file; they
are never written to `downloads.json`). This includes metadata probes, iframe
candidates and the media-domain page fallback. HLS/DASH manifests are handed to
yt-dlp rather than saved as text. When ffmpeg is installed, separate video and
audio streams are merged into one playable file and the output gets a media
extension, not the `.m3u8`/`.mpd` suffix.
The end-to-end regressions cover a three-hop iframe player chain, an HLS
master with a separate audio rendition, and a DASH manifest with separate
audio/video, all gated by the page referer and session cookie. A negative
metadata probe is retried when a newly learned referer/cookie makes the page
accessible.

### Verified real-site evidence and limits

A manual run scraped the public
W3Schools HTML5-video page and downloaded its 788,493-byte `mov_bbb.mp4`
through the normal analyser -> queue -> HTTP job path; ffprobe reported H.264
video and AAC audio. That real-site check covers a direct MP4 page, **not** a
remote third-party HLS/DASH manifest. HLS and DASH are covered end to end by
local ffmpeg-generated fixtures whose media is refused unless the page referer
and session cookie arrive during the download; ffprobe confirmed H.264 video
and AAC audio after merging in both cases. DRM-protected media is out of
scope: the Vimeo demo used for fallback discovery is DRM-gated, its yt-dlp job
fails with a DRM-format error, and no playable file is produced.

### Extractor crawl limits (per grab)

At most 64 extractor pages are crawled.
A page beyond that cap gets one metadata-only check instead, up to 64 such
checks, and its links are not followed. A page found by crawling gets one
nested metadata-only check and is never crawled itself. Past these bounds the
link produces no candidate, so media reachable only deeper is not discovered.

## Requirements

**Required to run:** Python ≥ 3.10 with PyQt6. The embedded ex-load hCaptcha
hand-off uses PyQt6-WebEngine, listed in `requirements.txt` (packaged as
`python3-pyqt6.qtwebengine` on Debian/Ubuntu/Linux Mint,
`python-pyqt6-webengine` on Artix/Arch and `python3-pyqt6-webengine` on
Fedora). On Artix/Arch: `sudo pacman -S python-pyqt6 python-pyqt6-webengine`.
On Debian/Ubuntu/Linux Mint:
`sudo apt install python3-pyqt6 python3-pyqt6.qtwebengine`. In a virtual
environment: `python3 -m pip install -r requirements.txt` (or
`pip install PyQt6 PyQt6-WebEngine`). If PyQt6-WebEngine cannot be imported,
JDLite still runs and uses the system browser fallback for hCaptcha pages.
`run.sh` and the installed launcher use a Python that has PyQt6 (preferring
`/usr/bin/python3`), so an activated virtual environment without PyQt6 does
not stop JDLite. The installed and packaged launchers start Python with `-E`,
so `PYTHONPATH` or other Python environment variables cannot inject a broken
PyQt6 module.

RAR/7z extraction uses `unrar`/`7zip` when installed and falls back to the
system **libarchive**, which is part of a normal Linux install. Without
either, ZIP and tar still work through `unzip`/`tar`.

**Optional helpers** (the app runs fine without them, features light up when
present):

| Package | Enables |
|---|---|
| `yt-dlp` | media downloads, plus recognition through the installed yt-dlp release's extractor set when its Python package is installed (the standalone binary gives downloads, the built-in host list and the page probe) |
| `ffmpeg` | merging separate video/audio streams (needed for high-res YouTube) |
| `libarchive` (system library) | RAR3/RAR5, 7z and ZIPX extraction in-process — recommended, part of a normal Linux install |
| `unrar` or `7zip` | solid RAR archives and multi-volume RAR sets (`7z`/`7zz` or `unrar`; the reduced `7za` build has no RAR codec) |
| `7zip` | split `.001` volumes (only 7-Zip joins them) |
| `unzip`, `tar` | ZIP/tar extraction (libarchive covers them too), used first when present |
| `libsecret` (`secret-tool`) | account passwords in the keyring instead of the config file |
| `xdg-utils` | "Open folder" / "Open file" |

Check what is installed on this machine:

```bash
./run.sh --check
```

Regular RAR3/RAR5 and 7z archives extract through libarchive alone; `unrar` and
`7zip` add solid RAR archives, multi-volume RAR sets and split `.001` volumes:

```bash
sudo pacman -S unrar 7zip    # or the equivalent for your distribution
```

ZIP and tar extraction work through `unzip`/`tar` as well.

Auto-extraction writes below **Settings → Extraction → Extraction folder**
(empty means beside the archive), optionally into a folder named after the
archive. **Archive passwords** are tried in order, so a list can cover a
batch of differently encrypted archives. Passwords are stored in plain text
in `~/.config/jdlite/settings.json`; use file permissions if that matters.
During automatic extraction, a wrong password, a corrupt archive, an unsafe
path or a pre-existing non-empty target leaves the download itself complete
and marks the row with an extraction error instead of blocking the queue.

A finished archive row (or an archive imported as a local file, or every
eligible row in a multi-selection) also offers **Extract now** in its context
menu until that extraction's output already exists. In subfolder mode a
pre-existing non-empty target folder, a file at that path, or a broken symlink
also withholds it; source-folder mode still offers it because its target is the
normal download folder, and leaves the collision check to extraction. It runs
the same extraction pipeline with the current extraction folder, password list,
delete-after-extract option and collision/traversal checks, so it can extract
with auto-extraction off or retry after a password is added. A multi-volume set
is only offered when every queued part has finished and its first volume is
present, then extracts from that volume and marks every volume row, so a second
run is not offered.

## Archive backend: the options

RAR and 7z need a decoder; there is no complete pure-Python RAR decoder. The
realistic options are:

| Option | RAR | 7z | Trade-off |
|---|---|---|---|
| **libarchive** — the in-process backend, through the bundled `jdlite/libarchive.py` ctypes binding | RAR3/RAR5; not solid, not multi-volume | LZMA/LZMA2/BZip2/Deflate, single volume | Already installed on Linux, no Python package, in-process; solid RAR and split volumes need a tool |
| `py7zr` | — | LZMA/LZMA2, multi-volume, encrypted | Pure Python but pulls several compiled dependencies; 7z only |
| `rarfile` | RAR3/RAR5, multi-volume, encrypted | — | Parsing is pure Python, decompression still runs `unrar`/`unar`/`7zip`/`bsdtar`; solid archives need a real backend |
| `unrar` bindings / `libunrar.so` | complete | — | Complete RAR, but a non-free native library must be installed |
| `patool`, `pyunpack` | via tools | via tools | Wrappers around command-line programs; no in-process decoder |
| `unrar`, `7zip`, `unar` binaries | complete | complete | Extra packages; JDLite tries them first when installed |

JDLite tries the external extractors first where they exist (`unrar` for RAR,
`7zip` for 7z and split `.001` volumes, `unzip` for ZIP, `tar` for tarballs)
and falls back to libarchive. Regular RAR3/RAR5 and 7z archives therefore
extract with nothing installed beyond libarchive; solid RAR archives and
multi-volume RAR sets use `unrar` or `7zip` when present, and a missing tool is
reported exactly. If libarchive is absent (rare on Linux), ZIP and tar still
work through `unzip`/`tar`, and RAR/7z through the external tools.

Entry paths are resolved below the extraction folder: absolute paths, `..`
components and hardlink targets that are absolute, traverse a symlink or point
outside the target are refused instead of being written. Hardlinks between
files inside the archive are preserved. A failed extraction keeps the download
but the row reads **Extraction failed** in red, with an error icon and the
reason in its tooltip, details and comment; a desktop notification says which
archive failed and why. A failure is announced once; a later queue completion
never repeats it or claims that all downloads are complete, while a clean
queue ends with a "downloads finished" notification. The hint says what is
actually missing: the absent volume when one is gone from the set,
`unrar`/`7zip` when no installed tool can read the archive, or — when the
tools are installed and the set still fails — that a volume of the set is
missing or damaged. After installing the missing tool, restart JDLite to
retry.

Multi-volume sets are extracted as a set, not as a pile of unrelated files.
The first volume (`show.part1.rar`, `show.rar` with `show.r00…`, or
`show.7z.001`) waits while the other volumes are still downloading — the row
says `waiting for the other volumes` — and extraction starts by itself when the
last volume finishes, retrying from the first volume. The output folder is
named after the set, so `show.part1.rar` … `show.part3.rar` extract into
`show/`, never into `show.part1/` or `show.7z/`. The volumes have to end up in
one folder, and the gate can only wait for volumes that are queued — so grab a
set in one go: that keeps them together in the package folder and lets the
first volume wait for the rest. With **Delete the archive after extraction**
the whole set is removed, not just its first volume.

## Run

```bash
./run.sh                 # start the app
./run.sh https://…       # start and add links
./run.sh ~/links.txt     # add a container file
./run.sh --minimized     # start in the tray
./run.sh agent serve     # run without a window (see below)
```

Install it for the current user (menu entry, icon and `~/.local/bin/jdlite`):

```bash
./install.sh              # install the current release, 1.7.0
./install.sh --version    # print the version that would be installed
./install.sh --uninstall  # remove the launcher, menu entry and app files
```

## Headless agent API and failure log

`jdlite agent` runs the same queue, LinkGrabber and plugins without a window,
for scripts and LLM agents. By default it creates no window, and separate
window and agent processes cannot use one configuration folder at the same
time: the window refuses to start while the agent runs, and `agent serve`
refuses while the window or another agent runs. Stop the window, or stop the
agent with `jdlite agent call shutdown`, before you switch.

To watch the agent work, turn on **Settings → General → Show the window while
the headless agent runs** (`show_gui_when_headless` in settings and
`config_set`). Close any window that is already open, then start
`jdlite agent serve`; with the box on it opens the normal JDLite window on the
agent's own queue: grabbed links, downloads, progress, logs and challenge
dialogs update live, and you can still use the window. Turning the box off in
the window or with `config_set` hides the window while the daemon keeps
running; saving an unrelated setting does not reopen a window you hid. If the daemon started without a window, a changed setting takes
effect at the next `serve` start. With close-to-tray active, closing the window
hides it and the agent continues; **Quit** stops the daemon. Without a tray,
closing the window stops the agent. If the box is on but no desktop display is
available (and `QT_QPA_PLATFORM` is unset), `serve` exits with
`gui_unavailable`. The daemon start line includes `gui`, and `status` includes
`gui_window`, `gui_open` and `show_gui_when_headless`. When the agent window is
hidden in the tray and the box is on, running `jdlite` shows and raises that
window (and exits 0) instead of reporting that the headless agent is already
running. This also works while the agent is blocked in `wait`. Any links on the
`jdlite` command line are sent to the window's LinkGrabber. A daemon started
with an explicit socket path records that path in
`~/.config/jdlite/agent-socket`, so a plain `jdlite` finds it too; you can also
select it directly with `jdlite --socket /tmp/jd.sock`. With the box off,
`jdlite` refuses to start a second window as before; if the agent was started
without a window, it asks you to stop and restart the agent with the box on.

Start the daemon in the foreground (or in a service). `./run.sh agent serve`
runs from the source tree; the installed command is `jdlite agent serve`. For
a compact walkthrough, see [`docs/LLM.md`](docs/LLM.md) (installed as
`$XDG_DATA_HOME/jdlite/LLM.md`, default `~/.local/share/jdlite/LLM.md`).

```bash
jdlite agent serve &                         # foreground daemon
jdlite agent serve --socket /tmp/jd.sock     # optional explicit socket path
jdlite agent methods                         # method catalog: names, params, aliases
jdlite agent call status
jdlite agent call grab '{"urls":["https://example.test/file.bin"]}'
jdlite agent call wait '{"target":"grabber","timeout":30}'
jdlite agent call move_to_downloads '{"start":true}'
jdlite agent call wait '{"target":"downloads","timeout":300}'
jdlite agent call downloads_list '{"state":"finished"}'
jdlite agent call shutdown
```

`jdlite --socket /tmp/jd.sock` shows the window of a daemon on that socket and
sends any command-line links to its LinkGrabber. `call` sends one newline-delimited JSON request (`{"method": …, "params": {…}}`)
and prints `{"ok":true,"result":…}` or `{"ok":false,"error":{"code":…,
"message":…,"details":…}}`. It exits 0 on success and 1 on an error (2 for
invalid CLI JSON). Pass `-` as `params` to read the JSON object from standard
input. The default socket is `$XDG_RUNTIME_DIR/jdlite-agent-<uid>.sock`, or
`~/.config/jdlite/agent.sock` when `XDG_RUNTIME_DIR` is unset. It is owner-only
(0600). Requests are capped at 1 MiB and responses at 32 MiB.

Main methods (see `jdlite agent methods` for every parameter and alias):

- `grab` (`add_urls`) adds URLs or local container files. `wait` pumps the app
  until the grabber and/or queue settles; a timeout is not an error — inspect
  `reached`, `stopped` and `status` (0–300 s, default 30). `SIGINT` or
  `SIGTERM` stops a running wait and then the daemon.
- `grabber_list` shows packages and links with permanent-filter state.
  `move_to_downloads` (`move`) moves unfiltered links, or the links in `uids`;
  hidden links need `include_filtered: true` (an explicit hidden UID fails with
  `filtered`). `start` defaults to `settings.auto_start`; `false` stages the
  links as paused. `remove_grabbed` and `clear_grabber` manage the grabber.
- `downloads_list` (`list_downloads`) filters by `state`, `uids` or `limit`;
  each link shows its `path` and pinned `folder`.
  `start`, `pause`, `stop` and `force_start` act on all links or on `uids`;
  `stop` without `uids` acts as Stop All and holds every Active or Queued
  link. A stopped link stays **Queued** with no error and is not retried
  until a later `start`. `change_download_location` (`change_location`) moves
  unfinished links to an absolute `folder` with their partial files. A
  running link pauses for the move; once its job stops, the partial files
  move and a paused link resumes in the new folder. The chosen folder stays
  pinned to each link, and colliding names get a numbered name. `moved`
  counts links moved now, `pending` counts links with a running job whose move
  is scheduled after that job stops, and `unchanged` counts links already in
  that folder. `failed` lists UIDs whose move failed during the call; each
  failure is written to the failure log with code `location_move_failed`. If
  a link counted in `pending` finishes, skips, extracts or becomes unverified
  before its move runs, the move is abandoned and recorded in the failure log
  with code `location_move_failed`; a pending move that fails later is
  recorded with the same code. Neither later outcome appears in the call's
  returned `failed` list. A pending link already in the target folder needs no
  move or failure record; a removed link is dropped without one. `skipped`
  lists links that cannot change location when the call runs (finished,
  unverified, skipped or extracting). A missing destination folder is created
  lazily when files move or a download starts.
  `remove_downloads` (`remove`, optional
  `delete_files`), `remove_finished` and `clean_errors` clean the queue.
- `challenges` lists captcha, browser-session and file-password waits.
  `resume_challenge` takes cookie text and/or a widget token in `input` (or
  `session`), `resume_password` takes a file password, and `skip_challenge`
  gives up without counting a failure. Headless mode opens no browser: solve
  the challenge elsewhere, then give the cookie text or password.
- `config_get` returns non-secret operational settings; `config_set` changes
  and saves the allowlisted settings shown by `methods`, including
  `show_gui_when_headless`. Proxy, account passwords and extraction password
  lists stay out of the API.
- `log_report` (`report_failure`), `log_query` (`log_list`) and `log_clear`
  read and write the failure log. `show_window` shows and raises the agent's
  window when it was hidden in the tray. It accepts an optional `urls` list
  and adds those links or local files to the LinkGrabber. `shutdown` saves
  state and stops the daemon. While a `wait` request blocks the loop, the
  daemon still services `ping`, `status`, `show_window` and `shutdown`.

Failed API calls are written to the failure log automatically under the tool
name that was called (except the `log_*` methods). Invalid JSON, oversized
requests and server errors use the tool name `agent.server`.

The failure log is `~/.cache/jdlite/logs/agent-log.jsonl` (respects
`XDG_CACHE_HOME`), mode 0600. Each line is one JSON object with `id`,
`timestamp` (Unix seconds), `time` (UTC ISO-8601), `level` (`info`, `warning`,
`error`), `origin` (`agent`, `tool`, `plugin`, `app`), `tool`, `plugin`, `code`,
`message`, `details` and `link_uid`. The file rotates at 2 MiB and keeps two
backups (`.1`, `.2`). A lock file serialises writers from different processes.
Keys in `details` that look like secrets (`password`, `passwd`, `passphrase`,
`token`, `cookie`, `secret`, `authorization`, `api_key`, `api-key`, `apikey`)
are replaced with `[redacted]`. Text is truncated and nesting is bounded.
`log_query` returns the newest matching records in time order and skips corrupt
lines.

The app logs terminal download failures (`download_failed`), extraction
failures (`extraction_failed`), download-folder errors (`folder_error`) and
location move failures (`location_move_failed`).
A hoster plugin failure during link checking (`hoster_check_failed`) or a
terminal download (`download_failed`) carries `origin: "plugin"` and the plugin
key, for example `exload`.

CLI report and query work with or without the daemon. Without a reachable
default daemon they read and write the local failure log directly; with
`--socket`, they require that daemon.

```bash
jdlite agent report "page parse failed" --plugin exload --tool parser \
    --code parse_failed --details '{"url":"https://example.test/p","token":"secret"}'
jdlite agent logs --plugin exload --limit 20
jdlite agent logs --level error --since 1766000000 --tool move_to_downloads
```

Tools and plugins written in Python use the same log directly (no daemon
needed):

```python
from jdlite.agent_log import report_failure, report_plugin_failure, report_tool_failure

report_tool_failure("my_tool", "could not parse input", code="parse_failed",
                    details={"input": "..."})
report_plugin_failure("exload", "page layout changed", code="parse_failed",
                      details={"url": "..."})
report_failure("background check failed", code="check_failed")
```

`report_tool_failure` sets `origin="tool"` and `tool`; `report_plugin_failure`
sets `origin="plugin"` and `plugin`. Pass `AgentLog(path)` to `AgentAPI`,
`DownloadManager`, `LinkGrabber` or `Analyzer` for a custom log file, or call
the module helpers above for the default log.

For an in-process controller, construct `AgentAPI` and call the same methods
through `dispatch` (it raises `AgentError` with `.code`, `.message` and
`.details`). Call `close()` to pause jobs and save state:

```python
from jdlite.agent_api import AgentAPI

api = AgentAPI()
try:
    api.dispatch("grab", {"urls": ["https://example.test/file.bin"]})
    api.dispatch("wait", {"target": "grabber", "timeout": 30})
    api.dispatch("move_to_downloads", {"start": True})
finally:
    api.close()
```

`AgentAPI` creates only a `QCoreApplication`; it creates no widgets. It also
acquires the same per-configuration lock as the window and daemon, releases it
in `close()`, and raises `AgentError` with code `already_running` when another
owner is active.

## Using it

1. Copy a link (the clipboard monitor grabs it), or press **Add links** /
   drag URLs onto the window, or pick a container file.
2. **LinkGrabber** analyses each link: host, size, availability, and for pages
   it lists every media/archive link (the page title becomes the package name). A missing title, or a title that is only the host name, uses a name built from the URL with a short hash, so untitled pages stay in separate folders. Hugging Face repository links always use their repository name as the package folder. Models use `owner - model`; datasets, spaces, kernels and containers keep their kind prefix, such as `datasets - owner - dataset` or `kernels - owner - kernel`. All pages and files of one repository share that folder; different repositories never share one. Other Hugging Face pages use the URL-based name with a short hash, so pages with the same generic title stay separate. On Hugging Face pages, repository viewer and navigation links (`/blob/`, `/tree/`, `/commits/`, `/blame/`, `/edit/`, `/delete/`) are skipped as download files; all `/resolve/` and `/raw/` file links become downloads, whatever their extension. Every
   page URL is matched against the installed yt-dlp release's extractor set;
   matching roots and container links go straight to the yt-dlp engine, matching page links are
   verified with a bounded metadata probe (or its page is crawled when it has no
   media), and playlists expand into single links. Pages that no extractor owns
   can be checked with **Ask yt-dlp about unrecognized pages**, one bounded,
   cached probe per grab.
3. Select what you want and press **Move to Downloads** (nothing selected moves
   everything currently visible; the active view and permanent filters decide,
   and **Show filtered** includes filtered links in a manual move).    Before
   moving, right-click a package to merge selected packages when their effective
   folders agree (including the default package-name folder). Right-click any
   package or link and open the **Download folder** submenu to set or clear its
   folder; multi-selected packages apply to whole packages, and multi-selected
   links apply to those links only; clearing a link folder returns it to the
   package folder. Right-click a link (or press `F2`)
   to rename the file; renaming refuses while `.part`/`.part.json`/`.ytdl`

   artifacts or completed yt-dlp format streams exist. The completed-stream
   predicate covers `f<digits>(-<digits>)*` (including `f137-0`) and
   `f(hls|dash|http|https|m3u8|mp4|webm)-<resolution|WxH|audio|video>` names
   with a known media extension. Ordinary look-alikes such as
   `report.final.mp4` and `report.fhls-notes.mp4` are not blocked.
   **Tools → Packagizer rules…** adds ordered URL/file-name
   rules that run when links move to Downloads and can rename, set the package,
   folder or comment, and stop after a match.
   **Rules…** in the LinkGrabber (or **Tools → LinkCrawler rules…**) opens
   the website scraping rule list. Each row is one website configuration: an
   enabled toggle, a name, a URL regex pattern, an optional replacement URL,
   an optional built-in site script and optional request headers, with a
   **Configure…** button on the row to edit its settings. **Add website…**
   creates a rule, **Add script…** adds a ready-to-use **Ex-Load download
   script** rule, **Remove** and **Move up** / **Move down** change the list,
   and the first matching enabled rule wins. A script rule runs the built-in
   hoster page flow for matching URLs (detecting errors, premium-only files,
   captcha and the countdown); it is a built-in flow, not arbitrary JavaScript.
   The rule editor's **Built-in site script** selector can add the script to a
   custom URL pattern, with optional rewrite and headers.
   **Import…** appends rules from a JSON file exported by JDLite (or a plain
   JSON list of rules); invalid entries are skipped and reported, and the list
   stays capped at 100 rules. **Export…** saves all rules as a JSON file with owner-only permissions;
   header values are in plain text. Rules apply to links you add and to
   links found by page crawls, and their headers travel with the page check,
   yt-dlp metadata and the download. Header values are stored in
   `settings.json` and saved link metadata in `downloads.json` in plain text.
   JDLite's HTTP client drops those headers on a redirect to another origin;
   yt-dlp handles its own redirects, so that protection does not cover yt-dlp
   downloads. Add a rule for another origin if it needs the headers.
   **Filters…** adds permanent hide filters; **Show filtered** restores the
   hidden rows temporarily, while the Views menu saves and restores display
   filters.
4. If a server answers with a captcha or browser check, the link pauses as
   **Captcha required** and joins the **Captcha and password hand-off** dock. The oldest
   challenge opens in your browser (other queued challenges wait). Solve it,
   then paste the site's cookies (`session=…; …`) or load a Netscape
   `cookies.txt` into the dock and press **Import & resume**. A wrong paste is
   rejected and the challenge stays; **Skip** marks it failed without counting
   a download attempt. The next challenge opens when the head is resolved.
5. The download list starts working automatically. Double-click a finished file
   to open it; the context menu has force start, remove, copy URL, open folder,
   rename package, and rename a queued link before any bytes are written.
6. Pause/stop keeps `.part` files; pressing Start verifies the finished ranges
   against their stored SHA-256 digests and resumes, even after restarting the
   application or after a crash. A truncated or damaged part is detected and
   downloaded again instead of being finalised. A pause or stop that arrives
   after the bytes are complete settles the link as Finished with its single
   output; it is never re-queued into another copy. Stop and Stop All act on
   Active and Queued links and hold each one in **Queued** with no error until
   an explicit Start, also after a restart; links already paused, failed,
   offline, unverified or waiting for a challenge stay unchanged. A finalising
   job stays Active until its outcome: complete bytes settle as Finished,
   otherwise the stopped link is held in Queued.
   Temp files live beside the final file, inside the download folder (or the
   package's custom folder). A successful download deletes its temp files,
   including a leftover `.part.json.tmp` from an interrupted resume-map write.
   A failed download keeps its resumable temp files and stays in the list;
   **Clean finished** leaves failed links alone, **Clean errors** next to it
   removes all failed links, their temp files and orphaned temp sidecar files
   in the download folders, and manual removal also deletes them. The sweep
   checks only known temp suffixes, stays inside the current, remembered and
   absolute package folders, and keeps final files and files owned by
   remaining links. Changing **Settings → Download folder**
   records the old folder so temp files left there are still swept.
   moves unfinished downloads that follow it to the new folder with their
   `.part` data; a link in an absolute custom package folder stays there, and
   the next download uses the newly chosen folder right away. Removing a link
   from the download list deletes its unfinished temp files automatically,
   including yt-dlp format streams waiting for a merge; **Remove and delete
   files** also deletes the finished payload. If that drive is unmounted, the
   delete stays pending and runs when the same drive folder returns.

Shortcuts: `Ctrl+N` add, `Ctrl+R` start, `Ctrl+P` pause, `Ctrl+T` stop,
`Delete` remove, `Ctrl+A` select all, `Ctrl+L` log, `Ctrl+Q` quit.

Settings cover the download folder, package subfolders, concurrency, threads per
download, per-host limit, retries, timeout, speed limit, proxy, user agent, theme
(desktop / dark / light), FolderWatch folder, clipboard behaviour, tray behaviour, the yt-dlp
binary, full-extractor link recognition, the opt-in yt-dlp page probe and
browser cookies, page crawling, extraction, the reconnect script and whether
the headless agent opens the window. Packagizer
rules, LinkCrawler rules, permanent LinkGrabber filters and saved views live in
the same settings file and are managed from **Tools → Packagizer rules…**,
**Tools → LinkCrawler rules…**, **Tools → LinkGrabber filters…** and the
LinkGrabber's view controls.

## Files

| Path | Contents |
|---|---|
| `~/.config/jdlite/settings.json` | application settings |
| `~/.config/jdlite/downloads.json` | packages, links, states, partial progress |
| `~/.config/jdlite/grabber.json` | grabbed packages and links waiting in the LinkGrabber |
| `~/.config/jdlite/grabber.json.bak` | previous grabbed state, kept for recovery |
| `~/.config/jdlite/accounts.json` | host accounts (obfuscated if no keyring) |
| `~/.config/jdlite/schedule.json` | scheduler tasks |
| `~/.config/jdlite/ui.json` | window layout |
| `~/.config/jdlite/agent.lock` | advisory lock shared by the window and the headless agent |
| `$XDG_RUNTIME_DIR/jdlite-agent-<uid>.sock` (or `~/.config/jdlite/agent.sock`) | owner-only headless agent socket |
| `~/.cache/jdlite/logs/jdlite.log` | rotating log file |
| `~/.cache/jdlite/logs/agent-log.jsonl` (plus `.1`, `.2`) | rotating structured failure log for agents, tools, plugins and the app |
| `<destination>/<file>.part` | in-progress data + `.part.json` resume map; `.part.json.tmp` is the temporary atomic-write file and is removed when the job ends; lives in the download folder, package subfolder or custom package folder beside the final file |

`grabber.json` holds the waiting LinkGrabber packages and links, including
custom package and link folders. **Clear LinkGrabber** removes them from that
file as well. After a clear or manual row removal, copy the links again to add
them back; an untouched clipboard is ignored. Session
cookies stay in memory, as they do for the download queue, and are never
written to this file. A normal save keeps the previous file as
`grabber.json.bak`, but an empty present file never replaces a non-empty backup.
If a background save would replace a non-empty file with an empty one, it
refuses; only an explicit clear or remove may write the empty list. Saves use a
temporary file and rename, so an interrupted write cannot truncate the current
file. A generation check and a lock refuse stale writes from a second loaded
instance. To recover the backup by hand, stop JDLite and copy
`grabber.json.bak` over `grabber.json`.

## How it works

```
jdlite/
  app.py            application bootstrap, single instance, --check
  agent_api.py      headless AgentAPI, local Unix-socket server, config lock
  agent_log.py      rotating JSONL tool/plugin/app failure log with redaction
  agent_cli.py      jdlite agent serve/call/report/logs/methods commands
  manager.py        queue scheduling, retries, persistence, auto-extraction
  engine_http.py    chunked, resumable HTTP engine (os.pwrite, Range, rate limiter)
  engine_ytdlp.py   media downloads through the yt-dlp CLI
  ytdlp_registry.py yt-dlp's extractor inventory and per-URL matching
  extractor.py      link analysis: probes, page crawling, containers, playlists
  crawler_rules.py  ordered LinkCrawler URL rewrites and request headers
  folderwatch.py    one-folder stable-container watcher and mover
  grabber.py        LinkGrabber model between the analyser and the UI
  net.py            redirect/cookie aware HTTP client, probes, token bucket
  accounts.py       host accounts + keyring
  captcha.py        challenge recognition and pasted session parsing
  archive.py        extraction order: unrar/7z/unzip/tar, then libarchive
  libarchive.py     ctypes binding to the system libarchive (RAR, RAR5, 7z)
  scheduler.py      timed actions
  stats.py          session totals and speed history
  theme.py, icons.py    Breeze-friendly palette, QSS and painted icons
  ui/               main window, tree + progress delegate, captcha dock, dialogs, tray, log
```

The HTTP engine probes with `Range: bytes=0-0`, splits the file into byte
ranges, writes each block at its absolute offset, and stores a small JSON map
of completed ranges plus a SHA-256 of the bytes each finished range claims. A pause, crash or kill leaves `.part` + `.part.json` beside the destination
(the map is rewritten every two seconds while data flows); there is no separate
temp directory. The next start validates size and ETag (or Last-Modified), reads
the completed prefixes once and continues only when they match their digests.
Changing the download folder moves queued, paused and failed links that follow
it, including their partial files, to the new folder; a link whose job is active
keeps its open partial file and moves when the job ends, an absolute custom
package folder stays fixed, and finished files are never moved. On success, the
engine removes the `.part`, `.part.json` and `.part.json.tmp` sidecars, and the
manager sweeps any leftover temp sidecars for the planned and final names
before marking the link finished. A failed job keeps its partial data and stays
in the list: **Clean finished** skips failed links, **Clean errors** removes all
failed links and their temp files, and also sweeps orphaned temp sidecars
inside the current and remembered download roots while preserving final files
and files owned by remaining links. Manual removal also deletes them and
their temp files. Removing a link
from the download list deletes its unfinished temp sidecars and unmerged yt-dlp
format streams; only **Remove and delete files** deletes the finished payload.
A delete that cannot reach an unmounted drive is saved and runs when the same
drive folder returns.
Otherwise the part and map are discarded and the file is downloaded again.
Maps written by older JDLite versions carry no digests and are discarded once.
At the end, an existing destination is reused only when its bytes match the
finished download; if a different file owns the name, the new one is saved as
`name (1).ext` instead of the old file being reported as the requested one.
A discovered video source whose basename is only `ts` is saved under the
name scraped from its page and used for the package folder. Its detected video
extension is kept when known (`Holiday Clip.ts`); for an extensionless player
stream the placeholder is just `Holiday Clip`, and yt-dlp appends the real
extension on completion. Ordinary names such as `clip.ts` are unchanged.
Before a link starts, a same-size file already at its destination is shown as
**File exists (unverified)** rather than counted as the download (its progress
stays blank until the content is verified); pressing Start then downloads and
verifies it (identical content is reused, different content gets a unique
name). Links saved as "Already exists" by older builds
become unverified on the next start instead of staying silently accepted.

## Tests

```bash
PYTHONPATH=. python3 -m unittest tests.test_archive_extraction -q   # 55 extraction tests
PYTHONPATH=. python3 -m unittest tests.test_agent_log tests.test_agent_api -q  # 44 agent tests
TMP=$(mktemp -d)
XDG_CONFIG_HOME="$TMP/config" XDG_CACHE_HOME="$TMP/cache" \
XDG_DATA_HOME="$TMP/data" PYTHONPATH=. \
    python3 -m unittest discover -s tests -t tests                 # 651 tests
PYTHONPATH=. python3 tests/ui_smoke.py /tmp/shots             # real window + downloads
PYTHONPATH=. python3 tests/ui_desktop.py tray                 # real tray host
JDLITE_PERSIST_ROOT=/tmp/jdlite-persist-live PYTHONPATH=. \
    python3 tests/persistence_live.py seed                     # 4 packages, 84 links
JDLITE_PERSIST_ROOT=/tmp/jdlite-persist-live PYTHONPATH=. \
    python3 tests/persistence_live.py quit                     # close-to-tray + quit
JDLITE_PERSIST_ROOT=/tmp/jdlite-persist-live PYTHONPATH=. \
    python3 tests/persistence_live.py restart                  # stays running
# The Xvfb browser modes use a temporary xdg-open recorder; no real browser opens.
xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
    env PYTHONPATH=. python3 tests/ui_desktop.py no-tray      # no tray host
xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
    env PYTHONPATH=. python3 tests/ui_desktop.py browser-ok    # test xdg-open
xvfb-run -a env -u DBUS_SESSION_BUS_ADDRESS QT_QPA_PLATFORM=xcb \
    env PYTHONPATH=. python3 tests/ui_desktop.py browser-fail  # failure shown
```

The suite covers the HTTP engine (multi-connection, redirects, pause/resume,
resume integrity for truncated/zero-filled/healthy parts, 404s, servers without
range support, empty files, and invalid URL or proxy values), the takefile and
ex-load hoster flow (local XFileSharingPro fixtures for both the older
`download1` flow and the current `download2`-only page: free form, countdown,
plaintext captcha, redirect and anchor direct URLs, offline, invalid and
premium-only pages, expired-session reload, skipped countdown, hCaptcha
hand-off, one connection, and the LinkCrawler Ex-Load script), the analyser
(page crawling, player-config and nested embedded-iframe scraping, containers,
unreachable hosts, and a nameless `ts` video source taking its package folder's
filename), the full yt-dlp
extractor registry (inventory, exact URL matching and the
binary-only inventory fallback), extractor-matched roots and page links with their
crawler fallback (including an extractor-owned article that must not become a
failed download and still has its media discovered, plus an extractor-owned page
that still downloads through yt-dlp from the accepted metadata, a path-only
match that must stay capped when the extractor probe budget is spent, a fourth
real page that still downloads through the bounded overflow check, a capped
player page whose logo/footer links must not hide it, forty real pages all
downloading under the mining cap and a page beyond the cap still getting its
metadata-only check, a URL shared between a root and a page link or
several roots or a mined page using one metadata process, a disabled-expansion
extractor playlist root keeping its prior result, a nested extractor page reached
through mining getting a bounded check, separate extractor/opt-in budgets, and a
mined article whose nested player is found by the opt-in probe), the opt-in
yt-dlp page probe (unlisted-page routing, cache
reuse, container/crawled/default-page link routing, asset skipping, media-link
priority, no-links status restoration, negative-cache reuse, binary-change
cache invalidation, non-media JSON, generic-page rejection, crawler/direct-file
fallback, playlist expansion, per-grab bound), the tray menu actions and
notification wiring, and the no-tray fallback. The live desktop script exercises
the real tray icon and menu (clipboard toggle, real download pause/resume,
show/hide, close-to-tray, session-bus notification and quit), and real
QDesktopServices browser hand-off (recorded URL and visible failure from both
the captcha opener and the tree open action). The suite covers the yt-dlp job (progress parsing and errors, extensionless output naming, stale-output rejection and concurrent stem reservation, using a fake binary), the quality picker (stream rows and selectors, MP4 assembly, the MKV fallback, and grabber/queue picks that update the name, size and path), archive extraction (7z, RAR3, RAR5, hardlinks, traversal refusal, the
solid-RAR message, a real three-volume RAR set and a generated split-7z set
through the external tools, a live three-volume RAR download through the HTTP
engine and UI covering the waiting state, extraction, deletion, notification
and rendered rows, and a live corrupt-RAR download covering the single failure
notification, red rows and kept archive), the scheduler, FolderWatch
(extension filtering, the stable-file delay and reset, duplicate filtering,
the busy-grab duplicate race, processed/error moves, move failures, name
collisions, size/read errors, no link truncation, folder validation, the
settings field, queued-file close safety before and during analysis, an edited
queued file that is kept and reprocessed through MainWindow, and a real
LinkGrabber end-to-end run that adds one new link, skips a known link and moves
the file), the model, the **Add container** panel button and File menu picker
with real local files and their shared `.pls` filter, its cancel, empty-file and
unreadable-file paths, the LinkGrabber's empty-save guard, backup, stale-writer
and interrupted-save handling, and the single-instance socket (including a forwarded
message split across two reads and an oversized message). LinkCrawler-rule tests cover rule
validation and first-match ordering (including overlapping rules, emitted media
candidates, host/name refresh and page links rewritten before the media
filter), malformed regex/absolute-replacement handling, header parsing and
injection refusal, JSON import/export round trips, owner-only atomic export
writes, length-limit enforcement, invalid and over-limit import handling, the
per-row Configure buttons, enabled toggles, the editor,
100-rule cap, LinkGrabber button, the real MainWindow menu action and dialog
save path, and header-gated HTTP runs for a rewritten direct link, a
page-crawled link and a cross-origin redirect through the analyzer, queue and
download engine. Captcha tests cover challenge-page and
yt-dlp-error recognition (including negative articles and a plain 403), cookie
header/Netscape parsing and host scoping, the HTTP and yt-dlp hand-off (including a header-only cloud challenge, 200/206
mid-download HTML challenges in both the segmented and single-stream paths, and
a redirected challenge whose final URL is opened), only the head opening a
browser, skip/remove, persistence across restart, the paused queue not opening
a browser, Qt's desktop URL dispatch, and the real MainWindow dock including a
row action and an automatically opened head that each select the right queue
entry plus tab-switch and dock-close action state: challenge row, browser call, rejected paste, session import,
resume, finished row and hidden empty dock. A UI boundary test drives the real toolbar and row-menu Pause/Stop
actions through gated HTTP downloads and checks the rendered row state, progress
(including that an unverified same-size file never paints completion, while a
mixed package still shows its measured progress) and final files for plain and
auto-extracting links. `ui_smoke.py` builds the
real window offscreen (or under `xvfb-run`), grabs links from a local server,
downloads them and saves screenshots.

## Credits

JDLite is created by **kimodelle**. It is inspired by
[JDownloader](https://jdownloader.org), the Java download manager whose Download
list and LinkGrabber it emulates. JDLite is an independent project and is not
affiliated with JDownloader.
