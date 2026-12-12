import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const rootDir = join(dirname(fileURLToPath(import.meta.url)), "..");

/**
 * Extract the pure-JS body of CANBusTrainMonitor (everything before its JSX `return (`)
 * and expose internal handlers/state for deterministic Node testing without external deps.
 */
function buildComponentRunner(source, exposedNames) {
  const startIdx = source.indexOf("const CANBusTrainMonitor = () => {");
  assert.notEqual(startIdx, -1, "expected CANBusTrainMonitor component definition");

  const returnIdx = source.indexOf("\n  return (\n", startIdx);
  assert.notEqual(returnIdx, -1, "expected JSX return block in CANBusTrainMonitor");

  assert.match(source, /\buseRef\b/, "expected source file to import/destructure useRef");
  const body = source.slice(startIdx + "const CANBusTrainMonitor = () => {".length, returnIdx);
  const exportsObj = `{ ${exposedNames.join(", ")} }`;
  const factorySrc = `
    const { useState, useEffect, useRef } = React;
    return function CANBusTrainMonitor() {
      ${body}
      return ${exportsObj};
    };
  `;

  return new Function("React", "WebSocket", "L", "document", "setInterval", "clearInterval", "console", factorySrc);
}

function createHarness(source, exposedNames) {
  const stateSlots = [];
  const refSlots = [];
  const effectSlots = [];
  let stateCursor = 0;
  let refCursor = 0;
  let effectCursor = 0;
  let mounted = true;

  const pendingEffects = [];
  const cleanups = [];

  const React = {
    useState(initial) {
      const idx = stateCursor++;
      if (!(idx in stateSlots)) {
        stateSlots[idx] = typeof initial === "function" ? initial() : initial;
      }
      const setState = (next) => {
        stateSlots[idx] = typeof next === "function" ? next(stateSlots[idx]) : next;
      };
      return [stateSlots[idx], setState];
    },
    useRef(initial) {
      const idx = refCursor++;
      if (!(idx in refSlots)) {
        refSlots[idx] = { current: initial };
      }
      return refSlots[idx];
    },
    useEffect(fn, deps) {
      const idx = effectCursor++;
      const prev = effectSlots[idx];
      const changed =
        !prev ||
        deps === undefined ||
        prev.deps === undefined ||
        deps.length !== prev.deps.length ||
        deps.some((d, i) => !Object.is(d, prev.deps[i]));
      effectSlots[idx] = { fn, deps };
      if (changed) {
        pendingEffects.push({ idx, fn });
      }
    },
  };

  const sockets = [];
  class MockWebSocket {
    constructor(url) {
      this.url = url;
      this.closed = false;
      this.sent = [];
      sockets.push(this);
    }
    send(payload) {
      this.sent.push(payload);
    }
    close() {
      this.closed = true;
      if (typeof this.onclose === "function") {
        this.onclose();
      }
    }
  }

  const mapCalls = {
    trainLatLngs: [],
    positionLatLngs: [],
    popups: [],
    panTos: [],
    icons: [],
    removed: false,
  };

  const mockMap = {
    setView() { return this; },
    panTo(coords, opts) { mapCalls.panTos.push({ coords, opts }); },
    remove() { mapCalls.removed = true; },
  };

  let markerIndex = 0;
  const L = {
    map() { return mockMap; },
    tileLayer() { return { addTo() { return this; } }; },
    polyline() { return { addTo() { return this; } }; },
    divIcon(opts) { return opts; },
    marker() {
      const id = markerIndex++;
      return {
        addTo() { return this; },
        bindPopup() { return this; },
        setLatLng(coords) {
          if (id === 2) mapCalls.trainLatLngs.push(coords);
        },
        setIcon(icon) {
          if (id === 2) mapCalls.icons.push(icon);
        },
        setPopupContent(html) {
          if (id === 2) mapCalls.popups.push(html);
        },
      };
    },
    circleMarker() {
      return {
        addTo() { return this; },
        setLatLng(coords) { mapCalls.positionLatLngs.push(coords); },
      };
    },
  };

  const mockDocument = {
    getElementById(id) {
      if (id === "map") return {};
      return null;
    },
  };

  const intervals = [];
  let nextTimerId = 1;
  const fakeSetInterval = (fn, ms) => {
    const id = nextTimerId++;
    intervals.push({ id, fn, ms, cleared: false });
    return id;
  };
  const fakeClearInterval = (id) => {
    const entry = intervals.find((t) => t.id === id);
    if (entry) entry.cleared = true;
  };

  const silentConsole = { log() {}, error() {}, warn() {} };
  const factory = buildComponentRunner(source, exposedNames);
  const Component = factory(
    React,
    MockWebSocket,
    L,
    mockDocument,
    fakeSetInterval,
    fakeClearInterval,
    silentConsole,
  );

  let latest = null;
  function render() {
    assert.ok(mounted, "cannot render after unmount");
    stateCursor = 0;
    refCursor = 0;
    effectCursor = 0;
    latest = Component();
    while (pendingEffects.length > 0) {
      const { idx, fn } = pendingEffects.shift();
      if (typeof cleanups[idx] === "function") {
        cleanups[idx]();
      }
      const cleanup = fn();
      cleanups[idx] = typeof cleanup === "function" ? cleanup : null;
    }
    return latest;
  }

  function unmount() {
    mounted = false;
    for (const cleanup of cleanups) {
      if (typeof cleanup === "function") {
        cleanup();
      }
    }
  }

  return {
    render,
    unmount,
    sockets,
    intervals,
    mapCalls,
    get latest() { return latest; },
  };
}

