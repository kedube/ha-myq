# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

## [0.49] - 2026-12-01

### Added

- Czech, Danish, Russian and Swedish translations for the integration, and
  Japanese for the sidebar panel and door card, so both now offer the same
  languages.
- Thermostats can be turned off and on by voice assistants, the tile card's
  power button, `climate.turn_off` and `climate.turn_on`. Turning one on goes
  back to the mode it last ran in, also after Home Assistant restarts.
- A camera's firmware entity shows when the camera is installing an update,
  such as one started in the MyQ app.
- A TC camera's live video tries first the way that last brought its video, for
  an hour, so a camera reached only through MyQ's relay or TLS channel doesn't
  wait for the ways that fail for it. Its diagnostics show it as
  `transport.mode_preferred`.

### Changed

- TC camera live video starts from the camera's first picture. The first
  keyframe of each session reached no player, so every start waited for the
  camera's next one.
- A TC camera's live video is renewed while players keep their connection
  when its video, or the connection to MyQ's camera service, drops after at
  least a minute of streaming, as it already was when the camera stopped
  sending. Before, players were cut off and turned away for 15 seconds.
- A TC camera start that reached the camera but got no video any way is tried
  again once at once. This replaces renewing a session that sent no video
  within 8 seconds, which could no longer happen since each way waits for its
  own first video.
- A connection to MyQ's camera service that stops answering without closing,
  after a router restart or an internet failover for example, is closed within
  about a minute and a half on Linux, and signed in again. Before, every TC
  camera start timed out until the system gave up on it, which can take 15
  minutes or more.
- A camera setting changed from Home Assistant re-reads only that camera.
  Before, every command, a door's included, re-read every camera and the
  account's roles on the next poll, and a camera setting waited for a full
  poll. A change MyQ refuses still re-reads everything, the roles included.
- When one of MyQ's services doesn't answer in time, its other reads wait for
  the next poll instead of each waiting 30 seconds. What they read before stays
  shown, and the read that got no answer goes last next time, so it can't hold
  back the others. A read MyQ refuses is sent again after five minutes, or once
  what it reads is changed from Home Assistant, not on every poll.
- Door clips are looked for once for each new door history entry, when its
  Activity event fires. They were looked for again on every poll for 10
  minutes, though a link found later never reached the event.
- A second viewer of a camera on MyQ's WebRTC route who arrives while the
  live view starts or closes waits for it, up to 30 seconds, then joins it or
  starts the next one, instead of being told the camera is busy.
- If MyQ refuses three session renewals in a row for app verification
  (401.122), Home Assistant asks you to sign in again, which gets a fresh App
  Check proof. Before, devices stayed unavailable with nothing to say why.
- An action called with input it can't take, such as an unknown device or an
  option that isn't offered, is reported as a validation error.
- Entity and action icons come from `icons.json`. Switches show their on and
  off states, such as **Disable remotes** and **Status light**.
- The panel and door card redraw their summary only when a door's state
  changes, not on every state change in Home Assistant.

### Fixed

- Siren and saved-position (**Go to …**) buttons on a TC camera work while a
  live view is open. They failed with `Tend signaling is not connected`.
- Cameras on a MyQ account shared with you no longer leave the camera status
  connection when MyQ's account roles can't be read. For TC cameras that
  connection carries live video, which ended, and a rate limit could keep it
  down for up to an hour.
- A camera's details read after a status message no longer replace newer
  details read meanwhile, which could then be kept for 15 minutes.
- The `get_accessories` action no longer starts reading the opener's
  accessories every five minutes until Home Assistant restarts. They are read
  only while one of their battery sensors is enabled.
- The panel's live view no longer leaves the microphone on when it is closed
  while the browser is still asking for permission.
- The sidebar panel no longer keeps every earlier copy of itself in memory each
  time it is opened.
- The door card shows when a door's remotes and keypads are disabled, and
  highlights a backup battery that is faulty or disconnected. It showed those as
  normal, and a battery chip for openers without a backup battery.
- The dashboard card's documentation link opens this project.
- A Wi-Fi lock gateway's **Camera connectivity** sensor turns off when the
  camera goes offline, instead of becoming unavailable.
- The **Smart Secure** switch moves to its new first camera when the cameras a
  configuration uses change in the MyQ app. A second switch appeared, and the
  first was left behind.
- The two-step sign-in's instructions are translated.

## [0.48] - 2026-12-01

### Fixed

- Talking to a TC camera no longer skips sound after a short delay in Home
  Assistant. 0.47 cut the sound back whenever sending ran 40 ms late, or more
  than 200 ms of sound was waiting, though sound that arrived during the delay
  was late too. Sending up to 120 ms behind now catches up without skipping,
  as before 0.47. Sound is skipped only after a stall of more than 120 ms, or a
  burst of more than 200 ms while sending keeps to its schedule.

## [0.47] - 2026-11-30

### Added

- A talk's diagnostics show how long its sound waited in Home Assistant before
  being sent (average and longest), how often its queue ran dry, and how often
  sending to the camera stalled.

### Changed

- Talking to a TC camera no longer falls behind after a network hiccup. Sound
  that arrives in a burst, or piles up while sending to the camera stalls, is
  cut back to 120 ms and the rest skipped. Before, up to half a second was
  kept, and the rest of the talk played that much later, or the backlog went to
  the camera all at once.
