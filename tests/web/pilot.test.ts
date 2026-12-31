import assert from "node:assert/strict";
import { test } from "node:test";
import { HoldController, type MovementIntent } from "../../web-next/lib/hold-controller";
import { analogAvailable, analogSupported } from "../../web-next/lib/navigation";
import type { RiderStatus } from "../../web-next/lib/model";

const timing = { click_threshold_ms: 200, hold_renewal_ms: 100, hold_timeout_ms: 400,
  request_ttl_ms: 300, supported: ["pulse","hold","release"] };

test("Rider joystick requires explicit ownership, fresh control and Pi analog support", () => {
  const panel = { version: 1, holder: "panel" };
  const safety = { state: "ARMED", owner: "manual", panel_control: panel, panel_motion_enabled: true,
    capabilities: { move: { available: true } }, generation: "g1", operator_intervention_version: 1 };
  const modes = { ...timing, analog_hold_version: 1, in_place_turn_version: 1 };
  const status = { control: { safety }, connection: { configured:true, status:"online" }, errors: {},
    settings: { revision: 1, control_modes: modes } } as unknown as RiderStatus;
  assert.equal(analogAvailable(status, "panel"), true);
  assert.equal(analogAvailable(status, "foreign"), false);
  safety.owner = "navigation";
  assert.equal(analogAvailable(status, "panel"), false);
  safety.owner = "manual";
  safety.state = "DISARMED";
  assert.equal(analogAvailable(status, "panel"), false);
  safety.state = "ARMED";
  status.errors.control = "stale";
  assert.equal(analogAvailable(status, "panel"), false);
  modes.analog_hold_version = 0;
  assert.equal(analogSupported(status), false);
  assert.equal(analogSupported(null), false);
});

function gestures(send:(intent:MovementIntent)=>Promise<void>) {
  return new HoldController({ timing: () => timing, canMove: () => true, canStick: () => true,
    send, onActive: () => {}, onError: error => assert.fail(String(error)) });
}
test("Rider renews only the latest axes, then sends a discrete release", async context => {
  context.mock.timers.enable({ apis:["setTimeout"] });
  const commands: MovementIntent[] = [];
  const hold = gestures(async intent => { commands.push(intent); });
  hold.stick(0.25, 0.6);
  hold.stick(0.2, -0.5);
  hold.stick(-0.3, 0);
  await new Promise(resolve => setImmediate(resolve));
  context.mock.timers.tick(100);
  hold.stick(0,0);
  assert.deepEqual(commands, [
    { mode:"hold", direction:"forward", analog:{ vx:0.6, yaw:0.25 } },
    { mode:"hold", direction:"left", turn_mode:"in_place", analog:{ vx:0, yaw:-0.3 } },
    { mode:"release", direction:"left", turn_mode:"in_place" },
  ]);
});
test("Rider neutral overtakes a stalled ACK and STOP retires later samples", async () => {
  const commands: MovementIntent[] = [];
  const ack = Promise.withResolvers<void>();
  const hold = gestures(async intent => { commands.push(intent); await ack.promise; });
  hold.stick(0, -0.5);
  hold.stick(0, 0);
  assert.deepEqual(commands.map(intent => intent.mode), ["hold", "release"]);
  ack.resolve();
  await new Promise(resolve => setImmediate(resolve));
  hold.stick(1, 0);
  hold.cancel();
  await new Promise(resolve => setImmediate(resolve));
  hold.stick(-1, 0);
  assert.equal(commands.length, 3);
  assert.equal(commands[2].direction, "right");
  hold.stick(0, 0);
  hold.stick(NaN, 0.2);
  assert.equal(commands.length, 3);
});
