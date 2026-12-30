// The console's words, in one place: every screen says a state, a cause, an answer and a time as
// written here, never the raw name.

// ---- Time: in the viewer's own time zone.

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "20 Dec, 14:02", with the year when it is not this year. */
export function exactTime(at: Date, now: Date = new Date()): string {
  const two = (n: number) => String(n).padStart(2, "0");
  const year = at.getFullYear() === now.getFullYear() ? "" : ` ${at.getFullYear()}`;
  return `${at.getDate()} ${MONTHS[at.getMonth()]}${year}, ${two(at.getHours())}:${two(at.getMinutes())}`;
}

/** "just now", "12 min ago", "3 h ago", else the exact form (a time to come is always exact). */
export function relativeTime(at: Date, now: Date = new Date()): string {
  const ago = now.getTime() - at.getTime();
  if (ago < 0 || ago >= DAY) return exactTime(at, now);
  if (ago < MINUTE) return "just now";
  return ago < HOUR ? `${Math.floor(ago / MINUTE)} min ago` : `${Math.floor(ago / HOUR)} h ago`;
}

/** A length of time: "52 min", "1 h", "1 h 5 min". */
export function duration(ms: number): string {
  const minutes = Math.max(0, Math.floor(ms / MINUTE));
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return h === 0 ? `${m} min` : m === 0 ? `${h} h` : `${h} h ${m} min`;
}

/** A length of time against its limit: "52 min of 1 h". */
export const durationOf = (ms: number, limitMs: number): string => `${duration(ms)} of ${duration(limitMs)}`;

/** The words a table has for a name; undefined when it has none. */
const said = (words: Readonly<Record<string, string>>, key: unknown): string | undefined =>
  typeof key === "string" && Object.hasOwn(words, key) ? words[key] : undefined;

// ---- Item states.

/** patina: moving or done; lantern: waits on a person; neutral: everything else. */
export type Tone = "neutral" | "patina" | "lantern";
export interface StateWords {
  label: string;
  tone: Tone;
  /** Who acts next. */
  who: string;
}

/** An item before its first run has no state yet. */
export const NOT_STARTED: StateWords = { label: "Not started", tone: "neutral", who: "the kernel, about to open its first run" };

export const ITEM_STATES: Readonly<Record<string, StateWords>> = {
  planning: { label: "Checking what it needs", tone: "neutral", who: "the dependency planner" },
  preflight: { label: "Checking what it needs", tone: "neutral", who: "the capability checker" },
  admitted: { label: "Queued for a slot", tone: "neutral", who: "the scheduler" },
  specifying: { label: "Writing the spec", tone: "patina", who: "the spec writer" },
  designing: { label: "Designing", tone: "patina", who: "the designer" },
  "design-review": { label: "Design in review", tone: "patina", who: "the design reviewer" },
  drafting: { label: "Writing the draft", tone: "patina", who: "the author" },
  "delivery-review": { label: "Draft in review", tone: "patina", who: "the delivery reviewer" },
  running: { label: "Running the command", tone: "patina", who: "the command runner" },
  building: { label: "Building", tone: "patina", who: "the executor" },
  checking: { label: "Checks running", tone: "patina", who: "the CI adapter" },
  reviewing: { label: "In review", tone: "patina", who: "the reviewer" },
  fixing: { label: "Fixing findings", tone: "patina", who: "the executor" },
  "fixing-checks": { label: "Fixing red checks", tone: "patina", who: "the executor" },
  "checking-after-fix": { label: "Checks running after a fix", tone: "patina", who: "the CI adapter" },
  merging: { label: "Merging", tone: "patina", who: "the merge adapter" },
  waiting: { label: "Waiting on a need", tone: "neutral", who: "the need's owner" },
  "waiting-on-ci": { label: "Waiting on CI", tone: "neutral", who: "CI" },
  "waiting-after-fix": { label: "Waiting on a need, after a fix", tone: "neutral", who: "the need's owner" },
  "waiting-on-base": { label: "Waiting on the base branch", tone: "neutral", who: "whoever fixes the base branch" },
  "waiting-on-base-after-fix": {
    label: "Waiting on the base branch, after a fix",
    tone: "neutral",
    who: "whoever fixes the base branch",
  },
  decision: { label: "Deciding", tone: "neutral", who: "the decision policy, in the same pass" },
  escalated: { label: "Waiting on a person", tone: "lantern", who: "a person: see the Inbox" },
  merged: { label: "Merged", tone: "patina", who: "nobody: done" },
  delivered: { label: "Delivered", tone: "patina", who: "nobody: done" },
  withdrawn: { label: "Withdrawn", tone: "neutral", who: "nobody: ended unmerged" },
};

