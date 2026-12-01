# Using the integration

- [Devices and entities](#devices-and-entities)
- [How updates work](#how-updates-work)
- [Cameras](#cameras)
- [Recordings](#recordings)
- [Actions](#actions)
- [Diagnostics and privacy](#diagnostics-and-privacy)

## Devices and entities

The integration finds the devices in every MyQ account your sign-in can see.
An entity is created only for what MyQ reports for a device: a missing field, or
a capability the device does not advertise, gets no entity. Devices added in the
app appear on a later poll. A device that MyQ stops returning for three polls in
a row is removed from Home Assistant.

Seeing a device does not mean you can control it. As in the app, each setting
and action is offered to the account roles the app offers it to (for example,
opener and camera settings to the account owner only), and every change checks
your current role first.

### Supported devices

| Device | Entities and controls | Not supported |
| --- | --- | --- |
| **Garage door openers** | Cover with open/close and door state. A door stopped partway is open, with its `door_state` attribute `stopped`. Owner settings: **Opener light timer**, **Time to close**, **Motion activated opener light** and **Disable remotes**. | Stop, position, switching the work light directly |
| **Virtual (learned) doors** | Cover and door-sensor status. Monitor-only unless changed in the app. | Control while monitor-only |
| **Gates and commercial doors** | Cover with open/close. | Stop, position, pedestrian or hold-open modes |
| **Lamps** | Light with on/off. | Brightness or colour |
| **Cameras** | Camera entity, settings, controls and recordings. Owners of a standalone camera also get its **Location**. See [cameras](#cameras). | Live video on cameras that are neither TC cameras nor on MyQ's WebRTC route |
| **Wi-Fi and partner locks** | Lock with lock/unlock and state. Wi-Fi lock owners and co-owners also get **Automatic lock delay**, **Door sensor**, and a **Calibrate lock** button (disabled by default) while the lock hasn't found which way its bolt turns. | Bluetooth-only operations, partner-lock settings |
| **Gateway-connected locks** | Lock with lock/unlock and state. Owners get **Auto relock** and **Auto relock delay**. Lock PINs through [actions](#actions). | Bluetooth-only operations |
| **Linked thermostats** | Climate entity with the thermostat's modes, fan modes and setpoint limits, and what it is doing. It can be turned off and on (by voice assistants, the tile card's power button or `climate.turn_off` and `climate.turn_on`); turning it on goes back to the mode it last ran in. Owners also get **Temperature unit** and the **Temperature alert** with its **low** and **high** limits. Presets and schedules can be read through an action. | Changing presets or schedules |
| **Wi-Fi chimes** | Owners get **Chime volume** and **Status light**. | Choosing chime sounds |
| **Video keypads** | Owners and co-owners get the wrong-PIN lockout settings (see below). Doors not paired with an opener can be renamed through an action. | Pairing doors |
| **Gateways, hubs, remotes, wall controls and other devices** | A device-type sensor and any diagnostics MyQ reports. An opener's paired accessories can be managed through actions. | Controls, pairing, Wi-Fi setup |

A garage door can't be operated while it is offline, its position is unknown,
it is monitor-only, locked out after wrong PIN attempts or reporting a work-light
error, or (for a virtual door) while its sensor reports a fault. Opening and
closing also need MyQ's unattended open and close permissions when the opener
reports them. A thermostat or a lock can be controlled only while MyQ reports it
as managed.

When MyQ refuses a request and says why, the error shows MyQ's own explanation,
as the app does.

### Diagnostic entities

These appear when MyQ reports the value:

- **Connectivity and power:** connectivity, offline reason, Wi-Fi signal,
  battery level, low battery, backup battery, and for cameras power source and
  charging.
- **Doors:** door state, last state change, door cycles, faults and fault
  codes, door sensor faults, and an unpaired work light.
- **Locks:** lock state, lock connection, door contact (**Door**), orientation,
  calibration problems, automatic-lock and door-sensor settings, and wrong-PIN
  lockout. A **Clear PIN lockout** button (disabled by default) is available to
  owners and co-owners while a lockout is active.
- **Wrong-PIN lockout:** on keypads and locks that report it, owners and
  co-owners get **Wrong-PIN lockout** (on or off), **Wrong-PIN attempts** (3, 5,
  7 or 10) and **Wrong-PIN lockout time** (1 to 30 minutes).
- **Firmware:** an update entity for locks, openers and cameras that report
  firmware versions. It shows that an update exists; installing is done in the
  app. While a camera installs an update, the entity shows it installing. For a
  camera with an update waiting, the update dialog shows MyQ's release notes. A camera's firmware entity uses Home Assistant's update icon rather than
  the MyQ logo.
- **Every device:** a **Device type** sensor, which also shows your account role
  and the device's linked camera, opener or gateway.

Door cycles and battery levels keep long-term statistics.

### Activity, alerts and accessories

- **Activity** event entities (one per door, lamp and lock, disabled by default)
  fire an event for each new history entry. `event_type` is the device event,
  such as `open` or `locked`, and `activity` is the kind of entry. For an opener
  with a camera, a door event also carries `recording`, the media ID of the clip
  the door started, when MyQ has it by the time the entry is first seen. While
  any Activity entity is enabled, each full poll reads one history page per
  account.
- **Alert: …** switches turn each MyQ notification rule on or off. A rule that
  is one half of a linked pair, such as a camera rule tied to a door's, changes
  together with the other half, on the other device, as in the app.
- **Smart Secure**, for the account owner, turns the account's Smart Secure on or
  off: cameras that see a person close doors, lock locks, sound a siren or turn
  on a light during their schedules. It is set up in the MyQ app (it needs a
  subscription) and appears on its first camera, moving to another camera if
  the cameras it uses change. Its attributes list the cameras
  and actions, and when a snooze ends. Snoozing and schedules are
  [actions](#actions).
- **Accessory battery** sensors for an opener's remotes and keypads are disabled
  by default; the `get_accessories` action creates them. While one of an
  opener's battery sensors is enabled, its accessories are read every five
  minutes.

### How devices are grouped

A Wi-Fi garage door opener and its built-in gateway share one Home Assistant
device, named after the opener, with the diagnostics of both. The device has
one **Connectivity**, **Device type** and **Last state change** entity, from
the opener. Connectivity is on only while both the opener and its gateway are
online; its `opener_online` and `gateway_online` attributes show which one is
offline. The gateway adds its Wi-Fi signal and any other diagnostics the
opener does not report.

Openers that were added before this was supported are combined automatically;
entity IDs and customizations are kept. The gateway's own Connectivity, Device
type and Last state change entities are removed, so automations that used them
need to use the opener's. Automations that targeted the gateway's device need
to target the combined device.

A camera built into an opener is listed under that opener. Standalone hubs and
gateways stay separate devices. A device can be deleted from Home Assistant only
after MyQ no longer returns it.

## How updates work

- **Polling.** Device state is read on the poll interval (60 seconds by
  default; 60–900 in the integration's options). Things the app reads only when
  you open a screen are read less often: camera details every 15 minutes, or
  when the camera reports a change; opener settings, alert rules, account
  roles, camera locations, Smart Secure and voice deterrent voices every 30
  minutes; the account's feature flags every hour; the list of accounts every 6
  hours. A change made from Home Assistant re-reads what it changed straight
  away: a camera setting re-reads only that camera. A change MyQ refuses
  re-reads everything, the account roles included, as a role may have changed.
- **After a command**, or while a poll shows a door or lock moving, that
  device's account is re-read every 5 seconds until the device reaches its
  target state, for up to 30 seconds (locks), 60 (openers and lamps), 90
  (virtual doors) or 120 (gates and commercial doors).
- **Commands are sent once.** A command is never queued or repeated, except one
  that MyQ refused because the session needed renewing, which is sent again
  after renewal. If a command times out, its outcome is reported as unknown; the
  next reported state is what counts.
- **Rate limits.** When MyQ answers "too many requests", nothing is sent to that
  MyQ service until its requested wait is over. Repeated limits without a stated
  wait back off from one minute to an hour.
- **Partial failures.** A failed camera, settings or management read does not
  make working door or lock entities unavailable. When one of MyQ's services
  does not answer in time, its other reads wait for the next poll instead of
  each waiting for the timeout. What they read before stays shown, and the read
  that got no answer is sent after the others at the next poll. A read MyQ
  refuses is not sent again for five minutes, or until what it reads is changed
  from Home Assistant; its error stays in the diagnostics meanwhile.
- **Sessions** renew automatically. See [sign-in](sign-in.md#staying-signed-in).

## Cameras

Cameras need camera discovery switched on in the integration's options (it is
on by default). Each camera MyQ returns gets a camera entity.

### Snapshots

- **Battery cameras** reuse the camera's latest image so they are not woken for
  every snapshot. They take a new one if that image can't be loaded, has no
  capture time or is at least 24 hours old, while the battery is above 10% and
  wake on motion is on.
- **Other cameras**, including opener cameras, take a new image and fall back
  to the latest one.
- **During a live view** on MyQ's WebRTC route, a snapshot is the newest frame
  of that view.

Images are cached for 60 seconds. The `image_captured_at` attribute shows when
the image was taken, and `image_source` shows `cloud` or `live`.

To save an image, use Home Assistant's `camera.snapshot` action with a path
your configuration allows:

```yaml
action: camera.snapshot
target:
  entity_id: camera.garage_camera
data:
  filename: /config/www/garage.jpg
```

### On, off and availability

A camera that can be switched off has an on/off control. It counts as off only
when it reports itself off, and shows no image while off. A sleeping battery
camera stays available while MyQ shows it offline, because opening a live view
wakes it.

### Live video

Open the camera entity, or a dashboard card with live view. A sleeping camera
is woken as the view opens, which can take several seconds. How the video
reaches you depends on the camera.

**TC cameras.** Cameras whose serial number starts with `TC`, including those
built into garage door openers, are an ordinary Home Assistant stream source.
The integration receives the camera's H.264 video and passes it to Home
Assistant unchanged, with the camera's sound, and Home Assistant plays it with
WebRTC (through its built-in go2rtc) or HLS. The video is not re-encoded, so
the load on the Home Assistant host is small.

- The camera's sound plays through WebRTC, in the camera's own dialog and in
  the MyQ panel's live view; the player's speaker button mutes it. Home
  Assistant's dashboard cards play live video muted, without sound, and its
  HLS player carries no sound from these cameras.
- The camera's audio connection opens at the same time as its video, as in the
  MyQ app. The view starts with the picture; if the sound is not there yet, it
  joins once the audio connection is open, and until then the sound is silent. A camera
  that sends G.711 sound has it converted to Opus; one that sends Opus is
  passed on as it is.
- **Sound in TC camera live video**, in the integration's options, is on by
  default. Turned off, live video never opens the camera's audio connection
  and carries no sound. The camera's speaker still works. The camera's
  diagnostics show it as `transport.sound`.
- No in-view pan/tilt or siren buttons. Talk through the camera with its
  [speaker](#speaker).
- Every viewer, and every Home Assistant feature reading the stream, shares one
  camera session. It closes about 15 seconds after the last one stops.
- The video comes over UDP, straight from the camera or through MyQ's relay.
  Where UDP is blocked, or connects but brings no video within 5 seconds, it
  falls back, as the MyQ app does, to MyQ's encrypted TLS video channel. Each
  fallback adds some seconds before the picture appears.
  `transport.mode_results` shows `No video came within 5 seconds` for a way
  that connected but stayed silent.
- The way that last brought a camera's video is tried first for the next hour,
  so a camera reached only through the relay or the TLS channel does not wait
  for the ways that fail for it. `transport.mode_preferred` shows it. If it
  fails, the usual order is tried, and the next start begins with that order.
- A start that reached the camera but got no video any way is tried again once
  straight away, as is one that lost its connection to MyQ's camera service.
- When MyQ's camera service stops answering without closing the connection
  (after a router restart or an internet failover, for example), Home
  Assistant closes it within about a minute and a half and signs in again.
- Live video runs over the connection the integration keeps signed in for the
  account's camera status, as the MyQ app does, so opening a view needs no
  sign-in. In the camera's diagnostics, `transport.signaling` is `shared`, or
  `own` when the view had to sign in for itself because that connection could
  not open. When Home Assistant stops, live video ends first, then that
  connection signs out.
- The picture each camera is asked for follows the MyQ app. When the camera's
  own video auto-adjust setting is on, it is asked for the quality, frame rate
  and size the app chooses for its model and for the way its video came: a
  camera built into an opener, for example, gets 1280-wide pictures at 20 frames
  a second straight from the camera and 15 through MyQ's relay or TLS channel.
  With the setting off it is asked for nothing and keeps its own settings. A
  camera whose details do not say either way is asked for what earlier releases
  asked for (quality 3, 20 frames a second, its first listed size).
  **Picture in TC camera live video**, in the integration's options, can choose
  otherwise for every camera on the account: always adjust for the camera's
  model and connection, whatever its own setting; keep the camera's own
  settings; or ask for the earlier releases' settings. Each request lasts for
  the session only: the camera's saved settings, which the MyQ app also uses,
  stay as they were, and `transport.picture` shows the choice in use. For cameras
  built into openers, when the app's choice was asked for, the quality then goes
  down a step when a quarter or more
  of the frames the camera sends fail to arrive, and up a step when a fifth more
  arrive, as in the app. `transport.video_settings` lists the latest 8 settings
  sent (when, in UTC, and the values), `transport.camera_fps` and
  `transport.camera_picture` what the video itself says the camera sends,
  `transport.quality` the quality reached by those steps, and
  `transport.received_fps` the frames a second that arrived over the latest 5
  seconds. `video_quality` shows the camera's model, its auto-adjust setting,
  the picture sizes and quality and frame-rate ranges it lists, and its own
  quality, frame rate and size.
- MyQ's camera service lists each camera with the details its video needs.
  `transport.camera_listed_by` is `alias` when it listed the camera under the
  camera's own name, or `opener` when the camera was found through the serial
  of the opener it is built into. `webrtc_listed` says whether the camera also
  reports MyQ's WebRTC route; these cameras use the route above either way.
- While video is playing, the camera's diagnostics show which way it comes,
  under `live_video_source`. `media_path` is `local` (straight from the camera
  on your network), `remote` (from the camera's public address), `relay`
  (through MyQ's relay) or `tcp_relay` (the TLS video channel).
  `transport.modes_tried` lists the video modes tried, in order: 9 or 8 straight
  to the camera, 10 or 11 through the relay, 0 the TLS channel.
  `transport.mode_results` says how each turned out: `connected`, or why not,
  such as the camera not answering the video request, or how far a UDP
  connection got (the relay did not answer; the relay named the camera, which
  did not answer; the camera answered but did not confirm).
  `camera_packets`, `lost_packets` and `unreadable_packets` count the video
  packets received whole, missing, and received whole but not readable. Of the
  unreadable ones, `incomplete_packets` were shorter than they say and
  `overfull_packets` longer.
- Each video packet comes in pieces, which are put back in order. When a piece
  of a packet is missing once a later packet has begun, the integration asks
  the camera to send it again, as the MyQ app does, and the later packets wait
  for it until 20 of them have begun (about a second of video), however long
  that takes. `resend_requests` counts
  those requests, `recovered_packets` the packets completed that way, and
  `abandoned_packets` those given up with pieces still missing.
  `late_datagrams` counts pieces that came again or too late, and
  `invalid_datagrams` pieces whose header did not fit their packet.
- Once the camera confirms the way its video comes,
  only that address is used; `other_address_datagrams` counts the video pieces
  another of the camera's addresses sent meanwhile, which are left out, and
  `other_address_setup` the camera's connection checks from another address,
  which go unanswered. `camera_datagrams` counts the video pieces that came at
  all, and `unknown_address_datagrams` those from an address never given for
  the camera, which are dropped.
  `camera_reports` counts the reports the camera sends about its stream every
  few seconds. `camera_report_age` is the number of seconds since the latest
  one, so a session whose video stopped shows whether the camera was still
  reporting.
  `transport.camera_messages` lists the latest 10 messages MyQ's service sent
  naming the camera, the latest first: when each came (UTC) and its command
  word alone (`other` for anything else).
  `unplayable_keyframes` counts keyframes that came before the picture's
  settings (its parameter sets), so no player could start from them. These are
  the diagnostics file's, not attributes of the camera entity.
- `start_failures` counts camera sessions that could not start, by reason.
  `recent_start_failures` lists the latest 8: when each failed (UTC), how many
  seconds the attempt took, why, and whether it was tried again at once.
  `start_seconds` is how long the latest session took to open after a player
  asked for it, and `first_video_after` how long until its first video. No
  player shows a picture before that video arrives.
  While a session is still starting, `starting` is true and `starting_for` is
  how many seconds the start has run; a start gives up after 150 seconds.
  `transport` then shows the video modes tried so far and their results.
- `session_ends` counts how camera sessions ended: `idle` (nobody was
  watching), `stopped` (turned off or stopped by Home Assistant), or the reason a
  session ended by itself. `Tend camera stopped sending video` means no video
  came for 30 seconds, or neither video nor the camera's reports for 6 seconds,
  as the MyQ app judges a camera gone; `Tend camera video arrived but could not be read` means
  the video kept coming but none of it could be read. `recent_sessions` keeps
  the latest 8 sessions, the latest first, after they are gone: when each ended
  (UTC), its route, packet counts, length in seconds, start times, how many
  video records and keyframes it served or could not, the camera's reports and
  the messages naming the camera (`camera_messages`).
- Home Assistant's stream features work, including `camera.record` and
  **Preload camera stream**. Preloading keeps the camera streaming all the time;
  leave it off unless you want that.
- A session starts when the camera's first video arrives, and a player waiting
  for it starts from that first picture.
- Some cameras end a live stream on their own after several minutes. When the
  camera stops sending, or its video or the connection to MyQ's camera service
  drops, after the session has streamed for at least a minute, a new session is
  started straight away while players keep their connection. Each player goes
  on from the new session's first keyframe, so a recording or Frigate sees a
  short pause instead of the stream ending. A session refused by MyQ, or whose
  camera could not be woken, ends instead. `sessions_renewed` counts renewals;
  `session_ends` counts each by why the session ended, such as `Tend camera
  stopped sending video`. `renewal_gaps` lists the latest 8 pauses in seconds,
  the latest first: from the last video before each renewal to the first video
  after it.
- A camera can also stall for a while without ending its session. Any gap of 2
  seconds or more between two pieces of a session's video counts in
  `video_pauses`. `recent_video_pauses` lists the latest 16, the latest first:
  when each began (UTC) and how many seconds it lasted. Each of `recent_sessions`
  counts its own.
- A start that loses its connection to MyQ's camera service, or times out on
  it, is tried again once straight away, so the player keeps waiting. The
  reason names where it failed. For a sign-in, it also names the step it
  stopped at, such as `Tend legacy video failed while signing in: waiting for
  the broker's answer (TimeoutError)`. A sign-in connects to MyQ's front door,
  which sends it on to a broker. The step is connecting to either, or waiting
  for its answer. The status connection's errors name the step the same way.
- If the camera can't be reached, or a session ends by itself without being
  renewed, Home Assistant's player shows an error and may retry. The
  integration waits 15 seconds before the next camera session, writes each reason to the log once with the camera's
  entity ID, and shows the last error in the camera's diagnostics.
- The video is served on an address only the Home Assistant host can reach. Its
  port and path change when Home Assistant restarts. In Home Assistant 2026.5
  and later, Home Assistant's go2rtc names the stream `myq_<serial>_camera`,
  after the camera's serial number; earlier releases name it after the entity
  ID.

**Cameras with MyQ's WebRTC capability.** Other cameras that advertise MyQ's
WebRTC capability are relayed to the browser over WebRTC. The integration
re-encodes the video for each viewer, which uses CPU on the Home Assistant host.
These cameras keep their audio features.

- Up to four people can watch one camera at once, sharing one MyQ session. A
  viewer who arrives while the session is starting or closing waits for it (up
  to 30 seconds), then joins it or starts the next one. A fifth viewer is told
  the camera is busy.
- A view ends when the last viewer closes it, or after ten minutes. Reopen the
  camera to start a new one. A failed view does not reconnect by itself.
- A WebRTC-capable browser is needed. There is no RTSP or HLS address, no
  casting and no `camera.record`.

Cameras that are neither TC cameras nor on the WebRTC route have snapshots and
recordings only.

**Both routes.** Live video stops when the camera is switched off, goes offline
or is removed, and when the integration unloads or Home Assistant stops. A
failed MyQ poll while video is playing does not stop it. If live video fails,
the MyQ panel and door card say so and go back to snapshots; press **Live**
again to retry.

**Network.** Home Assistant needs outbound HTTPS and outbound TCP port 5104 to
MyQ's video service (Tend). TC cameras also need UDP to Tend's relay and,
ideally, to the camera on your network; video comes through the relay when the
camera can't be reached directly. The WebRTC route needs access to the AWS
servers MyQ supplies for each session. Viewing from outside your network uses
Home Assistant's normal WebRTC setup.

### Frigate

[Frigate](https://frigate.video) can record a TC camera by reading its stream
from Home Assistant's go2rtc over RTSP. This needs Home Assistant 2026.8 or
later.

1. In the camera entity's settings, turn on **Preload camera stream**. Home
   Assistant then hands the stream to its go2rtc as it starts, so the stream is
   there whenever Frigate connects. The camera streams all the time.
2. On the camera's device page, find its serial number under **Device info**.
   The stream is named `myq_<serial>_camera`.
3. Make the stream reachable from Frigate. Home Assistant's go2rtc accepts RTSP
   only on `127.0.0.1:18554` on the Home Assistant host, with no password.
   - If Frigate shares the host's network, the stream is
     `rtsp://127.0.0.1:18554/myq_<serial>_camera`.
   - If Home Assistant runs in Docker with host networking and Frigate is on a
     Docker bridge network, forward the port to the bridge's address on the
     host, and start the forward at every boot:

     ```sh
     socat TCP-LISTEN:18554,bind=172.17.0.1,reuseaddr,fork TCP:127.0.0.1:18554
     ```

     `172.17.0.1` is the address of Docker's default bridge; use the address of
     the network Frigate is on. The stream is then
     `rtsp://172.17.0.1:18554/myq_<serial>_camera`. Anything that can reach
     that address can read every camera stream in Home Assistant's go2rtc.
4. Add the camera to Frigate's configuration. Through Frigate's own go2rtc, one
   connection to Home Assistant serves recording, detection and Frigate's live
   view:

   ```yaml
   go2rtc:
     streams:
       garage:
         - rtsp://172.17.0.1:18554/myq_<serial>_camera
         - "ffmpeg:garage#audio=aac"
   cameras:
     garage:
       ffmpeg:
         inputs:
           - path: rtsp://127.0.0.1:8554/garage
             input_args: preset-rtsp-restream
             roles:
               - record
               - detect
   ```

The stream carries H.264 video and Opus sound. Frigate's default recording
settings convert the sound to AAC. The `ffmpeg:garage#audio=aac` line adds an
AAC copy for Frigate's MSE live player, which needs AAC; its WebRTC player plays
the Opus sound as it is.

### Camera controls

Buttons appear for the controls a camera advertises:

| Control | Notes |
| --- | --- |
| Pan, tilt, zoom and stop | Need an open live view on the WebRTC route. Each press moves one step; a stop follows after one second. |
| **Go to …** saved positions | One button per position saved in the app. No live view needed; they also work while one is open. |
| Sound siren, stop siren | No live view needed; they also work while one is open. The siren is stopped after ten seconds. |
| Enable and mute microphone | Need an open live view on the WebRTC route. The microphone mutes itself after 30 seconds. |

Any account role can use these controls, as in the app. The timed stops are sent
by Home Assistant; they are not confirmations from the camera.

Camera settings appear as switches, numbers and selects when the camera
advertises them: microphone, motion detection and sensitivity, speaker and siren
volume, image orientation, night vision, status LED, doorbell chime and chime
type, PTZ auto tracking, wake on motion, power saver, voice deterrent and its
voice (chosen while it is on), and camera lights and their brightness. A sleeping
camera is woken before a setting is changed.

### Two-way audio

While a camera's live video plays in the **MyQ** sidebar panel or a MyQ door
card, hold **Hold to talk** (or Space or Enter) to speak through the camera, as
with the MyQ app's push-to-talk. The button appears for cameras that can talk,
for users allowed to control the camera.

- TC cameras talk through their **Speaker**, over the live view's audio
  connection. The first press asks for microphone permission; the microphone
  then stays open, muted, until the live view stops. The button turns red once
  the camera is listening. Home Assistant holds about 0.1 s of sound before
  sending it on. If more than 0.2 s builds up after a network hiccup, a moment
  of speech is skipped rather than delaying the rest of the talk.
- Cameras on the WebRTC route play in a live view of the panel's own, which
  sends the microphone on the same connection and unmutes it with the camera's
  microphone buttons. With several viewers, only the first viewer can talk.
- Releasing the button, leaving the tab or 30 seconds ends each talk. The
  browser's echo cancellation keeps the camera's own sound out of the
  microphone.
- Browsers allow microphone access only over HTTPS or on localhost.
- On a narrow screen with three or more doors, the panel shows compact cards.
  A compact card's camera opens Home Assistant's camera dialog, which has no
  **Hold to talk**. The layout button at the top of the panel (**Compact
  view**) switches to full cards; each browser keeps its own choice.

The **MyQ live view** card talks too. It loads automatically; add it to a
dashboard and choose the camera in the card editor, then the camera's speaker
for a TC camera or its two microphone buttons for a camera on the WebRTC route.
In YAML:

```yaml
type: custom:myq-live-card
entity: camera.garage_camera
speaker: media_player.garage_camera_speaker
```

```yaml
type: custom:myq-live-card
entity: camera.front_camera
microphone_on: button.front_camera_enable_microphone_for_30_seconds
microphone_off: button.front_camera_mute_microphone
```

**Start view** opens video and audio without a microphone. **Start with
microphone** asks for microphone permission and starts muted; hold **Hold to
talk** (or Space or Enter) to speak. Releasing it, leaving the tab, the
30-second limit or closing the view mutes the microphone. A TC camera's talk
that fails leaves the video playing.

#### Talking from Frigate

Frigate's talk button can talk through a TC camera's **Speaker** too. Frigate's
go2rtc hands the microphone to a command (its `exec` backchannel), and Frigate's
FFmpeg posts it to Home Assistant at `/api/myq/talk/<speaker entity ID>`. This
needs:

- The camera's stream in Frigate, set up as in [Frigate](#frigate).
- A Home Assistant [long-lived access token](https://www.home-assistant.io/docs/authentication/#your-account-profile)
  from a user allowed to control the Speaker.
- `GO2RTC_ALLOW_ARBITRARY_EXEC=true` in the Frigate container's environment:
  Frigate turns `exec` sources off unless it is set. It lets go2rtc's
  configuration run any command, so keep that configuration private.
- Frigate's [two-way talk](https://docs.frigate.video/configuration/live/#two-way-talk)
  requirements: WebRTC set up in Frigate, and Frigate opened over HTTPS.

Add the `exec` line to the camera's stream in Frigate's configuration, with the
token, the address Frigate reaches Home Assistant at, and the Speaker's entity
ID. The entity ID is in the Speaker's settings: on the camera's device page,
select **Speaker**, then the settings (gear) button.

```yaml
go2rtc:
  streams:
    garage:
      - rtsp://172.17.0.1:18554/myq_<serial>_camera
      - "ffmpeg:garage#audio=aac"
      - 'exec:/usr/lib/ffmpeg/8.0/bin/ffmpeg -hide_banner -loglevel error -fflags nobuffer -f alaw -ar 8000 -ac 1 -i - -f s16le -ar 16000 -ac 1 -flush_packets 1 -method POST -headers "Authorization: Bearer <token>" http://172.17.0.1:8123/api/myq/talk/media_player.garage_camera_speaker#backchannel=1#audio=alaw/8000'
```

go2rtc in Frigate's container does not find `ffmpeg` by name, so the command
names Frigate's own FFmpeg by its full path: `/usr/lib/ffmpeg/8.0/bin/ffmpeg`
in Frigate 0.18. `ls /usr/lib/ffmpeg` in the container lists the versions the
image includes.

The browser sends G.711 (`alaw/8000`); FFmpeg turns it into the 16 kHz 16-bit
mono PCM the integration takes. The camera is asked to listen only once sound
arrives, so Frigate checking the stream does not open it. go2rtc runs the
command as soon as talk is turned on, so the request waits up to a minute for
the browser's first sound. A talk ends when Frigate's talk button is turned off,
when no audio has arrived for 5 seconds (Frigate sends silence too while the
button is on), after 5 minutes, or when another talk takes the Speaker. While it
lasts, the Speaker plays nothing else, and it shows **Playing**.

go2rtc runs the command again whenever it exits. If the command cannot start,
for example because FFmpeg is not named by its full path, go2rtc keeps trying:
talk does nothing, or Frigate shows an error and turns talk off with
`exec: Stdin already set` in the browser's console, and go2rtc's log in Frigate
says why the command failed. The same error comes while another browser or
device is talking through the same stream, or for a few seconds after a talk
ends: go2rtc's `exec` source carries one talk at a time.

If the entity ID in the command is not a MyQ Speaker's, talk does nothing:
Home Assistant answers `404`, which FFmpeg does not show, and logs a warning
naming the ID the first time.

To check the way from Frigate to Home Assistant without the browser, send a
10-second tone from Frigate's container, with the same token, address and
entity ID (`frigate` is the container's name):

```sh
docker exec frigate /usr/lib/ffmpeg/8.0/bin/ffmpeg -v error -f lavfi -i sine=frequency=600:duration=10 -f s16le -ar 16000 -ac 1 /tmp/tone.raw
docker exec frigate curl -sS -o /dev/null -w '%{http_code}\n' --limit-rate 32000 -H "Authorization: Bearer <token>" --data-binary @/tmp/tone.raw http://172.17.0.1:8123/api/myq/talk/media_player.garage_camera_speaker
```

The camera plays the tone and `curl` prints `204`. `401` means Home Assistant
did not accept the token, or its user may not control the Speaker; `404` that
no MyQ Speaker has that entity ID; `409` or `503` that the camera could not
take the talk. If the tone plays but Frigate's talk button stays silent, the
browser's microphone is not reaching go2rtc: Frigate's talk goes over WebRTC,
so check that WebRTC works in Frigate (`chrome://webrtc-internals` in Chrome
shows whether the microphone's connection connects and sends audio). The
camera's diagnostics list its recent talks and the requests that brought no
sound (`talks`).

### Speaker

A TC camera that advertises talkback gets a **Speaker** media player. Anything
Home Assistant can play to a media player plays through the camera: text to
speech (`tts.speak`), files from **Media**, or an audio address. For example:

```yaml
action: tts.speak
target:
  entity_id: tts.home_assistant_cloud
data:
  media_player_entity_id: media_player.garage_camera_speaker
  message: The garage door is open.
```

- The integration downloads the audio (up to 10 MB), encodes it for the camera
  and sends at most the first two minutes. MP3, WAV, Ogg, FLAC, AAC and M4A
  files work.
- It talks over an open live view's audio connection, as the MyQ app does, so
  viewers hear the message from the camera. Without a live view it opens the
  camera's audio connection for the duration of the message.
- It encodes for the camera the way the MyQ app does: in the codec the camera
  lists for its speaker, or, when it lists none, in the codec of the camera's
  own sound.
- Playing something new stops what is playing; **Stop** ends it early.
- Talking with **Hold to talk** (see [Two-way audio](#two-way-audio)) goes
  through the Speaker too: it stops what is playing, and the Speaker shows as
  playing while someone talks.
- It needs an account role that can control devices.

A camera that lists sounds stored on it (only some cameras do) offers them when
you browse its speaker. Those sounds also play on cameras on the WebRTC route.

### Status updates

The integration keeps a connection to MyQ's video service. When a camera
reports a change, its details are read again, at most once a minute per camera.
For an account with TC cameras, live video runs over this connection too, so it
stays open while video plays. Otherwise it is read-only and closes while a live
view is open. On its own it never wakes a camera or opens video, and polling
continues alongside it.

The integration's diagnostics show whether the connection is up
(`camera_status_connected`), its last error (`camera_status_error`), and its
latest 8 sign-in attempts (`camera_status_attempts`), the latest first. Each
lists when it began (UTC), how many seconds it took, and its result:
`connected`, or why not. For one that connected, it also lists how many seconds
the connection lasted (`ended_after`) and why it ended (`ended`): `stopped` when
the integration closed it, `closed` when the account's cameras changed, or the
reason it broke.

## Recordings

Recorded clips are in **Media → MyQ recordings**, grouped by integration
entry, account and camera:

- Each clip shows a thumbnail, its local time, its length and detection labels
  (person, vehicle, package, animal, door).
- **Door events** lists clips started by the garage door opening or closing.
- **Older recordings** loads the next page.

What is available depends on MyQ's retention and your subscription. Clips
play through Home Assistant on a short-lived signed address, so the browser
never receives a MyQ token or cloud address. If a clip stops loading after a
long pause, select it again.

## Actions

The integration adds actions under `myq` (**Developer Tools → Actions**). They
need a Home Assistant administrator. Actions that target a device take its Home
Assistant device ID. Each change checks your MyQ role, is sent once, and waits
until MyQ reports it done; a pending or unconfirmed result is reported, not
retried. Actions that return data use Home Assistant's action responses.

| Action | Use |
| --- | --- |
| `get_device_history` | One page of a device's activity, oldest first, with a value for the next page. Not for guests. |
| `get_alerts` | The device's notification rules, whether each is on, and when the account's camera motion snooze ends (`snoozed_until`, empty when none is active). |
| `snooze_alerts`, `cancel_alert_snooze` | Snooze the motion notifications of all the account's cameras, with the app's choices (`two_hours`, `four_hours` or `until_morning`, which is 6:00 the next day in Home Assistant's time zone), or end the snooze. Owners and co-owners. |
| `rename_device` | Rename a device in MyQ (1 to 24 characters). Owner only. |
| `get_accessories` | List an opener's paired remotes and keypads, and create their battery sensors (disabled by default). |
| `rename_accessory`, `remove_accessory`, `assign_accessory` | Manage a paired accessory. Assigning needs an existing guest who already has access to the opener. |
| `set_auto_relock` | Turn a gateway lock's auto relock on or off, with its delay. |
| `set_auto_lock` | Set a Wi-Fi lock's automatic lock delay (30, 60, 90, 120 or 180 seconds), or 0 to turn it off. |
| `set_door_sensor` | Turn a Wi-Fi lock's calibrated door sensor on or off. |
| `get_pins`, `save_pin`, `delete_pin` | Manage a gateway lock's PINs. The PIN is read from a file; see below. |
| `get_guests`, `set_guest_devices`, `remove_guest` | List guests, change which devices a guest can use (keeping their time restrictions), or remove a guest. Unlike the app, these don't delete the guest's keypad PINs; remove those in the app first. |
| `get_schedules` | A camera feature's schedules and configuration IDs. |
| `save_schedule`, `set_schedule_enabled`, `delete_schedule` | Manage camera feature schedules (floodlight, patrol, privacy, voice deterrence). Times are `HH:mm:00` and weekdays lowercase names. Leave out the configuration ID only to create a feature's first configuration. |
| `get_thermostat_programs` | A thermostat's presets and schedules (read only). |
| `get_smart_secure` | The account's Smart Secure configurations: on or off, cameras, actions, snooze and schedules, with their IDs. Owner only. |
| `snooze_smart_secure`, `end_smart_secure_snooze` | Snooze Smart Secure for `two_hours` or `four_hours`, or end the snooze. Owner only. |
| `save_smart_secure_schedule`, `delete_smart_secure_schedule` | Add, change or delete a Smart Secure schedule. Times are local `HH:MM:SS`; an end before the start runs into the next day, and `00:00:00` to `23:59:59` is all day. Deleting the last schedule turns Smart Secure off. Owner only. |
| `get_keypad_doors`, `rename_keypad_door` | A video keypad's doors by button (1 to 9), and renaming a door that isn't paired with an opener (1 to 24 characters). Renaming is for the owner only. |
| `validate_session` | Check that the session works; see below. |

Use the IDs returned by the matching `get_*` action. Many of these have
entities too: the **Disable remotes**, **Auto relock**, **Automatic lock delay**
and **Door sensor** controls, **Alert** and **Smart Secure** switches and the
**Clear PIN lockout** button.

### PIN file

`save_pin` reads the PIN from a file directly in Home Assistant's
configuration directory, so the PIN never appears in action calls, traces or
logs. Create it with permissions `0600`, owned by Home Assistant's user:

```json
{"pin": "123456"}
```

Give the file name, the PIN's display name, the lock, and the existing `pin_id`
when replacing a PIN. Links, other file types and files others can read are
refused. Delete the file afterwards; Home Assistant backups include files left in
its configuration directory.

### Session validation

`myq.validate_session`, given the integration entry's ID, reads the profile,
accounts, devices and roles. With `refresh: true` it also renews the session,
saves the new tokens and checks the account is unchanged. The result has counts
and roles, never credentials or identifiers, and it never operates a device.

### Not available

Device pairing and setup, inviting guests and changing roles, firmware
installation, Bluetooth-only lock operations, setting up Smart Secure, and
creating or deleting notification rules are done in the MyQ app.

## Diagnostics and privacy

- **Diagnostics** (the device or integration's **Download diagnostics**) show
  device types, reported status, when MyQ last saw each device go online or
  offline (`online_changed_at`, in UTC, or `unrecognised` if MyQ sends
  something other than a time), account roles, camera routes, each camera's
  power state (online, sleep mode and interval, battery, hardware model; a sleep
  mode the integration does not recognise is shown as the camera sent it), its
  speaker capabilities (talkback, codecs, stored sounds, and whether it has a
  Speaker), the result of the last live-video wake-up, the account's live-video
  feature flags and the device list's version, a camera's listed picture sizes and its own picture settings,
  when Home Assistant first asked for a TC camera's stream and when a player
  first connected to it, which video and audio modes a TC camera tried and which ones it used, the
  picture settings it was asked for, which way its video comes and how many video packets went missing or
  arrived damaged, how its sessions ended, the codec of its sound, how much of it was served and how long it took
  to begin, how many players were told of the sound when they started, the
  last live-video error, a Speaker's recent talks from a microphone (when each
  began, how long the camera took to listen, how much sound came, how long it
  waited in Home Assistant before being sent, what was dropped to keep it close
  to what was said, and why it ended) and talk requests that brought no sound, and the camera status
  connection's recent sign-in attempts. They leave out tokens, names, serial numbers, account IDs,
  addresses and camera payloads.
- **Tokens** are stored in Home Assistant's configuration entry storage and are
  included in backups. Passwords, debug tokens and verification codes are not
  stored.
- **Video and images** are relayed through Home Assistant: the browser never
  receives a MyQ token, signed address or cloud media address. The integration
  saves no images or video itself.
- **Removing the integration** ends its MyQ session. The phone app and other
  sign-ins stay signed in.
