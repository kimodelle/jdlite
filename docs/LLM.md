# JDLite LLM quick start

JDLite is a native Qt download manager for Linux. It has a GUI and a headless
agent API. Use the headless API to add links, inspect the LinkGrabber, move
links to Downloads, control downloads, read the failure log and stop the agent.

## Prerequisite: PyQt6

JDLite needs Python 3.10 or newer and PyQt6. Check with
`python3 -c 'import PyQt6.QtWidgets'`. For the embedded ex-load hCaptcha
hand-off install PyQt6-WebEngine too (`python3 -c 'import PyQt6.QtWebEngineWidgets'`);
it is listed in `requirements.txt`. On Debian, Ubuntu or Linux Mint run
`sudo apt install python3-pyqt6 python3-pyqt6.qtwebengine`. On Artix or Arch
run `sudo pacman -S python-pyqt6 python-pyqt6-webengine`. In a virtual
environment run `python3 -m pip install -r requirements.txt`, or from a source
checkout run the same command. The local installer copies `requirements.txt`
beside the installed `LLM.md`. If PyQt6-WebEngine cannot be imported, JDLite
still starts and uses the system browser plus the paste/token hand-off for
hCaptcha pages. `run.sh` and the installed
`jdlite` launcher use a Python that has PyQt6 (preferring `/usr/bin/python3`),
so an active virtual environment without PyQt6 does not stop the app. The
installed and packaged launchers start Python with `-E`, so `PYTHONPATH` or
other Python environment variables cannot inject a broken PyQt6.

## Fast path

```bash
jdlite --version
jdlite agent serve &                 # start the daemon; prints ready JSON
jdlite agent call ping               # retry on connection_error until ok is true
jdlite agent methods                 # full JSON method catalog: params + aliases
```

Use `--socket PATH` after the agent command when you want a custom socket:

```bash
jdlite agent serve --socket /tmp/jd.sock &
jdlite agent call ping --socket /tmp/jd.sock
jdlite agent call status --socket /tmp/jd.sock
```

The default socket is `$XDG_RUNTIME_DIR/jdlite-agent-<uid>.sock`, or
`~/.config/jdlite/agent.sock` when `XDG_RUNTIME_DIR` is unset. It is owner-only.
One configuration folder can be owned by one window or one agent at a time:
close the GUI before `agent serve`, and stop the agent before opening the GUI.

## Call the API

```bash
jdlite agent call <method> '<json object>'
jdlite agent call <method> -          # read JSON params from stdin
jdlite agent call <method>             # empty params {}
```

The result is one JSON object:

```json
{"ok": true, "result": { ... }}
{"ok": false, "error": {"code": "...", "message": "...", "details": { ... }}}
```

Exit code is 0 on success, 1 on an API error, and 2 for invalid CLI JSON.
Run `jdlite agent methods` for every method, parameter and alias. Do not guess
parameters. Common error codes include `invalid_params`, `not_found`,
`conflict` and `already_running`; read `error.message` and `error.details`
before retrying.

## Normal workflow

```bash
jdlite agent call grab '{"urls":["https://example.test/file.bin"]}'
jdlite agent call wait '{"target":"grabber","timeout":30}'
jdlite agent call grabber_list '{}'
jdlite agent call move_to_downloads '{"start":true}'
jdlite agent call wait '{"target":"downloads","timeout":300}'
jdlite agent call downloads_list '{"state":"finished"}'
jdlite agent call shutdown
```

- `grab` (`add_urls`) accepts URLs and local container files.
- `wait` targets `grabber`, `downloads` or `all`; timeout is 0–300 s (default
  30). A timeout is not an error: check `reached`, `stopped` and `status`.
- `grabber_list` shows grabbed packages and links. `remove_grabbed` and
  `clear_grabber` manage the grabber.
- `move_to_downloads` (`move`) moves links; pass `uids` to choose links, or pass
  `include_filtered: true` to include links hidden by a permanent filter.
  `start` defaults to `settings.auto_start`; `false` stages links as paused.
