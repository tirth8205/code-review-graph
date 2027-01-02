# Contributing to code-review-graph

## Development Setup

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
uv sync --extra dev                  # requires uv
uv run pytest tests/ --tb=short -q   # check the setup
```

`uv sync` uses the newest Python it finds. CI tests 3.11 to 3.13, so add
`--python 3.13` to `uv sync` to match it.

You can run `install` inside this checkout: the root `.gitignore` lists what
each platform writes here. Claude Code, CodeBuddy, Antigravity and Gemini CLI
also change the tracked `CLAUDE.md`, `GEMINI.md` or `.mcp.json`; do not commit
those changes by accident.

## Running Tests

```bash
uv run pytest tests/ --tb=short -q                                                    # all tests
uv run pytest tests/ -n auto --dist loadfile -q                                       # all tests on every CPU, each file on one worker
uv run pytest --cov=code_review_graph --cov-report=term-missing --cov-fail-under=89   # with the CI coverage gate
uv run pytest tests/test_parser.py -v                                                 # one file
```

CI runs the suite on Python 3.11, 3.12 and 3.13 and fails below 89% line coverage, child processes included. The 3.13 run also has the `enrichment` and `communities` extras.

Your shell cannot change a result: before any test runs, `tests/conftest.py` clears API keys and every `CRG_` setting except the test switches it lists. A test that takes over five minutes is stopped (longer for the suites that build a whole repository), and an expected failure that passes turns the run red.

### Suites the ordinary run leaves out

These are slow or need more tools, so they skip unless you ask for them by name. CI runs all of them on a pull request except `corpus`, which the promotion gate runs.

| Command | What it checks | CI job |
| ------- | -------------- | ------ |
| `uv run pytest -m cli_surface -n 4 --dist loadfile -q` | Every command, flag and setting of the command line | `opt-in-suites` |
| `uv run pytest -m platform_lifecycle -q` | Install, reinstall and uninstall for every platform | `opt-in-suites` |
| `uv run --with xmlschema --with matplotlib python -m pytest -m exports -q` | Every export format | `opt-in-suites` |
| `uv run pytest -m surface -q` | Every MCP tool and prompt through a real client | `opt-in-suites` |
| `uv run pytest -m action_e2e -q` | The steps of the GitHub Action | `opt-in-suites` |
| `uv run pytest -m concurrency -q` | Locks, interrupted builds, the daemon and the watcher | `opt-in-suites` |
| `CRG_UPGRADE_TEST=1 uv run pytest -m upgrade -q -rxX` | Graphs built by released versions (needs network) | `release-checks` |
| `uv run pytest tests/test_packaging.py -m packaging -q` | The wheel and the sdist in a clean install (needs network) | `release-checks` |
| `uv run pytest -m determinism -q -rxX` | The same source gives the same graph | `release-checks` |
| `uv run pytest -m e2e -q` | The real MCP server over stdio | `e2e` |
| `uv run pytest -m browser -q` | The graph page in a real browser (needs the `browser-test` extra and `uv run python -m playwright install chromium`) | `viz-browser` |
| `uv run pytest -m corpus -q` | Eight pinned outside repositories (clones them) | promotion gate |

`tests/test_every_opt_in_suite_runs_in_ci.py` fails if a marker in `pyproject.toml` has no job. The extension has its own tests: `npm ci && npm test` in `code-review-graph-vscode/`.

`tests/test_parser_grammar_contract.py` checks every built-in class, function, import,
and call dispatch name against its bundled Tree-sitter grammar. When updating a grammar
or adding dispatch entries, use the grammar's actual named node types. This contract
checks configured dispatch names; language fixtures still verify extraction behaviour.

If your parser change makes the same source store different nodes or edges (a new kind,
a respelled qualified name, other line spans), add one to `PARSER_EPOCH` in
`code_review_graph/parser_epoch.py` in the same pull request. The next `update` on every
existing graph then parses each file again once, so old and new rows do not mix.

## Linting and Type Checking

```bash
uv run ruff check code_review_graph/ tests/ scripts/
uv run mypy code_review_graph/ --ignore-missing-imports --no-strict-optional
```

CI also runs `bandit -r code_review_graph/ -c pyproject.toml` and checks that `LATEST_VERSION` in `code_review_graph/migrations.py` equals `SUPPORTED_SCHEMA_VERSION` in the VS Code extension.

The `minimum-dependencies` job installs every direct dependency at the lowest version `pyproject.toml` allows, from `.github/requirements-minimum.txt`, and runs the tests on each supported Python. If you add a dependency or change its lower bound, change that file too, then run the command at the top of `.github/constraints-minimum.txt`, which holds everything else still for that job. `tests/test_dependency_floors.py` fails if the three disagree.

## What CI Checks on a Pull Request

Every job but `minimum-dependencies` (see above) installs the versions in `uv.lock`, so a new release of a dependency cannot turn your pull request red. If you change dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock` too; `lint` fails if the two disagree.

