# Governance

Short and plain, so it is easy to hold the project to it.

## Who decides

Joe Graham, the maintainer, decides today. That is the honest state: one maintainer. The
[contributor ladder](contributor-ladder.md) is how that grows. When there is more than one
maintainer, they decide together, and this page is updated to say how.

## How decisions are recorded

In [`DECISIONS.md`](../../DECISIONS.md), as records, not as prose scattered through other
documents. Each is an `SY-DEC-NNN` entry with an owner, a date, the question, the decision, the
alternatives considered, and how to reverse it. A premise that matters gets a record. If you want
to know why Sortyard is the way it is, read the records.

## How disagreements are resolved

Argue it in the open: on the issue, the pull request, or in Discussions. Bring evidence, not
volume. The maintainer weighs it and decides, and when the decision matters, writes it down as a
record so the reasoning is on file and can be reversed later by a dated amendment. A decision you
disagree with is not the end: the record names how to reverse it, and new evidence reopens it.

## If the company changes

Sortyard is run by NonceLogic today, and the maintainer works there. That does not own the
project's future. The facts that protect it:

- **The licence is Apache-2.0** (see [`LICENSE`](../../LICENSE)). A licence already granted cannot
  be retracted. Every version published under it stays available under it, for everyone, whatever
  happens to the company.
- **The code and its history are public.** The repository, its commits, its decision records and
  its docs are in the open. There is no private fork that is the "real" one.
- **It is self-hostable.** Sortyard installs with one Helm chart on any conformant Kubernetes, and
  the replica boots the whole system on a throwaway cluster. You do not depend on a hosted service
  to run it.

So if NonceLogic changes direction, is sold, or steps away, the project does not stop: the last
public commit is Apache-2.0, forkable, and runnable by anyone who takes it up. The intent is to
keep it independently runnable, and nothing here is a promise the licence does not already keep.

The name and marks are the project's. Forks are welcome; rename a fork rather than ship it as
Sortyard.