- The browser sends the microphone in 20 ms pieces instead of 40 ms, so sound
  reaches the camera up to 20 ms sooner.

## [0.46] - 2026-11-30

### Added

- The user guide says where to find the Speaker's entity ID for Frigate's talk
  command.

### Changed

- A talk posted to `/api/myq/talk` for an entity ID that isn't a MyQ camera
  Speaker logs a warning naming the ID, once for each ID. FFmpeg doesn't show
  the `404` it gets, so talking from Frigate with a wrong ID did nothing, with
  no message anywhere.

## [0.45] - 2026-11-30

### Added

- A camera's diagnostics show its Speaker's recent talks from a microphone:
  when each began, whether it came from a browser or was posted by a player such
  as Frigate, how long the camera took to listen, how much sound came and why
  it ended. Talk requests that brought no sound are counted, with why each
  ended.
- The user guide shows how to check talking from Frigate without the browser,
  by sending a tone from Frigate's container, and that a phone's compact panel
  cards have no talk button.

### Changed

- A talk posted to `/api/myq/talk` waits up to a minute for its first sound,
  rather than 5 seconds. go2rtc sends the request as soon as Frigate's talk
  button is turned on, before the browser's connection may carry any sound.

### Fixed

- The Frigate talk example names Frigate's FFmpeg by its full path. go2rtc in
  Frigate's container doesn't find `ffmpeg` by name, and talk then did nothing
  or failed with `exec: Stdin already set`.

## [0.44] - 2026-11-30

### Added

- A TC camera's diagnostics show `audio_skipped`, the audio packets left out
  because they arrived together after a pause.
- The user guide says that go2rtc's `exec` source carries one talk at a time,
  and what Frigate shows when a talk starts before the last one has been let go.

### Fixed

- A TC camera's audio times no longer go back after a pause, when the sound the
  camera held back arrives all at once. Frigate's FFmpeg logged runs of
  "Non-monotonic DTS" and "Queue input is backward in time" for it.

## [0.43] - 2026-11-30

## [0.42] - 2026-11-30

## [0.41] - 2026-11-30

### Changed

- Doors and gates open and close the way the MyQ phone app sends it, on MyQ's
  opener service. The route used before is the one the app's Android Auto
  support sends.
- A door whose position MyQ doesn't know is not sent a command, and an unmanaged
  lock is not sent one, as in the app.
- When MyQ refuses a request and says why, the error shows MyQ's explanation,
  as the app does.
- A notification rule that is one half of a linked pair, such as a camera rule
  tied to a door's, is turned on or off together with the other half, as in the
  app.
- **`snooze_alerts` takes `duration`**, with the app's choices: `two_hours`,
  `four_hours` or `until_morning` (6:00 the next day). It replaces `minutes`;
  automations that use `minutes` need changing. The action's description now
  says what MyQ snoozes: the motion notifications of all the account's cameras.
- The account's device list is read in the version its feature flags call for,
  as in the app.

### Added

- `get_alerts` returns when the account's camera motion snooze ends.
- Thermostats: **Temperature unit**, and the **Temperature alert** with its low
  and high limits, for the account owner.
- Standalone cameras: **Location**, for the account owner.
- **Smart Secure**: a switch for the account owner, with actions to read it,
  snooze it for two or four hours and change its schedules.
- Cameras with a voice deterrent: **Voice deterrent** and its voice.
- Wi-Fi chimes: **Chime volume** and **Status light**, for the account owner.
- Keypads and locks that report it: **Wrong-PIN lockout**, **Wrong-PIN
  attempts** and **Wrong-PIN lockout time**, for owners and co-owners.
- Wi-Fi locks that haven't found which way their bolt turns: a **Calibrate
  lock** button (disabled by default), for owners and co-owners.
- `get_keypad_doors` and `rename_keypad_door`, for a video keypad's doors that
  aren't paired with an opener.
- Talking through a TC camera from Frigate's talk button, through go2rtc's
  `exec` backchannel and a new `/api/myq/talk/<speaker>` endpoint. The user guide
  shows the Frigate configuration.
- A camera's firmware update shows MyQ's release notes.
- Diagnostics show the device list's version and any failed read of these new
  settings, and for a TC camera when Home Assistant first asked for its stream
  and when a player first connected to it.

### Fixed

- A TC camera's `audio_started_after` in diagnostics counts from when the video
  was asked for. When the camera's sound came before its video, it showed the
  host's uptime instead.

## [0.40] - 2026-11-30

### Changed

- TC cameras are asked for the picture the MyQ app chooses. When a camera's own
  video auto-adjust setting is on, it gets the quality, frame rate and size the
  app uses for its model and for the way its video came: for a camera built into
  an opener, 1280-wide pictures at 20 frames a second straight from the camera
  and 15 through MyQ's relay or TLS channel. With the setting off it is asked
  for nothing and keeps its own settings. Cameras built into openers then step
  their quality down when frames go missing, and up when more arrive, as in the
  app. A camera whose details do not say either way is asked for the same
  settings as before.
