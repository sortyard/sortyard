import { InertText } from "../catalog/text";
import { Time } from "../components/ui/time";
import { duration, eventWords, stateWords, workflowWords } from "../words";
import type { ItemEvent, Run, Timeline as Answer } from "./api";

interface Group {
  /** The run's own stays, none when the runs were read before it began. */
  stays: Run[];
  dispatch: number | null;
  events: ItemEvent[];
}

/** The events in order, those of one run together. An event of no stay (a change of the item's
 * inputs, a question put to a person) belongs to the run it happened in. A run that a request
 * interrupted goes on under its own dispatch: what came between belongs to it too. */
export function groupByRun(events: ItemEvent[], runs: Run[]): Group[] {
  const stays = new Map(runs.map((r) => [r.sequence, r]));
  const groups: Group[] = [];
  for (const e of events) {
    const sequence = typeof e.facts.sequence === "number" ? e.facts.sequence : null;
    const stay = sequence === null ? undefined : stays.get(sequence);
    const dispatch = stay?.dispatch ?? sequence;
    const at = dispatch === null ? groups.length - 1 : groups.findIndex((g) => g.dispatch === null || g.dispatch === dispatch);
    const group = groups[at] ?? { stays: [], dispatch, events: [] };
    if (at < 0) groups.push(group);
    else for (const between of groups.splice(at + 1)) group.events.push(...between.events);
    group.dispatch ??= dispatch;
    if (stay && !group.stays.includes(stay)) group.stays.push(stay);
    group.events.push(e);
  }
  return groups;
}

function took(stays: Run[], now: Date): string | null {
  const last = stays.at(-1);
  if (!last) return null;
  const ms = (last.left_at === null ? now.getTime() : Date.parse(last.left_at)) - Date.parse(stays[0].entered_at);
  if (Number.isNaN(ms)) return null;
  return last.left_at === null ? `for ${duration(ms)} so far` : `took ${ms < 60_000 ? "under 1 min" : duration(ms)}`;
}

export function Timeline({ timeline, runs, now }: { timeline: Answer; runs: Run[]; now: Date }) {
  // Its admission is an event too, of no run.
  if (runs.length === 0 && timeline.items.every((e) => typeof e.facts.sequence !== "number")) return <p>Admitted. Its first run has not started.</p>;
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <p className="text-sm text-slate-500 dark:text-slate-400">{workflowWords(timeline.definitions?.["state-table"])}</p>
      <ol aria-label="Timeline" className="flex min-w-0 flex-col gap-3">
        {groupByRun(timeline.items, runs).map((g) => {
          const stay = g.stays.at(-1);
          const state = stay?.state ?? g.events.filter((e) => e.transition.to).at(-1)?.transition.to;
          const time = stay?.state_kind === "terminal" ? null : took(g.stays, now);
          return (
            <li key={g.events[0].id} className="min-w-0 rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-700 dark:bg-slate-800">
              <h2 className="font-medium [overflow-wrap:anywhere]"><InertText value={stateWords(state, stay?.state_kind).label} /></h2>
              <p className="text-sm text-slate-500 dark:text-slate-400">
                {[g.dispatch === null ? null : `Run ${g.dispatch}`, stay?.attempt && stay.attempt > 1 ? `attempt ${stay.attempt}` : null, time].filter(Boolean).join(" · ")}
              </p>
              <ol className="mt-1 flex flex-col">
                {g.events.map((e) => (
                  <li key={e.id} className="flex min-h-11 min-w-0 flex-wrap items-center gap-x-3 text-sm">
                    <span className="text-slate-500 dark:text-slate-400"><Time at={e.ts} /></span>
                    <span className="min-w-0 [overflow-wrap:anywhere]">{eventWords(e.transition.name, e.facts)}</span>
                  </li>
                ))}
              </ol>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
