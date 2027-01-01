"use client";

import { useCallback, useState } from "react";
import { Activity, Bot, Boxes, BrainCircuit, Gamepad2, RefreshCw, SlidersHorizontal, Smile, Camera } from "lucide-react";
import { RobotPilot } from "@/components/robot-pilot/robot-pilot";
import { analogSupported } from "./lib/navigation";
import { operatorTelemetry } from "./lib/operator-telemetry";
import { CameraPanel, ManualPad, safetyLabel } from "./components/control";
import { PilotActions, PilotAuthority, PilotHeight } from "./components/pilot-controls";
import pilot from "./pilot.module.css";
import { useLanguage } from "@/lib/i18n";
import { useTheme } from "@/lib/theme";
import { translate, type Translator } from "./lib/i18n";
import { safetyOf, settingsOf, scalarText, type Section } from "./lib/model";
import { useRider } from "./lib/use-rider";
import {useStudyRecording} from "./lib/use-study-recording";
import {StudyRecordingBar} from "./components/study-recording";
import { OperatorTuningProvider } from "./lib/operator-tuning";
import { Calibration } from "./components/calibration";
import { FaceStudio } from "./components/face";
import { Measurements } from "./components/measurements";
import { Empty, Panel, Select } from "./components/primitives";
import { Resources } from "./components/resources";
import { NavigationLoop } from "./components/navigation-loop";
import { Compute } from "./components/compute";
import {SamplesPanel} from "./components/samples-panel";
import { OperatorDiagnostics, RiderMessages } from "./components/operator-console";
import styles from "./rider.module.css";

const tabs = [
  { id: "pilot", label: "pilot.tab", Icon: Gamepad2 },
  { id: "control", label: "pilot.automatic", Icon: Bot },
  { id: "face", label: "face", Icon: Smile },
  { id: "state", label: "pilot.state", Icon: Activity },
  { id: "calibration", label: "calibration", Icon: SlidersHorizontal },
  { id: "resources", label: "resources", Icon: Boxes },
  { id: "compute", label: "compute", Icon: BrainCircuit },
  { id: "samples", label: "samples", Icon: Camera },
] as const;
type RiderTab = (typeof tabs)[number]["id"];

type PageContentProps={section:Section;client:ReturnType<typeof useRider>;recording:ReturnType<typeof useStudyRecording>;language:string;t:Translator};

/** Render the stable selected panel without recreating the page hooks. */
function RiderSelectedPanel({section,client,recording,language,t}:PageContentProps){
  const connection=client.status?.connection;
  /** Select the visible panel through the existing loading and configuration precedence. */
  function selectedPanelContent(){
    if(section === "samples")return (<SamplesPanel recording={recording} client={client} t={t} language={language}/>);
    if(client.loading && !client.status)return (<Panel title={t("device")}><Empty>{t("loading")}</Empty>{section === "control" && <RiderMessages client={client} t={t} language={language}/>}</Panel>);
    if(!connection?.configured && section === "calibration")return (<Calibration recording={recording} client={client} t={t} language={language}/>);
    if(!connection?.configured)return (<Panel title={t("device")}><Empty><Bot size={40} />{t("unconfigured")}</Empty>{section === "control" && <RiderMessages client={client} t={t} language={language}/>}</Panel>);
    return (<>
        {section === "control" && <NavigationLoop key={connection.session} client={client} t={t} language={language} studyRecording={recording}
          operatorDetails={<OperatorDiagnostics client={client} t={t} language={language}/>}
        />}
        {section === "overview" && <Measurements status={client.status} t={t} language={language} />}
        {section === "calibration" && <Calibration key={connection.session} recording={recording} client={client} t={t} language={language} />}
        {section === "resources" && <Resources key={connection.session} client={client} t={t} language={language} />}
        {section === "face" && <FaceStudio key={connection.session} client={client} t={t} language={language} />}
        {section === "compute" && <Compute key={connection.session} client={client} t={t} language={language} />}
      </>);
  }

  return <div className={section === "control" ? styles.controlPanel : undefined} id={`rider-panel-${section}`}>
    {selectedPanelContent()}
  </div>;
}

function RiderDevice({ client, t }: Pick<PageContentProps, "client" | "t">) {
  return <Select aria-label={t("environment")} title={t("environmentHint")} data-testid="rider-environment"
    value={client.config?.device_id ?? ""} disabled={!client.config || !!client.busy || !!client.activeDirection}
    onChange={event => void client.selectDevice(event.target.value || null)}>
    <option value="">{t("selectDevice")}</option>
    {(["demo", "device"] as const).map(mode => {
      const devices = client.config?.devices.filter(device => device.mode === mode) ?? [];
      const label = t(mode === "demo" ? "environmentDemo" : "environmentProd");
      if (!devices.length) return <option key={mode} disabled value={`unavailable-${mode}`}>{label} · {t("notConfigured")}</option>;
      return devices.map(device => <option key={device.id} value={device.id}>
        {label}{devices.length > 1 ? ` · ${device.label}` : ""}
      </option>);
    })}
  </Select>;
}

