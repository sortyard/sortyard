// What one project merged in the last days (`/console/v/-/home/merged/<project>`): where Home's number
// leads. It has the same merges over the same UTC days, day by day, and the items that ended in them.
import { InertText } from "../catalog/text";
import { useKeptRead } from "../shell/frame-reads";
import { itemPath } from "../shell/routes";
import { ApiError, type Session } from "../shell/session";
import { ITEM_STATES, exactTime } from "../words";
import { Named, QUIET, ReadCard, RowLink } from "./Home";
import { MERGED_DAYS, readProjectMerges } from "./reads";

/** What an ended item's row says: only what the API counted it as, never its state's name. An item's
 * own table may give any name to either end, `merged` to a withdrawal too. */
const endedWords = (merged: boolean): string => (merged ? ITEM_STATES.merged.label : "Ended without a merge");

export function MergedPage({ session, project, tick, onOpen }: {
  session: Session;
  project: string;
  /** Changes each time the frame reads again. */
  tick: number;
  onOpen: (path: string) => void;
}) {
  const ws = session.workspace_id;
  const read = useKeptRead(() => readProjectMerges(ws, project), ws, tick);
  return (
    <div className="flex max-w-3xl min-w-0 flex-col gap-3 [overflow-wrap:anywhere]">
      <h1 className="text-xl font-semibold">Merged in <InertText value={project} /></h1>
      {read.failed instanceof ApiError && read.failed.status === 403 ? (
        <p role="alert">You cannot open this project.</p>
      ) : (
        <ReadCard title={`Last ${MERGED_DAYS} days`} what="what was merged" read={read}>
          {({ merged, days, ended }) => (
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
                    {ended.map((r) => (
                      <RowLink key={r.item_id} path={itemPath(r.item_id)} onOpen={onOpen}>
                        <Named id={r.item_id} project={r.project} title={r.title} />
                        <span className={QUIET}>{endedWords(r.merged)}, {exactTime(new Date(r.entered_at))}</span>
                      </RowLink>
                    ))}
                  </ul>
                </>
              )}
            </>
          )}
        </ReadCard>
      )}
    </div>
  );
}
