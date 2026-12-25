# Release Process

Releases produce a versioned Docker image published to `ghcr.io/knows-cloud/paperless-iq`
**and** an entry on the GitHub Releases page. The GitHub Actions workflow
(`.github/workflows/release.yml`) fires automatically on a `vX.Y.Z` tag: it pushes three
image tags (full semver, minor-pinned alias, `latest`) and then creates the GitHub Release.
Both come from the same tag — there is no such thing as a release with images but no
Releases entry.

## Steps to cut a release

1. **Bump the version** — update `version` in **both** files to the same value:
   - `pyproject.toml` → `version = "X.Y.Z"`
   - `frontend/package.json` → `"version": "X.Y.Z"`

2. **Run the pre-push gates** (`make check`, see "Before You Commit / Push" in
   `CLAUDE.md`) and fix anything they surface.

3. **Get the bump onto main** — via PR (preferred; CI runs on it) or directly:
   ```bash
   git add pyproject.toml frontend/package.json
   git commit -m "chore: bump version to X.Y.Z"
   ```

4. **Tag the commit *on main*, then push the tag** — this triggers the release workflow:
   ```bash
   git fetch origin
   git tag -a vX.Y.Z origin/main -m "vX.Y.Z"   # NOT a PR-branch commit
   git push origin vX.Y.Z
   ```
   **Tag `origin/main`, never a pre-squash branch commit.** Squash-merging rewrites the
   commit, so a tag cut from the PR branch points at a SHA that isn't in main's history —
   it dangles, and every `git log <tag>..HEAD` and auto-generated changelog against it is
   wrong. `v1.0.0` was tagged this way (`a2076f9`, not on main); check with
   `git merge-base --is-ancestor vX.Y.Z^{commit} origin/main` before pushing.

5. **Verify and curate** — the Actions tab shows the `Release` workflow building the
   multi-arch image, then creating the Release. Once green, `:X.Y.Z` and `:latest` are
   live and the Releases page has an entry. The version banner shows "Update available"
   to anyone on an older image within an hour.

   The workflow's notes are **auto-generated from merged PRs** — a bare list. For any
   release with behaviour changes, edit the notes afterwards
   (`gh release edit vX.Y.Z --notes-file notes.md`) to lead with what upgraders must know.
   `v1.1.0` is the worked example of the shape to aim for.

## Version source of truth

`pyproject.toml` is the canonical version. `importlib.metadata.version("paperless-iq")`
reads it at runtime via the installed package dist-info. `frontend/package.json` must
be kept in sync manually — never bump one without the other.
