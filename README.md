# Sortyard

Sortyard is an open-source delivery harness: it takes a written change request for a GitHub
repository and sees it through to a merged pull request, using AI coding agents. You write an
item (what should be true afterwards, and the tests that show it), and Sortyard runs one agent to
build it, waits for the repository's CI, runs a second agent to review it, has the findings fixed
and merges. Every step, log and decision is kept, and a question the agents cannot settle comes to
a person. It is for engineers and teams who want many agent runs going at once without losing
control of what gets merged. It runs on your own Kubernetes cluster, with a web console for people
and one HTTP API for everything else.

<!-- Screenshot: the console's home page with two merged items. Put the image at
     docs/images/console.png and show it here. -->

## Run it

One command starts all of Sortyard on a throwaway cluster on your machine and takes two items to
merged:

```sh
git clone https://github.com/sortyard/sortyard.git && cd sortyard
./replica/replica.sh up
```

It takes about five minutes the first time. It needs these on your `PATH`, and tells you what is
missing before it changes anything:

| Tool | Oldest version | Tested with |
|---|---|---|
| [Docker](https://docs.docker.com/get-docker/), running | | |
| [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) | 0.20.0 | 0.25.0 |
| [kubectl](https://kubernetes.io/docs/tasks/tools/) | 1.27.0 | 1.31.4 |
| [Helm](https://helm.sh/docs/intro/install/) | 3.12.0 | 3.16.3 |
| [curl](https://curl.se/download.html) | | |

**The GitHub and the agent in this replica are stand-ins.** The GitHub is a small fake inside the
cluster and the agent is a script that commits a fixed change, so you need no GitHub account and
no model account, and nothing leaves your machine except image and package downloads. The rest is
the real thing: the same chart, services, database and worker Jobs as a real install.

## What you then see

The command ends with an address and a token:

```text
==> the console, with the items the replica merged
    address: http://127.0.0.1:8080/console/
    token:   sy_...
```

Open the address, paste the token into "API token" and press "Sign in". The home page counts two
merged items for the project `proj-replica`. Open it for the list, then open an item to follow it from admitted through building, checking and
reviewing to merged, with the log of each agent run. The second one was merged although the
service that drives it was deleted halfway through: a restart loses nothing.

```sh
./replica/replica.sh console   # the address again, with a new token (each lasts an hour)
./replica/replica.sh lane      # two more items
./replica/replica.sh logs      # follow the service that drives the items
./replica/replica.sh down      # delete the cluster and everything in it
```

## Install it for real

[`docs/install.md`](docs/install.md) installs Sortyard on a cluster you keep, with one Helm chart:
the prerequisites, the Secrets to create, the install and a smoke test.

What a real install depends on:

- **GitHub.** Your repositories are there, their checks run there, and Sortyard works on them
  through a GitHub App you create.
- **A Kubernetes cluster**, 1.27 or newer: k3s, kind, kubeadm or a managed one. Postgres and the
  workflow engine come with the chart.
- **A model account of your own**, for the agents: Claude or OpenAI, by subscription or API key.
  Sortyard includes no model access, and what the agents use is billed to that account.

## Read more

| Page | What it covers |
|---|---|
| [How Sortyard works](docs/system/README.md) | Concepts, an item's life from start to end, and each component |
| [Install](docs/install.md) | A cluster you keep: Secrets, lanes, upgrade and removal |
| [Operators and signing in](docs/operators.md) | The first operator, and signing in with your identity provider |
| [Backlog](docs/backlog.md) | Writing work down, ranking it and admitting it |
| [Kernel service](docs/kernel.md) | The service that takes items to merged, and its two helpers |
| [Worker image](docs/worker-image.md) | Bringing your own agent, model credentials and limits |
| [API service](docs/api.md) | The API, its tokens and who may do what |
| [Data model](docs/data-model.md) | The schemas, the database and the event ledger |
| [Published image](docs/published-image.md) | The container images and naming them by digest |
| [Developing Sortyard](docs/develop.md) | Setup, tests, the install by hand and the repository's layout |

## Ask, report, contribute

- Questions and ideas: [GitHub Discussions](https://github.com/orgs/sortyard/discussions).
- Bugs and concrete requests: [an issue](https://github.com/sortyard/sortyard/issues).
- Security problems: privately, as [`SECURITY.md`](SECURITY.md) says.
- Changes: [`CONTRIBUTING.md`](CONTRIBUTING.md), then [`AGENTS.md`](AGENTS.md), the brief for
  anyone, person or agent, who changes this repository.

## Licence

Sortyard is open source. Sortyard is licensed under the Apache License, Version 2.0; see
LICENSE. Versions of this repository from commit c68a500d up to the commit that added this
notice were published under the Functional Source License, Version 1.1, ALv2 Future License
(FSL-1.1-ALv2); they are now also available under the Apache License, Version 2.0. The spec/
directory stayed under the Apache License, Version 2.0 throughout. Versions published before
commit c68a500d were published under the Apache License, Version 2.0 and remain available under
it. Third-party files included in the repository keep their own licences, as their provenance
records state.

The licence text is in [`LICENSE`](LICENSE), and the same statement is in [`NOTICE`](NOTICE).
