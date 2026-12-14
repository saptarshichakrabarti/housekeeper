"""End-to-end CLI tests: command dispatch, exit codes, and user-facing error handling."""

import csv
import json

from housekeeper.cli import main


def _ws(tmp_path):
    return ["--workspace", str(tmp_path / "ws")]


def test_standard_install_browser_launch_without_desktop(tmp_path, monkeypatch):
    import sys
    import tomllib
    from pathlib import Path

    import uvicorn
    from fastapi.testclient import TestClient

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    packages = {spec.split(">=")[0] for spec in project["dependencies"]}
    assert {"fastapi", "uvicorn", "python-multipart"} <= packages
    assert "pywebview" not in packages
    monkeypatch.setitem(sys.modules, "webview", None)
    launched = []

    def serve(app, host, **kwargs):
        with TestClient(app, base_url=f"http://{host}") as client:
            assert client.get("/").status_code == 200
            assert client.get("/", headers={"Host": "other.example"}).status_code == 403
            assert client.get("/api/csrf", headers={"Origin": "https://other.example"}).status_code == 403
            assert "/control/duplicates" in client.get("/fragments/control").text
            assert client.get("/basket").status_code == 200
            launched.append(host)

    monkeypatch.setattr(uvicorn, "run", serve)
    assert main([*_ws(tmp_path), "gui", "--no-open-browser"]) == 0
    assert launched == ["127.0.0.1"]


def test_app_is_not_a_second_browser_launcher():
    import pytest

    from housekeeper.cli import build_parser

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["app"])
    assert exc.value.code == 2


def _source(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.bin").write_bytes(b"duplicated")
    (root / "b.bin").write_bytes(b"duplicated")
    (root / "unique.txt").write_text("only one of me", encoding="utf-8")
    return root


def test_review_ready_cli_and_status(tmp_path, capsys):
    ws = _ws(tmp_path)
    assert main([*ws, "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "no_workspace"
    assert not (tmp_path / "ws").exists()
    root = _source(tmp_path)
    assert main([*ws, "duplicates", str(root), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["groups"] == 1
    assert main([*ws, "status", "--source", str(result["source_root_id"]), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["latest_snapshot"]["id"] == result["scan_run_id"]
    assert status["action"]["code"] == "review_duplicates"
    assert len(list(root.iterdir())) == 3


def test_discovery_help_preserves_full_reference(capsys):
    from housekeeper.cli import build_parser

    help_text = build_parser().format_help()
    assert "duplicates" in help_text and "benchmark" not in help_text
    assert main(["--help-all"]) == 0
    assert "benchmark" in capsys.readouterr().out
    assert build_parser().parse_args(["scan", "src"]).command == "scan"


def test_full_read_only_workflow(tmp_path, capsys):
    ws = _ws(tmp_path)
    root = _source(tmp_path)
    assert main([*ws, "init-workspace"]) == 0
    assert main([*ws, "scan", str(root)]) == 0
    assert main([*ws, "analyse", "all"]) == 0
    assert main([*ws, "classify"]) == 0
    assert main([*ws, "report", "all"]) == 0
    assert main([*ws, "stats"]) == 0
    assert main([*ws, "scan-status"]) == 0
    output = capsys.readouterr().out
    assert "entry_type" in output  # stats rendered as a readable table, not a Row repr
    assert "sqlite3.Row" not in output


def test_export_validate_and_move_dry_run(tmp_path):
    ws = _ws(tmp_path)
    root = _source(tmp_path)
    main([*ws, "scan", str(root)])
    main([*ws, "analyse", "exact-duplicates"])
    main([*ws, "classify"])
    manifest = tmp_path / "review.csv"
    assert main([*ws, "export-review", "--output", str(manifest)]) == 0
    # Approve the review-safe rows (simulating a human editing the manifest).
    rows = list(csv.DictReader(manifest.open(encoding="utf-8")))
    for row in rows:
        row["approved"] = "true"
    with manifest.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    assert main([*ws, "validate-manifest", str(manifest)]) == 0
    review_root = tmp_path / "review"
    assert main([*ws, "move-to-review", str(manifest), str(review_root), "--dry-run"]) == 0
    # A dry run never moves anything.
    assert (root / "a.bin").exists() and (root / "b.bin").exists()


def test_expected_error_returns_exit_code_not_traceback(tmp_path, capsys):
    ws = _ws(tmp_path)
    main([*ws, "init-workspace"])
    rc = main([*ws, "validate-manifest", str(tmp_path / "does-not-exist.csv")])
    assert rc == 1
    err = capsys.readouterr().err
    assert err.startswith("error:")


def test_non_loopback_dashboard_refused(tmp_path):
    ws = _ws(tmp_path)
    main([*ws, "init-workspace"])
    try:
        main([*ws, "dashboard", "--host", "0.0.0.0"])
    except SystemExit as exc:
        assert "non-loopback" in str(exc.code)
    else:  # pragma: no cover - must not silently bind
        raise AssertionError("dashboard should refuse a non-loopback host")


def test_diff_reports_changes(tmp_path):
    ws = _ws(tmp_path)
    root = _source(tmp_path)
    main([*ws, "scan", str(root)])
    (root / "c.bin").write_bytes(b"new file")
    main([*ws, "scan", str(root)])
    scans = ["--workspace", str(tmp_path / "ws")]
    assert main([*scans, "diff", "1", "2"]) == 0


def test_analyse_all_runs_advanced_analysers(tmp_path):
    from housekeeper.config import load_config
    from housekeeper.database import Database

    ws = _ws(tmp_path)
    root = _source(tmp_path)
    main([*ws, "scan", str(root)])
    assert main([*ws, "analyse", "all"]) == 0
    assert main([*ws, "classify"]) == 0
    db = Database(load_config(workspace_override=tmp_path / "ws").database_path)
    # analyse all + classify populate the advanced tables.
    assert db.fetch_one("SELECT COUNT(*) n FROM collection_clusters")["n"] >= 1
    assert db.fetch_one("SELECT COUNT(*) n FROM record_series_assignments")["n"] >= 1
    assert db.fetch_one("SELECT COUNT(*) n FROM review_priority")["n"] >= 1
    assert db.fetch_one("SELECT COUNT(*) n FROM entry_lifecycle")["n"] >= 1


def test_collections_retention_and_known_cli(tmp_path):
    ws = _ws(tmp_path)
    root = _source(tmp_path)
    main([*ws, "scan", str(root)])
    main([*ws, "analyse", "record-series"])
    assert main([*ws, "collections", "retention"]) == 0
    assert main([*ws, "known", "assert", "KNOWN_INSTALLER", "PATH_PATTERN", "setup"]) == 0
    assert main([*ws, "known", "list"]) == 0