const monitorSource = readFileSync(join(rootDir, "monitor.js"), "utf8");
const standaloneHtml = readFileSync(join(rootDir, "train-monitor-standalone.html"), "utf8");
const appSource = readFileSync(join(rootDir, "app.js"), "utf8");

describe("Issue #2: 32-bit CAN signal decoding (parseSignal & 0x500 odometer)", () => {
  for (const [label, src] of [
    ["monitor.js", monitorSource],
    ["train-monitor-standalone.html", standaloneHtml],
    ["app.js", appSource],
  ]) {
    it(`${label}: decodes 32-bit odometer and unsigned bit-31 signals without overflow`, () => {
      const harness = createHarness(src, ["parseSignal"]);
      const { parseSignal } = harness.render();

      // 0x500 odometer: 12345.6 km -> raw 123456 (0x0001E240)
      const odoBytes = [0x40, 0xe2, 0x01, 0x00, 0, 0, 0, 0];
      assert.equal(parseSignal(odoBytes, 0, 32, 0.1, 0), 12345.6);

      // Unsigned 32-bit with bit 31 set (0xFFFFFFFF = 4294967295)
      const maxU32 = [0xff, 0xff, 0xff, 0xff, 0, 0, 0, 0];
      assert.equal(parseSignal(maxU32, 0, 32, 1, 0), 4294967295);

      // 16-bit signal at byte 1 (battery voltage 400.0V -> 4000 = 0x0FA0)
      assert.equal(parseSignal([100, 0xa0, 0x0f, 0, 0, 0, 0, 0], 8, 16, 0.1, 0), 400.0);

      // 16-bit signal with negative offset (temp 25.0°C -> raw 650 = 0x028A, offset -40)
      assert.equal(parseSignal([0x8a, 0x02, 0, 0, 0, 0, 0, 0], 0, 16, 0.1, -40), 25.0);

      // Unaligned 12-bit signal at startBit=4 (0xABC -> [0xC0, 0xAB])
      assert.equal(parseSignal([0xc0, 0xab, 0, 0, 0, 0, 0, 0], 4, 12, 1, 0), 0xabc);

      harness.unmount();
    });
  }

  for (const [label, src] of [
    ["monitor.js", monitorSource],
    ["train-monitor-standalone.html", standaloneHtml],
  ]) {
    it(`${label}: updates odometer state on incoming 0x500 WebSocket CAN frame`, () => {
      const harness = createHarness(src, ["odometer"]);
      harness.render();
      assert.equal(harness.sockets.length, 1);

      const ws = harness.sockets[0];
      ws.onopen();
      // 5000.5 km -> raw 50005 = 0x0000C355
      ws.onmessage({ data: JSON.stringify({ id: 0x500, data: [0x55, 0xc3, 0x00, 0x00, 0, 0, 0, 0] }) });

      const after = harness.render();
      assert.equal(after.odometer, 5000.5);

      harness.unmount();
    });
  }
});

