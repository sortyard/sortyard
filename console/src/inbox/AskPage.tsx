// One ask: the question and what matters for it, the answers it takes, and what became of the one sent.
import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { InertText } from "../catalog/text";
import { Alert } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Loading } from "../components/ui/loading";
import { Time } from "../components/ui/time";
import { useKeptRead } from "../shell/frame-reads";
import { PageLink } from "../shell/NotFound";
import { stopCause } from "../items/api";
import { itemPath } from "../shell/routes";
import { ApiError, type Session } from "../shell/session";
import { answerWords, causeWords, defaultWords, durationOf, exactTime, heldWords, questionWords, stateWords } from "../words";
import { AnswerForm } from "./AnswerForm";
import { askCause, isYours, whoCanAnswer, type Ask, type Asks } from "./asks";
import { draftSession, isLive, onDraftSession, outlastsReload, readDraft, writeDraft, type Draft } from "./drafts";
import { Evidence, Section } from "./Evidence";
import { useNow } from "./Inbox";
import { readItem, readRequests, readRuns, type Item, type ItemRequest, type Run } from "./item-reads";

/** How often an answer just sent is looked for, and for how long. */
const FOLLOW_MS = 3_000;
const FOLLOW_FOR_MS = 10 * 60_000;
const PERSON = "person";

/** A time as a number, to the microsecond: the API tells two stays apart by it, and writes one moment
 * in more than one form. Date.parse alone keeps milliseconds. */
function instant(time: string | null | undefined): number {
  const digits = /\.(\d+)/.exec(time ?? "")?.[1] ?? "";
  return Date.parse((time ?? "").replace(/\.\d+/, "")) * 1000 + Number(digits.slice(0, 6).padEnd(6, "0"));
}
const sameStay = (a: string | null, b: string | null) => a === b || instant(a) === instant(b);

// A request's sender is the actor the API authenticated.
const personId = (session: Session) => session.actor?.id;
function byWords(by: ItemRequest["by"], session: Session): string {
  const id = typeof by?.id === "string" ? by.id : null;
  return id === null ? "somebody" : id === personId(session) ? "you" : id;
}

/** How the item's last ask ended, in words. */
function endedWords(runs: Run[], requests: ItemRequest[], session: Session): string {
  const at = runs.findLastIndex((r) => r.owner === PERSON);
  const stay = runs[at];
  const next = runs[at + 1];
  if (!stay || !next) return "This item is not waiting on a person.";
  const left = exactTime(new Date(stay.left_at ?? next.entered_at));
  if (next.cause === "limit") return `This ended by its default at ${left}.`;
  const took =
    requests.find((r) => r.delivered !== null && r.delivered.sequence === next.sequence) ??
    requests.findLast((r) => r.delivered !== null && instant(r.sent_at) >= instant(stay.entered_at) && instant(r.sent_at) <= instant(stay.left_at ?? next.entered_at));
  return took ? `This was answered by ${byWords(took.by, session)} at ${left}.` : `This stopped waiting on a person at ${left}.`;
}

function WhatStopped({ item, runs }: { item: Item; runs: Run[] }) {
  const phase = item.stop?.phase;
  if (!phase) return null;
  const run = runs.findLast((r) => r.state === phase && r.left_at !== null);
  const took = run?.left_at && run.deadline ? durationOf(Date.parse(run.left_at) - Date.parse(run.entered_at), Date.parse(run.deadline) - Date.parse(run.entered_at)) : null;
  return (
    <Section title="What stopped">
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        <dt>State</dt>
        <dd>{stateWords(phase, run?.state_kind, run?.owner).label}</dd>
        {run && run.dispatch !== null && (
          <>
            <dt>Run</dt>
            <dd>
              {run.dispatch}
              {run.attempt !== null && `, attempt ${run.attempt}`}
            </dd>
          </>
        )}
        {run && (took ?? run.limit) && (
          <>
            <dt>{took ? "Time used" : "Limit"}</dt>
            <dd>{took ?? run.limit}</dd>
          </>
        )}
      </dl>
    </Section>
  );
}

