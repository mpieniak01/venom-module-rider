import { useEffect, useRef, useState, type ReactNode } from "react";
import { CircleDot, Maximize2, Minimize2, ScanEye, SlidersHorizontal, Square, Video } from "lucide-react";
import type { Translator } from "../lib/i18n";
import type { RiderClient } from "../lib/use-rider";
import type { StudyRecording } from "../lib/use-study-recording";
import { SimulationPreview } from "./simulation";
import { safetyOf } from "../lib/model";
import styles from "../pilot.module.css";

type PilotCameraProps = {
  client: RiderClient; t: Translator; recording: StudyRecording;
  surface: ReactNode; batteryOverlay?: ReactNode; live: boolean; children: ReactNode;
  chooseStream: (stream: RiderClient["cameraStream"]) => Promise<void>;
  changePower: () => Promise<void>; cameraOn: boolean; previewBusy: boolean; failure: string;
};

/** Pilot uses the same decoded frame, controls and recording session as the advanced workspace. */
export function PilotCamera({ client, t, surface, batteryOverlay, live, children, recording, chooseStream,
  changePower, cameraOn, previewBusy, failure }: PilotCameraProps) {
  const [expanded, setExpanded] = useState(false);
  const [settings, setSettings] = useState(false);
  const { capture } = recording;
  const active = capture.session?.state === "collecting";
  const { pipeline, cameraStream, setCameraStream } = client;
  const simulated = client.status?.connection.mode === "demo" && safetyOf(client.status).simulated === true;
  const native = pipeline.status;
  const autoPreview = useRef(true);
  // Only subscribe to an already-running camera. Starting a producer requires a click.
  useEffect(() => {
    if (simulated || !autoPreview.current || !cameraOn || !client.canMutate) return;
    autoPreview.current = false;
    if (!cameraStream) setCameraStream("raw");
  }, [cameraOn, cameraStream, client.canMutate, setCameraStream, simulated]);
  const start = !!native && !cameraOn;
  const blocked = simulated || !client.canMutate || previewBusy || pipeline.busy || native?.state === "stopping"
    || (!native && pipeline.supported !== false);
  const analysis = native?.profile.analysis_location === "local" ? "proc" : "venom";
  const previewLabel = t(start ? "cameraSwitchOn" : cameraStream ? "hidePreview" : "showPreview");
  const expandLabel = t(expanded ? "pilot.collapse" : "pilot.expand");
  const togglePreview = () => {
    autoPreview.current = false;
    if (start) void changePower();
    else void chooseStream(cameraStream ? null : "raw");
  };
  return <div className={styles.camera} data-expanded={expanded}>
    <div className={styles.screen}>
      {simulated ? <SimulationPreview status={client.status} t={t}/> : surface}
      {batteryOverlay}
      {!simulated && live && <strong className={styles.live}>{t("pilot.live")}</strong>}
      <button type="button" className={styles.expand} aria-label={expandLabel} title={expandLabel}
        onClick={() => setExpanded(!expanded)} disabled={!!client.activeDirection}>
        {expanded ? <Minimize2 size={18}/> : <Maximize2 size={18}/>}
      </button>
      {failure && <div role="alert" className={styles.error}>{t(failure)}</div>}
      {settings && <div className={styles.settings}>
        <button type="button" onClick={() => setSettings(false)}>{t("close")}</button>
        {children}
      </div>}
    </div>
    <div className={styles.tools}>
      <button type="button" aria-label={previewLabel} title={previewLabel} aria-pressed={!!cameraStream && !start}
        disabled={blocked} onClick={togglePreview}><Video size={18}/><span>{t("camera")}</span></button>
      <button type="button" aria-pressed={cameraStream === analysis} disabled={blocked || start}
        onClick={() => void chooseStream(cameraStream === analysis ? "raw" : analysis)}>
        <ScanEye size={18}/>{t("workspace.analysis")}
      </button>
      <button type="button" aria-label={t(active ? "study.end" : "study.record")} title={t("study.globalHint")}
        aria-pressed={active} disabled={capture.busy || (!active && !client.canMutate)}
        onClick={() => active ? void capture.end() : void capture.start("manual")}>
        {active ? <Square size={16}/> : <CircleDot size={18}/>}{t(active ? "study.endShort" : "study.recordShort")}
      </button>
      <button type="button" aria-expanded={settings} aria-label={t("cameraTools")} title={t("cameraTools")}
        disabled={simulated || !!client.activeDirection} onClick={() => setSettings(!settings)}><SlidersHorizontal size={18}/></button>
      {expanded && <button type="button" className={styles.stop}
        onClick={() => void client.stopManual().catch(() => undefined)}>{t("stopShort")}</button>}
    </div>
  </div>;
}
