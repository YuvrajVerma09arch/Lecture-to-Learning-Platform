/**
 * The honest waiting screen while a lecture is being processed.
 *
 * Every line and every pixel of the bar comes from stage_state rows on the
 * backend. Nothing is a fake timer: a cache hit or a slow stage reads as
 * what it actually is.
 */
import { useEffect } from "react";
import type { Lecture, LectureDetail } from "../types";
import {
  STAGE_ORDER,
  activeStage,
  bootLines,
  progressPercent,
  stageLabel,
  stageStatus,
} from "../lib/progress";

type DetailState = "loading" | "ready" | "error";

export function ProcessingScreen({
  lecture,
  detail,
  detailState,
  onRefresh,
}: {
  lecture: Lecture | null;
  detail: LectureDetail | null;
  detailState: DetailState;
  onRefresh: () => void;
}) {
  // Poll the detail view directly: the shell list poll refreshes status,
  // but stage details live on /api/lectures/{id}.
  useEffect(() => {
    const timer = window.setInterval(onRefresh, 5000);
    return () => window.clearInterval(timer);
  }, [onRefresh]);

  const stages = detail?.stages;
  const percent = progressPercent(lecture, stages);
  const current = activeStage(lecture, stages);
  const lines = bootLines(detail);
  const failed = lecture?.status === "failed";

  return (
    <main className="mx-auto max-w-3xl px-4 py-8">
      <div className="card p-4">
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="eyebrow">Processing lecture</p>
            <h1 className="mt-2 font-serif text-xl font-bold text-ink">
              {lecture?.title || "Preparing your lecture"}
            </h1>
          </div>
          <span className={`chip ${failed ? "chip-warn" : "chip-accent"}`}>
            {failed ? "FAILED" : `${percent}%`}
          </span>
        </div>

        <div className="mt-5">
          <div className="flex items-center justify-between gap-2">
            <span className="eyebrow">{stageLabel(current)}</span>
            <span className="font-mono text-sm text-muted" aria-hidden="true">
              [{percent}%]
            </span>
          </div>
          <div
            className="well progress-track mt-2 h-6"
            role="progressbar"
            aria-label="Lecture processing progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent}
            aria-valuetext={`${stageLabel(current)}, ${percent} percent`}
          >
            <div
              className={`progress-fill ${failed ? "progress-fill--failed" : ""}`}
              style={{ width: `${percent}%` }}
            />
          </div>
        </div>

        <ol className="stepper mt-5" aria-label="Processing stages">
          {STAGE_ORDER.map((stage) => {
            const status = stageStatus(lecture, stages, stage);
            return (
              <li key={stage} className={`step step--${status}`}>
                <span aria-hidden="true">
                  {status === "done" ? "[OK]" : status === "running" ? "[>>]" : status === "failed" ? "[!!]" : "[##]"}
                </span>{" "}
                {stageLabel(stage)}
              </li>
            );
          })}
        </ol>

        <section className="boot-panel mt-5" aria-label="Processing log">
          <h2 className="eyebrow">Boot log</h2>
          <div className="boot-log well mt-2" role="log" aria-live="polite" aria-relevant="additions">
            {detailState === "error" ? (
              <p className="boot-line boot-line--failed" role="alert">
                [!!] Could not read the lecture status. Retrying.
              </p>
            ) : lines.length === 0 ? (
              <p className="boot-line boot-line--running">
                [RUN] QUEUED - the lecture has been accepted and its first
                stage has not started yet. If this line does not change
                within a minute, the upload can be restarted without
                losing the file.
                <span className="boot-caret" aria-hidden="true">_</span>
              </p>
            ) : (
              lines.map((line) => (
                <p key={line.key} className={`boot-line boot-line--${line.glyph.toLowerCase()}`}>
                  [{line.time}] [{line.glyph}] {line.text}
                </p>
              ))
            )}
          </div>
        </section>

        {failed && (
          <p className="well mt-4 border-l-4 border-l-warn px-3 py-2 text-sm text-body" role="alert">
            {lecture?.failure_reason || "The pipeline stopped. The transcript has been kept."}
          </p>
        )}
      </div>
    </main>
  );
}
