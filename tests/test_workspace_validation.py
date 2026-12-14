from housekeeper import workspace as dw


def test_cli_command_passes_workspace_explicitly(tmp_path):
    ws = tmp_path / "with space"
    cmd = dw.cli_command(ws)
    assert "--workspace" in cmd and "'" in cmd and cmd.endswith(" gui")


# --- validation -------------------------------------------------------------------------------


def test_workspace_inside_source_rejected(tmp_path):
    src = tmp_path / "src"
    (src / "ws").mkdir(parents=True)
    result = dw.check_workspace(src / "ws", [src])
    assert not result.ok and "inside scanned source" in result.errors[0]


def test_source_inside_workspace_rejected(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    assert not dw.check_workspace(ws, [ws / "src"]).ok


def test_same_device_source_warns(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "ws").mkdir()
    result = dw.check_workspace(tmp_path / "ws", [tmp_path / "src"])
    assert result.ok and any("device" in w for w in result.warnings)


def test_file_path_and_missing_read_only_rejected(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    assert not dw.check_workspace(f).ok
    assert not dw.check_workspace(tmp_path / "nope", read_only=True).ok


def test_new_workspace_under_existing_parent_ok(tmp_path):
    result = dw.check_workspace(tmp_path / "a" / "b")
    assert result.ok
    assert not (tmp_path / "a").exists()  # validation never creates