`ci-result` waits for every job that must pass and is red if one of them failed or was cancelled. The browser tests and the Windows leg of `e2e` only report. A new job needs a time limit and a place under `ci-result`; `tests/test_ci_result_covers_every_job.py` fails otherwise.

Two jobs look only at what a pull request into `staging` changes:

- `changed-lines` fails when the tests run under 85% of the changed package lines **and** miss more than ten of them. The job summary lists each missed line. It also fails if the coverage report leaves a changed file out.
- `test-proof` runs the changed test files three times in random order (once if more than 15 changed) and fails if any run does. The job summary counts the tests that skipped, as this shows nothing about them. It prints each seed, so you can repeat one: `uv run --with pytest-randomly python scripts/test_proof.py order --base "$(git merge-base origin/staging HEAD)" --seed N`. Then it runs them on the code from before your change and lists each file where nothing failed. That part only reports, but for a bug fix such a file does not show the bug.

## Standards

What every change is held to:

1. A pull request does one thing, and names the rule it protects.
2. A bug fix brings a test that fails without the fix.
3. A test asserts the exact answer. `>= 0`, "is a list" and "at least one" do not count when the data is fixed.
4. A test does not depend on the machine, on another test or on a fixed time limit. To test speed, compare two input sizes.
5. An expected failure names its bug and is strict, so the marker goes when the bug does.
6. Every suite and every optional extra runs in a named job. Nothing skips unseen.
7. Coverage never drops below 89%. When the real figure is two points higher, raise the floor.
8. Code that refuses unsafe input (hosts, repository roots, worktrees, locks) has a test for each refusal.
9. No input file may hang or crash a build.
10. The same source gives the same graph, and `update` gives the same graph as a fresh `build`.
11. Every tool, command, export and platform a user can reach has a test of what it returns on a real graph.
12. Generated files are never edited by hand. Change the source and run the script that writes them.
13. Every job and every test has a time limit, and every job works with a fork's read-only token. No job that runs a pull request's code gets a secret or write access.
14. Actions are pinned to a full commit, with the version after it. The weekly dependency pull requests keep them fresh.

### Review comments

Each review comment starts with one of these, so you know what it asks of you:

- **Blocking:** must be fixed before the merge.
- **Should fix:** fix it, or say why not.
- **Optional:** your choice.

Answer every thread with a commit or a reason before the merge. A pull request that combines several others lists every commit added while combining them, and those commits get a review of their own.

## Code Style

- Line length: 100 characters.
- Target: Python 3.11+.
- Linter: ruff with rules E, F, I, N, W. Imports are sorted by ruff.
- SQL: parameterised queries (`?` placeholders) only.

## Making Changes