/** Keep page subscriptions, STOP and section ownership in one stable hook lifecycle. */
export default function RiderPage() {

  const { language } = useLanguage();
  const { theme } = useTheme();
  const t = useCallback((key: string, replacements?: Record<string, string | number>) => translate(language, key, replacements), [language]);
  const [active, setActive] = useState<RiderTab>("pilot");
  const section: Section = active === "pilot" ? "control" : active === "state" ? "overview" : active;
  const client = useRider(section);
  const recording = useStudyRecording(client.config?.device_id ?? null, client.config?.session ?? null);
  const connection = client.status?.connection;
  const onPilot = active === "pilot";
  const { hold, stopManual } = client;
  const stop = useCallback(() => { void stopManual().catch(() => undefined); }, [stopManual]);
  const stick = useCallback((x: number, y: number) => hold.stick(x, y), [hold]);
  const changeTab = (id: string) => {
    const next = tabs.find(tab => tab.id === id);
    if (!next || next.id === active) return;
    hold.release();
    // Automation owns its preview selection, including attaching to an active Venom run.
    if (onPilot && client.cameraStream === "raw") client.setCameraStream(null);
    setActive(next.id);
  };
  const error = client.notice?.tone === "error" || connection?.status === "offline";
  const recordingStatus = !onPilot || recording.capture.error || recording.capture.session?.state === "collecting";
  const showMessages = active !== "control" && (!onPilot || error);
  const { battery } = operatorTelemetry(client.status);
  const hint = analogSupported(client.status) ? (client.canMove ? "pilot.busy" : "pilot.manual") : "pilot.unsupported";
  return <div className={pilot.root} data-testid="rider-page" data-section={active} data-theme={theme}>
    <OperatorTuningProvider key={connection?.device_id ?? "unconfigured"}>
      <RobotPilot title="Rider-Pi" connected={client.canMutate}
        device={<RiderDevice client={client} t={t}/>}
        battery={battery.lastValue} batteryStatus={{ stale: battery.quality === "stale" }}
        status={onPilot ? <PilotAuthority client={client} t={t}/> : <span>{t(safetyLabel(safetyOf(client.status).state))}</span>}
        headerActions={<button type="button" data-testid="rider-refresh" aria-label={t("refresh")}
          title={t(client.refreshing ? "connectionRefreshing" : "connectionRefreshHint")} aria-busy={client.refreshing}
          onClick={() => void client.refresh()} disabled={client.loading || !!client.busy}><RefreshCw size={16}/></button>}
        tabs={tabs.map(({ id, label, Icon }) => ({ id, label: t(label), icon: <Icon size={16}/> }))}
        activeTab={active} onTab={changeTab}
        camera={batteryOverlay => onPilot && <CameraPanel key={connection?.session} client={client} t={t} language={language} compact pilotRecording={recording} batteryOverlay={batteryOverlay}/>}
        joystickEnabled={onPilot && client.canStick}
        joystickHint={t(!connection?.configured ? "unconfigured" : hint)}
        onStick={stick} moving={!!client.activeDirection} onStop={stop}
        arrowsHaveStop
        arrows={onPilot && <ManualPad key={connection?.session} client={client} t={t} language={language} pilot minimal compact/>}
        adjustment={<PilotHeight key={connection?.session + ":" + scalarText(settingsOf(client.status).revision)}
          client={client} t={t} language={language}/>}
        actionsTitle={t("pilot.turn")} actions={<PilotActions client={client} t={t}/>}
        message={(showMessages || recordingStatus || safetyOf(client.status).state === "ESTOP") && <>
          {recordingStatus && <div data-testid="rider-toolbar"><StudyRecordingBar recording={recording} client={client} t={t} actions={!onPilot}/></div>}
          {showMessages && <RiderMessages client={client} t={t} language={language}/>}
          {onPilot && safetyOf(client.status).state === "ESTOP" && <span>{t("estop")}</span>}
        </>}>
        {!onPilot && <div className={styles.page + " " + pilot.workspace}>
          <RiderSelectedPanel section={section} client={client} recording={recording} language={language} t={t}/>
        </div>}
      </RobotPilot>
    </OperatorTuningProvider>
  </div>;
}
