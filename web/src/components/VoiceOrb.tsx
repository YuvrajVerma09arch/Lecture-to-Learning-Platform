/**
 * The little glowing orb beside the voice status line.
 *
 * It is decorative: the panel's aria-live sentence is the single accessible
 * announcement channel. The orb only mirrors that sentence in colour and
 * motion, and reacts to the same LevelMeter instances the meters read.
 */
import { useEffect, useRef } from "react";
import type { LiveKitRoom } from "../hooks/useLiveKitRoom";

type OrbMode =
  | "off"
  | "connecting"
  | "error"
  | "thinking"
  | "speaking"
  | "listening"
  | "interrupted"
  | "waiting";

/**
 * Mirrors the priority order of VoicePanel's describeState so the light
 * never disagrees with the words. Announcements stay sticky here too, which
 * is intentional: both surfaces tell the same story.
 */
function deriveMode(room: LiveKitRoom): OrbMode {
  if (room.status === "idle") return "off";
  if (room.status === "connecting" || room.status === "reconnecting") return "connecting";
  if (room.status === "error") return "error";
  if (room.announced === "thinking") return "thinking";
  if (room.announced === "speaking") return "speaking";
  if (room.announced === "listening") return "listening";
  if (room.interrupted) return "interrupted";
  if (room.agentSpeaking) return "speaking";
  if (room.studentSpeaking) return "listening";
  if (room.thinking) return "thinking";
  if (!room.agentPresent) return "waiting";
  return "listening";
}

export function VoiceOrb({ room }: { room: LiveKitRoom }) {
  const ref = useRef<HTMLSpanElement>(null);
  const mode = deriveMode(room);

  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const clear = () => element.style.setProperty("--orb-level", "0");
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      clear();
      return;
    }

    let frame = 0;
    const tick = () => {
      const meter =
        mode === "speaking"
          ? room.outputMeter
          : mode === "listening" || mode === "interrupted"
            ? room.inputMeter
            : null;
      // getLevel is non-destructive: the AudioMeter reads the same signal.
      const level = meter ? meter.getLevel() : 0;
      element.style.setProperty("--orb-level", level.toFixed(3));
      frame = window.requestAnimationFrame(tick);
    };
    frame = window.requestAnimationFrame(tick);
    return () => {
      window.cancelAnimationFrame(frame);
      clear();
    };
  }, [mode, room.inputMeter, room.outputMeter]);

  return <span ref={ref} aria-hidden="true" className={`orb orb--${mode}`} />;
}
