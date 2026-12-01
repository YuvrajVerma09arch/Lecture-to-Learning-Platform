/** The transcript behind a timestamp link, plus replay of the real audio. */
import { useRef, useState } from "react";
import { api } from "../api";
import { formatTime } from "../lib/format";
import type { Segment } from "../types";

function AudioReplay({
  lectureId,
  start,
  end,
}: {
  lectureId: string;
  start: number;
  end: number;
}) {
  const ref = useRef<HTMLAudioElement>(null);
  const [error, setError] = useState(false);
  const [playing, setPlaying] = useState(false);

  const play = async () => {
    const audio = ref.current;
    if (!audio) return;
    setError(false);
    try {
      audio.currentTime = start;
      await audio.play();
      setPlaying(true);
    } catch {
      setError(true);
    }
  };

  return (
    <div className="mt-2">
      <audio
        ref={ref}
        src={lectureId ? api.lectureAudioUrl(lectureId) : undefined}
        preload="none"
        onEnded={() => setPlaying(false)}
        onPause={() => setPlaying(false)}
        onTimeUpdate={() => {
          const audio = ref.current;
          if (audio && audio.currentTime >= end) audio.pause();
        }}
        onError={() => setError(true)}
        aria-label="Original lecture recording"
      />
      <button type="button" onClick={() => void play()} className="btn btn-secondary">
        {playing ? "Replay audio" : "Hear this moment"}
      </button>
      {error ? (
        <span className="ml-2 text-xs text-muted">
          The original recording is no longer cached on this server.
        </span>
      ) : null}
    </div>
  );
}

export function SourceExcerpt({
  start,
  end,
  segments,
  lectureId,
}: {
  start: number;
  end: number;
  segments: Segment[];
  lectureId: string;
}) {
  const covering = segments.filter(
    (segment) => segment.end_seconds > start && segment.start_seconds < end,
  );

  return (
    <div tabIndex={-1} className="well mt-2 px-3 py-2">
      <p className="eyebrow">
        Transcript {formatTime(start)} to {formatTime(end)}
      </p>
      {lectureId ? <AudioReplay lectureId={lectureId} start={start} end={end} /> : null}
      {covering.length === 0 ? (
        <p className="mt-1 text-sm text-muted">
          No transcript segment covers this span of the recording.
        </p>
      ) : (
        <ul className="mt-2 space-y-2">
          {covering.map((segment) => (
            <li key={segment.seq} className="text-sm text-body">
              <span className="mr-2 font-mono text-xs text-muted">
                {formatTime(segment.start_seconds)}
              </span>
              {segment.text}
              {segment.visual_dependent ? (
                <span className="mt-1 block border-l-2 border-strong-line pl-2 text-xs text-muted">
                  This part of the recording referred to material shown on
                  screen, so the transcript is incomplete.
                </span>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
