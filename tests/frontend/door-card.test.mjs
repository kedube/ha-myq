import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { answering, cover, decoded, flush, importFrontend, installClock, installPage, makeHass, setOnScreen, until } from "./support.mjs";

const window = installPage();
const clock = installClock();
await importFrontend("myq-card.js");

const door = { device_id: "dev-a", name: "Door A", model: "Opener", entities: { cover: "cover.door_a", camera: "camera.door_a" } };
const doorHass = (coverState, logbook = [], lastChanged = undefined) =>
  makeHass({
    states: {
      "cover.door_a": cover("cover.door_a", coverState, lastChanged),
      "camera.door_a": {
        entity_id: "camera.door_a",
        state: "idle",
        attributes: { entity_picture: "/api/camera_proxy/camera.door_a?token=t", supported_features: 2 },
      },
    },
    subscribe: answering(() => ({ doors: [door], cameras: [], appearance: {}, settings: {} })),
    callWS: async () => logbook.map((entry) => ({ ...entry, entity_id: "cover.door_a" })),
    components: ["logbook"],
  });
const snapshots = () => decoded.filter((source) => source.startsWith("/api/camera_proxy/")).length;

let card = null;
afterEach(async () => {
  card?.remove();
  card = null;
  await clock.advance(6000);
});

async function mount(hass) {
  card = document.createElement("myq-door-card");
  card.setConfig({ type: "custom:myq-door-card", entity: "cover.door_a" });
  document.body.append(card);
  card.hass = hass;
  await until(() => card.shadowRoot.querySelector(".door-card"), "the door card");
}
const peek = () => card.shadowRoot.querySelector(".peek");
const setState = async (state) => {
  card.hass = doorHass(state);
  await flush();
};
const activityRows = async () => {
  card.shadowRoot.querySelector("button.details-toggle").click();
  await clock.advance(0);
  await until(() => !card.shadowRoot.querySelector(".activity").hidden, "the activity");
  return card.shadowRoot.querySelectorAll(".activity-row").length;
};

test("a door MyQ reports stopped partway is drawn and labeled partly open", async () => {
  const stopped = doorHass("open");
  stopped.states["cover.door_a"].attributes.door_state = "stopped";
  await mount(stopped);
  const root = card.shadowRoot;
  assert.equal(root.querySelector(".scene").dataset.state, "stopped");
  assert.equal(root.querySelector(".pill").textContent, "Partly open");
  assert.equal(root.querySelector(".pill").dataset.state, "open", "it keeps the open color");
  assert.match(root.querySelector(".scene").getAttribute("aria-label"), /Partly open/);

  await setState("closing");
  assert.equal(root.querySelector(".scene").dataset.state, "closing");
  await setState("open");
  assert.equal(root.querySelector(".scene").dataset.state, "open", "open all the way without door_state");
});

test("fault chips display codes from this integration's structured fault attributes", async () => {
  const hass = doorHass("closed");
  hass.states["binary_sensor.door_faults"] = {
    entity_id: "binary_sensor.door_faults",
    state: "on",
    attributes: { faults: [{ code: 42, description: "Synthetic fault" }, { code: 7 }] },
  };
  hass.connection = makeHass({
    states: {},
    subscribe: answering(() => ({
      doors: [{ ...door, entities: { ...door.entities, active_fault: "binary_sensor.door_faults" } }],
      cameras: [], appearance: {}, settings: {},
    })),
  }).connection;
  await mount(hass);
  assert.match(card.shadowRoot.querySelector(".chip.fault").textContent, /42, 7/);
});

test("chips show disabled remotes and a backup battery that needs attention", async () => {
  const chipsFor = async (extra, entities) => {
    card?.remove();
    await clock.advance(6000); // Cards share their subscription until the last one has gone.
    const hass = doorHass("closed");
    Object.assign(hass.states, extra);
    hass.connection = makeHass({
      states: {},
      subscribe: answering(() => ({
        doors: [{ ...door, entities: { ...door.entities, ...entities } }],
        cameras: [], appearance: {}, settings: {},
      })),
    }).connection;
    await mount(hass);
    return [...card.shadowRoot.querySelectorAll(".chip")].map((chip) => [chip.className, chip.textContent]);
  };
  const state = (entity_id, value) => ({ [entity_id]: { entity_id, state: value, attributes: {} } });
  // The switch that disables remotes and keypads, or the sensor where it is not offered.
  assert.deepEqual(await chipsFor(state("switch.door_remotes", "on"), { lock_mode: "switch.door_remotes" }), [
    ["chip remotes", "Remotes disabled"],
  ]);
  assert.deepEqual(
    await chipsFor(state("binary_sensor.door_remotes", "on"), { in_vacation_mode: "binary_sensor.door_remotes" }),
    [["chip remotes", "Remotes disabled"]],
  );
  assert.deepEqual(await chipsFor(state("switch.door_remotes", "off"), { lock_mode: "switch.door_remotes" }), []);
  const battery = (value) =>
    chipsFor(state("sensor.door_battery", value), { battery_backup_state: "sensor.door_battery" });
  assert.equal((await battery("bad"))[0][0], "chip warning");
  assert.equal((await battery("disconnected"))[0][0], "chip warning");
  assert.equal((await battery("charging"))[0][0], "chip neutral");
  assert.deepEqual(await battery("none"), [], "no backup battery fitted");
});

