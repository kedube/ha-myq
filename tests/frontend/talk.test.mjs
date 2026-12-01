/* Hold-to-talk from the camera view, with stand-ins for the microphone, audio processing and WebRTC. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { flush, importFrontend, installClock, installPage, makeHass } from "./support.mjs";

const window = installPage();
customElements.define("ha-camera-stream", class extends HTMLElement {});
window.HTMLMediaElement.prototype.play = async () => {};
const clock = installClock();

/** Microphone tracks handed out, and the error the next request fails with. */
const microphones = [];
let microphoneError = null;
/** While set, a microphone request waits for it, as for the browser's permission prompt. */
let microphoneGate = null;
let workletGate = null;
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {
    mediaDevices: {
      async getUserMedia(constraints) {
        assert.equal(constraints.audio.echoCancellation, true);
        if (microphoneGate) await microphoneGate;
        if (microphoneError) throw microphoneError;
        const track = { kind: "audio", enabled: true, stopped: false, stop() { this.stopped = true; } };
        microphones.push(track);
        return { getTracks: () => [track], getAudioTracks: () => [track] };
      },
    },
  },
});

const contexts = [];
globalThis.AudioContext = class {
  constructor() {
    this.state = "running";
    this.closed = false;
    this.modules = [];
    this.destination = { name: "speakers" };
    this.audioWorklet = {
      addModule: async (url) => {
        if (workletGate) await workletGate;
        this.modules.push(url);
      },
    };
    contexts.push(this);
  }
  createMediaStreamSource(stream) {
    return { stream, connect: (node) => (node.source = stream) };
  }
  createMediaStreamDestination() {
    const track = { kind: "audio", silent: true, enabled: true, stop() {} };
    return { stream: { getAudioTracks: () => [track], getTracks: () => [track] } };
  }
  async resume() {}
  async close() {
    this.closed = true;
  }
};
const nodes = [];
globalThis.AudioWorkletNode = class {
  constructor(context, name) {
    Object.assign(this, { context, name, port: { onmessage: null } });
    nodes.push(this);
  }
  connect(target) {
    this.target = target;
  }
  disconnect() {
    this.disconnected = true;
  }
};
const peers = [];
globalThis.RTCPeerConnection = class {
  constructor(configuration) {
    Object.assign(this, { configuration, transceivers: [], connectionState: "new" });
    peers.push(this);
  }
  addTransceiver(source, options) {
    const sender = {
      track: typeof source === "string" ? null : source,
      async replaceTrack(track) {
        this.track = track;
      },
    };
    const transceiver = { kind: typeof source === "string" ? source : source.kind, ...options, sender };
    this.transceivers.push(transceiver);
    return transceiver;
  }
  async createOffer() {
    return { type: "offer", sdp: "synthetic-offer" };
  }
  async setLocalDescription(value) {
    this.localDescription = value;
  }
  async setRemoteDescription(value) {
    this.remoteDescription = value;
  }
  async addIceCandidate() {}
  close() {
    this.closed = true;
  }
};
globalThis.MediaStream = class {
  constructor() {
    this.tracks = [];
  }
  addTrack(track) {
    this.tracks.push(track);
  }
};

const { CameraView } = await importFrontend("camera-view.js");
const { TendTalk } = await importFrontend("talk.js");
const { loadTranslations, t } = await importFrontend("i18n.js");
await loadTranslations("en");

const TEND = { route: "tend", speaker: "media_player.garage_speaker" };
const WEBRTC = { route: "webrtc", microphone_on: "button.garage_talk", microphone_off: "button.garage_mute" };

