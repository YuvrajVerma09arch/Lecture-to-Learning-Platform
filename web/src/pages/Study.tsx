/**
 * Exam Sprint: one interleaved revision queue across every lecture.
 *
 * Cards are ordered by how badly they need rehearsing, then interleaved
 * by lecture so a session cannot turn into re-reading one topic. Each card
 * keeps its source lecture and the exact segment ids it came from.
 */
import { useMemo, useState } from "react";
import { api } from "../api";
import { useAsync } from "../hooks/useAsync";
import type { Flashcard } from "../types";
import { ErrorState, LoadingState } from "../components/States";

const GRADES = [
  { quality: 1, label: "Again" },
  { quality: 3, label: "Good" },
  { quality: 5, label: "Easy" },
] as const;

function buildQueue(cards: Flashcard[]): Flashcard[] {
  const groups = new Map<string, Flashcard[]>();
  for (const card of [...cards].sort((a, b) => b.lapses - a.lapses || a.due_at - b.due_at)) {
    const group = groups.get(card.lecture_id) ?? [];
    group.push(card);
    groups.set(card.lecture_id, group);
  }
  // Round-robin: unlike topics sit next to each other, deterministically.
  const queue: Flashcard[] = [];
  let remaining = true;
  while (remaining) {
    remaining = false;
    for (const group of groups.values()) {
      const card = group.shift();
      if (card) {
        queue.push(card);
        remaining = true;
      }
    }
  }
  return queue;
}

export function Study() {
  const cards = useAsync(() => api.flashcards(undefined, true), []);
  const [queue, setQueue] = useState<Flashcard[] | null>(null);
  const [position, setPosition] = useState(0);
  const [revealed, setRevealed] = useState(false);
  const [grading, setGrading] = useState(false);
  const [error, setError] = useState<Error | null>(null);

  const all = cards.data?.cards ?? [];
  const weak = useMemo(
    () =>
      [...all]
        .filter((card) => card.lapses > 0)
        .sort((a, b) => b.lapses - a.lapses)
        .slice(0, 3),
    [all],
  );

  const start = () => {
    setQueue(buildQueue(all));
    setPosition(0);
    setRevealed(false);
    setError(null);
  };

  const grade = async (quality: number) => {
    const card = queue?.[position];
    if (!card || grading) return;
    setGrading(true);
    setError(null);
    try {
      await api.reviewCard(card.id, quality);
      if (queue && position + 1 >= queue.length) {
        // Advance past the end; keep the queue so the summary can report
        // how many cards were actually revised.
        setPosition(position + 1);
        setRevealed(false);
      } else {
        setPosition(position + 1);
        setRevealed(false);
      }
    } catch (err) {
      setError(err instanceof Error ? err : new Error(String(err)));
    } finally {
      setGrading(false);
    }
  };

  if (cards.status === "loading") {
    return (
      <main id="main" className="mx-auto max-w-3xl px-4 py-6">
        <LoadingState label="Gathering your revision queue" />
      </main>
    );
  }
  if (cards.status === "error" && cards.error) {
    return (
      <main id="main" className="mx-auto max-w-3xl px-4 py-6">
        <ErrorState error={cards.error} onRetry={cards.reload} />
      </main>
    );
  }

  if (queue !== null) {
    const card = queue[position];
    if (!card) {
      return (
        <main id="main" className="mx-auto max-w-3xl px-4 py-6">
          <div className="card px-4 py-6">
            <h1 className="font-serif text-lg font-semibold text-ink">Sprint complete</h1>
            <p className="mt-2 text-sm text-body">
              You revised {queue.length} cards from across your lectures. Each now has its
              next scheduled date.
            </p>
            <button type="button" onClick={() => setQueue(null)} className="btn btn-primary mt-4">
              Back to overview
            </button>
          </div>
        </main>
      );
    }
    return (
      <main id="main" className="mx-auto max-w-3xl px-4 py-6">
        <p className="eyebrow" role="status">
          Card {position + 1} of {queue.length} · {card.lecture_title}
          {card.lapses > 0 ? ` · missed ${card.lapses}x` : ""}
        </p>
        <div className="card mt-2 px-4 py-6 sm:px-6">
          <h1 className="font-serif text-lg font-semibold leading-snug text-ink">
            {card.question}
          </h1>
          {revealed ? (
            <>
              <hr className="my-4 border-line" />
              <p className="whitespace-pre-line text-sm leading-6 text-body">{card.answer}</p>
              <div className="mt-5 flex flex-wrap gap-2">
                {GRADES.map((g) => (
                  <button
                    key={g.quality}
                    type="button"
                    disabled={grading}
                    onClick={() => grade(g.quality)}
                    className="btn btn-secondary"
                  >
                    {g.label}
                  </button>
                ))}
              </div>
            </>
          ) : (
            <button type="button" onClick={() => setRevealed(true)} className="btn btn-primary">
              Show answer
            </button>
          )}
        </div>
        {error ? (
          <div className="mt-4">
            <ErrorState error={error} />
          </div>
        ) : null}
      </main>
    );
  }

  return (
    <main id="main" className="mx-auto max-w-3xl px-4 py-6">
      <div className="card px-4 py-5 sm:px-6">
        <p className="eyebrow">Exam sprint</p>
        <h1 className="mt-2 font-serif text-xl font-bold text-ink">
          {all.length} cards due across your lectures
        </h1>
        <p className="mt-1 text-sm text-muted">
          Cards you keep missing come first, then the queue mixes lectures so you
          recall instead of re-reading one topic.
        </p>
        {weak.length > 0 ? (
          <div className="well mt-4 px-3 py-2 text-sm text-body" aria-label="Weak areas">
            <span className="eyebrow">Needs attention</span>
            <ul className="mt-1 list-inside list-disc">
              {weak.map((card) => (
                <li key={card.id}>
                  {card.lecture_title}: {card.question} (missed {card.lapses}x)
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        <div className="mt-4 flex flex-wrap gap-2">
          <button
            type="button"
            disabled={all.length === 0}
            onClick={start}
            className="btn btn-primary"
          >
            {all.length === 0 ? "Nothing due" : `Start sprint (${all.length})`}
          </button>
          <button type="button" onClick={cards.reload} className="btn btn-secondary">
            Refresh
          </button>
        </div>
      </div>
    </main>
  );
}