test("details list the remotes setting once where both its switch and sensor exist", async () => {
  const hass = doorHass("closed");
  Object.assign(hass.states, {
    "switch.door_remotes": {
      entity_id: "switch.door_remotes",
      state: "on",
      attributes: { friendly_name: "Door A Disable remotes" },
    },
    "binary_sensor.door_vacation": {
      entity_id: "binary_sensor.door_vacation",
      state: "on",
      attributes: { friendly_name: "Door A Vacation mode" },
    },
  });
  const entities = { ...door.entities, lock_mode: "switch.door_remotes", in_vacation_mode: "binary_sensor.door_vacation" };
  hass.connection = makeHass({
    states: {},
    subscribe: answering(() => ({ doors: [{ ...door, entities }], cameras: [], appearance: {}, settings: {} })),
  }).connection;
  await mount(hass);
  card.shadowRoot.querySelector("button.details-toggle").click();
  await clock.advance(0);
  const labels = [...card.shadowRoot.querySelectorAll(".detail-label")].map((label) => label.textContent);
  assert.equal(labels.length, 3, "the door, the switch and the camera");
  assert.ok(labels.some((label) => /Disable remotes/.test(label)));
  assert.ok(!labels.some((label) => /Vacation mode/.test(label)));
  assert.equal(card.shadowRoot.querySelectorAll(".chip.remotes").length, 1);
});

test("only a card on screen fetches a snapshot after its door moves", async () => {
  await mount(doorHass("closed"));
  const doorCard = card.shadowRoot.querySelector(".door-card");
  setOnScreen(doorCard, false);
  let before = snapshots();
  await setState("opening");
  await setState("open");
  await clock.advance(2000);
  assert.equal(snapshots(), before, "off screen: no snapshot");
  assert.ok(peek().hidden, "off screen: no preview");

  setOnScreen(doorCard, true);
  before = snapshots();
  await setState("closing");
  await setState("closed");
  await clock.advance(2000);
  assert.equal(snapshots(), before + 1, "on screen: one snapshot");
  assert.ok(!peek().hidden, "on screen: the preview shows");
});

test("a door coming back online is not listed as a new change", async () => {
  const now = Date.now() / 1000;
  await mount(
    doorHass("closed", [
      { when: now - 5000, state: "closed" },
      { when: now - 4000, state: "unavailable" },
      { when: now - 3000, state: "closed" },
      { when: now - 2000, state: "unavailable" },
      { when: now - 1000, state: "closed" },
    ]),
  );
  assert.equal(await activityRows(), 1);
});

test("a door that moves and stops in the same state is listed for each stop", async () => {
  const now = Date.now() / 1000;
  await mount(
    doorHass("closed", [
      { when: now - 3000, state: "closed" },
      { when: now - 2000, state: "opening" },
      { when: now - 1000, state: "closed" },
    ]),
  );
  assert.equal(await activityRows(), 2);
});

test("a door that moves again before its snapshot is taken shows no snapshot", async () => {
  await mount(doorHass("closed"));
  const before = snapshots();
  await setState("opening");
  await setState("open");
  await clock.advance(500);
  await setState("closing");
  await clock.advance(2000);
  assert.equal(snapshots(), before, "no snapshot is requested");
  assert.ok(peek().hidden, "no preview shows over the moving door");
});

test("a snapshot that arrives after the door moves again is not shown", async () => {
  await mount(doorHass("closed"));
  const decode = window.HTMLImageElement.prototype.decode;
  let finish = null;
  window.HTMLImageElement.prototype.decode = function decodeSlowly() {
    decoded.push(this.getAttribute("src") ?? "");
    return new Promise((resolve) => (finish = resolve));
  };
  try {
    await setState("opening");
    await setState("open");
    await clock.advance(2000);
    assert.ok(finish, "the snapshot is loading");
    await setState("closing");
    finish();
    await flush();
    assert.ok(peek().hidden, "the late snapshot stays hidden");
  } finally {
    window.HTMLImageElement.prototype.decode = decode;
  }
});

test("an open door keeps its open time through a failed poll", async () => {
  await mount(doorHass("open", [], new Date(clock.now - 2 * 3600000).toISOString()));
  const doorCard = card.shadowRoot.querySelector(".door-card");
  const subtitle = () => card.shadowRoot.querySelector(".subtitle").textContent;
  assert.ok(doorCard.classList.contains("left-open"), "open for two hours: highlighted");
  const before = subtitle();

  // A failed poll makes the door unavailable; the next one finds it open with a new last_changed.
  await setState("unavailable");
  await setState("open");
  assert.ok(doorCard.classList.contains("left-open"), "still highlighted");
  assert.equal(subtitle(), before, "still counting from when it opened");

  await setState("closing");
  await setState("closed");
  await setState("open");
  assert.ok(!doorCard.classList.contains("left-open"), "opened again: counting starts over");
});
