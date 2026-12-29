// What matters for an ask's cause: the red checks, the open findings, the end of the log.
import { useEffect, useState, type ReactNode } from "react";
import { InertText, safeHttpUrl } from "../catalog/text";
import { Button } from "../components/ui/button";
import { Loading } from "../components/ui/loading";
import { useKeptRead, type Kept } from "../shell/frame-reads";
import { UNCHECKED, readFindings, readLastLines, type Finding, type FindingRound, type Item, type LogLine, type Run } from "./item-reads";

/** The states whose Jobs leave a reviewer's words. */
export const REVIEWS = ["reviewing", "delivery-review"];

type Kind = "checks" | "findings" | "log";
const ALL: Kind[] = ["checks", "findings", "log"];
const MATTERS: Readonly<Record<string, Kind[]>> = {
  unproven: ["log"],
  unresolved: ["findings"],
  "no-change": ["checks", "findings"],
  stuck: ["findings", "log"],
  "unrelated-failure": ["checks"],
  "no-progress": ["checks"],
  limit: ["log"],
  "unanswered-after-fix": ["findings"],
  "output-unavailable": ["checks"],
  "result-unreadable": ["log"],
  refused: ["log"],
  "repeat-finding": ["findings"],
  "unknown-need": [],
  "blocker-withdrawn": [],
};

export function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="flex min-w-0 flex-col gap-1">
      <h2 className="text-base font-semibold">{title}</h2>
      {children}
    </section>
  );
}

function Read<T>({ read, what, onRetry, children }: { read: Kept<T>; what: string; onRetry: () => void; children: (value: T) => ReactNode }) {
  if (read.value !== null) return <>{children(read.value)}</>;
  if (read.failed === null) return <Loading rows={1} />;
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2">
      {what} could not be read.
      <Button variant="outline" className="h-11" onClick={onRetry}>Retry</Button>
    </p>
  );
}

function RedChecks({ item, runs }: { item: Item; runs: Run[] }) {
  const last = <T,>(of: (r: Run) => T | undefined) => runs.map(of).findLast((v) => v !== undefined);
  const pull = last((r) => (typeof r.detail.pull === "number" ? r.detail.pull : undefined));
  const said = last((r) => (typeof r.detail.finding === "string" && r.detail.finding.startsWith("checks failed") ? r.detail.finding : undefined));
  const url = pull === undefined || !item.repository ? null : safeHttpUrl(`https://github.com/${item.repository}/pull/${pull}/checks`);
  return (
    <Section title="Checks">
      {said && <p className="break-words"><InertText value={said} /></p>}
      {url ? (
        <a href={url} target="_blank" rel="noopener noreferrer" className="inline-flex min-h-11 items-center self-start underline">
          Open the checks' output on GitHub
        </a>
      ) : (
        <p>It has no pull request to show the checks of.</p>
      )}
    </Section>
  );
}

const KINDS: Readonly<Record<string, string>> = { security: "Security", "data-loss": "Data loss" };
/** The answers of a fixer that settle a finding, as getItemFindings counts what is open. */
const SETTLED = ["fixed", "already-fixed", "stale"];

/** What the fixer said of a finding. */
function openWords({ answer, with: other }: Finding): string {
  if (answer === "fixed") return "the fixer fixed it";
  if (answer === "already-fixed") return "the fixer says it was fixed already";
  if (answer === "stale") return "the fixer says it no longer applies";
  if (answer === undefined) return "not answered yet";
  if (answer === "disagree") return "the fixer disagrees with it";
  if (answer === "conflicts-with") return other === undefined ? "the fixer says it conflicts with another" : `the fixer says it conflicts with finding ${other + 1}`;
  if (answer === "unrelated-failure") return "the fixer says its cause is outside this change";
  return "the fixer gave no answer to it";
}

const Quote = ({ by, children }: { by: string; children: ReactNode }) => (
  <figure className="my-1 min-w-0">
    <figcaption className="text-sm text-slate-600 dark:text-slate-300">{by}</figcaption>
    <blockquote className="max-h-80 overflow-y-auto border-l-2 border-slate-300 pl-2 [overflow-wrap:anywhere] whitespace-pre-wrap dark:border-slate-600">{children}</blockquote>
  </figure>
);

const Unchecked = () => <p>What was written is being checked for secrets. It is shown here in a moment.</p>;

/** What a reviewer wrote of a finding, and the fixer of its answer: marked as theirs. */
function Words({ finding: { key, file, text, reason } }: { finding: Finding }) {
  return (
    <>
      {text === UNCHECKED ? <Unchecked /> : (
        <Quote by="The reviewer's words">
          <InertText value={key} />{file !== undefined && <> (<InertText value={file} />)</>}: <InertText value={text} />
        </Quote>
      )}
      {reason === UNCHECKED ? text !== UNCHECKED && <Unchecked /> : reason !== undefined && <Quote by="The fixer's words"><InertText value={reason} /></Quote>}
    </>
  );
}

const ROUNDS: Readonly<Record<string, string>> = { review: "a review", verify: "a review of the fixes", fix: "a fix", "delivery-review": "a review of the deliverable" };
const kindOf = (f: Finding) => (f.kind !== null && KINDS[f.kind]) || "Other";