// A state only an adopted table has: what its kind says of it, and who owns it. Never a raw name.
const KINDS: Readonly<Record<string, string>> = {
  queue: "Queued",
  work: "In work",
  need: "Waiting on a need",
  decision: "Deciding",
  terminal: "Ended",
};
const OWNERS: Readonly<Record<string, string>> = {
  "dependency-planner": "the dependency planner",
  "capability-checker": "the capability checker",
  scheduler: "the scheduler",
  "spec-writer": "the spec writer",
  designer: "the designer",
  "design-reviewer": "the design reviewer",
  author: "the author",
  "delivery-reviewer": "the delivery reviewer",
  "command-runner": "the command runner",
  executor: "the executor",
  reviewer: "the reviewer",
  "ci-adapter": "the CI adapter",
  "merge-adapter": "the merge adapter",
  need: "the need's owner",
  "decision-service": "the decision policy",
  person: "a person: see the Inbox",
};

/** The words of a state. One only an adopted table has is said by its kind and its owner. */
export function stateWords(state: string | null | undefined, kind?: string | null, owner?: string | null): StateWords {
  if (!state) return NOT_STARTED;
  if (Object.hasOwn(ITEM_STATES, state)) return ITEM_STATES[state];
  return {
    label: said(KINDS, kind) ?? "In a step of its own workflow",
    tone: owner === "person" ? "lantern" : "neutral",
    who: said(OWNERS, owner) ?? (kind === "terminal" ? "nobody: ended" : "a service of its workflow"),
  };
}

// ---- Why an item asks a person.

export const ASK_CAUSES: Readonly<Record<string, string>> = {
  unproven: "The build could not prove its acceptance tests.",
  unresolved: "Review findings are still open.",
  "no-change": "A fix changed nothing.",
  stuck: "The fixer said it is stuck.",
  "unrelated-failure": "A check failed for a reason outside this change.",
  "no-progress": "The same check failed again on the same commit.",
  limit: "It ran past its time limit.",
  unanswered: "An earlier question was not answered in time.",
  "unknown-need": "It needs something the lane does not declare.",
  "unanswered-after-fix": "The review of a fix was held for a person.",
  request: "A person interrupted it with a request.",
  "output-unavailable": "A check's output could not be read.",
  "result-unreadable": "The agent's result could not be read.",
  refused: "The reviewer refused to review this change.",
  "repeat-finding": "The same finding came back after two fixes.",
  "not-closer": "Its fixes brought it no closer to merging, so it was withdrawn and its slot went to the next item.",
  "blocker-withdrawn": "An item this one waits on was withdrawn.",
  "needs-spec": "It needs a spec before it can be built.",
  infeasible: "The spec writer found it cannot be done as asked.",
  "needs-direction": "The design needs a direction from a person.",
  "to-doctrine": "The design conflicts with a doctrine rule.",
  unagreed: "The design review did not agree after one revision.",
  unaccepted: "The delivery review did not accept the draft.",
  unrunnable: "The work could not be run.",
  unreviewed: "The change has a part that was not reviewed.",
  rounds: "It used all the rounds it may take.",
  "command-failed": "The command failed.",
  "command-limit": "The command ran past its time limit.",
  "model-capacity": "The model accounts have no room.",
  "job-cleanup-refused": "It has ended, but its finished Jobs could not be cleaned up.",
};

export const causeWords = (cause: string): string =>
  said(ASK_CAUSES, cause) ?? "It stopped for a reason this console has no words for.";

/** What an ask wants to know, by its cause. */
export function questionWords(cause: string | null): string {
  if (cause === "unknown-need") return "Should it get what it needs, or do without?";
  if (cause === "blocker-withdrawn") return "What should it wait on now?";
  if (cause === "not-closer") return "Is it worth asking for in another form?";
  if (cause === "needs-direction") return "Which direction should the design take?";
  return "How should it go on?";
}

/** How long until an ask's default answer applies: null when that is not known. */
export function defaultWords(deadline: string | null | undefined, now: Date = new Date()): string | null {
  if (deadline === undefined) return null;
  if (deadline === null) return "It waits until somebody answers.";
  const left = Date.parse(deadline) - now.getTime();
  if (Number.isNaN(left)) return null;
  return left <= 0 ? "Its default applies now." : `${duration(left)} left before its default applies.`;
}

