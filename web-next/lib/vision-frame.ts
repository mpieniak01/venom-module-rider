import { record, type JsonRecord } from "./model";

export type FrameTiming = { ageMs?: number; receivedAt?: number; ageSource?: string };
export function frameAge(frame: FrameTiming | null, now = performance.now()): number | null {
  if (!frame || !Number.isFinite(frame.ageMs) || !Number.isFinite(frame.receivedAt)) return null;
  return Math.max(0, frame.ageMs! + Math.max(0, now - frame.receivedAt!));
}
export const PREVIEW_ANALYSIS_MAX_CHARS = 4096;
/** Forward the original camera provenance only from an authenticated preview record. */
export function visionSourceFrame(source: JsonRecord | undefined) {
  if (!source) return undefined;
  const { camera_session, sequence, transport_epoch, pipeline_revision, frame_id, sha256 } = source;
  if (typeof camera_session !== "string" || !/^[a-zA-Z0-9_-]{1,160}$/.test(camera_session)
    || typeof frame_id !== "string" || !/^[a-zA-Z0-9_-]{1,160}$/.test(frame_id)
    || typeof sha256 !== "string" || !/^[a-f0-9]{64}$/.test(sha256)
    || typeof sequence !== "number" || !Number.isSafeInteger(sequence) || sequence < 1
    || typeof transport_epoch !== "number" || !Number.isSafeInteger(transport_epoch) || transport_epoch < 0
    || typeof pipeline_revision !== "number" || !Number.isSafeInteger(pipeline_revision) || pipeline_revision < 1
    || frame_id !== `${camera_session}-${sequence}`) return undefined;
  return { camera_session, sequence, transport_epoch, pipeline_revision, frame_id, sha256 };
}
export function readAnalysis(header: string | null): JsonRecord | undefined {
  if (!header || header.length > PREVIEW_ANALYSIS_MAX_CHARS) return undefined;
  try {
    const row = record(JSON.parse(header));
    if (typeof row.run_id !== "string" || typeof row.frame_id !== "string"
      || !Number.isInteger(row.sequence) || !Number.isInteger(row.config_revision)
      || !["clear", "obstacle", "unknown"].includes(String(row.state))) return undefined;
    return row;
  } catch { return undefined; }
}