- A TC camera's audio connection opens at the same time as its video, as in the
  MyQ app, instead of after the first video.
- All of a live view's commands carry one correlation ID, as the app's do, and
  the account's camera service connection sends a keepalive every 35 seconds,
  as the app does, instead of every 20.

### Added

- **Picture in TC camera live video**, in the integration's options, chooses
  what live video asks the account's TC cameras for: as the MyQ app (the
  default), always adjusted for the camera's model and connection, the camera's
  own settings, or the settings earlier releases asked for. It lasts for each
  session only and never changes the camera's saved settings.
- Diagnostics show each camera's listed picture sizes, quality and frame-rate
  ranges, its auto-adjust setting and its own picture settings (`video_quality`).
  A TC live view's transport shows the picture settings sent, the frame rate and
  picture size the video says the camera sends, and, for cameras built into
  openers, the quality reached and the frames a second that arrived.

## [0.39] - 2026-11-29

### Fixed

- Stopping or restarting Home Assistant signs out of MyQ's camera service, after
  ending live video, instead of dropping the connection.

## [0.38] - 2026-11-29

### Added

- Live video in the sidebar panel and MyQ door cards has a **Hold to talk**
  button, as the MyQ app's push-to-talk. TC cameras hear the browser's
  microphone through their Speaker, over the live view's audio connection.
  Cameras on the WebRTC route play in a view of the panel's own, which sends the
  microphone and unmutes it with the camera's microphone buttons. Each talk ends
  on release or after 30 seconds. The button appears only for users allowed to
  control the camera.
- The MyQ live view card talks through TC cameras too: choose the camera's
  speaker in the card editor (`speaker`).
- Diagnostics saved while a TC camera's live video is still starting show how
  long the start has run (`starting_for`) and, under `transport`, the video
  modes tried so far and what the camera answered.

## [0.37] - 2026-11-29

### Added

- A TC camera's diagnostics list how long the picture stood still at each of the
  latest renewals (`renewal_gaps`): from the last video before the camera
  stopped to the first video of the new session.
- A TC camera's diagnostics also count the times its video stopped for 2 seconds
  or more while the session stayed open (`video_pauses`). They list when the
  latest 16 began and how long each lasted (`recent_video_pauses`), and each
  ended session gives its own count.

## [0.36] - 2026-11-29

### Changed

- When a TC camera ends its live stream after streaming for at least a minute,
  a new session starts straight away while players keep their connection, so
  Frigate or a recording sees a short pause instead of the stream ending. The
  camera's diagnostics count these (`sessions_renewed`).
- A camera that stops sending both video and its regular reports is noticed
  after 6 seconds, as the MyQ app does, instead of 30.

### Fixed

- For an account with TC cameras, the connection kept signed in for camera
  status, which live video runs over, now starts even when a live view opened
  first, as Frigate's does at startup. Before, it did not start until every view
  had closed. Meanwhile each view signed in for itself, and camera status
  updates were ignored.

## [0.35] - 2026-11-29

### Added

- A TC camera's diagnostics say whether MyQ's camera service listed the camera
  under its own name or through its opener's serial (`transport.camera_listed_by`),
  and whether the camera also reports MyQ's WebRTC route (`webrtc_listed`).

### Fixed

- A TC camera whose video connection opens but brings no video now moves on to
  the next way of reaching the camera, as the MyQ app does, ending with MyQ's
  TLS video channel. Before, a connection through MyQ's relay that the camera
  never sent anything over counted as working. Each new session then went back
  to the same silent relay and never reached the TLS channel. A way that stays
  silent shows in `transport.mode_results` as `No video came within 5 seconds`.

## [0.34] - 2026-11-29

### Added

- The diagnostics show when MyQ last saw each device go online or offline
  (`online_changed_at`), so a camera or opener that dropped off and reconnected
  shows when it did.

## [0.33] - 2026-11-29

### Added

- A TC camera's diagnostics show whether the camera was still there once its
  video stopped: how many stream reports it sent (`camera_reports`) and how long
  ago the latest came (`camera_report_age`). They also show the latest messages
  MyQ's service sent naming the camera (`camera_messages`), by time and command
  word alone. Each ended session in `recent_sessions` keeps both.

## [0.32] - 2026-11-29

### Added

- A failed sign-in to MyQ's camera service says which step it stopped at:
  connecting to the front door or to the broker it sends the sign-in on to, or
  waiting for either's answer. This shows in a TC camera's start failures and in
  the camera status connection's errors.
- The diagnostics list the camera status connection's latest sign-in attempts
  (`camera_status_attempts`). Each lists when it began, how long it took and its
  result. For one that connected, it also lists how long the connection lasted
  and why it ended.

## [0.31] - 2026-11-29

### Fixed

- A TC camera's live video drops fewer frames. A frame whose pieces are slow to
  arrive, or are being sent again, is now waited for until 20 later frames have
  begun (about a second of video), as in the MyQ app. Before, it was given up
  after 0.4 seconds or 8 frames, even when no later frame was waiting on it.

## [0.30] - 2026-11-29

### Added

- A TC camera's diagnostics say how each video mode tried turned out
  (`transport.mode_results`). For a UDP connection that timed out, they say how
  far it got: whether the relay answered, and whether the camera did.

