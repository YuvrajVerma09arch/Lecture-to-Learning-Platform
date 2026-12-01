/**
 * Screen B: doubt chat.
 *
 * The voice tutor and the text path answer from the same lecture, so a
 * student can speak when the microphone works and type when it does
 * not. The screen shows which of the two is happening, what was heard
 * and what was said back.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { useLiveKitRoom } from "../hooks/useLiveKitRoom";
import { Conversation, type ConversationItem } from "../components/Conversation";
import { QuestionForm } from "../components/QuestionForm";
import { VoicePanel } from "../components/VoicePanel";
import { EmptyState } from "../components/States";
import { defaultLanguage } from "../lib/languages";
import type { ChatAnswer, Lecture } from "../types";

export function Chat({
  lectureId,
  lectures,
  onNavigate,
}: {
  lectureId: string | null;
  lectures: Lecture[];
  onNavigate: (path: string, params?: Record<string, string>) => void;
}) {
  const lecture = lectures.find((item) => item.id === lectureId) ?? null;
  // The tutor only works from a settled lecture: while the pipeline is
  // still moving there is nothing to answer from, so the voice panel
  // and the question box wait. The shell's poll re-renders this.
  const processing =
    lecture !== null && lecture.status !== "ready" && lecture.status !== "failed";
  const [pickedLanguage, setPickedLanguage] = useState<string | null>(null);
  const sessionLanguage =
    pickedLanguage ?? defaultLanguage(lecture?.language_code);
  const room = useLiveKitRoom(lectureId, sessionLanguage);
  const [allLectures, setAllLectures] = useState(false);
  const [question, setQuestion] = useState("");
  const [pending, setPending] = useState(false);
  const [answer, setAnswer] = useState<ChatAnswer | null>(null);
  const [askError, setAskError] = useState<Error | null>(null);
  const [items, setItems] = useState<ConversationItem[]>([]);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const lastQuestion = useRef("");

  useEffect(() => {
    setAnswer(null);
    setAskError(null);
    setItems([]);
    setPickedLanguage(null);
  }, [lectureId]);

  // Leaving the voice lecture closes the room. The hook tears down on
  // unmount only, so hiding VoicePanel alone would keep the microphone
  // and a live agent session running with no visible stop control.
  useEffect(() => {
    if (allLectures && room.status !== "idle") void room.stop();
  }, [allLectures, room]);

  useEffect(() => {
    const latest = items[items.length - 1];
    if (!latest) return;
    if (latest.kind === "voice" && !latest.final) return;
    transcriptRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [items]);

  const voiceItems: ConversationItem[] = useMemo(
    () =>
      room.entries.map((entry) => ({
        kind: "voice" as const,
        id: entry.id,
        at: entry.at,
        speaker: entry.speaker,
        text: entry.text,
        final: entry.final,
      })),
    [room.entries],
  );

  const merged = useMemo(
    () => [...items, ...voiceItems].sort((a, b) => a.at - b.at),
    [items, voiceItems],
  );

  const ask = async (textOverride?: string) => {
    const text = (textOverride ?? question).trim();
    if (!text || (!allLectures && !lectureId) || pending) return;
    lastQuestion.current = text;
    setPending(true);
    setAskError(null);
    setQuestion("");
    setItems((current) => [
      ...current,
      { kind: "question", id: `q-${Date.now()}`, at: Date.now(), text },
    ]);
    try {
      const result = await api.ask(text, allLectures ? null : lectureId);
      setAnswer(result);
      setItems((current) => [
        ...current,
        { kind: "answer", id: `a-${Date.now()}`, at: Date.now(), answer: result },
      ]);
    } catch (error) {
      setAskError(error instanceof Error ? error : new Error(String(error)));
      // The question is put back so it can be edited and sent again.
      setQuestion(text);
    } finally {
      setPending(false);
    }
  };

  if (!lectureId && !allLectures) {
    return (
      <main id="main" className="mx-auto max-w-3xl px-4 py-6">
        <h1 className="sr-only">Doubt chat</h1>
        <EmptyState
          title="Choose a lecture"
          body="Pick a lecture above. The tutor answers only about the lecture that is selected."
        />
      </main>
    );
  }

  return (
    <main id="main" className="mx-auto max-w-3xl px-4 pb-24 pt-4">
      <h1 className="font-serif text-xl font-bold tracking-[0.02em] text-ink">
        <span className="text-accent">▸</span> Doubt chat
      </h1>
      <p className="mt-1 text-sm text-muted">
        {allLectures
          ? "Searching every lecture you own. The answer cites the lecture it came from."
          : lecture
            ? `About ${lecture.title}. `
            : ""}
        {allLectures ? "Type your question." : "Speak to the tutor, or type your question."}
      </p>

      <div className="mt-3 flex flex-wrap gap-2" role="group" aria-label="Search scope">
        <button
          type="button"
          aria-pressed={!allLectures}
          onClick={() => setAllLectures(false)}
          className={allLectures ? "chip" : "chip chip-accent"}
        >
          This lecture
        </button>
        <button
          type="button"
          aria-pressed={allLectures}
          onClick={() => setAllLectures(true)}
          className={allLectures ? "chip chip-accent" : "chip"}
        >
          All my lectures
        </button>
      </div>

      {allLectures ? (
        <div className="mt-4 well px-3 py-2 text-sm text-body">
          Voice tutoring stays with one lecture; pick “This lecture” to speak.
          In this mode every answer is text and sources jump to their own lecture.
        </div>
      ) : null}

      {!allLectures && processing ? (
        <div className="card mt-4 px-4 py-5">
          <p className="eyebrow">Waiting for the lecture</p>
          <p className="mt-2 max-w-prose text-sm text-muted">
            This recording is still being transcribed and turned into notes.
            The tutor opens here as soon as it finishes — this page updates
            on its own.
          </p>
        </div>
      ) : (
        <>
          {allLectures ? null : (
          <VoicePanel
            room={room}
            language={sessionLanguage}
            onLanguageChange={setPickedLanguage}
          />
          )}

          <div ref={transcriptRef}>
            <Conversation
              items={merged}
              onOpenSource={(seconds, sourceLectureId) =>
                onNavigate("/notes", {
                  lecture: sourceLectureId,
                  source: String(Math.round(seconds)),
                })
              }
            />
          </div>

          <QuestionForm
            value={question}
            onChange={setQuestion}
            onSubmit={() => void ask()}
            pending={pending}
            error={askError}
            onRetry={() => void ask(lastQuestion.current)}
            lastAnswerMs={answer ? (answer.timings.total_ms ?? 0) : null}
          />
        </>
      )}
    </main>
  );
}
