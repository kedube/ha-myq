/**
 * Talk through a camera from this browser, as the MyQ app's push-to-talk. No imports: the
 * MyQ live view card loads this module too, from /myq/talk.js.
 *
 * TC cameras (TendTalk): the microphone is turned into 16 kHz PCM by talk-worklet.js and sent
 * to the integration over Home Assistant's websocket (myq/camera/talk), which passes it to the
 * camera's Speaker. WebRTC cameras (WebRtcView): a live view of the view's own, whose audio
 * sender carries silence until the first press brings in the microphone; the camera's two
 * microphone buttons unmute and mute it.
 */

const READY_MS = 20000;
const START_MS = 45000;

/** Why talking failed: "unsupported" (no microphone here), "blocked" (not allowed), or "failed". */
export class TalkError extends Error {
  /** @param {"unsupported" | "blocked" | "failed"} code @param {string} [detail] */
  constructor(code, detail = "") {
    super(detail || code);
    this.code = code;
    this.detail = detail;
  }
}

/**
 * Ask for the microphone, with the browser's echo cancellation so the camera's own sound is not
 * sent back to it. Browsers offer it only over HTTPS or on localhost.
 * @returns {Promise<MediaStream>}
 */
export async function openMicrophone() {
  if (!navigator.mediaDevices?.getUserMedia) throw new TalkError("unsupported");
  try {
    return await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      video: false,
    });
  } catch (error) {
    const name = /** @type {any} */ (error)?.name;
    if (name === "NotAllowedError" || name === "SecurityError") throw new TalkError("blocked");
    throw new TalkError("failed", /** @type {any} */ (error)?.message ?? "");
  }
}

function stopTracks(stream) {
  stream?.getTracks().forEach((track) => track.stop());
}

/** A TC camera's talk: the microphone stays open between presses until close(). */
export class TendTalk {
  /**
   * @param {any} hass
   * @param {string} speaker The camera's Speaker entity.
   * @param {() => void} [onEnded] Called when the talk ends by itself (its time limit, a failure).
   */
  constructor(hass, speaker, onEnded) {
    this.hass = hass;
    this.speaker = speaker;
    this.onEnded = onEnded;
    /** @type {MediaStream | null} */
    this.microphone = null;
    /** @type {AudioContext | null} */
    this._context = null;
    /** @type {AudioWorkletNode | null} */
    this._node = null;
    this._preparing = null;
    this._handler = 0;
    this._generation = 0;
    this._unsubscribe = null;
    this._settle = null;
    // Counts close(): a microphone granted after the talk was closed is given back.
    this._closes = 0;
  }

  /** Open the microphone and its processing once; later presses reuse them. */
  prepare() {
    this._preparing ??= this._prepare().catch((error) => {
      this._preparing = null;
      throw error;
    });
    return this._preparing;
  }

  async _prepare() {
    const closes = this._closes;
    const microphone = await openMicrophone();
    let context;
    try {
      // Closed while the browser asked for the microphone: nothing may keep it open.
      if (closes !== this._closes) {
        stopTracks(microphone);
        return;
      }
      context = new AudioContext();
      await context.audioWorklet.addModule(new URL("./talk-worklet.js", import.meta.url).href);
      if (closes !== this._closes) {
        stopTracks(microphone);
        context.close().catch(() => {});
        return;
      }
      const node = new AudioWorkletNode(context, "myq-talk");
      node.port.onmessage = (event) => this._send(event.data);
      context.createMediaStreamSource(microphone).connect(node);
      // The processor leaves its output silent; connected so every browser runs it.
      node.connect(context.destination);
      this.microphone = microphone;
      this._context = context;
      this._node = node;
    } catch (error) {
      stopTracks(microphone);
      context?.close().catch(() => {});
      throw new TalkError("failed", /** @type {any} */ (error)?.message ?? "");
    }
  }

  /**
   * Talk until stop(). Resolves true once the camera listens, or false if stop() came first;
   * rejects with a TalkError if the talk cannot start.
   */
  async start() {
    const generation = ++this._generation;
    await this.prepare();
    if (generation !== this._generation) return false;
    if (this._context?.state === "suspended") await this._context.resume().catch(() => {});
    const ready = new Promise((resolve, reject) => {
      this._settle = { resolve, reject };
    });
    let unsubscribe;
    try {
      unsubscribe = await this.hass.connection.subscribeMessage(
        (event) => this._event(generation, event),
        { type: "myq/camera/talk", entity_id: this.speaker },
      );
    } catch (error) {
      this._settle = null;
      throw new TalkError("failed", /** @type {any} */ (error)?.message ?? "");
    }
    if (generation !== this._generation) {
      unsubscribe().catch?.(() => {});
      return false;
    }
    this._unsubscribe = unsubscribe;
    const timer = setTimeout(() => this._settle?.reject(new TalkError("failed")), READY_MS);
    try {
      await ready;
    } catch (error) {
      if (generation === this._generation) this.stop();
      throw error;
    } finally {
      clearTimeout(timer);
    }
    return generation === this._generation;
  }