### Changed

- For an account with TC cameras, live video and talkback run over the
  connection the integration keeps signed in for camera status, as the MyQ app
  does, instead of signing in for each view. Opening a view no longer waits on
  a sign-in, and the status connection stays open during live video. If that
  connection is down, the view asks for it to reconnect at once, and signs in
  for itself if it cannot. The camera's diagnostics show which it used
  (`transport.signaling`). Camera commands keep their own sign-in.

## [0.29] - 2026-11-29

### Added

- A TC camera's video connection asks the camera to send again the pieces of a
  packet that went missing, as the MyQ app does. A packet missing a piece holds
  the ones after it for 0.4 seconds or 8 packets at most, then is given up. Its
  diagnostics count the requests (`resend_requests`), the packets completed
  that way (`recovered_packets`) and those given up (`abandoned_packets`), and
  pieces that came again or too late (`late_datagrams`) or did not fit their
  packet (`invalid_datagrams`).
- A TC camera's diagnostics list its latest 8 failed starts
  (`recent_start_failures`): when each failed, how long the attempt took, why,
  and whether it was tried again.

### Changed

- A TC camera's video and sound packets are put together by the index each
  piece carries, so pieces that arrive out of order no longer damage a packet.
- A TC camera's connection answers each report from the camera with a
  keepalive on the video port, and asks for 1 MiB socket buffers, as the MyQ
  app does.

### Fixed

