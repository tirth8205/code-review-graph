# Releasing

How a new version gets from `staging` to PyPI. Only the maintainer does this.
The branch rules behind it are in
[CONTRIBUTING.md](../CONTRIBUTING.md#branching-and-promotion).

```
release/vX.Y.Z --PR--> staging --PR--> testing --PR--> main --tag vX.Y.Z--> GitHub release --> PyPI
```

Nothing is ever released from `staging` or `testing`. `publish.yml` stops
before it builds anything if the tagged commit is not on `main`, if the tag is
not the version in `pyproject.toml`, or if the promotion gate did not pass for
that code (step 5).

## Release rhythm

Ship a patch release every 1 to 2 weeks when `staging` has merged fixes. If
no fixes have merged, wait. A patch release takes the steps below like any
other: the same manual promotion through `testing` and `main`, and the
maintainer's sign-off at each step. Nothing about the rhythm is automatic: no
workflow tags, releases or merges anything.

To see what has merged since the last release, run:

```bash
git fetch origin --tags
uv run python scripts/unreleased_summary.py --ref origin/staging
```

It prints, in Markdown you can paste into the release pull request:

- the notes under `## [Unreleased]` in `CHANGELOG.md`, as the file is in
  `--ref`;
- each pull request merged since the newest `vX.Y.Z` tag, grouped by the kind
  of change its title names (`fix:`, `feat:`, `docs:` and so on), or else by
  its branch name (`fix/...`). A merge batch is opened up, so each pull request
  in it is listed;
- whether a patch release is due: not yet, due (1 to 2 weeks after the last
  tag) or overdue. A change under Other names no kind, so it is not counted:
  check those by hand.

It only reads: it never fetches, tags, merges or writes. Add `--since vX.Y.Z`
to start from another tag. Before step 1, check that each merged fix has a
note under `### Fixed`.

## 1. Make the release branch

Branch off an up-to-date `staging`:

```bash
git fetch origin
git switch -c release/vX.Y.Z origin/staging
```

## 2. Move the version

Change every place below to the new version in one commit.
`tests/test_documentation.py::test_release_version_is_current_everywhere_it_is_written_down`
fails if one is missed.

- `pyproject.toml`: `version = "X.Y.Z"`.
- `code_review_graph/__init__.py`: `__version__ = "X.Y.Z"`.
- `uv.lock`: run `uv lock` so the lock file carries the new version.
- `CHANGELOG.md`: rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD`, then
  add a new, empty `## [Unreleased]` above it.
- `docs/FEATURES.md`: add `## vX.Y.Z (Current)` with the highlights, and take
  `(Current)` off the old heading. Only one heading may say it.
- `docs/USAGE.md`: `Applies to code-review-graph X.Y.Z.`
- The Action pins, `tirth8205/code-review-graph@vX.Y.Z`, in `README.md`, its
  four translations and `docs/GITHUB_ACTION.md`.
- The tag the Docker section clones, `git clone --branch vX.Y.Z`, in
  `docs/USAGE.md`.
- `.github/ISSUE_TEMPLATE/bug_report.yml`: the version `placeholder`.

A version may have a fourth number, as 2.2.3.1 and 2.4.0.1 do, for a small
release between X.Y.Z and the next one. pip, pipx, uv and
`git tag --sort=v:refname` put 2.4.0.1 after 2.4.0 and before 2.4.1. Write all
four numbers in every place above, the tag included.

If `SUPPORTED_SCHEMA_VERSION` in the VS Code extension changed since the last
release, bump the extension's version in `code-review-graph-vscode/package.json`
too, and add its row to the Versions table in
`code-review-graph-vscode/README.md`. The extension ships separately (step 6).
Its version always has three numbers, because `vsce` takes no other kind, so it
never copies a four-number version. When the schema did not change, leave its
version alone and add the new CLI version to its row in that table.

Then run the checks:

```bash
uv run pytest tests/ --tb=short -q
uv run ruff check code_review_graph/
uv run mypy code_review_graph/ --ignore-missing-imports --no-strict-optional
uv run --python 3.13 python -m pytest tests/test_packaging.py -m packaging
```

## 3. Promote it

1. Open a PR from `release/vX.Y.Z` into `staging` and merge it once CI is green.
2. Open the promotion PR into `testing` (`gh pr create --base testing --head staging`),
   read what it brings in, and merge it yourself with a merge commit. This starts
   the promotion gate.
3. Read the promotion gate's verdict. Then open the promotion PR into `main`
   (`gh pr create --base main --head testing`) and merge it yourself with a merge
   commit. Wait for the gate to pass first: `publish.yml` refuses a release
   whose code it did not pass.

The `Promote` workflow (Actions tab, "Run workflow") opens either promotion PR
for you. Its text ends with a QA note: write who tried the release, what they
tried, on which system, and what they found, before you merge. Running the
workflow again keeps what you wrote.

No workflow merges any of these. A person reviews and merges each one.

## 4. Tag the merge commit on `main`

Tag the merge commit the promotion made on `main`, with an annotated tag:

```bash
git fetch origin
git switch --detach origin/main
git log -1 --oneline        # check this is the promotion's merge commit
git tag -a vX.Y.Z -m "vX.Y.Z"
git push origin vX.Y.Z
```

## 5. Publish the GitHub release

Make a GitHub release from tag `vX.Y.Z`, targeting `main`, with the
`CHANGELOG.md` notes for this version. Publishing it starts `publish.yml`.
Before it uploads anything, it checks that:

- the tag is on a commit `main` itself pointed at. A commit that only came in
  with a merge, such as the tip of `testing`, does not count;
- the tagged commit is the promotion's merge commit, what it merged (its
  second parent) is a commit `testing` pointed at, and the two hold the same
  files. If `main` had a commit `testing` lacked, the files differ and the
  gate tested something else;
