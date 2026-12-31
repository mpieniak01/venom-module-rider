// Loopback-only fixture. The fake Pi grants the panel manual authority after an explicit click.
async page => {
  const base = new URL(page.url()).origin;
  const check = (condition, message) => { if (!condition) throw new Error(message); };
  check(new URL(base).hostname === "127.0.0.1", "fixture host required");
  await page.goto("about:blank");
  const calls = [], session = "pilot-fixture";
  let holder = null;
  const settings = { revision: 1, control_modes: {
    analog_hold_version: 1, in_place_turn_version: 1, hold_renewal_ms: 100, hold_timeout_ms: 500,
    request_ttl_ms: 500, click_threshold_ms: 170, supported: ["pulse", "hold", "release"],
  } };
  const safety = () => ({
    state: holder ? "ARMED" : "DISARMED", owner: holder ? "manual" : null, ready: true,
    operator_control: { version: 1, state: "idle" }, panel_control: { version: 1, holder },
    stale: false, generation: "pilot-1", last_seq: 0, observed_at: Date.now()/1000,
    panel_motion_enabled: true, capabilities: {move: {available:true}}, simulated: true,
  });
  await page.route("**/api/v1/rider/**", async route => {
    const req = route.request(), path = new URL(req.url()).pathname.slice("/api/v1/rider".length);
    const reply = json => route.fulfill({ json });
    if (req.method() !== "GET") {
      const body = req.postDataJSON();
      calls.push({path, ...body});
      if (body.action === "arm") holder = body.panel_id;
      if (body.action === "stop") holder = null;
      return reply({ok: true, confirmed:true, safety:safety()});
    }
    if (path === "/config") return reply({devices:[{id:"fixture",label:"Test",mode:"demo"}],device_id:"fixture",session});
    if (path === "/status") return reply({
      connection:{configured:true,status:"online",mode:"demo",device_id:"fixture",session},
      settings, errors:{}, control:{server_time:Date.now()/1000,safety:safety()},polling:{control_ms:250},
      health:{}, telemetry:{}, resources:{}, catalog:{features:[]}, logic:{}, face:{},
    });
    if (path === "/samples/sessions") return reply({sessions:[]});
    return reply({});
  });
  await page.goto(base+"/rider");
  const stick = page.locator(".rp-joy");
  const arm = page.getByRole("button",{name:"Uzbrój ręcznie",exact:true});
  await arm.waitFor();
  check(await stick.isDisabled() && !calls.length, "manual authority missing at entry");
  await arm.click();
  await page.waitForFunction(()=>document.querySelector(".rp-joy")?.disabled === false);
  const waitFor = mode => page.waitForRequest(req => req.method()==="POST" && req.url().endsWith("/control")
    && (req.postDataJSON().mode ?? req.postDataJSON().action)===mode);
  const centerStop = waitFor("stop");
  await stick.click();
  await centerStop;
  await arm.click();
  await page.waitForFunction(()=>document.querySelector(".rp-joy")?.disabled === false);
  const right = waitFor("hold");
  await stick.focus();
  await page.keyboard.down("ArrowRight");
  const held = (await right).postDataJSON();
  check(held.direction === "right" && held.turn_mode === "in_place" && held.analog.vx === 0 &&
    held.analog.yaw > 0 && held.analog.yaw <= 1 && held.panel_id === holder &&
    held.device_settings === true && !held.intervene && !held.operator_consent, "invalid right turn");
  const released = waitFor("release");
  await page.keyboard.up("ArrowRight");
  check(!("analog" in (await released).postDataJSON()), "analog leaked into release");
  const box = await stick.boundingBox();
  const forward = waitFor("hold");
  await page.mouse.move(box.x + box.width/2, box.y + box.height*.15);
  await page.mouse.down();
  check((await forward).postDataJSON().analog.vx > 0, "forward sign");
  const neutral = waitFor("release");
  await page.mouse.move(box.x + box.width/2, box.y + box.height/2);
  check(!("analog" in (await neutral).postDataJSON()), "neutral did not brake");
  await page.waitForTimeout(250);
  check(calls.at(-1)?.mode === "release", "renewed while centered");
  await page.mouse.move(box.x + box.width/2, box.y + box.height*.15);
  await page.mouse.up();
  await page.waitForTimeout(150);
  check(calls.at(-1)?.mode === "release", "drift after neutral resumed motion");
  const resume = waitFor("hold");
  await page.mouse.down();
  await resume;
  const stopped = waitFor("stop");
  await page.keyboard.press("Escape");
  await stopped;
  await page.mouse.move(box.x + box.width*.9, box.y + box.height*.4);
  await page.mouse.up();
  await page.waitForTimeout(300);
  check(calls.at(-1)?.action === "stop", "gesture resumed after STOP");
  await arm.click();
  await page.waitForFunction(()=>document.querySelector(".rp-joy")?.disabled === false);
  await page.getByRole("button",{name:"Strzałki",exact:true}).click();
  check(await page.locator(".rp-pad .rp-key").count() === 6 && await page.locator(".rp-pad .rp-turn").count() === 2, "direction keys missing");
  check(!await page.getByTestId("manual-feedback").count(), "duplicate authority");
  const continuous = page.getByRole("button",{name:"Jazda ciągła",exact:true});
  check((await page.locator(".rp-pad-mode").boundingBox()).height <= 40, "mode selector too tall");
  await continuous.click();
  const go = waitFor("hold");
  await page.getByTestId("rider-forward").click();
  check((await go).postDataJSON().direction === "forward", "arrow hold");
  await waitFor("hold");
  const padStop = waitFor("stop");
  await page.getByTestId("rider-pad-stop").click();
  await padStop;
  await page.waitForTimeout(300);
  check(calls.at(-1)?.action === "stop", "continuous hold resumed after STOP");
  check(calls.every(call=>call.path === "/control"), "unexpected command");
  await arm.click();
  await page.getByTestId("rider-forward").waitFor();
  await page.getByRole("button",{name:"Automatyzacja",exact:true}).click();
  await page.getByTestId("workspace-manual").click();
  await page.getByTestId("rider-manual-mode").selectOption("continuous");
  const automaticHold = waitFor("hold");
  await page.getByTestId("rider-forward").click();
  await automaticHold;
  const leaving = waitFor("release");
  await page.getByTestId("workspace-automatic").click();
  await leaving;
  const motion=page.getByTestId("tuning-tab-motion");
  await motion.click();
  await motion.press("ArrowRight");
  await page.getByTestId("operator-model-pane").waitFor({state:"visible"});
  check(await page.getByTestId("tuning-tab-model").getAttribute("aria-selected")==="true","keyboard tuning tab");
  check(calls.filter(c=>c.path==="/control").at(-1).mode==="release","hidden manual drive still active");
  return { fixtureOnly:true, cases:["arm","turn right","release","forward","neutral","Escape","continuous","STOP","no restart"] };
}
