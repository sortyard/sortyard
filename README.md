<p align="center">
  <a href="https://github.com/sortyard/sortyard"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.svg">
    <img src="docs/images/logo-light.svg" alt="Sortyard" width="380">
  </picture></a>
</p>

<p align="center"><strong>Agent work, in order.</strong><br>
The open-source delivery harness: AI coding agents take your written change
to a merged pull request, on your own cluster.</p>

<p align="center">
  <a href="https://github.com/sortyard/sortyard/actions/workflows/ci.yml"><img src="https://github.com/sortyard/sortyard/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-EFA63C" alt="Licence: Apache 2.0"></a>
  <a href="https://github.com/sortyard/sortyard/issues"><img src="https://img.shields.io/badge/report-Issues-56626A" alt="Report in Issues"></a>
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

- **A second agent reviews the work.** The one that built a change does not review it.
- **You settle the hard questions.** Decisions the agents hand up wait in the console.
- **Every item has a record.** Its steps, decisions and agent logs stay with it.
- **Restarts are safe.** The service that drives the work resumes from saved state.
- **Your cluster, your account.** Runs on Kubernetes; a Claude subscription is enough to start.

## Try it

You need [Docker](https://docs.docker.com/get-docker/),
[kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
[kubectl](https://kubernetes.io/docs/tasks/tools/), [Helm](https://helm.sh/docs/intro/install/)
and curl.

```sh
git clone https://github.com/sortyard/sortyard.git && cd sortyard
./replica/replica.sh up
```

After about five minutes it prints an address and a token: open the console to see two merged
items. `./replica/replica.sh down` deletes the demo's kind cluster, named `sortyard`.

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

[Apache 2.0](LICENSE).

<details>
<summary>Earlier versions and third-party files</summary>

Sortyard is licensed under the Apache License, Version 2.0; see
LICENSE. Versions of this repository from commit c68a500d up to the commit that added this
notice were published under the Functional Source License, Version 1.1, ALv2 Future License
(FSL-1.1-ALv2); they are now also available under the Apache License, Version 2.0. The spec/
directory stayed under the Apache License, Version 2.0 throughout. Versions published before
commit c68a500d were published under the Apache License, Version 2.0 and remain available under
it. Third-party files included in the repository keep their own licences, as their provenance
records state.

</details>