- the tag is the version in `pyproject.toml`: `vX.Y.Z` for `X.Y.Z`;
- the promotion gate passed for that `testing` commit. Only a run of
  `promotion-gate.yml` in this repository, on `testing`, for that commit
  counts, and when there are several, the newest. The whole run must have
  ended as a success;
- `twine check --strict` accepts the wheel and the sdist.

Then it uploads them to PyPI. The job installs its tools from
`.github/requirements-publish.txt`, which holds one exact version and the file
hashes of `build`, `twine`, `hatchling` and all they need. The top of that
file says how to write it again when a version moves.

If a check fails, nothing has been uploaded, and the failed step says which
check it was:

- **The tag is on the wrong commit, or is not the version.** Delete the release
  and the tag, then tag the merge commit on `main` and publish again.
- **The merge commit does not hold the files the gate tested.** Delete the
  release and the tag. Bring the commit `main` has into `testing` through
  `staging`, let the gate run, promote again and tag the new merge commit.
- **No run of the gate, or a failed one.** Leave the tag. Open the promotion
  gate's run for that `testing` commit and re-run it. When it passes, re-run
  the failed `publish.yml` job. If the gate fails for a real reason, the fix
  goes through `staging` as a new version.
- **`twine check` fails.** The fix is a change to the package, so it goes
  through `staging` as a new version.

Delete a tag only while nothing has reached PyPI. PyPI takes each version
once: after an upload, leave the tag where it is and ship the fix as the next
version.

The release page shows only this version's notes, so a link to another
version's heading, such as `#upgrade-notes-1`, leads nowhere there. In the
release text, point it at that heading in `CHANGELOG.md` at the tag instead,
such as
`https://github.com/tirth8205/code-review-graph/blob/vX.Y.Z/CHANGELOG.md#upgrade-notes-1`.
Leave `CHANGELOG.md` as it is.

## 6. Ship the VS Code extension, when needed

Only when step 2 bumped the extension. `publish.yml` does not ship it, and an
older extension cannot read a graph with a newer schema. Package it with
`npm run package` in `code-review-graph-vscode/` and publish it in the same
release. `vsce` 4 needs Node 22 or later.

## 7. Check it

```bash
pip install --upgrade code-review-graph==X.Y.Z
code-review-graph --version
```
