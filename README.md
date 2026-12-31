<p align="center">
  <a href="https://github.com/sortyard/sortyard"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.svg">
    <img src="docs/images/logo-light.svg" alt="Sortyard" width="380">
  </picture></a>
</p>

<p align="center"><strong>Agent work, in order.</strong><br>
AI coding agents take your written change to a merged pull request, on your own cluster.</p>

<p align="center">
  <a href="https://github.com/sortyard/sortyard/actions/workflows/ci.yml"><img src="https://github.com/sortyard/sortyard/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-EFA63C" alt="Licence: Apache 2.0"></a>
  <a href="https://github.com/orgs/sortyard/discussions"><img src="https://img.shields.io/badge/ask-Discussions-56626A" alt="Ask in Discussions"></a>
</p>

<p align="center">
  <a href="#try-it">Try it</a> &nbsp;•&nbsp;
  <a href="docs/install.md">Install</a> &nbsp;•&nbsp;
  <a href="docs/system/README.md">How it works</a> &nbsp;•&nbsp;
  <a href="CONTRIBUTING.md">Contribute</a>
</p>

<p align="center">
  <a href="docs/system/README.md"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/flow-dark.svg">
    <img src="docs/images/flow-light.svg" alt="A change is written by you, built by an agent, checked by your CI, reviewed by a second agent and merged on GitHub. Review findings go back to be fixed." width="860">
  </picture></a>
</p>

## Why Sortyard

- **A second agent reviews every change.** The one that wrote it never approves it.
- **You decide what agents can't.** Questions they cannot settle come to you.
- **Everything is on record.** Every step, log and decision is kept.
- **Restarts lose nothing.** Work picks up where it stopped.
- **Your cluster, your account.** Runs on Kubernetes with your Claude or OpenAI subscription or key.

## Try it

You need [Docker](https://docs.docker.com/get-docker/),
[kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
[kubectl](https://kubernetes.io/docs/tasks/tools/), [Helm](https://helm.sh/docs/intro/install/)
and curl.

```sh
git clone https://github.com/sortyard/sortyard.git && cd sortyard
./replica/replica.sh up      # about five minutes; prints the console's address and a token
./replica/replica.sh down    # removes all of it
```

It runs on your machine with a stand-in GitHub and agent, so it needs no accounts. For real work,
follow the [install guide](docs/install.md).

## Docs

[Install](docs/install.md) •
[Operators](docs/operators.md) •
[Backlog](docs/backlog.md) •
[API](docs/api.md) •
[Worker image](docs/worker-image.md) •
[Kernel](docs/kernel.md) •
[Data model](docs/data-model.md) •
[Published images](docs/published-image.md) •
[Development](docs/develop.md)

## Contributing

Start with [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`AGENTS.md`](AGENTS.md). Report security
problems privately, as [`SECURITY.md`](SECURITY.md) says.

## Licence

[Apache 2.0](LICENSE). Earlier versions: see [`NOTICE`](NOTICE).