function Step({ name, at, children }: { name: string; at?: string; children?: ReactNode }) {
  return (
    <li className="flex min-h-11 items-center gap-2">
      <span aria-hidden className={at ? "text-emerald-600 dark:text-emerald-400" : "text-slate-400"}>{at ? "●" : "○"}</span>
      {at ? <span>{name} <Time at={at} /></span> : <span>{children}</span>}
    </li>
  );
}

function Sent({ request, session, ended }: { request: ItemRequest; session: Session; ended: boolean }) {
  return (
    <li className="rounded-lg border border-slate-200 p-3 dark:border-slate-700">
      <p className="font-medium break-words">{answerWords(request.answer).button}, by {byWords(request.by, session)}</p>
      {request.reason && <p className="break-words whitespace-pre-wrap"><InertText value={request.reason} /></p>}
      <ol>
        <Step name="Sent" at={request.sent_at} />
        <Step name="Delivered" at={request.delivered?.at}>Not delivered yet</Step>
        <Step name="Picked up" at={request.picked_up?.at}>{ended ? "No work follows it: the item ended" : "Not picked up yet"}</Step>
      </ol>
    </li>
  );
}

/** What was typed and not sent, for an answer the ask does not take now or before an earlier answer or ask: it can still be copied. */
function Typed({ text, onDrop }: { text: string; onDrop: () => void }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="flex flex-col gap-2">
      <label htmlFor="typed">What you typed</label>
      <textarea id="typed" readOnly value={text} className="min-h-24 w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-base dark:border-slate-600 dark:bg-slate-800" />
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" className="h-11" onClick={() => void navigator.clipboard?.writeText(text).then(() => setCopied(true), () => {})}>
          {copied ? "Copied" : "Copy"}
        </Button>
        <Button variant="outline" className="h-11" onClick={onDrop}>Discard</Button>
      </div>
    </div>
  );
}
const joined = (texts: (string | undefined)[]) => texts.filter((t) => t?.trim()).join("\n\n");

export interface AskPageProps {
  session: Session;
  itemId: string;
  asks: Asks;
  /** Changes each time the frame reads again. */
  tick: number;
  onOpen: (path: string) => void;
}