- A TC camera's first live view sometimes failed with `Tend legacy video failed
  or timed out` and only worked on a later try. A start that loses its
  connection to MyQ's camera service, or times out on it, is now tried again
  once at once, while the player waits. The reason now says whether it failed
  while signing in or while starting video, and the kind of error.

## [0.28] - 2026-11-29

### Added

- An option, **Sound in TC camera live video** (on by default). Turned off, a
  TC camera's live video doesn't open the camera's audio connection. The
  camera's diagnostics show it as `transport.sound`.

## [0.27] - 2026-11-29

### Added

- A TC camera's diagnostics count camera sessions that could not start, by
  reason (`start_failures`). Before, a failed start left no trace once a later
  one worked. They also time the latest start: seconds until the session opened
  (`start_seconds`) and until its first video (`first_video_after`).
- A TC camera session whose video keeps arriving but can't be read ends with
  its own reason, `Tend camera video arrived but could not be read`, instead
  of `Tend camera stopped sending video`.

### Changed

- A TC camera's diagnostics keep the latest 8 camera sessions
  (`recent_sessions`), each with the time it ended, in place of the latest one
  alone (`last_session`). A long session that ended is no longer hidden by the
  failed attempts after it, and its end can be matched with a recording's clock.

## [0.26] - 2026-11-28

### Added

- A TC camera's diagnostics count the video pieces that came at all
  (`camera_datagrams`), the camera's connection checks left unanswered because
  they came from another of its addresses (`other_address_setup`), and
  datagrams from addresses never given for the camera
  (`unknown_address_datagrams`). A session that gets no video shows which of
  these happened.

### Fixed

- A TC camera's first live video session sometimes got no video and the
  picture took about 40 seconds to appear. A session that brings no video at
  all within 8 seconds is now replaced at once with a new one, while the player
  keeps waiting. It shows in `session_ends` as `The camera sent no video`.

## [0.25] - 2026-11-28

### Added

- A TC camera's diagnostics say why video packets could not be read: pieces
  missing (`incomplete_packets`), or pieces of another packet joined in
  (`overfull_packets`). They count video from another of the camera's addresses
  (`other_address_datagrams`), and keyframes that came before the picture's
  parameter sets, so no player could start from them (`unplayable_keyframes`).

### Changed

- Once a TC camera confirms the way its UDP video comes, the integration takes
  video only from that address, and answers the camera's checks only there. If
  the camera can also reach Home Assistant another way, such as from its public
  address or through MyQ's relay, the two copies are no longer joined into each
  other's packets. If that address sends nothing for two seconds while another
  still does, the video follows the other.

### Fixed

- A TC camera's `lost_packets` no longer starts again from zero when a damaged
  packet arrives.

## [0.24] - 2026-11-28

### Added

- A TC camera's diagnostics count how its camera sessions ended
  (`session_ends`), and keep the latest one's route, packet counts and length
  after it ends (`last_session`). Before, those numbers were only there while a
  session was open.

## [0.23] - 2026-11-28

### Added

- A TC camera's diagnostics count the video packets that never arrived
  (`lost_packets`), beside those received and those that arrived damaged. The
  user guide explains how to read which way the video comes.

### Changed

- A TC camera's stream keeps one clock across camera sessions. When a session
  ends and the next one starts, players that stayed connected through Home
  Assistant's go2rtc, such as Frigate, see the stream's time carry on instead of
  starting again.

## [0.22] - 2026-11-28

### Added

- Device pages show the device's serial number under **Device info**.
- The user guide explains how to record a TC camera in Frigate, through Home
  Assistant's go2rtc.

### Changed

- A camera's unique ID is now its serial number, without the MyQ account ID.
  In Home Assistant 2026.5 and later, Home Assistant's go2rtc names the stream
  after it: `myq_<serial>_camera`. The previous name held the account ID and
  percent-encoded colons, so go2rtc couldn't serve the stream by name over RTSP.
  Existing cameras keep their entity ID, name and history.
- When a TC camera's live video ends by itself, the reason is written to the log
  once. Live video log lines name the camera's entity ID.

## [0.21] - 2026-11-28

### Changed

- Setup and **Reconnect MyQ** open on the email, password and debug token form
  again, instead of a choice of sign-in method. Browser sign-in is a **Sign in
  with a browser** switch on that form: turn it on and enter only the debug
  token (or leave it blank to use an installed `myq_app_check.json`). Email and
  password aren't needed, and anything typed in them is not sent.

## [0.20] - 2026-11-28

### Added

- Setup and **Reconnect MyQ** open with a choice: **Sign in with email and
  password** or **Sign in with a browser**. Browser sign-in asks only for the
  debug token (or uses an installed `myq_app_check.json`) and checks it with
  Firebase before showing MyQ's sign-in link. Your password is entered only on
  MyQ's page.

### Changed

- When email and password sign-in continues in a browser, the browser sign-in
  screen shows a notice saying why.

## [0.19] - 2026-11-28

### Added

- Browser sign-in. When MyQ's sign-in pages show a browser check, or a screen
  the integration does not handle such as single sign-on, setup and reconnect
  continue with **Sign in with a browser** instead of stopping. Sign in on
  MyQ's page in a browser on a computer, then paste the `com.myqops://android`
  address it tries to open, or the browser console message containing it. The
  debug token already entered proves the app for the code exchange. See
  [browser sign-in](https://github.com/kedube/ha-myq/blob/main/docs/sign-in.md#browser-sign-in).

### Changed

- MyQ's sign-in pages are requested with Chrome's TLS and HTTP/2 profile,
  matching the Chrome identity they already sent, instead of Python's. This
  makes MyQ's browser check less likely to appear.

## [0.18] - 2026-11-27

### Fixed

- Sign-in now verifies the Firebase App Check debug token before sending a
  MyQ password or requesting a verification code. The proof is reused for
  the code exchange and for retries after a mistyped password, and refreshed
  if a long sign-in makes it stale.
- Firebase rate limits now retain their retry delay and show the rate-limit
  error. The cooldown survives retrying or restarting setup, rather than
  allowing another request immediately. A MyQ sign-in cooldown also survives
  restarting setup, for that account only.
- Joining an opener and its separately registered Wi-Fi gateway no longer
  fails on Home Assistant 2026.8, which stopped the integration from loading.

### Changed

- Compatibility checks now run the full test suite on current Home Assistant
  as well as the existing 2026.2.3 baseline. Current HA uses its official
  `pytest-homeassistant` fixtures in a separate environment.
- Dependency checks cover x86-64 and ARM64. Native runners also install the
  integration's requirements in the minimum and current official Home
  Assistant containers, import the platforms and camera libraries, send a
  loopback request through the native HTTP clients, and open the setup form
  without an account.

## [0.17] - 2026-11-25

### Added

- The MyQ panel and door card draw a door that MyQ reports stopped partway as
  partly open, labeled **Partly open**, instead of fully open. MyQ does not
  report how far a door is open, so it is drawn between open and closed.
- Door entities have a `door_state` attribute with MyQ's own door state, so
  automations can tell a door stopped partway (`stopped`) from one that is
  fully open. Home Assistant still shows both as open.

## [0.16] - 2026-11-25

### Fixed

- The MyQ panel's camera live view had no sound, and its speaker button could
  not unmute it. The panel started Home Assistant's player muted, and Home
  Assistant's WebRTC player leaves the sound out of a stream it starts muted.
  The panel now starts it unmuted, as the camera's own dialog does.

## [0.15] - 2026-11-25

### Fixed

- TC camera live views could still have no sound, with the player's speaker
  button unavailable. A view's stream listed an audio track only if the
  camera's sound had begun within five seconds of the session opening;
  otherwise it started without one, and go2rtc never looks for one later. The
  stream now lists its audio from the start and carries silence until the
  camera's sound arrives, so a view no longer waits for the sound to start.

### Added

- Diagnostics show how long the camera's sound took to begin, and how many
  players were told of the sound when they started.

## [0.14] - 2026-11-24

### Fixed

- Live video from TC cameras had no sound, so the player's speaker button stayed
  muted. As the MyQ app does, a live view now opens the camera's audio
  connection with its video, and the stream carries the camera's sound for
  WebRTC players: Opus as the camera sends it, or the camera's G.711 converted
  to Opus. A new view waits up to five seconds for the sound before it starts.
  Home Assistant's HLS player still has no sound from these cameras.
- The **Speaker** failed with "The camera does not name a talkback codec" on
  cameras that list no talkback codec in their details or their Tend login row.
  It now talks in the codec of the camera's own sound, as the app does.

### Changed

- The TC camera stream source is an MPEG transport stream instead of bare
  H.264. The video is still the camera's own, not re-encoded.
- The **Speaker** talks over an open live view's audio connection rather than a
  second one, as the app does.

### Added

- Diagnostics show the codec of the camera's sound, the Opus packets served and
  frames dropped, and the mode and codecs of the camera's audio connection.

## [0.13] - 2026-11-23

### Changed

- A Wi-Fi garage door opener and its built-in gateway have one
  **Connectivity**, **Device type** and **Last state change** entity instead of
  two of each. Connectivity is on only while both are online, and its
  `opener_online` and `gateway_online` attributes show which one is offline.
  The gateway's copies are removed, so automations that used them need to use
  the opener's.
- A camera's **Firmware** entity shows Home Assistant's update icon instead of
  the MyQ logo.

### Fixed

- Cameras built into openers report their power state as a short code (`FP`
  for full power). It was read as unknown, so every live view sent a needless
  wake-up request first, and 0.10 waited for a full-power state that never
  came. The short codes now read as the full names.
- TC cameras that advertise talkback but list no codecs in their details (as
  cameras built into openers do) now get a **Speaker**. It talks in the codec
  the camera's Tend login row lists.

### Added

- Diagnostics show the talkback codecs a TC camera's Tend login row lists.

## [0.12] - 2026-11-23

### Added

- Diagnostics show a sleep mode the integration does not recognise as the
  camera sent it, each camera's speaker capabilities, and whether it has a
  Speaker.

## [0.11] - 2026-11-23

### Fixed

- Fix live video failing with "MyQ camera did not wake up in time". Live video
  no longer waits up to 30 seconds for the camera to report full power, which
  cameras built into openers did not do. It wakes a camera that may be asleep
  the way the MyQ app does for the account: through Tend's video service
  (`wakeup=1|` on the video request) when MyQ enables `enable_vmw_wakeup`,
  otherwise with the wake-up request, and gives the camera 30 seconds to
  answer. This applies to TC cameras and to WebRTC cameras.
- A camera Tend could not wake now says why ("did not wake up in time", "cannot
  be woken right now", "already being woken") instead of a generic refusal.

### Added

- TC camera live video falls back as the MyQ app does when UDP to the camera
  does not get through: UDP through Tend's relay (modes 10/11, for cameras that
  list it), then Tend's TLS video channel (mode 0). A camera without an AES key
  is asked for mode 8, as in the app. Modes MyQ lists as failing for a camera
  are skipped when the account has `enable_connection_mode_override`.
- A **Speaker** media player for TC cameras that advertise talkback. Text to
  speech, media files and audio addresses play through the camera's speaker,
  encoded as Opus or G.711 as the camera allows, over the live view's session
  or a session of its own. On cameras that list stored sounds, the speaker
  also plays those.
- The integration reads the account's MyQ feature flags (`my/features`) to
  decide how live video wakes cameras and which modes to skip.
- Diagnostics show each camera's power state (online, sleep mode and interval,
  battery, hardware model), what the last live-video wake-up did, the account's
  live-video feature flags, and the video modes a TC camera tried and used, so
  a camera that does not stream can be diagnosed.

