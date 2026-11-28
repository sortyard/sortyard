"""The release side of Sortyard (HARNESS-V3 section 3.4; DECISIONS.md SY-DEC-018).

What happens after an item merges belongs here, not to the kernel: the kernel packages
(`engine`, `kernel`, `lane`) never import this package, so it is not counted against the kernel
budget (SY-DEC-010), and `tests/test_kernel_size.py` holds that. It does not import them either.

Today it holds the independent prober (SORTYARD-247): a product's declared contract
(`contracts/<product>.toml`, loaded by `contract.py`) checked against a target, its live URLs or
one site's base-URL override such as a Container Apps revision label URL (`prober.py`), over a
read-only HTTP port (`web.py`), answering pass, fail or fail-empty. `cli.py` is
`sortyard-release`.
"""