1. Fork the repository and create a branch from `staging`: `git checkout -b feature/your-feature origin/staging`.
2. Make the change and add tests for new behaviour.
3. Run the tests, ruff and mypy as above.
4. Update docs where behaviour changed (README, `docs/`, docstrings). README.md has four translations: README.zh-CN.md, README.ja-JP.md, README.ko-KR.md and README.hi-IN.md. If you add or remove a heading, change a code block or a link, or add or remove a table row in README.md, make the same change in all four. `tests/test_readme_parity.py` checks this. README.md is the front page: keep it short, show figures inline, put detail in `docs/` and link to it. Add a bullet under `## [Unreleased]` in `CHANGELOG.md` for anything a user will notice, in user terms, not function names. Changes only contributors see (tests, CI, internal names) go under `### Internal`.
5. Open a pull request against `staging` (the default branch, so GitHub picks it for you). The template asks for the linked issue, what changed and why, the commands you ran, and whether an AI tool helped.

## Branching and promotion

The repository keeps three long-lived branches. Code moves in one direction only:

```
feature branch --PR--> staging --PR--> testing --PR--> main --tag--> PyPI
```

| Branch    | Purpose                                                        | Who merges into it                      |
| --------- | -------------------------------------------------------------- | --------------------------------------- |
| `staging` | Default branch. Every feature and fix PR lands here first.     | Maintainers, once CI is green.          |
| `testing` | Candidate for the next release. Gets a longer soak and manual QA. | Maintainer only, by hand, via a promotion PR from `staging`. |
| `main`    | Released code. Nothing reaches `main` without passing QA on `testing`. | Maintainer only, by hand, via a promotion PR from `testing`. |

Rules that apply to all three branches (enforced by repository rulesets):

- Changes arrive only through a pull request. Direct pushes, force-pushes and branch
  deletion are blocked for everyone, admins included.
