import { useState } from "react";
import { Check, Minus, MoveVertical, Plus, RotateCcw, RotateCw, Scale, ShieldCheck, ShieldOff } from "lucide-react";
import { actuatorState, displayValue, finite, record, safetyOf, settingsOf, type NumericDescriptor } from "../lib/model";
import type { RiderClient } from "../lib/use-rider";
import type { Translator } from "../lib/i18n";
import styles from "../pilot.module.css";

type PilotProps = { client: RiderClient; t: Translator };

export function PilotAuthority({ client, t }: PilotProps) {
  const safety = safetyOf(client.status);
  const panel = record(safety.panel_control);
  const armed = safety.state === "ARMED";
  const manual = armed && safety.owner === "manual" && (panel.version !== 1 || panel.holder === client.panelId);
  const label = manual ? t("disarm") : t(armed ? "takeManual" : "arm");
  if (safety.state === "ESTOP") return <strong>{t("estop")}</strong>;
  if (!client.canMutate || !client.canArm) return <span>{t("unknown")}</span>;
  return <button type="button" className={styles.authority} data-testid="rider-arm"
    aria-label={label} title={label} disabled={!!client.busy || !!client.activeDirection}
    onClick={() => manual ? void client.command({ action: "disarm", owner: "manual" }) : void client.takeManual(t("manual"))}>
    {armed ? <ShieldCheck size={16}/> : <ShieldOff size={16}/>}
    {manual ? t("pilot.armed") : label}
  </button>;
}

/** Edit a local SDK target only. The Pi descriptor defines the scale, bounds and units. */
export function PilotHeight({ client, t, language }: PilotProps & { language: string }) {
  const [draft, setDraft] = useState<number | null>(null);
  const fields = record(record(settingsOf(client.status).parameter_schema).actuator_fields);
  const descriptor = record(fields.height) as NumericDescriptor;
  const { minimum, maximum, step = 1 } = descriptor;
  const target = record(actuatorState(client.status).height).value;
  const value = draft ?? (finite(target) ? target : undefined);
  const available = descriptor.type === "integer" && finite(minimum) && finite(maximum) && maximum >= minimum
    && Number.isInteger(step) && step > 0 && record(record(safetyOf(client.status).capabilities).height).available !== false;
  const valid = available && finite(value) && Number.isInteger(value) && value >= minimum && value <= maximum
    && (value - minimum) % step === 0;
  const blocked = !available || !client.canMutate || !!client.busy || !!client.activeDirection;
  const apply = () => {
    if (!valid) return;
    void client.command({ action: "height", height: value }).then(response => { if (response) setDraft(null); });
  };
  return <div className={styles.height}>
    <strong><MoveVertical size={18}/>{t("pilot.height")}</strong>
    <div className={styles.range}>
      <button type="button" aria-label={t("pilot.lower")} disabled={blocked || !valid || value - step < minimum}
        onClick={() => valid && setDraft(value - step)}><Minus size={16}/></button>
      <input type="range" aria-label={t("operator.height")} min={minimum} max={maximum} step={step}
        disabled={blocked} value={value ?? minimum ?? 0}
        onPointerDown={event => setDraft(Number(event.currentTarget.value))}
        onChange={event => setDraft(Number(event.currentTarget.value))}/>
      <button type="button" aria-label={t("pilot.raise")} disabled={blocked || !available || (finite(value) && value + step > maximum)}
        onClick={() => available && setDraft(finite(value) ? value + step : minimum)}><Plus size={16}/></button>
    </div>
    <output>{valid ? displayValue(value, descriptor, language) : "—"} {descriptor.display_unit}</output>
    <button type="button" aria-label={t("apply")} className={styles.apply} disabled={blocked || !client.canSetHeight || !valid}
      onClick={apply}><Check size={16}/><span>{t("apply")}</span></button>
  </div>;
}

export function PilotActions({ client, t }: PilotProps) {
  const settings = settingsOf(client.status);
  const fields = record(record(settings.parameter_schema).actuator_fields);
  const balance = record(actuatorState(client.status).balance);
  const capabilities = record(safetyOf(client.status).capabilities);
  const canTurn = client.canNavigate && record(settings.control_modes).in_place_turn_version === 1;
  return <>
    {(["left", "right"] as const).map(direction => {
      const Icon = direction === "left" ? RotateCcw : RotateCw;
      const label = t(direction === "left" ? "turnInPlaceLeft" : "turnInPlaceRight");
      return <button key={direction} type="button" title={label} aria-label={label}
        disabled={!canTurn || !!client.activeDirection || !!client.busy}
        onClick={() => {
          client.hold.start(direction, -5, "in_place");
          client.hold.end(-5);
        }}><Icon size={18}/>{t(direction)}</button>;
    })}
    <button type="button" title={t("balance")} aria-pressed={balance.enabled === true}
      disabled={!client.canSetBalance || !!client.busy || !!client.activeDirection ||
        record(fields.balance).type !== "boolean" || record(capabilities.balance).available === false}
      onClick={() => void client.command({ action:"balance", enabled:balance.enabled !== true })}>
      <Scale size={18}/>{t("pilot.balance")}
    </button>
  </>;
}
