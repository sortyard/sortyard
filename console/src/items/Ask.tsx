import { PageLink } from "../shell/NotFound";
import { askPath } from "../shell/routes";
import { answerWords, causeWords } from "../words";
import { askOf, type Item } from "./api";

/** What the item asks a person (/console/items/<id>/ask): its question and the answers it takes, in
 * words. It only reads: an answer is sent from the ask's page, under the Inbox. */
export function Ask({ item, mayAnswer, onOpen }: { item: Item; mayAnswer: boolean; onOpen: (path: string) => void }) {
  const ask = askOf(item);
  if (!ask) return <p>This item asks nothing of a person now.</p>;
  const answers = ask.answers.map(answerWords);
  return (
    <section aria-label="Question" className="flex min-w-0 flex-col gap-2">
      <h2 className="font-medium">What it asks</h2>
      <p>{ask.cause === null ? "It waits on a person, and no question was recorded." : causeWords(ask.cause)}</p>
      {answers.length > 0 && (
        <>
          <h3 className="text-sm text-slate-500 dark:text-slate-400">Answers it takes</h3>
          <ul className="flex flex-col gap-1">
            {answers.map((a) => (
              <li key={a.button}>{a.button}{a.required && `: say ${a.required}`}</li>
            ))}
          </ul>
        </>
      )}
      {mayAnswer && <PageLink path={askPath(item.id)} onOpen={onOpen} className="self-start">Answer it in the Inbox</PageLink>}
    </section>
  );
}
