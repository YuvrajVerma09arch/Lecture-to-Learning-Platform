/**
 * Progress derived from the real stage_state rows, never from a timer.
 *
 * Only three stages are persisted by the pipeline (ingest is a log line),
 * and a cache hit can skip transcribe entirely, so a missing row is inferred
 * as done once a later stage exists.
 */
import type { Lecture, LectureDetail, StageState } from "../types";

export const STAGE_ORDER = ["transcribe", "segment", "note"] as const;
export type StageName = (typeof STAGE_ORDER)[number];

const LABELS: Record<StageName, string> = {
  transcribe: "Transcribing audio",
  segment: "Building topics",
  note: "Writing notes",
};

export function stageLabel(stage: StageName): string {
  return LABELS[stage];
}

export function stageStatus(
  lecture: Lecture | null,
  stages: Record<string, StageState> | undefined,
  stage: StageName,
): "done" | "running" | "failed" | "todo" {
  const value = stages?.[stage]?.status;
  if (value === "done" || value === "running" || value === "failed") return value;
  // A skipped stage produces no row, and the only skip the pipeline makes
  // is transcribe on a cache hit -- proven by any row after it. Every
  // other stage is written "done" before its successor starts, so a
  // missing row means it has not run yet; inferring backwards would show
  // "Writing notes: done" while the pipeline was still transcribing.
  if (
    stage === "transcribe" &&
    Boolean(stages?.["segment"] ?? stages?.["note"])
  ) {
    return "done";
  }
  if (lecture?.status === "ready") return "done";
  if (lecture?.failed_stage === stage) return "failed";
  return "todo";
}

export function progressPercent(
  lecture: Lecture | null,
  stages: Record<string, StageState> | undefined,
): number {
  if (lecture?.status === "ready") return 100;
  const done = STAGE_ORDER.filter((s) => stageStatus(lecture, stages, s) === "done").length;
  const running = STAGE_ORDER.some((s) => stageStatus(lecture, stages, s) === "running");
  return Math.min(100, Math.round(done * (100 / STAGE_ORDER.length)) + (running ? 6 : 0));
}

export interface BootLine {
  key: string;
  time: string;
  glyph: "OK" | "RUN" | "!!";
  text: string;
}

export function bootLines(detail: LectureDetail | null): BootLine[] {
  if (!detail) return [];
  const rows: BootLine[] = [];
  for (const stage of STAGE_ORDER) {
    const state = detail.stages?.[stage];
    if (!state) continue;
    const stamp = state.updated_at
      ? new Date(state.updated_at * 1000).toLocaleTimeString()
      : "";
    const detailText = state.detail?.trim();
    const glyph = state.status === "done" ? "OK" : state.status === "failed" ? "!!" : "RUN";
    const text = `${stage.toUpperCase()}${detailText ? ` - ${detailText}` : ""}`;
    rows.push({ key: `${stage}-${state.status}-${state.updated_at ?? ""}`, time: stamp, glyph, text });
  }
  return rows;
}

export function activeStage(
  lecture: Lecture | null,
  stages: Record<string, StageState> | undefined,
): StageName {
  return (
    STAGE_ORDER.find((s) => stageStatus(lecture, stages, s) === "running") ??
    STAGE_ORDER.find((s) => stageStatus(lecture, stages, s) === "todo") ??
    "note"
  );
}