export const heldWords = (held: number): string =>
  held === 0 ? "Holds up no other item" : `Holds up ${held} ${held === 1 ? "item" : "items"}`;

// ---- What a person may answer. A button is offered only when the ask lists the answer.

export interface AnswerWords {
  button: string;
  /** What the text that goes with a required answer must say; null when text is optional. */
  required: string | null;
  /** The person types the item's id before it is sent. */
  confirm: boolean;
}

const answer = (button: string, required: string | null = null, confirm = false): AnswerWords => ({ button, required, confirm });

export const ANSWERS: Readonly<Record<string, AnswerWords>> = {
  continue: answer("Continue"),
  choose: answer("Choose", "which option"),
  direct: answer("Give direction", "the direction"),
  waive: answer("Waive", "why"),
  defer: answer("Defer the finding", "why"),
  "accept-out-of-scope": answer("Accept as out of scope"),
  "change-spec": answer("Change the spec", "the new spec text"),
  "re-scope": answer("Narrow the scope", "the narrower scope"),
  relink: answer("Change what it waits on", "item ids"),
  restart: answer("Start over", null, true),
  withdraw: answer("Withdraw", "why", true),
  wait: answer("Wait"),
  recheck: answer("Run the checks again"),
  "add-to-set": answer("Add the need to the lane's set"),
  proceed: answer("Proceed without it"),
};

/** A name of an adopted table as a person reads it: "ask-legal_team" is "Ask legal team". */
const readable = (name: string): string => {
  const words = name.replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  return words === "" ? "Another answer" : words.charAt(0).toUpperCase() + words.slice(1);
};
/** The words of an answer. One only an adopted table has is its name made readable (a person must
 * still tell the buttons apart), its text optional. */
export const answerWords = (name: string): AnswerWords => (Object.hasOwn(ANSWERS, name) ? ANSWERS[name] : answer(readable(name)));

// ---- Subscriptions and signing one in.

/** What the API says in its own words ("the refresh token was refused"), as a sentence. */
export function sentence(text: string): string {
  const said = text.trim();
  return said && said[0].toUpperCase() + said.slice(1) + (/[.!?]$/.test(said) ? "" : ".");
}