## [0.10] - 2026-11-23

### Fixed

- Fix every connection to MyQ's video service failing, which left live video,
  the background camera status connection and camera commands (siren, saved
  positions) not working. The service redirects each login to a broker that
  presents the main server's certificate; the broker is now verified against
  that name instead of its own, which never matched.
- Fix TC camera live video (the cameras built into garage door openers, among
  others). Release 0.09 decoded and re-encoded the video inside Home Assistant,
  which is slow on a Raspberry Pi and lowers picture quality. TC cameras are now
  a Home Assistant stream source: Home Assistant's own players (WebRTC through
  its built-in go2rtc, or HLS) play the camera's H.264 unchanged. This has local
  tests only; playback on a physical camera is not yet confirmed.
- Make the TC video exchange as tolerant as clients known to work with these
  cameras: other messages before the login answer, a camera listed under its
  opener, any acceptance message, undecodable service messages, a first
  connection attempt that times out (retried once), video arriving from another
  port or through the service's relay, and partly malformed video packets no
  longer end a session.
- Fix a door, lock, light or settings command being sent to MyQ twice with no
  error shown. The network library re-sends any request when a connection it is
  reusing fails before an answer arrives; commands and session renewals now use
  a connection of their own, and such a failure is reported as "outcome
  unknown" instead.
- Fix a timed siren that could be left sounding: when the request to start it
  had an unknown outcome, when a second press failed, or when "stop" was
  pressed while the camera's details were unavailable. The stop is now
  scheduled before the siren is asked to sound and is cancelled only once a
  stop has been sent.
- Fix live video ending whenever one MyQ poll, or one re-read of that camera's
  details, failed. A camera's last details are kept for up to 30 minutes when a
  re-read fails.
- Fix TC camera video starts that Home Assistant gave up on after 30 seconds
  beginning again from the login on every retry. The start now continues and
  the retry joins it. Turning the camera off, unloading and stopping Home
  Assistant end a start immediately instead of waiting up to 90 seconds, and
  stopping Home Assistant now closes camera sessions.
- Fix the Home Assistant log filling with "does not generate unique IDs" errors,
  one per poll, after an entity ID was renamed, and entities that are disabled
  being built and refused again on every poll.
- Fix every device-targeted `myq.*` action failing with "device not found" for
  a garage door once a helper entity (template, threshold and similar) was
  attached to its device.