/** Every round's findings and answers, the settled ones and the noticed ones too, newest first. */
function EveryRound({ rounds }: { rounds: FindingRound[] }) {
  const told = rounds.filter((r) => r.reason !== undefined || r.findings.length + (r.noticed?.length ?? 0) > 0).reverse();
  return told.map((r) => (
    <details key={r.round} className="min-w-0">
      <summary className="min-h-11 cursor-pointer content-center underline">All of round {r.round}, {ROUNDS[r.kind] ?? r.kind}</summary>
      {r.reason === UNCHECKED ? <Unchecked /> : r.reason !== undefined && <Quote by="The reviewer's words"><InertText value={r.reason} /></Quote>}
      <ul aria-label={`Findings of round ${r.round}`} className="flex list-disc flex-col gap-1 pl-5">
        {r.findings.map((f) => (
          <li key={f.index}>
            Finding {f.index + 1}, {kindOf(f)}{r.kind === "fix" && <>: {openWords(f)}</>}{f.closed !== undefined && ", closed by a person"}
            <Words finding={f} />
          </li>
        ))}
        {r.noticed?.map((f, n) => (
          <li key={`noticed ${n}`}>
            Noticed beside the change, {kindOf(f)}
            <Words finding={f} />
          </li>
        ))}
      </ul>
    </details>
  ));
}

/** Whether a text of these rounds is not checked for secrets yet. */
const unchecked = (rounds: FindingRound[]) =>
  rounds.some((r) => [r.reason, ...[...r.findings, ...(r.noticed ?? [])].flatMap((f) => [f.key, f.file, f.text, f.reason])].includes(UNCHECKED));

/** The findings still open, then every round's, with their words for who is served them. `turn`:
 * read again when it changes. `tick`: the page's own, on which it is read again only while a text
 * of it is not checked yet, for each read of the words is audited. */
export function ReviewFindings({ workspaceId, itemId, turn, tick }: { workspaceId: string; itemId: string; turn: unknown; tick: unknown }) {
  const [attempt, setAttempt] = useState(0);
  const read = useKeptRead(() => readFindings(workspaceId, itemId), itemId, `${turn} ${attempt}`);
  const waits = read.value !== null && unchecked(read.value.rounds);
  useEffect(() => {
    if (waits) setAttempt((n) => n + 1);
  }, [tick]); // not on `waits`: the read that says so is not made again at once
  return (
    <Section title="Open findings">
      <Read read={read} what="The findings" onRetry={() => setAttempt((n) => n + 1)}>
        {({ open, words, rounds }) => {
          // `open` counts the last round that says what it left open: that round's are the ones shown.
          const at = rounds.findLastIndex((r) => r.open !== null);
          const left = (rounds[at]?.findings ?? []).filter((f) => f.closed === undefined && !SETTLED.includes(f.answer ?? ""));
          const fixedSince = at >= 0 && rounds.slice(at + 1).some((r) => r.kind === "fix");
          return (
            <>
              <p>{open === null ? (rounds.length === 0 ? "It has not been reviewed yet." : "How many are open is not known.") : open === 1 ? "1 finding is open." : `${open} findings are open.`}</p>
              {left.length > 0 && (
                <ul aria-label="Open findings" className="flex list-disc flex-col gap-1 pl-5">
                  {left.map((f) => (
                    <li key={f.index}>
                      Finding {f.index + 1} of round {rounds[at].round}, {kindOf(f)}: {openWords(f)}
                      {words === "served" && f.text !== undefined && <Words finding={f} />}
                    </li>
                  ))}
                </ul>
              )}
              {left.length > 0 && words === "withheld" && <p>What the reviewer wrote is shown only to who may answer.</p>}
              {fixedSince && <p>A fix ran after that, and what it settled is not known.</p>}
              {words === "served" && <EveryRound rounds={rounds} />}
            </>
          );
        }}
      </Read>
    </Section>
  );
}

/** The API puts one notice in the place of each line a review wrote: said once for a run of them. */
const once = (lines: LogLine[]) => lines.filter((l, i) => !(l.text.startsWith("[withheld: ") && l.text === lines[i - 1]?.text));

function LastLines({ workspaceId, item, dispatch }: { workspaceId: string; item: Item; dispatch: string }) {
  const [attempt, setAttempt] = useState(0);
  const read = useKeptRead(() => readLastLines(workspaceId, item.id, dispatch), `${item.id} ${dispatch}`, attempt);
  return (
    <Read read={read} what="The log" onRetry={() => setAttempt((n) => n + 1)}>
      {(lines) =>
        lines.length === 0 ? (
          <p>It printed nothing.</p>
        ) : (
          <pre tabIndex={0} className="max-h-80 overflow-y-auto rounded border border-slate-200 bg-white p-2 text-xs break-words whitespace-pre-wrap dark:border-slate-700 dark:bg-slate-950">
            <InertText value={once(lines).map((l) => l.text).join("\n")} />
          </pre>
        )
      }
    </Read>
  );
}

export function Evidence({ workspaceId, item, runs, cause, tick }: { workspaceId: string; item: Item; runs: Run[]; cause: string | null; tick: unknown }) {
  const shown = cause !== null && Object.hasOwn(MATTERS, cause) ? MATTERS[cause] : cause === null ? [] : ALL;
  // `stop.log` is the log's address: the dispatch is what it names.
  const dispatch = /[?&]dispatch=(\d+)/.exec(item.stop?.log ?? "")?.[1];
  return (
    <>
      {shown.includes("checks") && <RedChecks item={item} runs={runs} />}
      {(shown.includes("findings") || runs.some((r) => REVIEWS.includes(r.state))) && <ReviewFindings workspaceId={workspaceId} itemId={item.id} turn={item.entered_at} tick={tick} />}
      {shown.includes("log") && (
        <Section title="Last lines of the log">
          {dispatch ? <LastLines key={dispatch} workspaceId={workspaceId} item={item} dispatch={dispatch} /> : <p>No log was kept.</p>}
        </Section>
      )}
    </>
  );
}
