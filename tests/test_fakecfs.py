"""
Tests of the configfs emulation itself, so the safety net cannot silently
stop catching mistakes.
"""

import errno

import pytest


def raises_errno(code):
    """pytest.raises() for an OSError with the given errno."""
    return pytest.raises(OSError, match=rf"^\[Errno {code}\] ")


def test_root_tree_exists(cfs):
    assert cfs.root.is_dir()
    assert (cfs.root / "core").is_dir()
    assert cfs.read("dbroot").strip() == str(cfs.default_dbroot)


def test_mkdir_populates_device(cfs):
    cfs.path("core", "fileio_0").mkdir()
    cfs.path("core", "fileio_0", "d").mkdir()
    dev = cfs.path("core", "fileio_0", "d")
    for name in (
        "info",
        "control",
        "enable",
        "udev_path",
        "attrib/block_size",
        "wwn/vpd_unit_serial",
        "pr/res_aptpl_metadata",
        "alua/default_tg_pt_gp/tg_pt_gp_id",
    ):
        assert (dev / name).exists(), name


@pytest.mark.parametrize(
    "parts",
    [
        ("core", "nosuchplugin_0"),
        ("core", "fileio"),
        ("iscsi", "iqn.2003-01.x:y", "tpg1"),
    ],
)
def test_mkdir_invalid_names(cfs, parts):
    for i in range(1, len(parts)):
        if not cfs.path(*parts[:i]).exists():
            cfs.path(*parts[:i]).mkdir()
    with raises_errno(errno.EINVAL):
        cfs.path(*parts).mkdir()


def test_mkdir_in_default_group_is_refused(cfs):
    cfs.path("core", "fileio_0").mkdir()
    cfs.path("core", "fileio_0", "d").mkdir()
    with pytest.raises(PermissionError):
        cfs.path("core", "fileio_0", "d", "attrib", "x").mkdir()


def test_fabric_needs_module(cfs):
    cfs.loaded.discard("iscsi_target_mod")
    with raises_errno(errno.ENODEV):
        cfs.path("iscsi").mkdir()


def test_rmdir_with_only_defaults_succeeds(cfs):
    cfs.path("iscsi").mkdir()
    cfs.path("iscsi", "iqn.2003-01.x:y").mkdir()
    tpg = cfs.path("iscsi", "iqn.2003-01.x:y", "tpgt_1")
    tpg.mkdir()
    tpg.rmdir()
    assert not tpg.exists()


def test_rmdir_with_user_group_inside_default_group(cfs):
    cfs.path("iscsi").mkdir()
    cfs.path("iscsi", "iqn.2003-01.x:y").mkdir()
    tpg = cfs.path("iscsi", "iqn.2003-01.x:y", "tpgt_1")
    tpg.mkdir()
    (tpg / "np" / "0.0.0.0:3260").mkdir()
    with raises_errno(errno.ENOTEMPTY):
        tpg.rmdir()


def test_rmdir_default_group_is_refused(cfs):
    cfs.path("iscsi").mkdir()
    with pytest.raises(PermissionError):
        cfs.path("iscsi", "discovery_auth").rmdir()


def _enabled_fileio(cfs, backing_file, name="d"):
    cfs.path("core", "fileio_0").mkdir()
    dev = cfs.path("core", "fileio_0", name)
    dev.mkdir()
    (dev / "control").write_text(f"fd_dev_name={backing_file},fd_dev_size=4096")
    (dev / "enable").write_text("1")
    return dev


def _lun_dir(cfs):
    cfs.path("iscsi").mkdir()
    cfs.path("iscsi", "iqn.2003-01.x:y").mkdir()
    cfs.path("iscsi", "iqn.2003-01.x:y", "tpgt_1").mkdir()
    lun = cfs.path("iscsi", "iqn.2003-01.x:y", "tpgt_1", "lun", "lun_0")
    lun.mkdir()
    return lun


def test_symlink_and_rmdir_rules(cfs, backing_file):
    dev = _enabled_fileio(cfs, backing_file)
    lun = _lun_dir(cfs)
    (lun / "link").symlink_to(dev)
    assert "Status: ACTIVATED" in (dev / "info").read_text()

    # The device is the target of a link
    with raises_errno(errno.EBUSY):
        dev.rmdir()
    # The LUN still holds a link
    with raises_errno(errno.ENOTEMPTY):
        lun.rmdir()

    (lun / "link").unlink()
    assert "Status: DEACTIVATED" in (dev / "info").read_text()
    lun.rmdir()
    dev.rmdir()


def test_link_to_unconfigured_device(cfs):
    cfs.path("core", "fileio_0").mkdir()
    dev = cfs.path("core", "fileio_0", "d")
    dev.mkdir()
    lun = _lun_dir(cfs)
    with raises_errno(errno.ENODEV):
        (lun / "link").symlink_to(dev)


def test_files_cannot_be_created(cfs):
    with pytest.raises(PermissionError):
        (cfs.root / "newfile").write_text("x")


def test_read_only_and_write_only(cfs):
    cfs.path("core", "fileio_0").mkdir()
    dev = cfs.path("core", "fileio_0", "d")
    dev.mkdir()
    with pytest.raises(PermissionError):
        (dev / "info").write_text("x")
    with pytest.raises(PermissionError):
        (dev / "control").read_text()


def test_unit_serial_is_rendered(cfs):
    cfs.path("core", "fileio_0").mkdir()
    dev = cfs.path("core", "fileio_0", "d")
    dev.mkdir()
    (dev / "wwn" / "vpd_unit_serial").write_text("abc\n")
    assert (dev / "wwn" / "vpd_unit_serial").read_text() == "T10 VPD Unit Serial Number: abc\n"


def test_outside_paths_untouched(tmp_path):
    path = tmp_path / "plain"
    path.mkdir()
    (path / "f").write_text("hello")
    assert (path / "f").read_text() == "hello"
    (path / "f").unlink()
    path.rmdir()
    assert not path.exists()
