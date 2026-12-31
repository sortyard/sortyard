// One button for each answer an ask accepts, and the field of the one that is open.
import { useEffect, useId, useState } from "react";
import { Alert } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Unauthorized, ApiError, type Session } from "../shell/session";
import { answerWords } from "../words";
import type { Draft } from "./drafts";
import { sendAnswer, type AnswerBody, type Item } from "./item-reads";

const FIELD =
  "min-h-24 w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-base text-slate-900 outline-none focus-visible:ring-2 focus-visible:ring-slate-400 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100";

/** The one answer of an item closed with its fix rounds spent. */
const START_OVER = "start-over";
/** What each answer's field asks for, where the answer brings the item something new. */
const HINTS: Readonly<Record<string, string>> = {
  "change-spec": "What the item should do. The rest of its spec stays as it is.",
  "re-scope": "The files or folders it may change, one on each line.",
  [START_OVER]: "It is filed as a new item. Change here what it should do, or leave it as it was.",
  relink: "Every item it should wait on from now on. Leave it empty and it waits on none.",
};
/** What the field of such an answer starts with: what the item has now. */
function startOf(answer: string, item: Item): string {
  if (answer === "change-spec" || answer === START_OVER) return typeof item.spec?.outcome === "string" ? item.spec.outcome : "";
  if (answer === "re-scope") return Array.isArray(item.scope?.paths) ? item.scope.paths.join("\n") : "";
  return answer === "relink" ? item.blocked_by.join(", ") : "";
}
const parts = (text: string, by: RegExp) => text.split(by).map((s) => s.trim()).filter((s) => s !== "");

function bodyOf(answer: string, text: string, item: Item): AnswerBody {
  // Only the outcome is sent: the rest of the spec, as read here, has its secrets masked.
  if (answer === "change-spec") return { answer, reason: "The spec's outcome was changed.", outcome: text };
  if (answer === START_OVER) return { answer, reason: "Start over.", ...(text === "" || text === startOf(answer, item).trim() ? {} : { outcome: text }) };
  if (answer === "re-scope") {
    const named = item.scope?.repositories;
    return { answer, reason: "The scope was narrowed.", scope: { repositories: Array.isArray(named) && named.length ? named : [item.repository], paths: parts(text, /\n/) } };
  }
  if (answer === "relink") return { answer, reason: "What it waits on was changed.", blocked_by: parts(text, /[\s,]+/) };
  // The API takes no answer without a reason: with nothing typed, the answer's own words.
  return { answer, reason: text || `${answerWords(answer).button}.` };
}

/** What a refused or lost answer says. The draft stays in every case. That the item moved on (409)
 * is said by the page, which outlives this form. */
function refusal(e: unknown): string[] {
  if (!(e instanceof ApiError)) return ["Sortyard did not say whether it took your answer. Look below for it before you send it again."];
  if (e.status === 409) return [];
  if (e.status === 403) {
    const roles = e.problem.roles;
    return [Array.isArray(roles) && roles.length === 1 && roles[0] === "admin" ? "Only an admin can answer this one." : (e.detail ?? "You may not give this answer.")];
  }
  if (e.status === 422) {
    const reasons = Array.isArray(e.problem.reasons) ? e.problem.reasons.filter((r) => typeof r === "string") : [];
    if (reasons.length) return reasons;
  }
  if (e.status === 503) return ["Sortyard is not taking answers now. Your answer was not sent."];
  return [e.detail ?? `Your answer was not sent (${e.message}).`];
}

export interface AnswerFormProps {
  session: Session;
  item: Item;
  answers: string[];
  draft: Draft | null;
  onDraft: (draft: Draft) => void;
  /** Whether the ask is still open to the person is not known now: they may type, not send. */
  blocked: boolean;
  /** The API took the answer. */
  onSent: (id: string, body: AnswerBody, followUp?: string) => void;
  /** It did not, or did not say: what the item is now is read again. `moved`: the item had moved on. */
  onRefused: (moved: boolean) => void;
}

