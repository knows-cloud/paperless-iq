---
description: Cut a release by following docs/RELEASING.md
argument-hint: "[X.Y.Z]"
disable-model-invocation: true
---

Cut release "$ARGUMENTS" of Paperless IQ.

Read `docs/RELEASING.md` and follow its steps in order; it is the only description of the
process. If no version was given, propose one from the merged PRs since the last tag and ask.

Ask for explicit confirmation before anything that leaves the machine: pushing a branch or
tag, opening a PR, editing the GitHub release.