describe("Issue #3: Map train animation refs and WebSocket unmount cleanup", () => {
  for (const [label, src] of [
    ["monitor.js", monitorSource],
    ["train-monitor-standalone.html", standaloneHtml],
  ]) {
    it(`${label}: moves train marker during simulation and live CAN updates`, () => {
      const harness = createHarness(src, [
        "setIsRunning",
        "setSpeed",
        "setBatteryLevel",
        "speed",
      ]);
      const first = harness.render();

      const animTimer = harness.intervals.find((t) => t.ms === 50);
      assert.ok(animTimer, "expected 50ms animation interval");

      // Initially stopped -> no movement
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 0);

      // Start simulation with speed=60 and battery=45
      first.setIsRunning(true);
      first.setSpeed(60);
      first.setBatteryLevel(45);
      harness.render();

      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 1);
      assert.equal(harness.mapCalls.positionLatLngs.length, 1);
      assert.equal(harness.mapCalls.panTos.length, 1);
      assert.match(harness.mapCalls.popups[0], /Speed: 60\.0 km\/h/);
      assert.match(harness.mapCalls.popups[0], /Battery: 45\.0%/);

      // Stop simulation while disconnected -> no further movement
      harness.latest.setIsRunning(false);
      harness.render();
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 1);

      // Live CAN updates (canConnected=true, isRunning=false) -> animates with CAN speed
      const ws = harness.sockets[0];
      ws.onopen();
      ws.onmessage({ data: JSON.stringify({ id: 0x100, data: [0x20, 0x03, 0, 0, 0, 0, 0, 0] }) }); // 80.0 km/h
      harness.render();

      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 2);
      assert.match(harness.mapCalls.popups[1], /Speed: 80\.0 km\/h/);

      harness.unmount();
      assert.equal(animTimer.cleared, true);
      assert.equal(harness.mapCalls.removed, true);
    });

    it(`${label}: stops map animation after stopping simulation even when WebSocket is connected`, () => {
      const harness = createHarness(src, [
        "setIsRunning",
        "setSpeed",
        "setBatteryLevel",
      ]);
      const first = harness.render();

      const animTimer = harness.intervals.find((t) => t.ms === 50);
      assert.ok(animTimer, "expected 50ms animation interval");

      // WebSocket connects to server.py in simulation mode (no 0x100 CAN frames sent)
      const ws = harness.sockets[0];
      ws.onopen();
      harness.render();

      // Start simulation and advance marker
      first.setIsRunning(true);
      first.setSpeed(65);
      first.setBatteryLevel(80);
      harness.render();
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 1);

      // Stop simulation while socket remains open and speed remains 65 -> must NOT keep moving
      harness.latest.setIsRunning(false);
      harness.render();
      animTimer.fn();
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 1);

      // Real 0x100 CAN speed frame resumes live movement
      ws.onmessage({ data: JSON.stringify({ id: 0x100, data: [0x20, 0x03, 0, 0, 0, 0, 0, 0] }) });
      harness.render();
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 2);

      // Starting and stopping simulation clears live CAN flag so Stop still halts movement
      harness.latest.setIsRunning(true);
      harness.render();
      harness.latest.setIsRunning(false);
      harness.render();
      animTimer.fn();
      assert.equal(harness.mapCalls.trainLatLngs.length, 2);

      harness.unmount();
    });

    it(`${label}: closes active WebSocket on unmount (both after open and while connecting)`, () => {
      // Case 1: unmounted after onopen
      const h1 = createHarness(src, []);
      h1.render();
      assert.equal(h1.sockets.length, 1);
      h1.sockets[0].onopen();
      h1.render();
      assert.equal(h1.sockets[0].closed, false);
      h1.unmount();
      assert.equal(h1.sockets[0].closed, true);

      // Case 2: unmounted before onopen
      const h2 = createHarness(src, []);
      h2.render();
      assert.equal(h2.sockets.length, 1);
      h2.unmount();
      assert.equal(h2.sockets[0].closed, true);
    });
  }
});

