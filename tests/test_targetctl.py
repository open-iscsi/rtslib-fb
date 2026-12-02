"""
Tests of the targetctl command line tool.
"""

import json
import sys
from pathlib import Path

import pytest

from rtslib import FileIOStorageObject, RTSRoot, targetctl


class _Stderr:
    """Writes to whatever sys.stderr is at the time (capsys replaces it)."""

    def write(self, text):
        return sys.stderr.write(text)

    def flush(self):
        sys.stderr.flush()


@pytest.fixture
def run(monkeypatch, capsys):
    """Run targetctl as root with the given arguments; returns (out, err)."""
    monkeypatch.setattr(targetctl.os, "geteuid", lambda: 0)
    # err is bound to sys.stderr at import time, so capsys would not see it
    monkeypatch.setattr(targetctl, "err", _Stderr())

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["targetctl", *args])
        targetctl.main()
        return capsys.readouterr()

    return run


def test_must_be_root(run, monkeypatch, capsys):
    monkeypatch.setattr(targetctl.os, "geteuid", lambda: 1000)
    with pytest.raises(SystemExit) as excinfo:
        run("save")
    assert excinfo.value.code == -1
    assert capsys.readouterr().err == "Must run as root\n"


@pytest.mark.parametrize("args", [(), ("--help",), ("bogus",), ("save", "a", "b")])
def test_usage(run, capsys, args):
    with pytest.raises(SystemExit) as excinfo:
        run(*args)
    assert excinfo.value.code == -1
    err = capsys.readouterr().err
    assert err.startswith("syntax: targetctl save [file_to_save_to]\n")
    assert f"default file is: {targetctl.default_save_file}" in err


@pytest.mark.usefixtures("fileio")
def test_save_default_file(run, save_file):
    run("save")
    saved = json.loads(Path(save_file).read_text())
    assert [so["name"] for so in saved["storage_objects"]] == ["disk1"]


@pytest.mark.usefixtures("fileio")
def test_save_and_restore_file(run, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    run("save", "~/backup.json")
    assert (tmp_path / "backup.json").exists()
    run("clear")
    assert list(RTSRoot().storage_objects) == []
    out, err = run("restore", "~/backup.json")
    assert (out, err) == ("", "")
    assert FileIOStorageObject("disk1").exists


def test_restore_missing_file_message(run, tmp_path, capsys):
    path = tmp_path / "missing.json"
    with pytest.raises(SystemExit) as excinfo:
        run("restore", str(path))
    assert excinfo.value.code == 0
    assert capsys.readouterr().out == f"No saved config file at {path}, ok, exiting\n"


def test_restore_reports_errors(run, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"storage_objects": [{"name": "x", "plugin": "nope"}]}))
    _, err = run("restore", str(path))
    assert err == "'plugin' not defined or invalid in storageobject x, skipped\n"


def test_clear(run, fileio):
    run("clear")
    assert not fileio.exists
