/** Camera snapshots with on-demand live video through Home Assistant's own camera player. */

import { h, icon, moreInfo, relativeTime, supportsFeature, toast } from "./dom.js";
import { currentLocale, t } from "./i18n.js";
import { TendTalk, WebRtcView } from "./talk.js";

/** Matches the integration's shared 30-second snapshot cache, so polling never adds cloud requests. */
const REFRESH_MS = 30000;
const STREAM_FEATURE = 2;
/** One press talks for at most this long, as the integration's own limit. */
const TALK_MS = 30000;
let playerReady;

/** Load Home Assistant's camera player element if no other page has loaded it yet. */
function ensureCameraPlayer() {
  if (customElements.get("ha-camera-stream")) return Promise.resolve(true);
  playerReady ??= (async () => {
    try {
      const helpers = await /** @type {any} */ (window).loadCardHelpers?.();
      await helpers?.importMoreInfoControl?.("camera");
    } catch {
      // The timeout below decides whether the player became available.
    }
    const defined = await Promise.race([
      customElements.whenDefined("ha-camera-stream").then(() => true),
      new Promise((resolve) => setTimeout(() => resolve(false), 8000)),
    ]);
    if (!defined) playerReady = undefined;
    return defined;
  })();
  return playerReady;
}

export class CameraView {
  constructor(host) {
    this.host = host;
    this.entityId = null;
    this.stateObj = null;
    this.hass = null;
    this.active = false;
    this.live = false;
    this._liveFailed = false;
    this._liveRequest = 0;
    this._visible = true;
    this._timer = 0;
    this._capturedAt = 0;
    this._attemptedAt = 0;
    this._loading = false;
    /** Home Assistant's camera player element while live video plays. @type {any} */
    this._player = null;
    this._image = h("img", { class: "camera-image", alt: "" });
    this._message = h("div", { class: "camera-message" });
    this._updated = h("span", { class: "camera-updated" });
    this.el = h("div", { class: "camera" }, this._image, this._message, this._updated);
    this._liveLabel = h("span");
    this._liveIcon = icon("mdi:play");
    this.liveButton = h(
      "button",
      { class: "glass-button wide", type: "button", onclick: () => this.toggleLive() },
      this._liveIcon,
      this._liveLabel,
    );
    this.expandButton = h(
      "button",
      { class: "glass-button", type: "button", onclick: () => moreInfo(this.host, this.entityId) },
      icon("mdi:arrow-expand"),
    );
    /** How the camera talks, from the panel payload; null if it cannot or the user may not. */
    this.talk = null;
    this._talking = false;
    this._talkGeneration = 0;
    this._talkTimer = 0;
    /** @type {TendTalk | null} */
    this._tendTalk = null;
    /** The live view of a WebRTC camera that talks, in place of Home Assistant's player. */
    /** @type {WebRtcView | null} */
    this._webrtc = null;
    this._talkLabel = h("span");
    this.talkButton = h(
      "button",
      {
        class: "glass-button wide talk",
        type: "button",
        "aria-pressed": "false",
        onpointerdown: (event) => {
          event.preventDefault();
          if (event.button !== 0) return;
          this.talkButton.setPointerCapture?.(event.pointerId);
          this._talkStart();
        },
        onpointerup: () => this._talkEnd(),
        onpointercancel: () => this._talkEnd(),
        onlostpointercapture: () => this._talkEnd(),
        onkeydown: (event) => {
          if (event.key !== " " && event.key !== "Enter") return;
          event.preventDefault();
          if (!event.repeat) this._talkStart();
        },
        onkeyup: (event) => {
          if (event.key !== " " && event.key !== "Enter") return;
          event.preventDefault();
          this._talkEnd();
        },
        oncontextmenu: (event) => event.preventDefault(),
      },
      icon("mdi:microphone"),
      this._talkLabel,
    );
    /** Buttons for the host to place in its own toolbar. */
    this.controls = h(
      "span",
      { class: "camera-controls" },
      this.liveButton,
      this.talkButton,
      this.expandButton,
    );
    this._observer = new IntersectionObserver((entries) => {
      this._visible = entries.some((entry) => entry.isIntersecting);
      this._schedule();
    });
    this._onVisibility = () => {
      if (document.hidden) this._talkEnd();
      this._schedule();
    };
    this._onBlur = () => this._talkEnd();
  }

  setEntity(entityId) {
    if (entityId === this.entityId) return;
    this.entityId = entityId;
    this.stateObj = null;
    this._capturedAt = 0;
    this._attemptedAt = 0;
    this.el.classList.remove("has-image");
    this._stopLive();
  }

