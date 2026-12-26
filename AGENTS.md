# Working rules for this repo

These rules apply to every contributor, human or agent.

## Before changing code
- Read this file and the README first.
- Keep the pipeline usable with only a company name: no CRM, HubSpot, or API-key dependencies.

## Branches and commits
- Branch from `main`. Name branches after the commit type: `feat/<scope>-<short-thing>`, `fix/<scope>-<short-thing>`, `chore/<scope>-<short-thing>`.
- Use Conventional Commits: `<type>(<scope>): <subject>`, e.g. `fix(discovery): sum duplicate ECHO chemical totals`.
- Never add `Co-Authored-By`, `Signed-off-by`, or "Generated with…" trailers to commits or PR descriptions.

## Pull requests
- One concern per PR. Aim for under ~400 changed lines and 15 files; split anything bigger.
- Use the PR template sections: `## What`, `## Why / root cause`, `## Tests`, `## Links`.
- Open PRs for review. Never merge, force-push to `main`, or change repository settings without the maintainer's explicit OK.

## Checks (run locally before opening a PR)
```bash
pip install -e ".[dev]"
pytest -q                      # offline; add --live for the live EPA smoke test
ruff check src tests
ruff format --check src tests
mypy src
```
- Add or update tests next to the code for every behavior change, and say in the PR what ran.
- Tests must stay offline by default; live EPA calls belong behind `@pytest.mark.live`.
