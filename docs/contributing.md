# Contributing and synthetic fixture

Install the development environment:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
```

Run the checks from the repository root: `pytest`, `ruff check .` and `mypy src` (or `make check`
for all three). Tests must use isolated temporary directories and synthetic files. Never run move,
restore or purge against a real workspace.

Run `python scripts/browser_smoke.py` to exercise the installed browser workflow with synthetic
files. It starts a local server, scans two files, and checks the review link and storage pages.

## Synthetic fixture walkthrough

Generate a throwaway tree and run the full read-only pipeline plus a staged move against it:

```bash
housekeeper --workspace /tmp/hk-fixture-ws init-workspace
python scripts/create_test_fixture.py --output /tmp/housekeeper-fixture --clean
housekeeper --workspace /tmp/hk-fixture-ws scan /tmp/housekeeper-fixture
housekeeper --workspace /tmp/hk-fixture-ws analyse exact-duplicates
housekeeper --workspace /tmp/hk-fixture-ws classify
housekeeper --workspace /tmp/hk-fixture-ws report all
housekeeper --workspace /tmp/hk-fixture-ws export-review --output /tmp/hk-fixture-ws/manifests/review_candidates.csv
housekeeper --workspace /tmp/hk-fixture-ws validate-manifest /tmp/hk-fixture-ws/manifests/review_candidates.csv
housekeeper --workspace /tmp/hk-fixture-ws move-to-review /tmp/hk-fixture-ws/manifests/review_candidates.csv /tmp/drive-review --dry-run
```

Only run `move-to-review ... --yes` after setting `approved` to `true` on rows of the synthetic
manifest, and keep the review root outside the fixture tree.

See [headless.md](headless.md) for command details and [architecture](architecture.md) and
[threat model](threat_model.md) before changing file-handling code.
