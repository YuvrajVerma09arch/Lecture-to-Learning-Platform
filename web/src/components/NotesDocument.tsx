/**
 * The notes document.
 *
 * The Markdown that the backend produced is rendered with a few
 * replacements that the document's own shape calls for: the `Source:
 * 0:44 - 3:56` line becomes a button that shows the transcript behind
 * it, the blockquote that starts with "Needs the original visual
 * material." becomes a labelled note instead of an ordinary quote, and
 * the short code spans that hold equations are rendered with KaTeX.
 *
 * KaTeX is loaded only when the document actually contains maths. It is
 * about 270 KB of JavaScript and its own font family, and the notes screen
 * is the first screen a student sees, so a document without maths -- which
 * is every real notes document measured so far -- must not download it.
 *
 * The renderers are defined once, outside the component, and read the
 * document's state from a context. Rebuilding them on every render
 * would remount the whole document and lose the reader's place.
 */
import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  UNCERTAIN_MARKER,
  hasMath,
  loadMath,
  looksLikeEquation,
  parseSourceSpan,
  renderWith,
  remarkHeadingIds,
  type SourceSpan,
} from "../lib/markdown";
import type { Segment } from "../types";
import { SourceExcerpt } from "./SourceExcerpt";

type Katex = typeof import("katex").default;
type RemarkPlugin = NonNullable<
  React.ComponentProps<typeof ReactMarkdown>["remarkPlugins"]
>[number];
type RehypePlugin = NonNullable<
  React.ComponentProps<typeof ReactMarkdown>["rehypePlugins"]
>[number];

/**
 * The maths renderer, once it has been loaded.
 *
 * `null` means "not loaded yet": a document with maths renders without it
 * for a moment and re-renders when it arrives. The common case never gets
 * here, because `hasMath` says no and the loader is never called.
 */
let katex: Katex | null = null;

/**
 * The maths plugins, once both have loaded.
 *
 * They are kept together with the renderer so the document has a single
 * "maths is ready" state to read, and so an import that fails leaves the
 * document rendering normally instead of half-plugged-in.
 */
let mathsPlugins: { remark: RemarkPlugin; rehype: RehypePlugin } | null = null;

interface HastNode {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
}

interface NotesContextValue {
  activeSpan: SourceSpan | null;
  onToggleSource: (span: SourceSpan) => void;
  segments: Segment[];
  lectureId: string;
}

const NotesContext = createContext<NotesContextValue>({
  activeSpan: null,
  onToggleSource: () => undefined,
  segments: [],
  lectureId: "",
});

function hastText(node?: HastNode): string {
  if (!node) return "";
  if (node.value) return node.value;
  return (node.children ?? []).map(hastText).join("");
}

function headingId(node?: HastNode): string {
  const id = node?.properties?.id;
  return typeof id === "string" ? id : "";
}

function Heading1({ node, children }: { node?: HastNode; children?: ReactNode }) {
  return (
    <h1 id={headingId(node)} tabIndex={-1} className="mt-2 outline-none">
      {children}
    </h1>
  );
}

function Heading2({ node, children }: { node?: HastNode; children?: ReactNode }) {
  return (
    <h2
      id={headingId(node)}
      tabIndex={-1}
      className="mt-8 scroll-mt-24 outline-none"
    >
      {children}
    </h2>
  );
}

function Heading3({ node, children }: { node?: HastNode; children?: ReactNode }) {
  return (
    <h3
      id={headingId(node)}
      tabIndex={-1}
      className="mt-6 scroll-mt-24 outline-none"
    >
      {children}
    </h3>
  );
}

function Paragraph({ node, children }: { node?: HastNode; children?: ReactNode }) {
  const { activeSpan, onToggleSource, segments, lectureId } = useContext(NotesContext);
  const span = parseSourceSpan(hastText(node));
  if (!span) return <p className="mt-4 leading-7 text-body">{children}</p>;

  const active =
    activeSpan !== null &&
    activeSpan.start === span.start &&
    activeSpan.end === span.end;

  return (
    <div className="mt-3">
      <button
        type="button"
        data-source-start={span.start}
        onClick={() => onToggleSource(span)}
        aria-expanded={active}
        className="inline-flex items-center gap-2 border-2 border-strong-line bg-surface-2 px-2.5 py-1.5 text-sm font-bold text-accent-ink shadow-[2px_2px_0_0_var(--color-shadow)] hover:bg-accent-soft"
      >
        <span aria-hidden="true">{active ? "▾" : "▸"}</span>
        <span>
          Source: {span.label}
          <span className="ml-2 font-normal text-muted">
            {active ? "hide transcript" : "show transcript"}
          </span>
        </span>
      </button>
      {active ? (
        <SourceExcerpt
          start={span.start}
          end={span.end}
          segments={segments}
          lectureId={lectureId}
        />
      ) : null}
    </div>
  );
}