function setup(talk) {
  microphoneError = null;
  const subscriptions = [];
  const calls = [];
  const socket = { readyState: 1, sent: [], send: (data) => socket.sent.push([...data]) };
  const connection = {
    socket,
    async subscribeMessage(callback, message) {
      const entry = { callback, message, unsubscribed: 0 };
      subscriptions.push(entry);
      if (message.type === "camera/webrtc/offer") {
        callback({ type: "session", session_id: "session-1" });
        callback({ type: "answer", answer: "synthetic-answer" });
      }
      return async () => {
        entry.unsubscribed++;
      };
    },
  };
  const hass = makeHass({
    states: {
      "camera.garage": {
        entity_id: "camera.garage",
        state: "idle",
        attributes: { supported_features: 2, entity_picture: "/api/camera_proxy/camera.garage?token=t" },
      },
    },
    connection,
    calls,
    callWS: async (message) => {
      calls.push(message.type);
      return { configuration: { iceServers: [] } };
    },
  });
  const host = document.createElement("div");
  document.body.append(host);
  const toasts = [];
  host.addEventListener("hass-notification", (event) => toasts.push(event.detail.message));
  const camera = new CameraView(host);
  host.append(camera.el, camera.controls);
  camera.setEntity("camera.garage");
  camera.setTalk(talk);
  camera.update(hass);
  camera.activate();
  const talks = () => subscriptions.filter((entry) => entry.message.type === "myq/camera/talk");
  return { camera, host, socket, calls, toasts, subscriptions, talks };
}

const press = (button) => button.dispatchEvent(new PointerEvent("pointerdown", { button: 0, pointerId: 1 }));
const release = (button) => button.dispatchEvent(new PointerEvent("pointerup", { button: 0, pointerId: 1 }));

test("a TC camera talks through its speaker while the button is held", async (context) => {
  const { camera, socket, talks } = setup(TEND);
  context.after(() => camera.destroy());
  assert.ok(camera.talkButton.hidden, "talking needs the live view");
  await camera.toggleLive();
  assert.ok(!camera.talkButton.hidden);
  assert.equal(camera.talkButton.textContent, "Hold to talk");

  press(camera.talkButton);
  await flush();
  const [first] = talks();
  assert.deepEqual(first.message, { type: "myq/camera/talk", entity_id: "media_player.garage_speaker" });
  assert.equal(camera.talkButton.dataset.state, "connecting");
  const node = nodes.at(-1);
  assert.equal(node.name, "myq-talk");
  assert.match(contexts.at(-1).modules[0], /\/talk-worklet\.js$/);
  node.port.onmessage({ data: Int16Array.of(5) });
  assert.equal(socket.sent.length, 0, "nothing is sent before the camera listens");

  first.callback({ type: "ready", handler_id: 4 });
  await flush();
  assert.equal(camera.talkButton.dataset.state, "talking");
  assert.equal(camera.talkButton.getAttribute("aria-pressed"), "true");
  node.port.onmessage({ data: Int16Array.of(1, -2) });
  assert.deepEqual(socket.sent, [[4, 1, 0, 254, 255]], "the handler's byte, then 16-bit samples");

  release(camera.talkButton);
  await flush();
  assert.equal(first.unsubscribed, 1, "letting go finishes the talk");
  assert.equal(camera.talkButton.dataset.state, "idle");
  node.port.onmessage({ data: Int16Array.of(1) });
  assert.equal(socket.sent.length, 1, "nothing is sent once released");

  const opened = microphones.length;
  press(camera.talkButton);
  await flush();
  talks()[1].callback({ type: "ready", handler_id: 5 });
  await flush();
  assert.equal(microphones.length, opened, "the next press reuses the open microphone");
  await camera.toggleLive();
  assert.equal(talks()[1].unsubscribed, 1);
  assert.ok(microphones.at(-1).stopped, "stopping the view closes the microphone");
  assert.ok(contexts.at(-1).closed);
  assert.ok(camera.talkButton.hidden);
});

test("a talk is let go after 30 seconds, or when the camera ends it", async (context) => {
  const { camera, talks } = setup(TEND);
  context.after(() => camera.destroy());
  await camera.toggleLive();
  press(camera.talkButton);
  await flush();
  talks()[0].callback({ type: "ready", handler_id: 1 });
  await flush();
  await clock.advance(30000);
  assert.equal(camera.talkButton.dataset.state, "idle");
  assert.equal(talks()[0].unsubscribed, 1);

  release(camera.talkButton);
  press(camera.talkButton);
  await flush();
  talks()[1].callback({ type: "ready", handler_id: 2 });
  await flush();
  talks()[1].callback({ type: "ended" });
  await flush();
  assert.equal(camera.talkButton.dataset.state, "idle");
  assert.equal(talks()[1].unsubscribed, 1);
});