  /** @param {import("./types.js").TalkPayload | null | undefined} talk */
  setTalk(talk) {
    const next = talk ?? null;
    if (JSON.stringify(next) === JSON.stringify(this.talk)) return;
    // A view opened for the old way of talking is no use for the new one.
    if (this.live) this._stopLive();
    this.talk = next;
    this._render();
  }

  update(hass) {
    this.hass = hass;
    const stateObj = hass.states[this.entityId];
    const changed = stateObj !== this.stateObj;
    this.stateObj = stateObj;
    if (this._player) {
      this._player.hass = hass;
      if (changed) this._player.stateObj = stateObj;
    }
    if (changed) {
      if (!this.available && this.live) this._stopLive();
      this._render();
      // A fresh access token arrives with the state; use it for the first image.
      if (this.active && !this._timer) this._schedule();
    }
  }

  get available() {
    return Boolean(this.stateObj) && this.stateObj.state !== "unavailable";
  }

  get canStream() {
    return this.available && supportsFeature(this.stateObj, STREAM_FEATURE);
  }

  activate() {
    if (this.active) return;
    this.active = true;
    this._observer.observe(this.el);
    document.addEventListener("visibilitychange", this._onVisibility);
    window.addEventListener("blur", this._onBlur);
    this._render();
    this._schedule();
  }

  deactivate() {
    if (!this.active) return;
    this.active = false;
    this._observer.disconnect();
    document.removeEventListener("visibilitychange", this._onVisibility);
    window.removeEventListener("blur", this._onBlur);
    clearTimeout(this._timer);
    this._timer = 0;
    this._stopLive();
  }

  destroy() {
    this.deactivate();
    this.el.remove();
  }

  tick() {
    this._renderTime();
  }

  /** Fetch a new snapshot now instead of waiting for the next scheduled one. */
  refreshNow() {
    this._attemptedAt = 0;
    this._schedule();
  }

  /** Load one snapshot outside the schedule; resolves to a decoded image, or null if none came. */
  async snapshot() {
    if (!this.available) return null;
    const image = this._newImage();
    if (!image) return null;
    try {
      await image.decode();
      return image;
    } catch {
      return null;
    }
  }

  _newImage() {
    const picture = this.stateObj?.attributes?.entity_picture;
    if (!picture) return null;
    const path = `${picture}${picture.includes("?") ? "&" : "?"}_=${Date.now()}`;
    const image = new Image();
    image.alt = "";
    image.src = typeof this.hass?.hassUrl === "function" ? this.hass.hassUrl(path) : path;
    return image;
  }

  async toggleLive() {
    if (this.live) {
      this._stopLive();
      this._schedule();
      return;
    }
    if (!this.canStream) return;
    const request = ++this._liveRequest;
    this._liveFailed = false;
    this._render();
    if (this.talk?.route === "webrtc") {
      // Started within the click, so the browser lets its sound play.
      this._startWebRtc(this.talk);
      return;
    }
    const ready = await ensureCameraPlayer();
    if (request !== this._liveRequest || !this.active || this.live || !this.canStream) return;
    if (!ready) {
      moreInfo(this.host, this.entityId);
      return;
    }
    const player = /** @type {any} */ (document.createElement("ha-camera-stream"));
    player.className = "camera-player";
    // Older frontends read hass directly; newer ones use context from the page.
    player.hass = this.hass;
    player.stateObj = this.stateObj;
    // Not muted, as in HA's own camera dialog: HA's WebRTC player drops the audio track
    // of a player created muted, leaving no sound to unmute. Live video starts from a click.
    player.muted = false;
    player.controls = true;
    player.allowExoPlayer = true;
    player.fitMode = "contain";
    player.setAttribute("controls", "");
    player.setAttribute("allow-exoplayer", "");
    player.addEventListener("stream-type-changed", (event) => {
      // HA may fall back to snapshots after live video fails. Undefined means setup is pending.
      if (this._player !== player || event.detail?.type !== "mjpeg") return;
      this._stopLive(true);
      this._schedule();
    });
    this._player = player;
    this.live = true;
    // update() restarts snapshots only while no timer is set, so clear the ID along with the timer.
    clearTimeout(this._timer);
    this._timer = 0;
    this.el.append(player);
    this._render();
  }

  /** Home Assistant's player only receives, so a WebRTC camera that talks gets a view of its own. */
  _startWebRtc(talk) {
    const view = new WebRtcView(this.hass, this.entityId, talk, () => {
      if (this._webrtc !== view) return;
      this._stopLive(true);
      this._schedule();
    });
    this._webrtc = view;
    this.live = true;
    clearTimeout(this._timer);
    this._timer = 0;
    this.el.append(view.el);
    this._render();
    view.start();
  }