export function AnswerForm({ session, item, answers, draft, onDraft, blocked, onSent, onRefused }: AnswerFormProps) {
  const id = useId();
  // Start over is an ask's one answer: its field is open, and one press sends it.
  const single = answers.length === 1 && answers[0] === START_OVER;
  const [open, setOpen] = useState<string | null>(single ? START_OVER : draft && answers.includes(draft.answer) ? draft.answer : null);
  const [confirmed, setConfirmed] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string[]>([]);
  // An answer the item no longer takes closes; what was typed for it stays in the draft.
  useEffect(() => {
    if (open !== null && !answers.includes(open)) setOpen(null);
  }, [answers.join(" ")]);

  const words = open === null ? null : answerWords(open);
  const text = open === null ? "" : (draft?.texts[open] ?? startOf(open, item));
  // An empty list of items to wait on is an answer too.
  const ready = words !== null && (words.required === null || open === "relink" || text.trim() !== "") && (!words.confirm || confirmed.trim() === item.id);

  const keep = (answer: string, typed?: string) =>
    onDraft({ stay: item.entered_at, answer, texts: { ...draft?.texts, ...(typed === undefined ? {} : { [answer]: typed }) } });

  async function send() {
    if (open === null || !ready || blocked || sending) return;
    const body = { ...bodyOf(open, text.trim(), item), ...(item.entered_at === null ? {} : { stay_entered_at: item.entered_at }) };
    setSending(true);
    setRefused([]);
    try {
      const { id: sent, follow_up } = await sendAnswer(session.workspace_id, item.id, body);
      onSent(sent, body, follow_up);
    } catch (e) {
      if (e instanceof Unauthorized) return;
      setRefused(refusal(e));
      onRefused(e instanceof ApiError && e.status === 409);
    } finally {
      setSending(false);
    }
  }

  return (
    <form
      aria-label="Answer"
      className="flex flex-col gap-3"
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
    >
      <div className="flex flex-wrap gap-2">
        {!single && answers.map((a) => (
          <Button
            key={a}
            variant="outline"
            aria-expanded={open === a}
            disabled={sending}
            className="h-auto min-h-11 whitespace-normal aria-expanded:border-amber-400 aria-expanded:bg-amber-100 dark:aria-expanded:border-amber-400 dark:aria-expanded:bg-amber-950"
            onClick={() => {
              setConfirmed("");
              setRefused([]);
              setOpen(open === a ? null : a);
              if (open !== a && draft) keep(a);
            }}
          >
            {answerWords(a).button}
          </Button>
        ))}
      </div>
      {open !== null && words && (
        <div className="flex flex-col gap-2">
          <label htmlFor={`${id}-text`}>{open === START_OVER ? "What the new item should do" : words.required === null ? "Add a note, if it helps" : `Say ${words.required}`}</label>
          {HINTS[open] && <p id={`${id}-hint`} className="text-sm text-slate-600 dark:text-slate-300">{HINTS[open]}</p>}
          <textarea
            id={`${id}-text`}
            aria-describedby={HINTS[open] ? `${id}-hint` : undefined}
            value={text}
            disabled={sending}
            onChange={(e) => keep(open, e.target.value)}
            className={FIELD}
          />
          {words.confirm && (
            <>
              <label htmlFor={`${id}-confirm`}>
                This cannot be taken back. Type <strong className="break-all">{item.id}</strong> to confirm.
              </label>
              <Input id={`${id}-confirm`} autoComplete="off" autoCapitalize="off" value={confirmed} disabled={sending} onChange={(e) => setConfirmed(e.target.value)} className="h-11 text-base" />
            </>
          )}
          <Button type="submit" variant={words.confirm ? "destructive" : "default"} disabled={!ready || blocked || sending} className="h-auto min-h-11 self-start whitespace-normal">
            {sending ? "Sending…" : single ? words.button : `Send: ${words.button}`}
          </Button>
        </div>
      )}
      {refused.length > 0 && (
        <Alert variant="destructive" className="break-words">
          {refused.map((r) => (
            <p key={r}>{r}</p>
          ))}
        </Alert>
      )}
    </form>
  );
}