describe("Issue #5: app.js WebSocket connection lifecycle and encodeSignal packing", () => {
  it("connects WebSocket on mount, encodes multi-byte SPEED frames accurately, and closes on unmount", () => {
    const harness = createHarness(appSource, [
      "encodeSignal",
      "parseSignal",
      "handleSpeedChange",
      "canConnected",
    ]);
    const initial = harness.render();

    // connectToCAN() must be invoked inside useEffect
    assert.equal(harness.sockets.length, 1);
    const ws = harness.sockets[0];
    assert.equal(ws.url, "ws://localhost:8080");

    // Verify encodeSignal packs multi-byte little-endian payloads without corrupting byte 0
    // 85.5 km/h with factor 0.1 -> raw 855 = 0x0357 -> [0x57, 0x03, 0, 0, 0, 0, 0, 0]
    const encodedSpeed = initial.encodeSignal(85.5, 0, 16, 0.1, 0);
    assert.deepEqual(encodedSpeed, [0x57, 0x03, 0, 0, 0, 0, 0, 0]);
    assert.equal(initial.parseSignal(encodedSpeed, 0, 16, 0.1, 0), 85.5);

    // 16-bit signal at byte offset 1 (voltage 400.0V -> 4000 = 0x0FA0)
    const encodedVolt = initial.encodeSignal(400.0, 8, 16, 0.1, 0);
    assert.deepEqual(encodedVolt, [0, 0xa0, 0x0f, 0, 0, 0, 0, 0]);
    assert.equal(initial.parseSignal(encodedVolt, 8, 16, 0.1, 0), 400.0);

    // 32-bit signal round-trip including bit 31
    const encodedU32 = initial.encodeSignal(0xdeadbeef, 0, 32, 1, 0);
    assert.deepEqual(encodedU32, [0xef, 0xbe, 0xad, 0xde, 0, 0, 0, 0]);
    assert.equal(initial.parseSignal(encodedU32, 0, 32, 1, 0), 0xdeadbeef);

    // Unaligned 12-bit signal at startBit=4
    const encodedUnaligned = initial.encodeSignal(0xabc, 4, 12, 1, 0);
    assert.deepEqual(encodedUnaligned, [0xc0, 0xab, 0, 0, 0, 0, 0, 0]);
    assert.equal(initial.parseSignal(encodedUnaligned, 4, 12, 1, 0), 0xabc);

    // Open WebSocket and trigger handleSpeedChange -> sends encoded 0x100 frame
    ws.onopen();
    const connected = harness.render();
    assert.equal(connected.canConnected, true);

    connected.handleSpeedChange(85.5);
    assert.equal(ws.sent.length, 1);
    const frame = JSON.parse(ws.sent[0]);
    assert.equal(frame.id, 0x100);
    assert.deepEqual(frame.data, [0x57, 0x03, 0, 0, 0, 0, 0, 0]);

    // Unmount closes the created WebSocket
    assert.equal(ws.closed, false);
    harness.unmount();
    assert.equal(ws.closed, true);
  });
});
