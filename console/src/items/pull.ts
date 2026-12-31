// Which pull request an item has, by what its stays say.
import type { Item, Run } from "./api";

type Stay = Pick<Run, "detail">;

/** The pull request a stay names: the one an item ended with, as read when it ended (the stay may
 * still carry an earlier one), else the one it worked on. */
function pullIn({ detail }: Stay): number | undefined {
  const left = detail.left_open as { pull_number?: unknown } | null | undefined;
  return [left?.pull_number, detail.pull].find((n): n is number => Number.isInteger(n));
}

/** The pull request of the newest stay that has one. */
export function pullOf(item: Pick<Item, "repository">, stays: Stay[]): { number: number; url: string } | null {
  const number = stays.map(pullIn).filter((n) => n !== undefined).at(-1);
  if (number === undefined || !item.repository || !/^[\w.-]+\/[\w.-]+$/.test(item.repository)) return null;
  return { number, url: `https://github.com/${item.repository}/pull/${number}` };
}
