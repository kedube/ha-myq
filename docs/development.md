# Development

- [Environment](#environment)
- [Checks](#checks)
- [Packaging and releases](#packaging-and-releases)
- [Layout](#layout)
- [Ground rules](#ground-rules)
- [Research tools](#research-tools)

## Environment

The test environment uses Python 3.13 and Home Assistant 2026.2.3.
`hacs.json` declares Home Assistant 2026.2.0 as the minimum supported release.
The Validate workflow also runs the full suite on the current stable HA release,
with the newest available patch of its required Python series and matching
official test fixtures.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install --group test
npm ci
```

`--group` needs pip 25.1 or later. The `test` group in `pyproject.toml` holds
Home Assistant, pytest, ruff, mypy and the runtime dependencies; add
`--group browser` for the opt-in browser tests. Don't install the project
itself: the tests import the integration from the checkout, and an editable
install gives `custom_components` a path entry that Home Assistant's loader
cannot read.

For current Home Assistant, use a separate environment with its required Python
(3.14 for HA 2026.11):

```sh
python3.14 -m venv .venv-current
.venv-current/bin/python -m pip install uv==0.13.6
.venv-current/bin/python -m uv pip install --python .venv-current/bin/python --group test-current
.venv-current/bin/python -m pytest -q
```

The `test-current` group uses the official `pytest-homeassistant` package;
the baseline uses `pytest-homeassistant-custom-component`. Never install both
fixture packages in one environment. Tests import their shared helpers through
`tests/ha.py`. CI pins current HA and its fixtures to the same stable release:
the newest one whose `pytest-homeassistant` release and container image are
both published. When the latest release lacks either, CI tests the one before
it and adds a notice to the run.

## Checks

The same checks CI runs:

```sh
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m mypy
.venv/bin/python -m pytest -q
npm run typecheck
npm test
```

Use a current Node LTS release. The sidebar and door card tests run under Node
with jsdom (`tests/frontend/`); the pytest run includes the live card's Node
tests (`tests/test_live_card.mjs`). Browser sign-in tests open Chrome, so they
are opt-in:

```sh
MYQ_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/test_browser_auth.py
```

Tests use synthetic MyQ responses and local HTTP, TLS, UDP and WebRTC peers.
`tests/test_tend_end_to_end.py` runs a TC camera's live video from a simulated
Tend service and camera through Home Assistant's stream worker.

Every action in `.github/workflows/` is pinned to a commit, with its release in a
comment; update them by editing the commit and the comment together.

On GitHub, the Validate workflow runs HACS, hassfest and the current-HA suite
on every push, nightly and before a release. For the minimum version in
`hacs.json` and that current release, it also checks dependency resolution under
HA's package pins for x86-64 and ARM64 Alpine Linux. A conflict there makes
adding the integration fail with a 500 error. Resolution needs network access
and `uv`, and runs locally too:

```sh
.venv/bin/python scripts/check_requirements.py            # minimum and latest
.venv/bin/python scripts/check_requirements.py 2026.10.4  # specific versions
```

Resolution alone does not prove a native library will install or load. Separate
x86-64 and ARM64 jobs run `scripts/check_runtime.py` inside each official HA
container. That script uses HA's installer, imports every platform, loads the
camera codecs, sends a loopback request through each native HTTP client with
the Android TLS and HTTP/2 options applied, and opens the empty setup form. It
makes no MyQ requests and mounts no registration file or existing HA
configuration.
Run it only in a disposable environment: it can install dependencies.

## Packaging and releases

```sh
.venv/bin/python scripts/package.py
```

This writes two archives to `dist/`, each with a `.sha256` file:

- `myq.zip`: the Home Assistant component, which HACS extracts into
  `custom_components/myq`. It leaves out the desktop-only modules
  (`api/browser.py`, `api/har.py`).
- `myq-<version>.zip`: the component, the research scripts, the README,
  changelog, license and `docs`.

For a private installation that includes an App Check registration:

```sh
python scripts/package.py --private-registration myq_app_check.json
```

This writes `analysis/private/install/myq-install-private.zip` with mode `0600`,
containing `custom_components/myq/` and `myq_app_check.json`. It stays out of
`dist/`, which releases publish, and public archives never include a
registration file.

### Releasing

Releases are manual: **Actions → Release → Run workflow** on `main`, or
`gh workflow run release.yml -f bump=minor`.

| Kind | Effect |
| --- | --- |
| `minor` (default) | Adds 0.01: 0.09 → 0.10 → … → 0.99 → 1.00 |
| `major` | The next whole number: 0.37 → 1.00, 1.04 → 2.00 |

Versions are `MAJOR.NN` and are the repository's tags. The workflow runs the CI
and Validate checks, writes the version into `manifest.json`, `pyproject.toml`
and `api/const.py`, moves the changelog's **Unreleased** section under the
version, commits and tags on `main`, and publishes a GitHub release with that
section as its notes and both archives attached. Running it again after a
failure past the tag publishes the same version. `scripts/release.py` does the
version and file updates.

Keep the changelog's **Unreleased** section current; it becomes the release
notes. The workflow pushes to `main` with `GITHUB_TOKEN`, so a protected `main`
must allow GitHub Actions to push.

## Layout

| Path | Contents |
| --- | --- |
| `custom_components/myq/` | Home Assistant platforms, config flow, coordinator, actions, media source, diagnostics |
| `custom_components/myq/frontend/` | Sidebar panel, dashboard door card, door artwork and UI translations (registered by `panel.py`) |
| `custom_components/myq/www/` | The live view card |
| `custom_components/myq/api/` | The MyQ client, independent of Home Assistant |
| `scripts/` | Packaging, release, requirement checks and research tools |
| `tests/` | Client unit tests and Home Assistant tests that load the integration |
| `docs/` | User documentation and the [API reference](api.md) |

The client in `api/`:

| Area | Modules |
| --- | --- |
| Sign-in and sessions | `auth.py` (hosted pages), `oauth.py` (PKCE), `tokens.py` (exchange, renewal, revocation), `firebase.py` and `app_check.py` (App Check) |
| Transport | `http.py`, `android_http.py` (routes each request), `curl_http.py` and `android_tls.py` (native requests with Android's TLS profile, hosted sign-in pages with Chrome's), `backoff.py` |
| Accounts and devices | `client.py` (discovery and commands), `models.py`, `garage.py`, `locks.py`, `climate.py`, `account_access.py`, `associations.py` |
| Management | `management.py`, `alerts.py`, `history.py`, `smart_secure.py`, `device_options.py` (camera location, Wi-Fi chimes, wrong-PIN lockout settings, lock calibration, video keypad doors) |
| Cameras | `video.py` (REST, snapshots, wake-up), `camera_settings.py`, `camera_commands.py`, `recordings.py` |
| Tend signaling | `tend.py` (Cxnet framing and the mode-12 session), `status.py` (the account's status connection, which TC live video also runs over), `live_controls.py` |
| TC live video | `tend_legacy.py` (`TendConnection`, the shared signed-in connection; video mode negotiation and the camera's audio connection), `tend_rtp.py` (UDP receiver), `tend_channel.py` (TLS media channel), `tend_quality.py` (the picture each camera is asked for, and its quality steps), `tend_source.py` (loopback stream source), `mpegts.py` (transport stream writer), `live_audio.py` (camera sound as Opus), `tend_audio.py` (talkback, live talk and stored sounds) |
| WebRTC live video | `kvs.py` (KVS signaling), `live.py` (aiortc relay to browsers) |

Live video takes one of two paths in `camera.py`:

- **TC cameras** (`MyQTendCamera`) are a Home Assistant stream source.
  `TendSource` serves an MPEG transport stream on a random loopback HTTP path:
  the camera's H.264 records, one picture to each PES, with start codes written
  the way FFmpeg writes them, and the camera's sound as Opus (`LiveAudio`
  re-encodes G.711). Every reader starts at its first keyframe, led by the PAT,
  PMT, SPS and PPS. go2rtc reads only the first PMT, so the PMT lists the audio
  while the camera's audio connection is still opening, and the audio carries
  20 ms Opus silence until the camera's sound continues its timeline. The
  audio's times never go back: a packet that would put the timeline more than
  250 ms ahead of its arrival, as the sound held back during a pause does when
  it arrives at once, is left out, and a new session's audio goes on from where
  the last one's ended. go2rtc and
  the stream worker both read the stream. The source owns the
  camera session, shares it among readers, and closes it 15 seconds after the
  last one leaves. `LegacyTendSession.start` returns once the camera's first
  video has arrived, so readers waiting for a start are subscribed while it
  runs and get that first keyframe. `_open` tries a start once more at once
  when it lost the camera service (`SignalingFailed`) or reached the camera
  without any video (`NoVideo`). A session that ends with a `CannotConnect`
  other than `CameraWakeFailed` after streaming for `RENEW_AFTER_SECONDS` is
  replaced while its readers stay subscribed, each restarting at the new
  session's first keyframe. `MyQTendCamera` remembers the video mode that last
  brought a camera's video for `MODE_MEMORY_SECONDS` and hands it to the next
  session as `preferred_mode`, which `_modes` tries first. A live view's
  session also holds the camera's audio connection, which the speaker's
  talkback shares.
- Talking from a browser to a TC camera runs over Home Assistant's websocket
  (`live_talk.py`). A `myq/camera/talk` subscription names the camera's Speaker,
  which opens a talk (`MyQCameraSpeaker.async_start_live_talk`). Its `ready`
  event names a binary handler, and the browser sends its microphone as 16-bit
  mono PCM at 16 kHz in binary messages of 20 ms, led by that handler's byte. `LiveTalk`
  encodes the audio as it arrives (`FrameEncoder`) and holds
  `LIVE_HOLD_FRAMES` (120 ms, as the app) before sending a DATA every 20 ms. It
  keeps the delay from growing. Sending a little behind catches up, as a short delay
  in Home Assistant holds up the sound's arrival as much as its sending. A queue
  longer than `LIVE_MAX_FRAMES` while sending keeps to its schedule (a burst of
  sound) is cut back to the hold, and sending more than `LIVE_MAX_BEHIND_FRAMES`
  behind (a stall) goes on from now with the queue cut back the same way, instead of
  sending the backlog at once. While nothing is sent, the queue keeps at most
  `LIVE_LIMIT_FRAMES`. It counts the frames it drops, its underruns and
  stalls, and how long each frame waited, for the talk's diagnostics. Ending the subscription
  finishes the talk; `MAX_TALK_SECONDS` ends it by itself with an `ended` event.
  The handler stays registered until the browser unsubscribes, so audio already on
  its way is not logged as an error. `MyQTalkView` (`POST /api/myq/talk/<speaker>`)
  takes the same audio as a request body, for go2rtc's `exec` backchannel behind
  Frigate's talk button. It opens the talk only once the body brings sound, which
  it waits `FIRST_AUDIO_SECONDS` for (go2rtc runs the command as soon as talk is
  turned on), and ends it when the body ends or breaks, after `IDLE_SECONDS` with
  no audio, or after `MAX_POSTED_TALK_SECONDS`. A request for an entity that is not
  a Speaker gets `404` and a warning, once for each of up to `MAX_UNKNOWN_IDS` IDs,
  as FFmpeg never shows the response. Each Speaker's `TalkStats`, kept
  in `coordinator.talk_stats`, holds its recent talks for diagnostics: the
  callers record their own reasons for ending a talk, and `async_start_live_talk`'s
  `on_end` adds a failure or what stopped it. In the browser, `frontend/talk.js` holds the
  microphone code (`TendTalk`, with `talk-worklet.js` downsampling to 16 kHz) and
  the WebRTC route's own view (`WebRtcView`). The live view card loads the same
  module from `/myq/talk.js`. The panel payload's `talk` (cameras) and
  `camera_talk` (doors) say how a camera talks, only for users who may control
  the entities involved.
- For an account with TC cameras, `CameraStatusMonitor` keeps one
  `TendConnection` signed in, in the client profile mode-9 video needs, as the
  app's ConnectionManager does. Status pushes arrive on it, and each live view
  and talk attaches a `LegacyTendSession` to it instead of signing in. Live views
  never pause it, and it starts even when a view opened first (Frigate's, from
  startup). A view's audio connection opens alongside its video, as the app's
  do: video requests take `request_lock` and audio requests
  `audio_request_lock`, so one of each may be out at once. A view has no socket
  of its own: everything it sends, siren and preset commands included
  (`_send_native`), goes over the connection. Every Tend socket sets TCP
  keepalive and, on Linux, `TCP_USER_TIMEOUT` (`_end_when_silent`), so a
  connection whose far end went away without a reset fails within about 95
  seconds; the connection's failure is a `SignalingFailed`. All of a view's
  commands carry one `CorrelationID`, made as the app's (`LOG-` and 28 letters
  or digits). Stopping Home Assistant unloads no entries, so a stop listener in
  `async_setup_entry` ends every source's live video, then closes the monitor,
  which signs the connection out (action 408). Only one
  video or audio request is outstanding on it at a time, as the camera's answer
  can name only the account. A view that cannot get the connection within
  `LIVE_CONNECT_SECONDS` signs in with a connection of its own. Camera commands
  keep their own short sign-in in the app's profile. A sign-in records the step
  it is on (`TendSession.sign_in_step`), which a network failure's message
  names, and the monitor keeps its latest attempts for diagnostics
  (`recent_attempts`).
- **WebRTC cameras** (`MyQCamera`) answer Home Assistant's WebRTC offers
  themselves: `LiveSession` opens the KVS session with an aiortc peer and relays
  it to up to four browser peers. An offer that arrives while another viewer's
  session starts or closes waits for it (`JOIN_WAIT_SECONDS`), then joins or
  starts; closing its viewer meanwhile cancels the wait (`_live_waits`).

Changes go through `MyQCoordinator.execute`. A change to a camera's settings
passes `camera=` with the camera's device key: that camera's cached details are
dropped and it alone is read again afterwards (`_refresh_camera`), or the
account when it cannot be read alone; other changes poll the account. A refusal
(`CommandRejected`, `AccessDenied`) drops the cached account roles and the
remembered read refusals, and polls everything. In a full poll, each optional
read loop stops at a rate limit or a `ServiceTimeout` (a request that got no
answer within the network timeout), recording that error for its remaining items
while keeping what they have cached; an item whose read timed out goes last in
the next poll (`_slow_last`). A read the service refused (`api.errors.refused`:
not a timeout, rate limit or session failure) is not sent again for
`REFUSED_RETRY` seconds, or until its cache is dropped. Input errors in actions
raise `ServiceValidationError` (`exceptions.invalid`); entity and action icons
are in `icons.json`.

## Ground rules

- **Clean room.** The integration is written from observed protocol behaviour.
  Don't copy decompiled app code, or another integration's code, into the
  repository. The panel, door card and door artwork are Katherine Dubé's UI,
  reused with her permission.
- **Keep private material out of git.** APKs, decompiled sources, HAR files,
  tokens, captures and registration files stay outside the repository or in
  `analysis/private/` (see `.gitignore`).
- **No live side effects in tests.** Use synthetic responses and local peers;
  no test may contact MyQ or operate a device.

## Research tools

Command-line tools for investigating MyQ's sign-in and API are separate from
the integration. The account probe reads device data without operating devices;
the capture helper writes private authentication evidence. Install the desktop
tools in their own environment, since they import the installed package:

```sh
python3.13 -m venv .venv-tools
.venv-tools/bin/python -m pip install '.[browser,curl]'
```

### Account probe

`scripts/probe_account.py` signs in, then reads the profile, accounts, devices
and camera capabilities without changing anything. It ends with a
`SANITIZED REPORT` that is safe to share.

```sh
.venv-tools/bin/python scripts/probe_account.py --browser --app-check
```

`--browser` opens an isolated Chrome window for MyQ's sign-in pages and captures
only the return to `com.myqops://android`. `--browser-har` instead prints an
authorization address to open in your own Chrome, and reads a HAR exported
after the redirect. `--app-check` asks for an App Check token at a hidden prompt;
`--app-check-file` reads one from a file. Other options:

| Option | Effect |
| --- | --- |
| `--browser --connection-check` | Stop once the sign-in page loads |
| `--refresh` | Test an existing refresh token, entered at a hidden prompt |
| `--http` | Use the plain HTTP form transport |
| `--curl` | Use `curl_cffi` for HTTP |
| `--curl-profile chrome` | Use the desktop Chrome profile instead of Android Chrome |

### iPhone capture

`scripts/capture_native.py` observes the sign-in of your own MyQ iPhone app
through a temporary local mitmproxy. Only `partner-identity.myq-cloud.com` and
`firebaseappcheck.googleapis.com` are decrypted, and the report keeps only
selected OAuth fields, statuses and App Check tokens.

```sh
python -m venv analysis/private/capture-venv
analysis/private/capture-venv/bin/python -m pip install 'mitmproxy>=12,<13'
analysis/private/capture-venv/bin/python scripts/capture_native.py --prepare
analysis/private/capture-venv/bin/python scripts/capture_native.py \
  --session <directory printed by --prepare> --listen-host <Mac's local IP>
```

On the iPhone:

1. **Settings → Wi-Fi → (i) → Configure Proxy → Manual**: the Mac's address,
   port 8088.
2. Open the local address the helper prints in Safari, download the
   certificate, and install the profile.
3. **Settings → General → About → Certificate Trust Settings**: trust it.
4. Sign in to MyQ. Share only `sanitized-report.json`.

The capture stops after 15 minutes (`--minutes` to change). `--passthrough`
restores the phone's connection without decrypting anything, and
`--firebase-only` decrypts only Firebase. Afterwards, turn the proxy off, remove
the certificate profile, and delete the capture directory: it holds the
certificate's private key and any captured tokens.

### APK route extraction

With JADX installed, `scripts/analyze_apk.py` lists the HTTP routes the app
declares:

```sh
.venv-tools/bin/python scripts/analyze_apk.py '/path/to/MyQ.xapk' \
  --work-dir /path/outside/the/repository
```

It writes `analysis/api_inventory.json` by default. Keep the work directory
outside the repository; the inventory holds route facts and source locations,
not app code.