  _event(generation, event) {
    if (generation !== this._generation) return;
    if (event.type === "ready") {
      this._handler = event.handler_id;
      this._settle?.resolve();
    } else if (event.type === "error") {
      this._settle?.reject(new TalkError("failed", event.message ?? ""));
    } else if (event.type === "ended") {
      this.stop();
      this.onEnded?.();
    }
  }

  /** @param {Int16Array} samples */
  _send(samples) {
    const socket = this.hass.connection.socket;
    if (!this._handler || !socket || socket.readyState !== 1) return;
    const message = new Uint8Array(1 + samples.byteLength);
    message[0] = this._handler;
    message.set(new Uint8Array(samples.buffer, samples.byteOffset, samples.byteLength), 1);
    socket.send(message);
  }

  /** Stop talking. Nothing more is sent before the subscription ends, which finishes the talk. */
  stop() {
    this._generation++;
    this._handler = 0;
    this._settle?.resolve();
    this._settle = null;
    const unsubscribe = this._unsubscribe;
    this._unsubscribe = null;
    if (unsubscribe) Promise.resolve().then(unsubscribe).catch(() => {});
  }

  /** Stop talking and close the microphone, also one still being opened. */
  close() {
    this._closes++;
    this.stop();
    this._node?.disconnect();
    this._context?.close().catch(() => {});
    stopTracks(this.microphone);
    this.microphone = null;
    this._context = null;
    this._node = null;
    this._preparing = null;
  }
}

/**
 * A WebRTC camera's live view with a microphone, as the MyQ live view card's: Home Assistant's own
 * player only receives. Only the camera's first viewer can talk.
 */
export class WebRtcView {
  /**
   * @param {any} hass
   * @param {string} entityId The camera.
   * @param {{ microphone_on: string, microphone_off: string }} buttons
   * @param {() => void} onFailed Called once if the view cannot start or stops working.
   */
  constructor(hass, entityId, buttons, onFailed) {
    this.hass = hass;
    this.entityId = entityId;
    this.buttons = buttons;
    this.onFailed = onFailed;
    this.el = document.createElement("video");
    this.el.className = "camera-player";
    this.el.autoplay = true;
    this.el.playsInline = true;
    this.el.controls = true;
    this.el.setAttribute("playsinline", "");
    this.closed = false;
    /** @type {RTCPeerConnection | null} */
    this._peer = null;
    /** @type {RTCRtpSender | null} */
    this._sender = null;
    /** @type {AudioContext | null} */
    this._context = null;
    /** @type {MediaStream | null} */
    this.microphone = null;
    this._session = null;
    this._candidates = [];
    this._remoteCandidates = [];
    this._messages = Promise.resolve();
    this._unsubscribe = null;
    this._timer = 0;
    this._grace = 0;
    this._talking = false;
    this._talkGeneration = 0;
  }

  /** Open the view. Call from the click that asked for it, so the browser lets sound play. */
  async start() {
    this._timer = setTimeout(() => this._fail(), START_MS);
    try {
      // A silent track holds the audio sender's place until the microphone is wanted.
      this._context = new AudioContext();
      const silence = this._context.createMediaStreamDestination();
      const config = await this.hass.callWS({
        type: "camera/webrtc/get_client_config",
        entity_id: this.entityId,
      });
      if (this.closed) return;
      const peer = (this._peer = new RTCPeerConnection(config?.configuration || {}));
      peer.addTransceiver("video", { direction: "recvonly" });
      const [track] = silence.stream.getAudioTracks();
      this._sender = peer.addTransceiver(track, { direction: "sendrecv", streams: [silence.stream] }).sender;
      const output = new MediaStream();
      this.el.srcObject = output;
      peer.ontrack = (event) => {
        if (this.closed) event.track.stop();
        else output.addTrack(event.track);
      };
      peer.onicecandidate = (event) => {
        if (this.closed || !event.candidate) return;
        const candidate = event.candidate.toJSON();
        if (this._session) this._sendCandidate(candidate);
        else if (this._candidates.length < 128) this._candidates.push(candidate);
        else this._fail();
      };
      peer.onconnectionstatechange = () => {
        clearTimeout(this._grace);
        if (["failed", "closed"].includes(peer.connectionState)) this._fail();
        // "disconnected" often recovers by itself (Wi-Fi roam, brief loss); allow 5 s.
        else if (peer.connectionState === "disconnected")
          this._grace = setTimeout(() => {
            if (peer.connectionState !== "connected") this._fail();
          }, 5000);
      };
      await peer.setLocalDescription(await peer.createOffer());
      if (this.closed) return;
      const unsubscribe = await this.hass.connection.subscribeMessage(
        (message) => {
          this._messages = this._messages.then(() => this._message(message)).catch(() => this._fail());
        },
        { type: "camera/webrtc/offer", entity_id: this.entityId, offer: peer.localDescription?.sdp },
      );
      // Closing meanwhile must still end Home Assistant's side of the session.
      if (this.closed) unsubscribe().catch?.(() => {});
      else this._unsubscribe = unsubscribe;
    } catch {
      this._fail();
    }
  }

