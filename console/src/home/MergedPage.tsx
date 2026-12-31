// What was merged, in every project (`/console/v/-/home/merged`, where Home's number leads) or in one
// (`/console/v/-/home/merged/<project>`): the same merges over the same last UTC days, day by day, the
// items that ended in them, and the merges before them, as far back as is asked for.
import { useMemo, useState } from "react";
import { Button } from "../components/ui/button";
import { InertText } from "../text";
import { useKeptRead } from "../shell/frame-reads";
import { itemPath } from "../shell/routes";
import { ApiError, type ItemProject, type Session } from "../shell/session";
import { ITEM_STATES, exactTime } from "../words";
import { Named, QUIET, ReadCard, RowLink, byProject } from "./Home";
import { MERGED_DAYS, readMerges, readOf, withEnded, type Ended } from "./reads";

/** How many earlier merges are shown at first, and how many more each time. */
const EARLIER = 10;

/** What an ended item's row says: only what the API counted it as, never its state's name. An item's
 * own table may give any name to either end, `merged` to a withdrawal too. */
const endedWords = (merged: boolean): string => (merged ? ITEM_STATES.merged.label : "Ended without a merge");

const EndedRow = ({ row, onOpen }: { row: Ended; onOpen: (path: string) => void }) => (
  <RowLink path={itemPath(row.item_id)} onOpen={onOpen}>
    <Named id={row.item_id} project={row.project} title={row.title} />
    <span className={QUIET}>{endedWords(row.merged)}, {exactTime(new Date(row.entered_at))}</span>
  </RowLink>
);

export function MergedPage({ session, project, projects, projectsFailed, onRetryProjects, tick, onOpen }: {
  session: Session;
  /** "" for every project Home is about. */
  project: string;
  /** Those projects; null until listItemProjects answers. */
  projects: ItemProject[] | null;
  projectsFailed: boolean;
  onRetryProjects: () => void;
  /** Changes each time the frame reads again. */
  tick: number;
  onOpen: (path: string) => void;
}) {
  const ws = session.workspace_id;
  const every = project === "";
  const [wanted, setWanted] = useState(EARLIER);
  const turn = useMemo(() => ({}), [every ? projects : tick, wanted]);
  const names = every ? projects && withEnded(projects) : [project];
  const kept = useKeptRead(names && (() => readMerges(ws, names, wanted)), every ? readOf(ws, projects) : ws, turn);
  const read = every ? byProject(kept, projectsFailed, onRetryProjects) : kept;
  return (
    <div className="flex max-w-3xl min-w-0 flex-col gap-3 [overflow-wrap:anywhere]">
      <h1 className="text-xl font-semibold">{every ? "Merged" : <>Merged in <InertText value={project} /></>}</h1>
      {read.failed instanceof ApiError && read.failed.status === 403 ? (
        <p role="alert">You cannot open this project.</p>
      ) : (
        <ReadCard title={`Last ${MERGED_DAYS} days`} what="what was merged" read={read}>
          {({ merged, days, ended, earlier, more }) => (
            <>
              <p>{merged === 0 ? "Nothing was merged." : `${merged} ${merged === 1 ? "item was" : "items were"} merged.`}</p>
              <ul aria-label="Merged by day">
                {days.map((d) => (
                  <li key={d.date} className="flex justify-between gap-3 py-1">
                    <span>{d.date}</span>
                    <span className="font-semibold">{d.merged}</span>
                  </li>
                ))}
              </ul>
              <p className={QUIET}>Days are counted in UTC.</p>
              {ended.length > 0 && (
                <>
                  <h2 className="font-semibold">Items that ended in these days</h2>
                  <ul aria-label="Items that ended" className="flex flex-col gap-2">
                    {ended.map((r) => <EndedRow key={r.item_id} row={r} onOpen={onOpen} />)}
                  </ul>
                </>
              )}
              {earlier.length > 0 && (
                <>
                  <h2 className="font-semibold">Merged before</h2>
                  <ul aria-label="Merged before" className="flex flex-col gap-2">
                    {earlier.map((r) => <EndedRow key={r.item_id} row={r} onOpen={onOpen} />)}
                  </ul>
                  {more && (
                    <Button variant="outline" className="h-auto min-h-11 self-start" disabled={earlier.length < wanted} onClick={() => setWanted(earlier.length + EARLIER)}>
                      {earlier.length < wanted && read.failed === null ? "Loading…" : "Show older"}
                    </Button>
                  )}
                </>
              )}
            </>
          )}
        </ReadCard>
      )}
    </div>
  );
}
