// What matters for an ask's cause: the red checks, the open findings, the end of the log.
import { useState, type ReactNode } from "react";
import { InertText, safeHttpUrl } from "../catalog/text";
import { Button } from "../components/ui/button";
import { Loading } from "../components/ui/loading";
import { useKeptRead, type Kept } from "../shell/frame-reads";
import { readFindings, readLastLines, type Item, type Run } from "./item-reads";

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

function OpenFindings({ workspaceId, item }: { workspaceId: string; item: Item }) {
  const [attempt, setAttempt] = useState(0);
  const read = useKeptRead(() => readFindings(workspaceId, item.id), item.id, `${item.entered_at} ${attempt}`);
  return (
    <Section title="Open findings">
      <Read read={read} what="The findings" onRetry={() => setAttempt((n) => n + 1)}>
        {({ open, rounds }) => {
          const findings = rounds.at(-1)?.findings ?? [];
          const grave = Object.keys(KINDS).flatMap((k) => {
            const n = findings.filter((f) => f.kind === k).length;
            return n ? [`${KINDS[k]}: ${n}`] : [];
          });
          return (
            <p>
              {open === null ? (rounds.length === 0 ? "It has not been reviewed yet." : "How many are open is not known.") : open === 1 ? "1 finding is open." : `${open} findings are open.`}
              {grave.length > 0 && ` In the last round: ${grave.join(", ")}.`}
            </p>
          );
        }}
      </Read>
    </Section>
  );
}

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
            <InertText value={lines.map((l) => l.text).join("\n")} />
          </pre>
        )
      }
    </Read>
  );
}

export function Evidence({ workspaceId, item, runs, cause }: { workspaceId: string; item: Item; runs: Run[]; cause: string | null }) {
  const shown = cause !== null && Object.hasOwn(MATTERS, cause) ? MATTERS[cause] : cause === null ? [] : ALL;
  // `stop.log` is the log's address: the dispatch is what it names.
  const dispatch = /[?&]dispatch=(\d+)/.exec(item.stop?.log ?? "")?.[1];
  return (
    <>
      {shown.includes("checks") && <RedChecks item={item} runs={runs} />}
      {shown.includes("findings") && <OpenFindings workspaceId={workspaceId} item={item} />}
      {shown.includes("log") && (
        <Section title="Last lines of the log">
          {dispatch ? <LastLines key={dispatch} workspaceId={workspaceId} item={item} dispatch={dispatch} /> : <p>No log was kept.</p>}
        </Section>
      )}
    </>
  );
}
