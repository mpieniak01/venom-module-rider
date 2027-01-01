// Every Rider endpoint is intercepted before loading the UI; no real ARM or motor calls.
async page => {
  const base=new URL(page.url()).origin,check=(ok,message)=>{if(!ok)throw new Error(message);};
  check(["localhost","127.0.0.1","[::1]"].includes(new URL(base).hostname),"loopback UI required");
  await page.goto("about:blank");
  const wait=async(fn,message)=>{const end=Date.now()+8000;while(!await fn()){check(Date.now()<end,message);await new Promise(resolve=>setTimeout(resolve,40));}};
  const sha="a".repeat(64),calls=[],saved=[];
  let observe=true,drive=false,motionActive=false,estop=false,rejectSave=false,rejectResume=false,generation="settings-fixture";
  // Same incomplete ground calibration and saved drive mode as the deployed Pi.
  let policy={motion_limits:{version:1,max_motion_ms:500,max_speed:1,max_turn_ms:500,max_turn_speed:1},protocol_version:1,revision:53,mode:"drive",speed:.1,max_motion_ms:150,decision_budget_ms:300,corridor:[.35,.8,.65,.95],verified:true,calibration_id:"operator-fixture",model_sha256:sha,model_tuning_supported:true,perception:{artifact_sha256:sha,engine:"depth_plane",model_id:"depth-anything-v2-indoor-small",residual_limit:.06,outlier_limit:.005,slope_min:2},avoidance:{enabled:false,protocol_version:3,sweep_verified:false,mirrored:false,turn_speed:.05,turn_ms:100,max_turn_pulses:3,max_stalled_corrections:2,progress_min_delta:.03,geometry:{mode:"ground",fx:null,fy:null,cx:.5,cy:.5,radius_ratio:null,lookahead_ratio:2,max_heading_deg:45}}};
  const settings={revision:1,directions:Object.fromEntries(["forward","backward","left","right"].map(key=>[key,{speed:.2,duration:.25,minimum:0,maximum:1,step:.01}])),parameter_schema:{direction_fields:{speed:{display_factor:100,display_precision:0,display_unit:"%"}}},control_modes:{version:1,supported:["pulse","hold","release"],hold_renewal_ms:150,hold_timeout_ms:500,click_threshold_ms:180,request_ttl_ms:500}};
  settings.values={linear_speed:.6,turn_speed:.6,pulse_duration:.3,speed_limit:.6,linear_rate:.5,linear_deceleration:1,turn_rate:4,turn_deceleration:4,reversal_pause:0,ramp_mode:0};
  for(const [key,row] of Object.entries(settings.directions))Object.assign(row,{speed:.6,maximum:.6,duration:key==="forward"?.25:.3});
  settings.parameter_schema={direction_fields:Object.fromEntries(["speed","minimum","maximum","step","duration"].map(key=>[key,{type:"number",minimum:key==="duration"?.01:0,maximum:key==="duration"?.5:1,display_factor:key==="duration"?1000:100,display_unit:key==="duration"?"ms":"%",display_precision:2}])),value_fields:Object.fromEntries(["linear_rate","linear_deceleration","turn_rate","turn_deceleration","reversal_pause"].map(key=>[key,{minimum:key==="reversal_pause"?0:.001,maximum:key==="reversal_pause"?.25:100,display_factor:key==="reversal_pause"?1000:100,display_unit:key==="reversal_pause"?"ms":"%/s"}])),ramp_modes:[{value:0,id:"linear"},{value:1,id:"smooth_s"},{value:2,id:"logarithmic"}]};
  const modelCatalog=()=>({models:[{id:"depth-anything-v2-indoor-small",label:"Depth V2",engine:"depth_plane",installation:"ready",installed:true,selectable:true,drive_supported:true,sha256:sha},{id:"depth-fixture-second",label:"Depth fixture second",engine:"depth_plane",installation:"ready",installed:true,selectable:true,drive_supported:true,sha256:"b".repeat(64)}],selection:{model_id:policy.perception.model_id,artifact_sha256:sha,revision:policy.revision},provider:"venom",pipeline_revision:1,providers:[{id:"venom",available:true}],local_models:[],diagnostics:{},switching:false});
  const safety=()=>({state:estop?"ESTOP":motionActive?"ARMED":"DISARMED",owner:motionActive?"navigation":null,moving:motionActive,operator_control:{version:1,state:motionActive?"active":"idle"},generation,navigation_journey_version:1,panel_motion_enabled:true,ready:true,can_move:false,stale:false,observed_at:Date.now()/1000,capabilities:{move:{available:true}},panel_control:{version:1,holder:null},remote_decision_deadline_supported:true,scoped_stop_generation_supported:true});
  const navigation=()=>({config:policy,status:{running:observe||drive,stale:false,mode:drive?"drive":"observe",decision:{state:"clear",vision_action:"go",clear_count:3}},goals:{observe,drive},runtime:{drive:true,observe:true,known:true},detector:{configured:true,loaded:true,sha256:sha,drive_supported:true,navigation_journey_version:1,ground_geometry_supported:true,supported_protocol_versions:[3]}});
  await page.route("**/api/v1/rider/**",async route=>{
    const req=route.request(),path=new URL(req.url()).pathname.slice("/api/v1/rider".length);
    const json=(body,status=200)=>route.fulfill({status,contentType:"application/json",body:JSON.stringify(body)});
    if(req.method()!=="GET"){
      if(path==="/perception/prepare")return json({ok:true});
      const body=req.postDataJSON();calls.push({path,body});
      if(path==="/control"){check(body.action==="stop","unexpected actuation");motionActive=false;drive=false;generation="stopped-"+calls.length;return json({ok:true,data:{status:"executed",state:"DISARMED",generation,safety:safety()}});}
      if(path==="/settings"){check(!observe&&!drive&&!motionActive,"manual settings written before idle");check(body.revision===settings.revision,"stale manual revision");Object.assign(settings.values,body.values);settings.directions=body.directions;settings.revision++;return json({ok:true,data:{...settings,persisted:true}});}
      if(path==="/perception/selection"){check(!observe&&!drive,"model changed while observing");check(body.revision===policy.revision,"model revision mismatch");policy={...policy,revision:policy.revision+1,verified:false,mode:"observe",perception:{...policy.perception,model_id:body.model_id}};return json({config:policy});}
      if(path==="/goal/s14_venom_navigation"){check(body.enabled===false,"save restarted navigation");drive=false;return json({ok:true,data:{ok:true}});}
      if(path==="/goal/s15_venom_perception"){
        if(body.enabled&&rejectResume)return json({detail:{code:"fixture_analysis_restart_failed"}},503);
        observe=body.enabled;return json({ok:true,meta:{},data:{ok:true}});
      }
      if(path==="/navigation/config"){
        check(!observe&&!drive,"saved before observation stopped");
        if(rejectSave)return json({detail:{code:"navigation_configuration_conflict"}},409);
        check(body.revision===policy.revision,"stale revision");
        check(body.values.mode==="observe"&&body.values.verified===false,"changed drive policy did not revoke drive mode");
        saved.push(body.values);policy={...body.values,motion_limits:{version:1,max_motion_ms:500,max_speed:1,max_turn_ms:500,max_turn_speed:1},protocol_version:1,revision:policy.revision+1};
        return json({ok:true,meta:{},data:{ok:true,persisted:true,config:policy}});
      }
      throw new Error("unexpected mutation: "+path);
    }
    if(path==="/perception/models")return json(modelCatalog());
    if(path==="/config")return json({devices:[{id:"fixture",label:"Fixture",mode:"demo"}],device_id:"fixture",session:"journey-settings-fixture"});
    if(path==="/status")return json({connection:{configured:true,status:"online",session:"journey-settings-fixture",device_id:"fixture",mode:"demo"},polling:{control_ms:100},settings,errors:{},control:{server_time:Date.now()/1000,safety:safety()},health:{},telemetry:{},resources:{},catalog:{features:[]},logic:{},face:{}});
    if(path.startsWith("/navigation/"))return json(navigation());
    if(path==="/camera/pipeline")return json({contract_id:"rider.camera_pipeline",contract_version:1,supported:true,revision:1,state:"active",camera_session:"fixture-camera",transport_epoch:1,active_profile:{analysis_location:"venom",local_engine:"canny",remote_transport:"snapshots"},effective_stages:{},error:null,capabilities:{analysis_locations:["venom"],local_engines:["canny"],remote_transports:["snapshots"]},profile:{analysis_location:"venom",local_engine:"canny",remote_transport:"snapshots"}});
    if(path==="/camera/raw"||path==="/camera/venom")return route.fulfill({status:200,contentType:"image/png",headers:{
      "X-Rider-Stale":"false","X-Rider-Frame-Age-Ms":"0","X-Rider-Frame-Id":"frame-"+policy.revision,
      "X-Rider-Capture-Key":"revision-"+policy.revision,
      "X-Rider-Analysis-Json":JSON.stringify({run_id:"fixture-run",frame_id:"frame-"+policy.revision,sequence:policy.revision,state:"clear",model_id:policy.perception.model_id,artifact_sha256:sha,config_revision:policy.revision})
    },body:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC","base64")});
    if(path.startsWith("/camera/"))return json({detail:{code:"camera_off"}},404);
    return json({});
  });
  try {
    await page.goto(base+"/rider");
    await page.getByRole("button",{name:"Automatyzacja",exact:true}).click();
    await page.getByTestId("workspace-manual").click();
    const ids=["rider-forward","rider-left","rider-pad-stop","rider-right","rider-backward","rider-spin-left","rider-spin-right"];
    const bounds=async()=>Promise.all(ids.map(id=>page.getByTestId(id).boundingBox()));
    const same=async(expected,label)=>{
      const actual=await bounds();
      actual.forEach((box,i)=>check(box&&expected[i]&&Math.abs(box.y-expected[i].y)<=1&&Math.abs(box.x-expected[i].x)<=1,label+": "+ids[i]+" moved from "+JSON.stringify(expected[i])+" to "+JSON.stringify(box)));
    };
    const checkTuningScroll=async viewport=>{
      const scrollbars=await page.getByTestId("operator-tuning").evaluate(el=>{
        return [el,...el.querySelectorAll("*")].filter(node=>node.scrollHeight>node.clientHeight+2&&["auto","scroll"].includes(getComputedStyle(node).overflowY)).map(node=>node.className);
      });
      check(scrollbars.length<=1&&scrollbars.every(name=>name.includes("tuningBody")),"unexpected tuning scrollbars at "+viewport.width+": "+scrollbars.join(", "));
    };
    for(const viewport of [{width:1440,height:1000},{width:1280,height:720},{width:390,height:844}]){
      await page.setViewportSize(viewport);
      motionActive=false;
      await wait(async()=>!(await page.getByTestId("takeover-manual").count()),"idle state not applied");
      await page.getByTestId("rider-forward").waitFor({state:"visible"});
      await page.waitForTimeout(150);
      const initial=await bounds();
      const camera=page.getByTestId("workspace-content").locator("img").first();
      const cameraBefore=await camera.boundingBox();
      const cameraPanel=await page.getByTestId("workspace-content").boundingBox();
      const rail=await page.getByTestId("operator-tuning").boundingBox();
      const pad=await page.getByTestId("manual-pad").locator('[role="group"]').boundingBox();
      const mode=await page.getByTestId("rider-manual-mode").boundingBox();
      check(cameraBefore&&cameraPanel&&rail&&pad&&mode,"workspace geometry missing");
      check(mode.y>=pad.y+pad.height,"mode selector must be below the directional pad");
      check(initial.every(box=>box&&box.width>=56&&Math.abs(box.width-box.height)<=1&&box.width===initial[0].width),"direction and STOP targets must share square dimensions");
      await checkTuningScroll(viewport);
      if(viewport.width>=1280)check(Math.abs(cameraPanel.y-rail.y)<=1&&cameraPanel.x+cameraPanel.width<=rail.x,"camera and primary controls must align side by side");
      check(cameraBefore.height>=180&&cameraBefore.height<=420,"preview height must be bounded by the viewport");
      check(!(await page.getByTestId("operator-posture").innerText()).includes("undefined"),"unavailable height exposes undefined bounds");
      const sameCamera=async label=>{
        const current=await camera.boundingBox();
        check(current&&["x","y","width","height"].every(key=>Math.abs(current[key]-cameraBefore[key])<=1),label+": camera changed geometry");
      };
      motionActive=true;
      await page.getByTestId("takeover-manual").waitFor({state:"visible"});
      await same(initial,"owner/notice transition "+viewport.width);
      await sameCamera("owner transition");
      motionActive=false;
      estop=true;
      await page.getByTestId("rider-clear-estop").waitFor({state:"visible"});
      await same(initial,"estop transition "+viewport.width);
      await sameCamera("estop transition");
      const messageBox=await page.getByTestId("workspace-messages").boundingBox();
      check(messageBox&&messageBox.y>=cameraPanel.y+cameraPanel.height-1,"messages must be below the camera");
      estop=false;
      motionActive=false;
      await wait(async()=>!(await page.getByTestId("takeover-manual").count())&&!(await page.getByTestId("rider-clear-estop").count()),"disarmed state not applied");
      await same(initial,"notice cleared "+viewport.width);
      const cameraAfter=await camera.boundingBox();
      check(cameraAfter&&Math.abs(cameraAfter.y-cameraBefore.y)<=1&&Math.abs(cameraAfter.height-cameraBefore.height)<=1,"message changed camera geometry");
      await page.getByTestId("tuning-tab-model").click();
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
      await same(initial,"model settings opened");
      await sameCamera("model settings opened");
      await checkTuningScroll(viewport);
      await page.getByTestId("tuning-tab-motion").click();
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
      if(viewport.width>=1280&&viewport.height>=740){
        const scrolled=await page.getByTestId("operator-tuning").evaluate(el=>{
          const panel=el.querySelector('[class*="tuningBody"]');
          // Ensure the fixture exercises overflow even if the real options fit.
          const spacer=document.createElement("div");
          spacer.dataset.scrollFixture="true";
          spacer.style.height=panel.clientHeight+"px";
          spacer.setAttribute("aria-hidden","true");
          panel.append(spacer);
          panel.scrollTop=panel.scrollHeight;
          return panel.scrollTop>0&&panel.scrollHeight>panel.clientHeight&&["auto","scroll"].includes(getComputedStyle(panel).overflowY);
        });
        check(scrolled,"tuning options must actually scroll");
        await same(initial,"options scrolled");
        await sameCamera("options scrolled");
        await page.getByTestId("operator-tuning").evaluate(el=>{
          const panel=el.querySelector('[class*="tuningBody"]');
          panel.scrollTop=0;
          panel.querySelector("[data-scroll-fixture]").remove();
        });
        await page.getByTestId("workspace-settings-toggle").click();
        await page.waitForTimeout(300);
        await sameCamera("workspace details opened");
        await page.getByTestId("workspace-settings-toggle").click();
      }
      await page.getByTestId("workspace-automatic").click();
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
      await sameCamera("automatic mode");
      await page.getByTestId("workspace-journey").click();
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
      await sameCamera("journey mode");
      await page.getByTestId("workspace-manual").click();
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
      await sameCamera("manual mode");
      const legend=page.getByTestId("directional-results");
      const analysis=page.getByRole("button",{name:"Wizja Venom",exact:true});
      const raw=page.getByRole("button",{name:"Obraz surowy",exact:true});
      await analysis.click();
      await wait(async()=>await legend.getAttribute("aria-hidden")!=="true","analysis legend is hidden");
      const analysisLegend=await legend.boundingBox();
      await raw.click();
      await wait(async()=>await legend.getAttribute("aria-hidden")==="true","raw legend is visible");
      const rawLegend=await legend.boundingBox();
      check(analysisLegend&&rawLegend&&Math.abs(analysisLegend.height-rawLegend.height)<=1,"raw preview must reserve the analysis legend space");
      await analysis.click();
      await wait(async()=>await legend.getAttribute("aria-hidden")!=="true","analysis legend did not return");
      await page.getByTestId("rider-page").evaluate(el=>{el.scrollTop=0;});
    }
    check(calls.length===0,"layout test sent a mutation");
    return {pass:true,viewports:3,robot_contacted:false};
  } finally {
    // Stop polling before removing mocks, then wait for in-flight handlers.
    await page.goto("about:blank");
    await page.unrouteAll({behavior:"wait"});
  }
}