test("a talk that cannot start says why and leaves the video playing", async (context) => {
  const { camera, toasts, talks } = setup(TEND);
  context.after(() => camera.destroy());
  await camera.toggleLive();
  press(camera.talkButton);
  await flush();
  talks()[0].callback({ type: "error", message: "The camera's speaker is unavailable" });
  await flush();
  assert.deepEqual(toasts, [`${t("camera.talk_failed")} The camera's speaker is unavailable`]);
  assert.equal(camera.talkButton.dataset.state, "idle");
  assert.ok(camera.live);

  release(camera.talkButton);
  microphoneError = Object.assign(new Error("denied"), { name: "NotAllowedError" });
  camera._tendTalk.close();
  camera._tendTalk = null;
  press(camera.talkButton);
  await flush();
  assert.equal(toasts.at(-1), "Allow this site to use the microphone to talk.");
  assert.equal(talks().length, 1, "no talk is asked for without a microphone");
});

test("a WebRTC camera gets a view of its own whose microphone the buttons unmute", async (context) => {
  const { camera, calls, subscriptions } = setup(WEBRTC);
  context.after(() => camera.destroy());
  await camera.toggleLive();
  await flush();
  assert.equal(camera.el.querySelector("ha-camera-stream"), null);
  const video = camera.el.querySelector("video.camera-player");
  assert.ok(video);
  const peer = peers.at(-1);
  const [videoReceiver, audio] = peer.transceivers;
  assert.deepEqual([videoReceiver.kind, videoReceiver.direction], ["video", "recvonly"]);
  assert.equal(audio.direction, "sendrecv");
  assert.equal(audio.sender.track.silent, true, "silence until the microphone is wanted");
  const offer = subscriptions.find((entry) => entry.message.type === "camera/webrtc/offer");
  assert.deepEqual(offer.message, { type: "camera/webrtc/offer", entity_id: "camera.garage", offer: "synthetic-offer" });
  assert.equal(peer.remoteDescription.sdp, "synthetic-answer");
  assert.ok(!camera.talkButton.hidden);

  const before = microphones.length;
  press(camera.talkButton);
  await flush();
  const microphone = microphones[before];
  assert.equal(audio.sender.track, microphone);
  assert.equal(microphone.enabled, true);
  assert.ok(calls.includes("button.press button.garage_talk"));
  assert.equal(camera.talkButton.dataset.state, "talking");

  release(camera.talkButton);
  await flush();
  assert.equal(microphone.enabled, false);
  assert.equal(calls.at(-1), "button.press button.garage_mute");

  await camera.toggleLive();
  assert.ok(peer.closed);
  assert.equal(offer.unsubscribed, 1, "Home Assistant's session ends with the subscription");
  assert.ok(microphone.stopped);
  assert.equal(camera.el.querySelector("video.camera-player"), null);
});

test("a camera that cannot talk shows no talk button", async (context) => {
  const { camera } = setup(null);
  context.after(() => camera.destroy());
  await camera.toggleLive();
  assert.ok(camera.live && camera.talkButton.hidden);
  camera.setTalk(TEND);
  assert.ok(!camera.live, "a new way to talk needs a new view");
});

test("a microphone allowed after the talk was closed is given back at once", async () => {
  for (const step of ["permission", "worklet"]) {
    let allow;
    const gate = new Promise((resolve) => (allow = resolve));
    if (step === "permission") microphoneGate = gate;
    else workletGate = gate; // Allowed, then closed while the audio processing loads.
    const before = { microphones: microphones.length, contexts: contexts.length };
    const talk = new TendTalk(makeHass({}), TEND.speaker);
    const preparing = talk.prepare();
    await flush();
    talk.close(); // The live view stopped while the browser was still asking.
    allow();
    await preparing;
    microphoneGate = workletGate = null;
    const opened = microphones.slice(before.microphones);
    assert.equal(opened.length, 1, step);
    assert.ok(opened[0].stopped, `${step}: the microphone is released`);
    assert.ok(contexts.slice(before.contexts).every((context) => context.closed), step);
    assert.equal(talk.microphone, null, step);
  }
});