- `downloads_list` (`list_downloads`) filters by `state`, `uids` and `limit`;
  each link includes its `path` and pinned `folder`.
  Control links with `start`, `pause`, `stop` and `force_start` (all links, or
  `{"uids":[...]}`). `stop` without `uids` acts as Stop All and holds every
  Active or Queued link; paused, failed, offline, unverified and challenged
  links stay unchanged. A stopped link stays Queued without an error and is
  not retried until a later `start`; this holds after a restart.
  `change_download_location` (`change_location`) moves unfinished downloads to
  an absolute `folder` with the same collision-safe naming and pinned-folder
  behavior as the GUI action: pass `{"uids":[...], "folder":"/path"}`. A
  running download pauses for the move; once its job stops, the partial files
  move and a paused download resumes in the new folder. `moved` counts links
  moved now, `pending` counts links with a running job whose move is scheduled
  after that job stops, and `unchanged` counts links already in that folder.
  `failed` lists UIDs whose move failed during the call; each failure is
  recorded in the failure log with code `location_move_failed`. If a link
  counted in `pending` finishes, skips, extracts or becomes unverified before
  its move runs, the move is abandoned and recorded there with the same code;
  a pending move that fails later is also recorded there. Neither later
  outcome appears in the returned `failed` list. A pending link already in the
  target folder needs no move or failure record; a removed link is dropped
  without one. `skipped` lists links that cannot change location when the call
  runs (finished, unverified, skipped or extracting). A missing destination
  folder is created lazily when files move or a download starts. Use
  `remove_finished`, `remove_downloads` (optional `delete_files`) and
  `clean_errors` to clean the queue.

## Configuration, challenges and logs

- `config_get` returns non-secret settings. `config_set` changes allowlisted
  settings such as `download_dir`, `max_concurrent`, `chunks_per_file`
  (threads per download, 1–99), `auto_retry_failed`, `timeout`, `probe_links`,
  `auto_start` and `show_gui_when_headless`. Check the catalog for exact
  parameters. Proxy passwords and account secrets stay out of the API.
- `challenges` lists waiting captcha, session or file-password requests.
  For an ex-load hCaptcha page in the GUI (or an agent with
  `show_gui_when_headless` on), JDLite opens the page in an embedded Qt
  WebEngine window; tick the checkbox there and the captured token and
  cookies resume the download automatically, with no solver service. The
  embedded browser uses the configured JDLite proxy, including proxy
  authentication; restart JDLite after changing the proxy. A
  windowless headless agent opens no browser: solve the page in a browser and
  send the cookies and `h-captcha-response` token with `resume_challenge`.
  Use `resume_password` with the file password, or `skip_challenge`.
- `log_report` (`report_failure`), `log_query` (`log_list`) and `log_clear`
  read and write the structured failure log. CLI shortcuts:

```bash
jdlite agent report "page parse failed" --plugin exload --tool parser \
  --code parse_failed --details '{"url":"https://example.test/page"}'
jdlite agent logs --level error --limit 20
```

The log is at `~/.cache/jdlite/logs/agent-log.jsonl` (respects
`XDG_CACHE_HOME`). Failed API calls are logged automatically, except `log_*`.
Secrets in `details` are redacted.

## Window during headless runs

Turn on Settings → General → **Show the window while the headless agent runs**
(or set `show_gui_when_headless` to `true` before starting `agent serve`).
Then the daemon opens the normal JDLite window on its queue. Ex-load hCaptcha
challenges open in that window's embedded browser and resume after the
checkbox is ticked; without a window, use a separate browser and
`resume_challenge`. If the window is hidden in the tray, run `jdlite` to show
it again:

```bash
jdlite                         # shows the hidden agent window
jdlite https://example.test/   # shows it and sends the link to LinkGrabber
jdlite --socket /tmp/jd.sock   # target a daemon on a custom socket
```

`jdlite` exits 0 when it shows the window. This also works while the daemon is
blocked in a long `wait`. A daemon started with `--socket` records its path in
`~/.config/jdlite/agent-socket`, so plain `jdlite` finds it too. With the box
off, `jdlite` reports that the agent is already running.

The RPC methods `show_window` (optional `{"urls":[...]}`) and `status` expose
the same state: `status` includes `gui_window`, `gui_open` and
`show_gui_when_headless`. While a `wait` is blocking the main loop, the daemon
still answers `ping`, `status`, `show_window` and `shutdown`.

## Practical rules

- One agent or window per configuration folder. Stop the agent with
  `jdlite agent call shutdown` (add `--socket PATH` for a custom socket).
- Use local Unix sockets only; there is no web server or remote login.
- Run `jdlite --check` to check optional helpers (yt-dlp, ffmpeg, archive tools).
- The GUI can be started with `jdlite`; links can be passed on its command line.
- More detail: `jdlite agent --help`, `jdlite agent methods`, and `README.md`.
  A local install keeps this guide at `$XDG_DATA_HOME/jdlite/LLM.md` (default
  `~/.local/share/jdlite/LLM.md`).