- Fix a camera setting showing its old value for up to 15 minutes after a
  successful change when a poll ran during the change, and a camera's pushed
  status update being overwritten by a poll already in progress.
- Fix MyQ WebRTC live views using memory without limit while a viewer's browser
  could not complete its connection, and a camera reporting "busy" until
  restart after one viewer's connection failed or a start hit an unexpected
  error.
- Fix a session renewal that MyQ had already answered being lost when the
  integration was unloaded at that moment, which then required signing in again.
- Fix a reconnect delay for the background camera connection that only ever
  grew, reaching 15 minutes after four ordinary disconnects.
- Fix an unreadable saved session failing setup with an error instead of asking
  for a new sign-in.
- Smaller fixes: a signed MyQ WebRTC address written without a path was
  rejected; a long recording playlist was silently cut short; a recording
  thumbnail was served without checking that the event belongs to the selected
  camera; an accessory could be renamed to an existing name by adding a space;
  a rate-limited command was watched as if it might have run; removing a device
  while the integration was not loaded raised an error; and malformed values
  from MyQ in several places raised a Python error instead of a MyQ one.

### Changed

- A camera whose serial starts with `TC` always uses the stream-source route,
  whatever it reports about MyQ's WebRTC capability. Other cameras with that
  capability keep the integration's WebRTC relay.
- TC live video is video only and has no in-view pan/tilt or siren buttons. Its
  camera session is shared by everything reading the stream and closes about 15
  seconds after the last reader stops. Home Assistant stream features such as
  `camera.record` now apply to TC cameras.
- Diagnostics report each camera's live video route, the TC stream source's
  counters and last error, and whether the camera status connection is up, so a
  download shows where live video stopped. No addresses or identifiers are
  included.
- A failed session renewal is not sent again for 30 seconds, and never again
  with a session MyQ has ended. A request answered "unauthorized" within five
  minutes of a renewal fails by itself instead of renewing again, so one
  endpoint that always refuses cannot rotate the session on every poll.
- The actions that only read (`myq.get_*`), pan/tilt, saved positions and the
  siren no longer discard cached roles and camera details and force a full poll.
- Door clip links for the Activity entity are read again only when the door's
  history changes, or while a recent event may still be waiting for its clip.
- TC video is accepted only on a UDP port the camera has confirmed. A TC
  session that provides no playable keyframe within 25 seconds ends with that
  reason in diagnostics, which now also count records that were not H.264.
- Siren and saved-position commands for a TC camera use its open video session
  when there is one, instead of a second login beside it.
- Home Assistant 2026.11's entry-scoped device lookups are used throughout,
  which removes its deprecation warnings for this integration.
