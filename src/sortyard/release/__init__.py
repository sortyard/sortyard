"""The release side of Sortyard (HARNESS-V3 section 3.4; DECISIONS.md SY-DEC-018).

What happens after an item merges belongs here, not to the kernel: the kernel packages
(`engine`, `kernel`, `lane`) never import this package, so it is not counted in
the kernel's measured size (SY-DEC-010), and `tests/test_kernel_size.py` holds that. It
reaches the kernel's engine only through `sortyard.engine`, and GitHub through the App client of `sortyard.lane.github`, as
the red-main observer does; nothing else of the kernel (SY-DEC-020).

It holds the independent prober (SORTYARD-247): a product's declared contract
(`contracts/<product>.toml`, loaded by `contract.py`) checked against a target, its live URLs or
one site's base-URL override such as a Container Apps revision label URL (`prober.py`), over a
read-only HTTP port (`web.py`), answering pass, fail or fail-empty.

And the release queue (SORTYARD-245, SY-DEC-020): one Temporal workflow per product
(`queue.py`), configured as data (`products/<product>.toml`, loaded by `config.py`), that takes
each merge on the product's main branch as a release candidate, releases the newest, and
dispatches the product's canary stage through a GitHub port (`github.py`). `service.py` runs
its worker and the watcher that tells it about merges.

`cli.py` is `sortyard-release` (`probe`, `queue`).
"""
