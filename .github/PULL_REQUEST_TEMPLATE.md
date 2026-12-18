<!-- One task per change. Leave unrelated cleanups for their own pull request. -->

**What changed.** One or two sentences: the problem and the fix.

**Links.** The item or issue this closes.

**Checklist.**

- [ ] If this touches shipped code, it adds or changes a test that **fails on the base**
      (`scripts/ci/new_tests_fail_on_base.py`). Docs-only or tests-only changes are exempt.
- [ ] The build loop passes locally (`AGENTS.md` → Build loop): codegen check, lint, strict
      typecheck, tests.
- [ ] If behaviour changed, the docs it made wrong are updated in this change (`README.md`,
      `AGENTS.md`, chart `values.yaml` comments).
- [ ] The one required `test` check is green. Red never merges.
