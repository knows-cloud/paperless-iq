---
description: Print the commands to deploy a branch to the test instance
argument-hint: "[branch]"
disable-model-invocation: true
---

Print the steps to deploy branch "$ARGUMENTS" (default: the current branch) to the test
instance, with the branch name filled in. The maintainer runs them; don't connect to any
host yourself. Keep `<…>` placeholders: hostnames, addresses, ports and paths of the test
host don't belong in this public repository.

First check locally and tell the maintainer:

- The branch is pushed (`git ls-remote origin <branch>`), otherwise the host can't fetch it.
- Whether it adds an Alembic revision
  (`git diff --stat origin/main...<branch> -- backend/alembic/versions`). Migrations run at
  startup, and going back to `main` does not undo them: back up the data volume first.

Steps on `<test-host>`. The compose service must use a `build:` block that points at the
clone (README, "Building from source") and its own data volume, not the production one.

```bash
cd <clone-dir>
git fetch origin <branch>
git switch --detach origin/<branch>
cd <compose-dir>
docker compose build paperless-iq && docker compose up -d paperless-iq
docker compose logs --tail=100 paperless-iq
```

Then open `http://<test-host>:<port>` and check what the PR lists under its test notes.
To go back, repeat the steps with `main`.