- The documentation is rewritten and reduced to the README, a
  [sign-in guide](https://github.com/kedube/ha-myq/blob/main/docs/sign-in.md),
  a [user guide](https://github.com/kedube/ha-myq/blob/main/docs/user-guide.md),
  an [API reference](https://github.com/kedube/ha-myq/blob/main/docs/api.md) and
  [development notes](https://github.com/kedube/ha-myq/blob/main/docs/development.md).
  The research notes and generated route catalogs are no longer published.

## [0.09] - 2026-11-22

## [0.08] - 2026-11-22

### Fixed

- Preserve the device list's top-level `parent_device_id` so Wi-Fi opener/gateway
  pairs merge when MyQ supplies that parent relationship instead of `gateway_id`.
  Diagnostics now distinguish unmatched pairs from blocked registry merges without
  exposing device identifiers.
- Accept JSON-quoted debug tokens, copied `debug_token` lines, and registration
  JSON objects in the sign-in form. Only the extracted credential is sent to
  Firebase; malformed pasted JSON is rejected before sign-in.

## [0.07] - 2026-11-22

### Changed

- Combine an explicitly linked Wi-Fi garage opener and its built-in Wi-Fi gateway
  into one Home Assistant device. Existing entities and their IDs are preserved;
  gateway diagnostics move under the opener. Shared or unrelated hubs stay separate.
  Device-target actions and sidebar status use the opener within the combined device.

### Added

- A masked **Debug token** field follows email and password in setup and
  reauthentication. Entering a registered token uses bundled public Firebase app
  metadata without a separate JSON installation. The token is not saved;
  existing registration files remain available when the field is blank.
- A private install ZIP can include both the integration and an existing App Check
  registration, installing them together into Home Assistant's configuration
  directory. Public release archives continue to exclude registration credentials.

## [0.06] - 2026-11-22

### Fixed

- Check the private App Check registration before sending credentials or asking
  for MFA. Missing, unreadable and invalid registration files now have distinct
  messages with installation guidance, separate from Firebase service failures.

## [0.05] - 2026-11-22

### Fixed

- Fix "Invalid handler specified" when opening MyQ setup with curl_cffi 0.17
  already installed. Pass browser aliases to its public session API instead of
  importing the internal `normalize_browser_type` helper removed in that version.
- Fix the rate-limit cooldown escalating too fast and not clearing. A single 429
  without a `Retry-After` header was counted twice (once by the transport, once
  by the client), doubling the back-off step per response, and a native MyQ host's
  streak never reset after a later success, so the cooldown stayed elevated. Each
  429 now advances the streak once, and any non-429 response clears it.

## [0.04] - 2026-11-22

### Added

- Katherine Dubé's sidebar panel, dashboard door card and customizable animated
  door artwork, reused with permission. Includes appearance and layout settings,
  camera views, activity, translations and open-door warnings.
- Panel inventory uses this integration's account-scoped entity IDs, associated
  camera devices and Home Assistant read permissions. Sidebar options apply
  without reloading the MyQ connection.

### Changed

- Email/password sign-in now acquires Firebase App Check proof automatically
  using a private registered debug-provider configuration. Proof is cached with
  expiry checks and attached only to the one-time code exchange. Firebase
  acquisition was verified; a complete MyQ sign-in is still unverified.
- Hosted form requests use the unified authorization flow and mobile Chrome
  identity from the working-reference behavior. Credential/OTP field variants,
  email MFA selection, checked controls and post-MFA consent are supported,
  including resuming authorization after consent returns HTTP 200.
- Native OAuth and MyQ API requests use a measured Android TLS/HTTP2
  profile through curl_cffi, now a runtime dependency. Cookie isolation and
  native connection-pool cleanup are covered by local tests.
- The selected model is corrected from the emulator's display name to its actual
  Build.MODEL. The private `myq_app_check.json` registration is excluded from
  source control and release archives; install it in HA's configuration directory.

## [0.03] - 2026-11-21

### Changed

- Connect MyQ now opens directly to email and password. Setup and reauthentication
  no longer offer browser handoff, refresh-token import, or manual app-verification
  token fields. MFA and automatic session renewal remain available. This UI change
  does not resolve MyQ's browser challenge or app-verification requirement.

### Fixed

- Native authentication and MyQ API requests now use an Android device-format
  User-Agent, the app's gzip/header defaults, and no browser cookies or client
  hints. OAuth forms use the Android client's encoding. Browser navigation keeps
  its separate identity. This does not supply App Check proof or establish a
  successful login; Android TLS and HTTP/2 equivalence remain unverified.

### Removed

- The "One-time MyQ sign-in link" setup option. MyQ's link page,
  `https://www.myliftmaster.com/ids/auth/onetime-login`, now says web login is
  no longer supported and to use the mobile app instead.

## [0.02] - 2026-11-21

### Fixed

- Adding the integration failed with "Config flow could not be loaded: 500
  Internal Server Error" on Home Assistant 2026.7 and later. Those versions pin
  a newer PyAV than aiortc 1.14.0 allows, so the requirement could not be
  installed. The integration now requires aiortc 1.16.0.

## [0.01] - 2026-11-21

First public release. Nothing in it has been tested against a
real MyQ account yet; see the [README](https://github.com/kedube/ha-myq/blob/main/README.md) for what that means.

### Added

- Garage doors and gates, lamps, locks, linked thermostats and cameras, with the
  MyQ app's safety checks, health sensors, opener and lock settings, recordings,
  live video and two-way audio. See [devices](https://github.com/kedube/ha-myq/blob/main/docs/user-guide.md#devices-and-entities) and
  [cameras](https://github.com/kedube/ha-myq/blob/main/docs/user-guide.md#cameras).
- Sign-in through a browser helper with an App Check token, a one-time MyQ
  sign-in link, or an existing refresh token. Deleting the integration ends its
  MyQ session.
- Account management actions for accessories, lock PINs, guests, camera
  schedules, alerts and device names. See [actions](https://github.com/kedube/ha-myq/blob/main/docs/user-guide.md#actions).
- Translations into German, Spanish, French, Italian, Japanese, Dutch, Polish,
  Brazilian Portuguese and Simplified Chinese, including entity names, select
  options and error messages.
- An integration icon (a neutral garage drawing, not MyQ's logo).

### Changed

These follow a review of the integration against the MyQ Android app's code.

- Settings and actions are offered by account role, as the app's screens do, and
  the account you created counts as yours even when MyQ's role data cannot be
  read. The app never uses the per-account permission lists, so the integration
  no longer does either.
- Thermostat changes round targets as the app does, instead of refusing values
  Home Assistant converted from another unit. They keep the heating and cooling
  gap by moving the other target and carry the fan inside the mode change. The
  thermostat is re-read two seconds after a change. Off is always offered.
- Guests can be given only the device types the app offers them. Accessory
  names follow the app's 24-character, no-duplicates rule. Enabled camera
  schedules may not overlap.
- Fewer requests: camera details, opener settings, alert rules, roles and the
  accounts list are re-read on longer intervals, as the app reads them only when
  a screen opens. The poll interval is at least 60 seconds. Repeated rate limits
  back off up to an hour, and a cooldown survives setup retries.

### Known limitations

- Removing a guest, or taking a video keypad away from one, does not delete the
  guest's keypad PINs; the app does, through a service this integration cannot
  reach. Remove them in the MyQ app first.
- The integration's domain is `myq`, the same as Home Assistant's own MyQ
  integration, which was removed in 2023, and other MyQ custom integrations. It
  replaces any of them installed in `custom_components/myq`. Entries the removed
  integration left behind fail to set up with a message to delete them.
- Signing in has not worked yet; see the [sign-in guide](https://github.com/kedube/ha-myq/blob/main/docs/sign-in.md).