  async _message(message) {
    const peer = this._peer;
    if (this.closed || !peer) return;
    if (message.type === "session") {
      this._session = message.session_id;
      for (const candidate of this._candidates.splice(0)) await this._sendCandidate(candidate);
    } else if (message.type === "answer") {
      await peer.setRemoteDescription({ type: "answer", sdp: message.answer });
      for (const candidate of this._remoteCandidates.splice(0)) await peer.addIceCandidate(candidate);
      clearTimeout(this._timer);
      try {
        Promise.resolve(this.el.play?.()).catch(() => {});
      } catch {
        // The controls let the person start it.
      }
    } else if (message.type === "candidate") {
      if (peer.remoteDescription) await peer.addIceCandidate(message.candidate);
      else if (this._remoteCandidates.length < 128) this._remoteCandidates.push(message.candidate);
      else throw new Error("Too many candidates");
    } else if (message.type === "error") {
      throw new Error("Camera session failed");
    }
  }

  async _sendCandidate(candidate) {
    try {
      await this.hass.callWS({
        type: "camera/webrtc/candidate",
        entity_id: this.entityId,
        session_id: this._session,
        candidate,
      });
    } catch {
      this._fail();
    }
  }

  /**
   * Unmute or mute the microphone. The camera's button is pressed before the microphone is
   * turned on, and the microphone off before the button is pressed. Resolves true once talking,
   * false if released meanwhile; rejects with a TalkError if talking is not possible.
   * @param {boolean} on
   */
  async talk(on) {
    const generation = ++this._talkGeneration;
    if (!on) {
      const was = this._talking;
      this._talking = false;
      this.microphone?.getTracks().forEach((track) => (track.enabled = false));
      if (was) await this._press(this.buttons.microphone_off).catch(() => {});
      return false;
    }
    if (this.closed || !this._sender) throw new TalkError("failed");
    if (!this.microphone) {
      const microphone = await openMicrophone();
      const [track] = microphone.getAudioTracks();
      track.enabled = false;
      if (this.closed) {
        stopTracks(microphone);
        return false;
      }
      this.microphone = microphone;
      await this._sender.replaceTrack(track);
    }
    if (generation !== this._talkGeneration) return false;
    this._talking = true;
    try {
      await this._press(this.buttons.microphone_on);
    } catch (error) {
      this._talking = false;
      throw new TalkError("failed", /** @type {any} */ (error)?.message ?? "");
    }
    if (generation !== this._talkGeneration || this.closed) {
      // Released while the camera was asked: never turn the microphone on afterwards.
      await this._press(this.buttons.microphone_off).catch(() => {});
      return false;
    }
    this.microphone.getTracks().forEach((track) => (track.enabled = true));
    return true;
  }

  _press(entityId) {
    return this.hass.callService("button", "press", { entity_id: entityId });
  }

  _fail() {
    if (this.closed) return;
    this.close();
    this.onFailed();
  }

  /** Stop the view and close the microphone. */
  close() {
    if (this.closed) return;
    this.closed = true;
    this._talkGeneration++;
    clearTimeout(this._timer);
    clearTimeout(this._grace);
    if (this._talking) this._press(this.buttons.microphone_off).catch(() => {});
    this._talking = false;
    stopTracks(this.microphone);
    this.microphone = null;
    this._peer?.close();
    this._context?.close().catch(() => {});
    this.el.srcObject = null;
    this.el.remove();
    // Home Assistant closes the camera session when the offer subscription ends.
    const unsubscribe = this._unsubscribe;
    this._unsubscribe = null;
    if (unsubscribe) Promise.resolve().then(unsubscribe).catch(() => {});
  }
}