/** A countdown: "14:59", "0:07"; never below zero. */
export function countdown(ms: number): string {
  const seconds = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export const SUBSCRIPTION_STATES: Readonly<Record<string, { label: string; tone: "good" | "warn" | "bad" | "neutral" }>> = {
  valid: { label: "Working", tone: "good" },
  expiring: { label: "Working, expires soon", tone: "warn" },
  "refresh-failed": { label: "Not working: could not be refreshed", tone: "bad" },
  expired: { label: "Not working: expired", tone: "bad" },
  unknown: { label: "Not known if it works", tone: "neutral" },
};

// A Claude sign-in's step: what the API's poll says of it while it is pending.
const SIGN_IN_STEPS: Readonly<Record<string, string>> = {
  "the sign-in is requested": "Sign-in requested",
  "preparing the sign-in": "Preparing the sign-in",
  "starting the sign-in": "Starting the sign-in",
  "verifying the code with Claude": "Checking your code with Claude",
  "storing the credential": "Saving the sign-in",
};
export const signInStep = (reason: string | null): string =>
  reason !== null && Object.hasOwn(SIGN_IN_STEPS, reason) ? SIGN_IN_STEPS[reason] : "Checking how far the sign-in is";

/** Why a subscription call was refused, by the problem's reason_code. */
export const SUBSCRIPTION_REFUSALS: Readonly<Record<string, string>> = {
  credential_store: "The credential store is not answering. Nothing was changed.",
  outcome_unknown: "The credential store is not answering.",
  credential_workspace: "This installation does not say which workspace keeps its subscriptions.",
  sign_in_unavailable: "Signing in to Claude Code is not set up on this installation.",
  provider: "OpenAI did not give a sign-in code. Nothing was changed.",
  role: "Only an owner or admin signs a subscription in.",
  sign_in_storing: "It is too late to cancel: the sign-in is being saved.",
  not_awaiting_code: "Claude is not waiting for a code now.",
  stale_revision: "It was signed in or changed since this page read it. Nothing was removed.",
  revision_required: "It was signed in or changed since this page read it. Nothing was removed.",
  foreign_slot: "Another workspace holds that name. Nothing was changed.",
};

/** What is left until a limit runs out: "52 min left", "Past its limit". No limit is said as such. */
export function timeLeft(deadline: string | null, now: Date = new Date()): string {
  if (deadline === null) return "No time limit";
  const left = Date.parse(deadline) - now.getTime();
  if (Number.isNaN(left)) return "Time left not known";
  if (left <= 0) return "Past its time limit";
  return left < MINUTE ? "Under 1 min left" : `${duration(left)} left`;
}

/** "14:02:09": the time of a log line. */
export function clockTime(at: string): string {
  const d = new Date(at);
  return Number.isNaN(d.getTime()) ? "" : [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}

// ---- What happened to an item: one sentence for each event of its timeline.

const OUTCOMES: Readonly<Record<string, string>> = {
  ready: "Everything it needs is there.",
  prerequisite: "It waits for an item it is blocked by.",
  gap: "Something it needs is missing.",
  dispatched: "It got a slot.",
  built: "The change was built.",
  capacity: "The model accounts had no room.",
  "missing-dependency": "The work found something it needs missing.",
  green: "The checks passed.",
  red: "The checks failed.",
  "red-on-base": "The checks fail on the base branch too.",
  "dependency-unavailable": "CI was not available.",
  approved: "The review approved the change.",
  findings: "The review has findings.",
  "not-closer": "The last fix brought it no closer to merging: this attempt is over.",
  moved: "The change moved on, so it is looked at again.",
  fixed: "The findings were fixed.",
  replied: "The findings were answered without a change.",
  "checks-green": "The checks passed without a fix.",
  conflict: "The change conflicts with the base branch.",
  unreviewed: "The change has a part that was not reviewed.",
  merged: "The change was merged.",
  closed: "What it waited on is there.",
  operational: "What it waited on works again.",
  specified: "The spec was written.",
  designed: "The design was written.",
  "not-risky": "It needs no design first.",
  revise: "The review asks for a revision.",
  drafted: "The draft was written.",
  accepted: "The delivery review accepted the draft.",
  change: "It is a code change: it goes on to that work.",
  completed: "The command completed.",
  answered: "The question was answered.",
};

// The answers the decision policy gives by itself, beside those of a person (ANSWERS).
const DECIDED: Readonly<Record<string, string>> = { resume: "Go on", rebuild: "Build again", escalate: "Ask a person" };

const EVENTS: Readonly<Record<string, string>> = {
  admit: "The item was admitted.",
  start: "Its workflow started.",
  limit: "Its time limit ran out.",
  "no-progress": "The work came back with nothing changed.",
  "output-unavailable": ASK_CAUSES["output-unavailable"],
  unreviewed: OUTCOMES.unreviewed,
  amend: "The item was changed.",
  answer: "A person answered.",
};

const answerOf = (given: unknown): string | undefined => {
  const name = given !== null && typeof given === "object" ? (given as { answer?: unknown }).answer : given;
  return said(DECIDED, name) ?? (typeof name === "string" && Object.hasOwn(ANSWERS, name) ? ANSWERS[name].button : undefined);
};

/** An event in words. One that has none here says only that something happened, never its raw name. */
export function eventWords(name: string, facts: Readonly<Record<string, unknown>>): string {
  if (name === "outcome") return said(OUTCOMES, facts.outcome) ?? said(ASK_CAUSES, facts.outcome) ?? "This step ended.";
  if (name === "decision" || name === "request") {
    const answer = answerOf(facts[name]);
    if (name === "decision") return answer ? `Decided: ${answer}.` : "A decision was made.";
    return answer ? `A person asked: ${answer}.` : "A person sent a request.";
  }
  if (name === "escalation") {
    if (facts.person_must_answer === true) return "A person was asked.";
    if (facts.need === "model-capacity") return "An operator was told that the model accounts have no room.";
    if ("attempt_merged" in facts) return "The pull request of an attempt it had left was merged.";
    if ("job_collection_pending" in facts) return "Its Jobs' last results are not collected yet.";
    return "job_cleanup_refused" in facts ? "Its finished Jobs could not be cleaned up." : "It was reported as waiting.";
  }
  return said(EVENTS, name) ?? said(ASK_CAUSES, name) ?? "The item moved on.";
}

/** The workflow an item runs on for its life (its pinned state table). */
export function workflowWords(pinned: { scope: string; version: number | null } | null | undefined): string {
  if (!pinned) return "Workflow version not recorded";
  if (pinned.scope === "default" || pinned.version === null) return "Workflow: the one Sortyard ships";
  return `Workflow: the ${pinned.scope === "project" ? "project" : "workspace"}'s version ${pinned.version}`;
}