- The same status checks must pass on every PR (see
  [What CI Checks on a Pull Request](#what-ci-checks-on-a-pull-request)): `lint`, `type-check`, `security`,
  `schema-sync`, and `test` on Python 3.11 through 3.13. Feature PRs into `staging`
  must also be up to date with `staging` before merging; promotion PRs are exempt from
  the up-to-date rule because a merge-commit promotion always leaves the target one
  commit ahead of its source.
- On `staging` only, a repository admin may merge a pull request past these rules,
  never push past them. On `testing` and `main` nobody can.

**Feature PRs** target `staging`. Squash-merging is fine for a single-author PR; use a
merge commit when a PR has several authors so nobody loses attribution. Rebase-merge is
also allowed on `staging`.

**Promotion PRs** move everything on `staging` to `testing`, and later everything on
`testing` to `main`. They are always merged with a **merge commit**, never squashed, so
every contributor stays the author of their commits; the `testing` and `main` rulesets
allow no other merge method. Opening a promotion PR re-queues every required check on a
commit that already had them green from the push run, so the PR sits blocked for a
quarter of an hour or so before it can be merged. That is normal.

**No promotion is automatic.** Green checks are necessary but not sufficient: a person
reviews and merges every promotion, and no workflow may merge a pull request.
`tests/test_promotion_is_manual.py` fails if one tries.

**The QA note.** Every promotion PR carries a short note written by the person who merges
it: who tried what, on which system, and what they saw. For example: "macOS, Python
3.13: built two repositories and asked for a review in Claude Code; no problem."

**Promotion to `testing`.** Open it with `gh pr create --base testing --head staging`, read
what it brings in, wait for the required checks, and merge it yourself with a merge commit.
The `Promote` workflow in the Actions tab can open the PR instead, but it needs Settings →
Actions → General → Workflow permissions → **Allow GitHub Actions to create and approve pull
requests**, which is off here on purpose. Merging into `testing` starts the promotion gate.

**Promotion to `main` is never automatic.** Open it by hand with
`gh pr create --base main --head testing` (the `Promote` workflow, `testing -> main`, needs
the same setting as above), read the promotion gate's verdict first, and merge it
yourself. That is the maintainer's sign-off: CI green is necessary but not sufficient.

**Hotfixes** for a released version follow the same path. If a fix is urgent, open the PR
against `staging` and promote twice in a row; do not open PRs against `main`.

### The promotion gate

Every time something lands on `testing`, `.github/workflows/promotion-gate.yml` tests the
merged state, which no single pull request did. It also runs on demand from the Actions
tab. It never runs on a pull request, but the `release-checks` job there runs its first
three checks, so a broken upgrade or wheel shows before the merge.

It runs seven checks:

| Check | What it does | If it fails |
| ----- | ------------- | ----------- |
| `upgrade-path` | Installs the last three PyPI releases, builds a real graph with each, then opens and updates that graph with the current code. | Blocks |
| `packaging`    | Builds the wheel and the sdist, installs each into a clean environment with the checkout out of reach, and drives the installed program. | Blocks |
| `determinism`  | Rebuilds one corpus nine times, serial and parallel, thread and process, under two hash seeds, and compares every table. | Blocks |
| `suite`        | The ordinary test suite with its coverage floor, on Python 3.11, 3.12 and 3.13. | Blocks |
| `e2e`          | Drives the real MCP server over stdio on Linux, macOS and Windows. | Blocks on Linux and macOS, reports on Windows |
| `corpus`       | Clones eight pinned third-party repositories, builds a graph over each, and compares twelve measured properties against recorded baselines. | Reports |
| `browser`      | Renders the generated visualization page in headless Chromium. | Reports |

**Blocks** means: do not promote `testing` to `main` until it is green or the maintainer
has decided in writing why it does not matter. **Reports** means the failure is recorded
and shown but does not hold a release.

The split is not about how important a check is, it is about whether a failure is
evidence about our code:

- `upgrade-path` blocks because it is the only check that proves a database a user
  already has survives the upgrade. A migration that corrupts it cannot be undone by a
  later patch release.
- `packaging` blocks because a wheel missing a data file is broken for every user at once
  and needs another release to fix. It installs from PyPI, which every other job here
  already does, so it adds no new way to fail.
- `determinism` blocks because it needs no network and no third-party checkout: a
  failure is a real difference, never an outage.
- `suite` blocks because it is the same suite the pull-request CI already requires,
  re-run against the merged state of `testing`, which no single pull request tested.
- `e2e` blocks on Linux and macOS because the stdio MCP interface is what every editor
  integration speaks. The Windows leg reports, because process spawning and file-handle
  timing on the Windows runner is the flakiest surface in this repository and a runner
  hiccup must not hold a release.
- `corpus` reports because it clones eight repositories that belong to other people. A
  rate limit, an outage or an upstream force-push fails it for a reason that has nothing
  to do with this code, and a failed clone must not stop a release. A property that moved
  is still a real regression: read the numbers and decide.
- `browser` reports because it downloads a Chromium build at run time, and a page that
  fails to render damages nobody's data.

Reporting is not the same as ignoring. Every check is wrapped by
`scripts/promotion_gate.py`, which fails it when its test module is not in the checkout,
when the run collected almost nothing, or when the tests were skipped instead of
run, including a `browser` run that skipped because Playwright was missing. A check that
quietly tested nothing is recorded as a failure, not as a pass.

The result is posted twice: to the run's job summary, and as one comment on the open
issue labelled `promotion-gate` (the workflow opens that issue the first time it needs
it). The report names every check, whether it passed, and for a failure the exact
assertion that moved: for example the property, its baseline and the measured delta.

The gate opens no pull request and merges nothing. Promotion to `main` stays the
maintainer's decision. Its jobs install the versions in `uv.lock`, and its `suite` keeps
the coverage floor of the pull request job. `publish.yml` asks for the gate's run for the
commit that was promoted, and uploads nothing to PyPI unless that run passed.

### The nightly and weekly runs

Three workflows run on a schedule, in this repository only, never on a fork and never
on a pull request. None of them blocks a merge.

- `.github/workflows/nightly.yml`, each night on `staging`: the suite on the newest
  release of every package (Python 3.13 and 3.14); the suite three times in random order,
  after which `scripts/flaky_report.py` lists the tests whose answer changed; the whole
  suite on macOS and Windows; the pinned outside repositories; `pip-audit` and
  `npm audit`; and a build of the `Dockerfile`. Its last job keeps the issue titled
  "Nightly run on staging" up to date and adds a comment only when the result changes.
  It takes only the issue the workflow itself opened, and a run started by hand on
  another branch leaves the issue alone.

  `.github/pip-audit-ignore.txt` lists the known holes `pip-audit` leaves out. Each line
  has the advisory's id, the day to look again and the reason. Add a line only after you
  have read the advisory; from the day to look again the nightly reports the hole again.
- `.github/workflows/mutation.yml`, each week: changes the code that refuses unsafe input
  in small ways and lists the changes its tests did not catch. It runs only for a module
  that changed that week, itself or its tests, and never fails for a survivor.
- `.github/workflows/eval.yml`, each week: the two smallest benchmarks. It goes red when
  the eval command fails.

`tests/test_workflow_rules.py` holds the rules for every workflow: each action is pinned
to a full commit SHA, each job has a time limit, no job that runs a pull request's
code has write access or a secret, and every job of a scheduled workflow runs in this
repository only.

To run any of these by hand, see
[Suites the ordinary run leaves out](#suites-the-ordinary-run-leaves-out).

**Releases** are cut from `main` only: move the `[Unreleased]` notes in `CHANGELOG.md`
under the new version, update `docs/FEATURES.md`, bump the version, tag `vX.Y.Z`, publish
a GitHub release, and the `publish` workflow uploads to PyPI. When
`SUPPORTED_SCHEMA_VERSION` in the VS Code extension changes, publish the extension in the
same release and add its row to the Versions table in `code-review-graph-vscode/README.md`:
the `publish` workflow does not ship it, and an older extension cannot read the new graph.
Nothing is ever released from `staging` or `testing`. The full steps, and the
rhythm for patch releases, are in [docs/RELEASING.md](docs/RELEASING.md).

**Archived branches.** Old branches are not deleted outright. A branch that carried work
not on `main` is kept as a tag under `archive/<branch-name>` (list them with
`git tag -l 'archive/*'`), and local review copies live under the hidden namespace
`refs/archive/local/*` (fetch them with `git fetch origin 'refs/archive/*:refs/archive/*'`).
Nothing anyone contributed has been removed from history.

## Project Structure

The module list is in the Architecture section of `CLAUDE.md`. In outline:

```
code_review_graph/         # core package: parser, graph store, incremental update, MCP server, CLI
  tools/                   # MCP tool implementations
  eval/                    # benchmark runner
tests/                     # pytest suite
  fixtures/                # sample files per language
code-review-graph-vscode/  # VS Code extension (separate package)
docs/                      # user documentation
skills/                    # shipped agent skills, bundled into the wheel
```

The text of `skills/build-graph`, `skills/review-delta` and `skills/review-pr` lives in `DOCUMENTARY_SKILLS` in `code_review_graph/skills.py`. Edit it there, then run `uv run python scripts/generate_documentary_skills.py`; a test fails if the files drift. The other four (`debug-issue`, `explore-codebase`, `refactor-safely`, `review-changes`) come from `_SKILLS` in the same file, which `install` writes out; change the text there and in `skills/<name>/SKILL.md` together, as `tests/test_skill_template_schema_sync.py` checks that they match byte for byte.

## Adding Language Support

If you only need a language for your own repository, you may not need to change this project: add a `.code-review-graph/languages.toml` that maps extensions and node types to any grammar in tree-sitter-language-pack (see [docs/CUSTOM_LANGUAGES.md](docs/CUSTOM_LANGUAGES.md)). To add built-in support:

1. Add the extension mapping to `EXTENSION_TO_LANGUAGE` in `parser.py`.
2. Add the tree-sitter node types to `_CLASS_TYPES`, `_FUNCTION_TYPES`, `_IMPORT_TYPES` and `_CALL_TYPES`.
3. Add a sample file in `tests/fixtures/`.
4. Add parsing tests in `tests/test_multilang.py`.

Robot Framework is a built-in structural fallback rather than a Tree-sitter
grammar. Its `.robot` and `.resource` files are handled in `parser.py`, where
tests, user keywords, keyword calls, and `Resource`/`Library`/`Variables`
settings are extracted. Changes to this support should include focused tests
for both extensions in `tests/test_parser.py`.

## Adding a Platform Target

Every supported AI tool is permanent maintenance surface: its config path, schema, install merge, uninstall and tests have to keep working on every release. Some existing targets were merged without evidence that they worked in a released client, and those are the ones that break. New targets are held to the bar below.

Start with a platform request issue (https://github.com/tirth8205/code-review-graph/issues/new/choose) so the client can be discussed before anyone writes code. A pull request that adds a platform will not be reviewed until it includes all of the following.

1. A link to the platform's official MCP configuration documentation. Blog posts, forum replies and screenshots of a settings dialog are not enough.
2. The exact config file path and the exact schema of a server entry: which top-level key holds the servers, whether that value is an object or an array, and whether a `type` field is required.
3. The entry added through the existing `PLATFORMS` table in `code_review_graph/skills.py`, plus `_PLATFORM_CHOICES` in `code_review_graph/cli.py`. Use the fields already there: `name`, `config_path`, `key`, `detect`, `format`, `needs_type`, and where needed `config_paths`, `legacy_keys`, `server_type`, `entry_fields`. If the client needs something the table cannot express, say so in the pull request and explain why, rather than adding a separate code path beside it.
4. Preservation of unrelated user settings. Install must merge only the `code-review-graph` server entry and leave every other server, key and top-level setting intact. If the file cannot be parsed, install must skip it rather than rewrite it.
5. A byte-idempotent reinstall. Running install twice must leave the config file and any generated instruction file byte for byte identical.
6. A working uninstall in `code_review_graph/uninstall.py` that removes only what install added, including any legacy keys, and leaves the rest of the file untouched.
7. Lifecycle tests matching the existing ones: an install, reinstall and uninstall test in `tests/test_cli_install.py` shaped like `test_copilot_cli_install_reinstall_uninstall_lifecycle`, and a passing run of the all-platforms sweep in `tests/test_uninstall.py` (`test_uninstall_removes_mcp_entry_for_every_current_platform_spec`), which covers every new entry automatically. Also add the platform to `EXPECTATIONS` in `tests/test_platform_lifecycle.py` (and raise the platform count there), add its key to the `--platform` list in README.md and its translations, and list every file it writes inside the repository in the root `.gitignore`; `tests/test_platform_lifecycle.py -m platform_lifecycle` and `tests/test_install_outputs_are_ignored.py` fail otherwise.
8. Evidence from a real released client: a screenshot or transcript of a session in that client where a code-review-graph tool is invoked and returns a result. A rendered image of text, a mockup or a description of what should happen is not evidence.

If no maintainer can install and run the client, the request may be declined or left open until someone who uses it is willing to own it and respond when it breaks. An existing target may also be removed if it breaks and nobody steps up to fix it.

## Reporting Issues

- Open an issue through the issue forms: https://github.com/tirth8205/code-review-graph/issues/new/choose (bug report, feature request or platform request; blank issues are disabled).
- For questions and ideas, use GitHub Discussions: https://github.com/tirth8205/code-review-graph/discussions
- Include your Python version, OS, steps to reproduce and the error output.

## License

By contributing, you agree that your contributions are licensed under the MIT License.