  _stopLive(failed = false) {
    ++this._liveRequest;
    this._talkEnd();
    this._tendTalk?.close();
    this._tendTalk = null;
    const webrtc = this._webrtc;
    this._webrtc = null;
    webrtc?.close();
    this._player?.remove();
    this._player = null;
    this.live = false;
    this._liveFailed = failed;
    this._render();
  }

  get _canTalk() {
    return this.live && Boolean(this.talk) && (this.talk?.route !== "webrtc" || Boolean(this._webrtc));
  }

  /** Talk while the button is held: the camera listens until it is released. */
  async _talkStart() {
    if (this._talking || !this._canTalk || document.hidden) return;
    const talk = /** @type {import("./types.js").TalkPayload} */ (this.talk);
    this._talking = true;
    const generation = ++this._talkGeneration;
    this._renderTalk("connecting");
    try {
      let started;
      if (talk.route === "tend") {
        // Its microphone stays open, muted, until the live view stops.
        this._tendTalk ??= new TendTalk(this.hass, /** @type {string} */ (talk.speaker), () =>
          this._talkEnd(),
        );
        started = await this._tendTalk.start();
      } else {
        started = await /** @type {WebRtcView} */ (this._webrtc).talk(true);
      }
      if (!started || generation !== this._talkGeneration) return;
      this._renderTalk("talking");
      this._talkTimer = setTimeout(() => this._talkEnd(), TALK_MS);
    } catch (error) {
      if (generation !== this._talkGeneration) return;
      this._talkEnd();
      toast(this.host, talkMessage(error));
    }
  }

  _talkEnd() {
    if (!this._talking) return;
    this._talking = false;
    this._talkGeneration++;
    clearTimeout(this._talkTimer);
    this._tendTalk?.stop();
    this._webrtc?.talk(false).catch(() => {});
    this._renderTalk("idle");
  }

  _renderTalk(state) {
    this.talkButton.dataset.state = state;
    this.talkButton.setAttribute("aria-pressed", String(state !== "idle"));
  }

  _schedule() {
    clearTimeout(this._timer);
    this._timer = 0;
    if (!this.active || this.live || document.hidden || !this._visible || !this.available) return;
    const due = Math.max(0, this._attemptedAt + REFRESH_MS - Date.now());
    this._timer = setTimeout(() => {
      this._timer = 0;
      this._refresh();
    }, due);
  }

  async _refresh() {
    if (this._loading) return;
    const image = this._newImage();
    if (!image) return;
    this._loading = true;
    this._attemptedAt = Date.now();
    image.className = "camera-image";
    try {
      await image.decode();
      if (this.active && !this.live) {
        this._image.replaceWith(image);
        this._image = image;
        this.el.classList.add("has-image");
        this._capturedAt = Date.now();
      }
    } catch {
      // Keep the previous image and try again on the normal schedule.
    } finally {
      this._loading = false;
      this._render();
      this._schedule();
    }
  }

  _render() {
    const hasImage = this.el.classList.contains("has-image");
    this.el.classList.toggle("live", this.live);
    this._message.textContent = !this.available
      ? t("camera.unavailable")
      : this._liveFailed
        ? t("camera.live_failed")
        : hasImage || this.live
          ? ""
          : t("camera.loading");
    this.liveButton.hidden = !this.canStream;
    this._liveLabel.textContent = this.live ? t("camera.stop_live") : t("camera.live");
    this._liveIcon.setAttribute("icon", this.live ? "mdi:image-outline" : "mdi:play");
    this.liveButton.setAttribute("aria-pressed", String(this.live));
    this.talkButton.hidden = !this._canTalk;
    this._talkLabel.textContent = t("camera.talk");
    if (!this._talking) this._renderTalk("idle");
    this.expandButton.title = t("camera.expand");
    this.expandButton.setAttribute("aria-label", t("camera.expand"));
    this.expandButton.disabled = !this.stateObj;
    this._renderTime();
  }

  _renderTime() {
    const show = this._capturedAt && !this.live && this.el.classList.contains("has-image");
    this._updated.hidden = !show;
    if (show) {
      this._updated.textContent = t("camera.updated", { time: relativeTime(this._capturedAt, currentLocale()) });
    }
  }
}

/** What to tell the person when talking failed. */
function talkMessage(error) {
  const code = /** @type {any} */ (error)?.code;
  if (code === "unsupported") return t("camera.microphone_unavailable");
  if (code === "blocked") return t("camera.microphone_blocked");
  const detail = /** @type {any} */ (error)?.detail;
  return detail ? `${t("camera.talk_failed")} ${detail}` : t("camera.talk_failed");
}