export function AskPage({ session, itemId, asks, tick, onOpen }: AskPageProps) {
  const ws = session.workspace_id;
  const now = useNow();
  const [attempt, setAttempt] = useState(0);
  const again = () => setAttempt((n) => n + 1);
  const turn = `${tick} ${attempt}`;
  const itemRead = useKeptRead(
    async () => {
      const asOf = Date.now();
      return { item: await readItem(ws, itemId), asOf };
    },
    itemId,
    turn,
  );
  const runsRead = useKeptRead(() => readRuns(ws, itemId), itemId, turn);
  const requestsRead = useKeptRead(() => readRequests(ws, itemId), itemId, turn);

  // The session this page began in. Once it ended the page has no text any more, whoever is in next.
  const [begunIn] = useState(draftSession);
  const inSession = useSyncExternalStore(onDraftSession, () => isLive(begunIn));
  const [kept, setDraft] = useState<Draft | null>(() => readDraft(begunIn, itemId));
  const draft = inSession ? kept : null;
  // The latest one, for an answer that arrives after the page has moved on.
  const draftNow = useRef(kept);
  const shown = useRef(false);
  useEffect(() => {
    shown.current = true;
    return () => {
      shown.current = false;
    };
  }, []);
  const keepDraft = (d: Draft | null) => {
    if (!isLive(begunIn)) return;
    draftNow.current = d;
    writeDraft(begunIn, itemId, d);
    setDraft(d);
  };
  const [refusedAsMoved, setRefusedAsMoved] = useState(false);
  // The answers this page sent, shown at once: listItemRequests has them from its next read on.
  const [justSent, setJustSent] = useState<ItemRequest[]>([]);
  const [answerAgain, setAnswerAgain] = useState(false);

  const item = itemRead.value?.item ?? null;
  const runs = runsRead.value ?? [];
  const listed = requestsRead.value ?? [];
  const requests = [...listed, ...justSent.filter((s) => !listed.some((r) => r.id === s.id))];
  const ended = item?.state_kind === "terminal";

  // An answer sent from here is followed until work picked it up.
  const last = justSent.at(-1);
  const following = last !== undefined && !ended && !requests.find((r) => r.id === last.id)?.picked_up;
  useEffect(() => {
    if (!following) return;
    const until = Date.now() + FOLLOW_FOR_MS;
    const timer = setInterval(() => {
      if (Date.now() > until) clearInterval(timer);
      else if (document.visibilityState === "visible") again();
    }, FOLLOW_MS);
    return () => clearInterval(timer);
  }, [following, last?.id]);

  // Asking: in a state a person owns, or listed as an ask in the stay it is in now (one that is no
  // question of its workflow: a withdrawn blocker, no model capacity, a Job left behind).
  const projectAsks = asks.of(item?.project_id ?? "");
  const inList: Ask | undefined = projectAsks.asks?.find((a) => a.item_id === item?.id && a.state === item.state && a.stay_entered_at !== null && sameStay(a.stay_entered_at, item.entered_at));
  const personOwned = item?.owner === PERSON && !ended;
  // The list may be older than the item, or its project not in it: it is read once more for this
  // stay. The item may be the older one as well (its project was just found to have no ask): then it
  // is the item that is read first, and the list only if a person still owns it.
  const unlisted = personOwned && inList === undefined;
  const itemIsOlder = projectAsks.at !== null && (itemRead.value?.asOf ?? 0) <= projectAsks.at;
  const thisStay = `${projectAsks.at === null ? "first" : "again"} ${instant(item?.entered_at)}`;
  const [listReadFor, setListReadFor] = useState<string | null>(null);
  const listDue = unlisted && listReadFor !== thisStay;
  useEffect(() => {
    if (!item || !listDue) return;
    if (itemIsOlder) return again();
    setListReadFor(thisStay);
    asks.retry(item.project_id);
  }, [listDue, thisStay, itemRead.value?.asOf, projectAsks.at]);

  if (item === null) {
    if (itemRead.failed === null) return <Loading />;
    const status = itemRead.failed instanceof ApiError ? itemRead.failed.status : null;
    return (
      <Alert variant="destructive" className="flex max-w-3xl flex-wrap items-center gap-2">
        <span className="break-all">
          {status === 403 ? "This item is not in your project." : status === 404 ? `There is no item ${itemId} that you can read.` : `The item ${itemId} could not be read.`}
        </span>
        <Button variant="outline" className="h-11" onClick={again}>Retry</Button>
      </Alert>
    );
  }

  const asking = personOwned || (inList !== undefined && inList.acting === undefined);
  const cause = personOwned ? stopCause(item) : (inList?.stop_cause ?? inList?.cause ?? null);
  const answers = personOwned ? (item.question?.answers ?? []) : [];
  // Who is asked is the list's to say, of this very stay. Until it does, nobody is offered an answer.
  const mayAnswer = inList !== undefined && isYours(session, inList.asked);

  const stay = runs.findLast((r) => r.owner === PERSON);
  const current = personOwned && stay && stay.left_at === null ? stay : undefined;
  const left = defaultWords(inList ? inList.deadline : current?.deadline, now);
  const since = instant(asking ? item.entered_at : stay?.entered_at);
  const forThis = requests.filter((r) => Number.isNaN(since) || instant(r.sent_at) >= since || justSent.some((s) => s.id === r.id));
  const waitingFor = asking && !answerAgain ? forThis.findLast((r) => r.delivered === null) : undefined;

  // A draft is for the stay it was typed in. A later ask of the item, though it takes the same
  // answers, is another question: it starts with none, and the earlier text can only be copied.
  const live = draft && sameStay(draft.stay, item.entered_at) ? draft : null;
  const earlier = live ? (live.earlier ?? "") : joined([draft?.earlier, ...Object.values(draft?.texts ?? {})]);
  const moved = refusedAsMoved || (live === null && joined(Object.values(draft?.texts ?? {})) !== "");
  const unsaved = joined([draft?.earlier, ...Object.values(draft?.texts ?? {})]) !== "" && !outlastsReload(begunIn, itemId);
  const canType = asking && mayAnswer && !waitingFor;
  // What was typed for an answer that has no field now.
  const without = Object.keys(live?.texts ?? {}).filter((a) => live?.texts[a].trim() && !(canType && answers.includes(a)));
  const need = (item.detail.question as { detail?: { needs?: unknown } } | undefined)?.detail?.needs;
  const needs = cause === "unknown-need" && Array.isArray(need) ? need.filter((n): n is string => typeof n === "string") : [];
  const typed = joined([earlier, ...without.map((a) => live?.texts[a])]);
  const routingUnread = (
    <p role="alert" className="flex flex-wrap items-center gap-2">
      Who can answer this could not be read, so it cannot be answered now.
      <Button variant="outline" className="h-11" onClick={() => (projectAsks.failed ? asks.retry(item.project_id) : setListReadFor(null))}>Retry</Button>
    </p>
  );
  const staleRead = [itemRead, runsRead, requestsRead].find((r) => r.failed !== null);

  return (
    <article className="flex max-w-3xl min-w-0 flex-col gap-4 [overflow-wrap:anywhere]">
      <header className="flex flex-col gap-1">
        <h1 className="text-xl font-semibold break-words"><InertText value={item.title} /></h1>
        <p className="text-sm break-all text-slate-600 dark:text-slate-300"><InertText value={item.id} /> · <InertText value={item.project_id} /></p>
      </header>
      {staleRead && (
        <Alert className="flex flex-wrap items-center gap-2">
          <span>Could not refresh.{itemRead.at !== null && <> The item was read <Time at={new Date(itemRead.at).toISOString()} />.</>}</span>
          <Button variant="outline" className="h-11" onClick={again}>Retry</Button>
        </Alert>
      )}
      {moved && <Alert>The item moved on while you were answering.</Alert>}

      {asking ? (
        <>
          <Section title="Question">
            <p className="text-lg">{questionWords(cause)}</p>
            <p>{inList && cause === null ? askCause(inList) : cause === null ? "It needs an answer from a person." : causeWords(cause)}</p>
            {needs.length > 0 && <p className="break-words">It needs: {needs.join(", ")}.</p>}
            {inList && inList.blockers.length > 0 && <p className="break-all">Withdrawn: {inList.blockers.join(", ")}.</p>}
            {left && <p className="text-sm text-slate-600 dark:text-slate-300">{left}</p>}
          </Section>
          {runsRead.value === null ? runsRead.failed === null && <Loading rows={1} /> : <WhatStopped item={item} runs={runs} />}
          {runsRead.value !== null && <Evidence workspaceId={ws} item={item} runs={runs} cause={cause} />}
          {inList && (
            <Section title="What it holds up">
              <p>{heldWords(inList.held)}</p>
              {inList.held_ids.length > 0 && (
                <ul className="flex flex-wrap gap-x-4">
                  {inList.held_ids.map((id) => (
                    <li key={id} className="break-all"><PageLink path={itemPath(id)} onOpen={onOpen}>{id}</PageLink></li>
                  ))}
                </ul>
              )}
            </Section>
          )}
          <Section title="Answer">
            {/* The list as last read still shows the ask, but who is asked may have changed since. */}
            {inList !== undefined && projectAsks.failed && routingUnread}
            {inList === undefined ? (
              projectAsks.reading || (projectAsks.asks === null && !projectAsks.failed) ? (
                <Loading rows={1} />
              ) : listDue && itemIsOlder && !projectAsks.failed ? (
                itemRead.failed === null ? <Loading rows={1} /> : <p>It cannot be answered until the item is read again.</p>
              ) : (
                routingUnread
              )
            ) : !mayAnswer ? (
              <>
                <p>{whoCanAnswer(session, inList.asked)}</p>
                {answers.length > 0 && <p>It takes: {answers.map((a) => answerWords(a).button).join(", ")}.</p>}
              </>
            ) : waitingFor ? (
              <div className="flex flex-col items-start gap-2">
                <p>An answer was sent and is on its way to the item.</p>
                <Button variant="outline" className="h-11" onClick={() => setAnswerAgain(true)}>Answer again</Button>
              </div>
            ) : answers.length === 0 ? (
              <p>
                {cause === "blocker-withdrawn"
                  ? "It cannot be answered here yet: change what the item waits on, or withdraw it, through the API."
                  : "There is nothing to choose here: it goes on once the cause is gone."}
              </p>
            ) : (
              <AnswerForm
                key={instant(item.entered_at)}
                session={session}
                item={item}
                answers={answers}
                draft={live}
                blocked={projectAsks.failed || !inSession}
                onDraft={(d) => keepDraft(earlier ? { ...d, earlier } : d)}
                onSent={(id, body) => {
                  if (!isLive(begunIn)) return;
                  // Only the text that was sent goes. What was typed for another answer, or for an
                  // earlier ask, can still be copied, and a draft for a later stay is left as it is.
                  // The store is asked first: this page may have been left and opened again since. Once
                  // left, what the store no longer has was discarded, or went with the session.
                  const d = readDraft(begunIn, itemId) ?? (shown.current ? draftNow.current : null);
                  if (d && sameStay(d.stay, item.entered_at)) {
                    const unsent = joined([d.earlier, ...Object.entries(d.texts).map(([a, t]) => (a === body.answer && t === live?.texts[a] ? "" : t))]);
                    keepDraft(unsent ? { stay: d.stay, answer: "", texts: {}, earlier: unsent } : null);
                  }
                  setRefusedAsMoved(false);
                  setAnswerAgain(false);
                  setJustSent((s) => [...s, { id, answer: body.answer, reason: body.reason, by: { id: personId(session) }, sent_at: new Date().toISOString(), delivered: null, picked_up: null }]);
                  again();
                }}
                onRefused={(m) => {
                  setRefusedAsMoved(m);
                  again();
                }}
              />
            )}
          </Section>
        </>
      ) : (
        <Section title="Answer">
          {runsRead.value === null || requestsRead.value === null ? (
            runsRead.failed === null && requestsRead.failed === null ? <Loading rows={1} /> : <p>This item is not waiting on a person.</p>
          ) : (
            <p className="break-words">{endedWords(runs, listed, session)}</p>
          )}
          <p>It is now: {stateWords(item.state, item.state_kind, item.owner).label}.</p>
        </Section>
      )}
      {unsaved && <Alert>Your browser could not save what you typed. Reloading this page would lose it.</Alert>}
      {typed !== "" && (
        <Typed
          text={typed}
          onDrop={() => {
            const texts = Object.fromEntries(Object.entries(live?.texts ?? {}).filter(([a]) => !without.includes(a)));
            keepDraft(live && Object.keys(texts).length > 0 ? { stay: live.stay, answer: live.answer, texts } : null);
            setRefusedAsMoved(false);
          }}
        />
      )}
      {forThis.length > 0 && (
        <Section title={forThis.length === 1 ? "The answer sent" : "The answers sent"}>
          <ul className="flex flex-col gap-2">
            {forThis.map((r) => (
              <Sent key={r.id} request={r} session={session} ended={ended} />
            ))}
          </ul>
        </Section>
      )}
      <nav aria-label="From here" className="flex flex-wrap gap-4">
        <PageLink path={itemPath(item.id)} onOpen={onOpen}>Open the item</PageLink>
      </nav>
    </article>
  );
}