function Blockquote({
  node,
  children,
}: {
  node?: HastNode;
  children?: ReactNode;
}) {
  if (hastText(node).trim().startsWith(UNCERTAIN_MARKER)) {
    return (
      <aside
        aria-label="Visual material not in the audio"
        className="well mt-4 border-l-4 border-l-warn px-3 py-2"
      >
        <p className="eyebrow">Visual material not in the audio</p>
        <div className="mt-1 text-sm text-body">{children}</div>
      </aside>
    );
  }
  return (
    <blockquote className="mt-4 border-l-2 border-strong-line pl-3 italic text-muted">
      {children}
    </blockquote>
  );
}

function Code({
  className,
  children,
}: {
  className?: string;
  children?: ReactNode;
}) {
  const text = String(children ?? "");
  if (className?.startsWith("language-")) {
    return <code className={className}>{children}</code>;
  }
  if (looksLikeEquation(text) && katex) {
    const html = renderWith(katex, text);
    if (html) {
      return (
        <span
          className="math-inline"
          dangerouslySetInnerHTML={{ __html: html }}
        />
      );
    }
  }
  return (
    <code className="border border-line bg-canvas px-1 py-0.5 font-mono text-[0.9em] text-ink">
      {children}
    </code>
  );
}

const COMPONENTS = {
  h1: Heading1,
  h2: Heading2,
  h3: Heading3,
  p: Paragraph,
  blockquote: Blockquote,
  code: Code,
  pre: ({ children }: { children?: ReactNode }) => (
    <pre className="well mt-4 overflow-x-auto p-3 text-sm">
      {children}
    </pre>
  ),
  a: ({ href, children }: { href?: string; children?: ReactNode }) => (
    <a href={href} target="_blank" rel="noreferrer noopener" className="link">
      {children}
    </a>
  ),
  table: ({ children }: { children?: ReactNode }) => (
    <div className="mt-4 overflow-x-auto">
      <table className="w-full border-collapse text-sm">{children}</table>
    </div>
  ),
  th: ({ children }: { children?: ReactNode }) => (
    <th className="border border-line bg-surface-2 px-2 py-1 text-left font-semibold text-ink">
      {children}
    </th>
  ),
  td: ({ children }: { children?: ReactNode }) => (
    <td className="border border-line px-2 py-1 text-body">{children}</td>
  ),
} as unknown as Components;

export function NotesDocument({
  markdown,
  segments,
  activeSpan,
  onToggleSource,
  lectureId,
}: {
  markdown: string;
  segments: Segment[];
  activeSpan: SourceSpan | null;
  onToggleSource: (span: SourceSpan) => void;
  lectureId: string;
}) {
  const context: NotesContextValue = { activeSpan, onToggleSource, segments, lectureId };
  const needsMath = useMemo(() => hasMath(markdown), [markdown]);
  const [mathReady, setMathReady] = useState(() => katex !== null);

  useEffect(() => {
    if (!needsMath || katex !== null) return;
    let cancelled = false;
    void Promise.all([
      loadMath(),
      import("remark-math"),
      import("rehype-katex"),
    ])
      .then(([renderer, remarkMath, rehypeKatex]) => {
        if (cancelled) return;
        katex = renderer;
        mathsPlugins = {
          remark: remarkMath.default as RemarkPlugin,
          rehype: rehypeKatex.default as RehypePlugin,
        };
        setMathReady(true);
      })
      .catch(() => {
        // Without the renderer the equations stay as plain code, which is
        // still readable. The document does not fail.
      });
    return () => {
      cancelled = true;
    };
  }, [needsMath]);

  const remarkPlugins = useMemo<RemarkPlugin[]>(() => {
    const plugins: RemarkPlugin[] = [remarkGfm, remarkHeadingIds];
    if (mathReady && mathsPlugins) plugins.splice(1, 0, mathsPlugins.remark);
    return plugins;
  }, [mathReady]);

  const rehypePlugins = useMemo<RehypePlugin[]>(
    () => (mathReady && mathsPlugins ? [mathsPlugins.rehype] : []),
    [mathReady],
  );

  return (
    <div className="doc">
      <NotesContext.Provider value={context}>
        <ReactMarkdown
          remarkPlugins={remarkPlugins}
          rehypePlugins={rehypePlugins}
          components={COMPONENTS}
        >
          {markdown}
        </ReactMarkdown>
      </NotesContext.Provider>
    </div>
  );
}
