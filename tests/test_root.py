"""
Tests of RTSRoot: setup, listing, dump, save and restore.
"""

import copy
import json
import os
import stat
from pathlib import Path

import pytest
from fakecfs import INITIATOR_IQN, TARGET_IQN

import rtslib.root
from rtslib import (
    LUN,
    TPG,
    FabricModule,
    FileIOStorageObject,
    MappedLUN,
    NodeACL,
    RDMCPStorageObject,
    RTSRoot,
    Target,
)
from rtslib.utils import RTSLibError

# -- setup ----------------------------------------------------------------------


def test_init(cfs):
    root = RTSRoot()
    assert root.path == str(cfs.root)
    assert root.exists
    assert str(root) == "rtslib"
    assert cfs.mount_calls == 1
    assert cfs.modprobe_calls == []


def test_init_mounts_configfs(cfs):
    cfs.mounted = False
    cfs.loaded.discard("configfs")
    RTSRoot()
    assert cfs.modprobe_calls == ["configfs"]
    assert cfs.mounted
    assert cfs.mount_calls == 2


def test_init_loads_target_core(cfs):
    cfs.unload("target_core_mod")
    root = RTSRoot()
    assert cfs.modprobe_calls == ["target_core_mod"]
    assert root.exists


def test_init_without_target_core(cfs):
    cfs.unload("target_core_mod")
    cfs.unavailable.add("target_core_mod")
    with pytest.raises(RTSLibError, match="Could not load module target_core_mod"):
        RTSRoot()


def test_dbroot_is_moved_to_preferred(cfs, dbroot):
    root = RTSRoot()
    assert root.dbroot == dbroot
    assert cfs.dbroot == dbroot
    assert cfs.writes_to("dbroot") == [f"{dbroot}\n"]
    RTSRoot()
    assert len(cfs.writes_to("dbroot")) == 1


def test_dbroot_preferred_missing(dbroot):
    Path(dbroot).rename(dbroot + ".gone")
    with pytest.raises(RTSLibError, match="Please check if this directory exists"):
        RTSRoot()


def test_dbroot_after_devices_are_registered(cfs, backing_file):
    """
    The kernel refuses to change the dbroot once a device is configured;
    rtslib warns and keeps the old one.
    """
    with pytest.warns(UserWarning, match="Target devices have already been registered"):
        FileIOStorageObject("disk1", dev=str(backing_file), size=4096)
    assert cfs.dbroot == str(cfs.default_dbroot)
    with pytest.warns(UserWarning, match="Cannot set dbroot"):
        root = RTSRoot()
    assert root.dbroot == str(cfs.default_dbroot)


def test_dbroot_old_kernel(cfs):
    """Kernels without the dbroot attribute use the default."""
    cfs.path("dbroot").unlink()
    assert RTSRoot().dbroot == RTSRoot._default_dbroot


# -- listing ------------------------------------------------------------------


@pytest.fixture
def config(rtsroot, tpg, lun, node_acl):
    """One of everything."""
    tpg.network_portal("0.0.0.0", 3260)
    tpg.enable = True
    MappedLUN(node_acl, 0, lun)
    node_acl.tag = "group1"
    return rtsroot


def test_lists(config, fileio, target, tpg, lun, node_acl):
    assert list(config.storage_objects) == [fileio]
    assert list(config.targets) == [target]
    assert list(config.tpgs) == [tpg]
    assert list(config.luns) == [lun]
    assert list(config.node_acls) == [node_acl]
    assert [m.mapped_lun for m in config.mapped_luns] == [0]
    assert [n.name for n in config.node_acl_groups] == ["group1"]
    assert [g.mapped_lun for g in config.mapped_lun_groups] == [0]
    assert [(p.ip_address, p.port) for p in config.network_portals] == [("0.0.0.0", 3260)]
    assert [g.name for g in config.alua_tpgs] == ["default_tg_pt_gp"]
    assert list(config.sessions) == []
    assert "iscsi" in [f.name for f in config.fabric_modules]


def test_empty(rtsroot):
    assert list(rtsroot.storage_objects) == []
    assert list(rtsroot.targets) == []
    assert rtsroot.dump() == {"storage_objects": [], "targets": [], "fabric_modules": []}


# -- dump, save and restore ---------------------------------------------------


def test_dump(config):
    d = config.dump()
    assert [so["name"] for so in d["storage_objects"]] == ["disk1"]
    (t,) = d["targets"]
    assert t["wwn"] == TARGET_IQN
    (tpg,) = t["tpgs"]
    assert tpg["enable"] is True
    assert tpg["node_acls"][0]["tag"] == "group1"
    assert tpg["node_acls"][0]["mapped_luns"][0]["tpg_lun"] == 0
    assert d["fabric_modules"] == []


def test_dump_fabric_with_discovery_auth(config):
    fm = FabricModule("iscsi")
    fm.discovery_userid = "user"
    fm.discovery_enable_auth = True
    assert config.dump()["fabric_modules"] == [
        {"name": "iscsi", "discovery_userid": "user", "discovery_enable_auth": True},
    ]


def test_save_to_file(config, save_file):
    config.save_to_file()
    text = Path(save_file).read_text()
    assert text.endswith("}\n")
    assert json.loads(text) == config.dump()
    assert stat.S_IMODE(Path(save_file).stat().st_mode) == 0o600
    assert not Path(save_file + ".temp").exists()


def test_save_to_file_replaces_permissive_file(config, tmp_path):
    path = tmp_path / "saved.json"
    path.write_text("old")
    path.chmod(0o644)
    tmp = tmp_path / "saved.json.temp"
    tmp.write_text("left over")
    tmp.chmod(0o666)
    config.save_to_file(str(path))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == config.dump()


def current_umask():
    umask = os.umask(0o022)
    os.umask(umask)
    return umask


# The caller's umask is set explicitly: it differs between systems (0o002 on
# Fedora). The _isolate fixture restores it afterwards.


def test_save_to_file_keeps_umask(config, tmp_path):
    os.umask(0o027)
    config.save_to_file(str(tmp_path / "saved.json"))
    assert current_umask() == 0o027


def test_save_to_file_error_keeps_umask(config, tmp_path):
    os.umask(0o027)
    with pytest.raises(RuntimeError, match="Could not open"):
        config.save_to_file(str(tmp_path / "missing" / "saved.json"))
    assert current_umask() == 0o027


def test_restore_roundtrip(config, cfs):
    iscsi = FabricModule("iscsi")
    iscsi.discovery_userid = "user"
    iscsi.discovery_password = "secret"
    iscsi.discovery_enable_auth = True
    config.save_to_file()
    before = config.dump()
    config.clear_existing(confirm=True)
    assert config.dump() == {"storage_objects": [], "targets": [], "fabric_modules": []}
    assert list(cfs.path("core").glob("*_*")) == []

    errors = config.restore_from_file()
    assert errors == []
    after = config.dump()
    # Generated aliases and LUN links are restored as they were
    assert after == before
    assert after["fabric_modules"] == [
        {
            "name": "iscsi",
            "discovery_userid": "user",
            "discovery_password": "secret",
            "discovery_enable_auth": True,
        },
    ]


def test_restore_legacy_config(config):
    """Configs saved by older versions have more keys on storage objects and
    no ALUA group on LUNs."""
    before = config.dump()
    old = copy.deepcopy(before)
    (so,) = old["storage_objects"]
    so["exists"] = True
    so["buffered_mode"] = True
    (lun,) = old["targets"][0]["tpgs"][0]["luns"]
    del lun["alua_tg_pt_gp_name"]
    config.clear_existing(confirm=True)

    assert config.restore(old) == []
    assert config.dump() == before


def test_restore_refuses_to_overwrite(config):
    d = config.dump()
    with pytest.raises(RTSLibError, match="storageobject 'fileio:disk1' exist not restoring"):
        config.restore(copy.deepcopy(d))
    d["storage_objects"] = []
    with pytest.raises(RTSLibError, match=f"target with wwn {TARGET_IQN} exist"):
        config.restore(d)


def test_restore_with_clear_existing(config):
    d = config.dump()
    assert config.restore(copy.deepcopy(d), clear_existing=True) == []
    assert config.dump() == d


def test_restore_errors(rtsroot):
    errors = rtsroot.restore(
        {
            "storage_objects": [
                {"plugin": "fileio"},
                {"name": "x", "plugin": "nope"},
                {"name": "y", "plugin": "fileio", "dev": "/nonexistent/dir/file"},
            ],
            "fabric_modules": [{"discovery_userid": "u"}],
            "targets": [
                {"fabric": "iscsi"},
                {"wwn": TARGET_IQN},
                {"wwn": TARGET_IQN, "fabric": "nope"},
            ],
        },
    )
    assert errors == [
        "'name' not defined in storage object 0, skipped",
        "'plugin' not defined or invalid in storageobject x, skipped",
        "Could not create StorageObject y: Path is to a file, size needed, skipped",
        "'name' not defined in fabricmodule 0, skipped",
        "'wwn' not defined in target 0, skipped",
        f"target {TARGET_IQN} missing 'fabric' field, skipped",
        "Unknown fabric 'nope', skipped",
    ]


def test_restore_abort_on_error(rtsroot):
    with pytest.raises(RTSLibError, match="'name' not defined in storage object 0"):
        rtsroot.restore({"storage_objects": [{"plugin": "fileio"}]}, abort_on_error=True)


def test_restore_bad_attribute(rtsroot, backing_file):
    errors = rtsroot.restore(
        {
            "storage_objects": [
                {
                    "name": "d",
                    "plugin": "fileio",
                    "dev": str(backing_file),
                    "size": 4096,
                    "attributes": {"nosuchattr": 1, "block_size": 4096},
                },
            ],
        },
    )
    assert errors == ["Storage Object fileio/d: Cannot find attribute: nosuchattr, skipped"]
    assert FileIOStorageObject("d").get_attribute("block_size") == "4096"


def test_restore_lun_without_storage_object(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [
                        {
                            "tag": 1,
                            "luns": [
                                {"index": 0, "storage_object": "/backstores/fileio/missing"},
                                {"index": 1, "storage_object": "garbage"},
                                {"storage_object": "/backstores/fileio/missing"},
                            ],
                        },
                    ],
                },
            ],
        },
    )
    assert errors == [
        "Could not find matching StorageObject for LUN 0, skipped",
        "Malformed storage object field for LUN 1, skipped",
        "'index' missing from a LUN in TPG 1, skipped",
    ]


@pytest.mark.usefixtures("fileio")
def test_restore_lun_creation_fails(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [
                        {
                            "tag": 1,
                            "luns": [
                                {
                                    "index": 0,
                                    "storage_object": "/backstores/fileio/disk1",
                                    "alias": "a/b",
                                    "alua_tg_pt_gp_name": "default_tg_pt_gp",
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    )
    assert errors == ["Creating TPG 1 LUN index 0 failed, skipped"]


@pytest.mark.usefixtures("fileio")
def test_restore_mapped_lun_errors(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [
                        {
                            "tag": 1,
                            "node_acls": [
                                {
                                    "node_wwn": INITIATOR_IQN,
                                    "mapped_luns": [
                                        {"index": 0},
                                        {"tpg_lun": 0},
                                        {"index": 0, "tpg_lun": 5},
                                    ],
                                },
                                {"node_wwn": "bad wwn"},
                                {},
                            ],
                        },
                    ],
                },
            ],
        },
    )
    assert errors == [
        "'tpg_lun' not in a mapped_lun, skipped",
        "'index' not in a mapped_lun, skipped",
        "Could not find matching TPG LUN 5 for MappedLUN 0, skipped",
        "Error when creating NodeACL for bad wwn: WWN not valid as: iqn, naa, eui, skipped",
        "'node_wwn' missing in node_acl, skipped",
    ]


def test_restore_portal_errors(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [{"tag": 1, "portals": [{"port": 3260}, {"ip_address": "0.0.0.0"}]}],
                },
            ],
        },
    )
    assert errors == [
        "'ip_address' field missing from a portal in TPG 1, skipped",
        "'port' field missing from a portal in TPG 1, skipped",
    ]


def test_restore_unknown_tpg_setting(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [
                        {
                            "tag": 1,
                            "chap_userid": "u",
                            "nexus": "naa.5001405000000001",
                            "node_acls": [{"node_wwn": INITIATOR_IQN, "tcq_depth": 8}],
                        },
                    ],
                },
            ],
        },
    )
    assert errors == ["Could not set tpg 1 attribute 'nexus', skipped"]
    tpg = TPG(Target(FabricModule("iscsi"), TARGET_IQN), 1)
    assert tpg.chap_userid == "u"
    assert NodeACL(tpg, INITIATOR_IQN).tcq_depth == "8"


def test_restore_unknown_acl_setting(rtsroot):
    errors = rtsroot.restore(
        {
            "targets": [
                {
                    "wwn": TARGET_IQN,
                    "fabric": "iscsi",
                    "tpgs": [
                        {"tag": 1, "node_acls": [{"node_wwn": INITIATOR_IQN, "session": "x"}]},
                    ],
                },
            ],
        },
    )
    assert errors == [f"Could not set nodeacl {INITIATOR_IQN} attribute 'session', skipped"]


def test_restore_does_not_modify_input(config):
    d = config.dump()
    original = copy.deepcopy(d)
    config.restore(d, clear_existing=True)
    assert d == original


def test_restore_from_missing_file(rtsroot, tmp_path):
    with pytest.raises(FileNotFoundError):
        rtsroot.restore_from_file(str(tmp_path / "missing.json"))


def _two_targets(rtsroot, backing_file):
    a = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    b = RDMCPStorageObject("b", size=4096)
    t1 = Target(FabricModule("iscsi"), TARGET_IQN)
    LUN(TPG(t1, 1), 0, a)
    t2 = Target(FabricModule("iscsi"), "iqn.2003-01.org.example:other")
    LUN(TPG(t2, 1), 0, b)
    return rtsroot.dump()


def test_restore_single_target(rtsroot, backing_file):
    d = _two_targets(rtsroot, backing_file)
    rtsroot.save_to_file()
    rtsroot.clear_existing(target=TARGET_IQN, confirm=True)
    assert [t.wwn for t in rtsroot.targets] == ["iqn.2003-01.org.example:other"]
    # Storage objects are kept when a target is given
    assert len(list(rtsroot.storage_objects)) == 2
    assert rtsroot.restore_from_file(target=TARGET_IQN) == []
    after = rtsroot.dump()
    assert sorted(after["targets"], key=lambda t: t["wwn"]) == sorted(
        d["targets"],
        key=lambda t: t["wwn"],
    )


def test_restore_single_storage_object(rtsroot, backing_file):
    _two_targets(rtsroot, backing_file)
    for t in rtsroot.targets:
        t.delete()
    rtsroot.save_to_file()
    rtsroot.clear_existing(storage_object="b", confirm=True)
    assert [so.name for so in rtsroot.storage_objects] == ["a"]
    assert rtsroot.restore_from_file(storage_object="b") == []
    assert sorted(so.name for so in rtsroot.storage_objects) == ["a", "b"]


def test_restore_storage_object_only_skips_targets(rtsroot, backing_file):
    _two_targets(rtsroot, backing_file)
    rtsroot.save_to_file()
    rtsroot.clear_existing(confirm=True)
    assert rtsroot.restore_from_file(storage_object="a") == []
    assert [so.name for so in rtsroot.storage_objects] == ["a"]
    assert list(rtsroot.targets) == []


def test_clear_existing_needs_confirm(config):
    with pytest.raises(RTSLibError, match="confirm=True"):
        config.clear_existing()


def test_clear_existing_resets_discovery_auth(config):
    fm = FabricModule("iscsi")
    fm.discovery_userid = "user"
    fm.discovery_enable_auth = True
    config.clear_existing(confirm=True)
    assert fm.discovery_userid == ""
    assert fm.discovery_enable_auth is False


def test_clear_existing_removes_stale_hba(rtsroot, cfs):
    cfs.path("core", "fileio_5").mkdir()
    rtsroot.clear_existing(confirm=True)
    assert not cfs.path("core", "fileio_5").exists()


# -- partial save (StorageObject.delete(save=True)) -------------------------


@pytest.mark.usefixtures("fileio", "lun")
def test_save_one_storage_object_to_new_file(rtsroot, save_file):
    rtsroot.save_to_file(so_path="/backstores/fileio/disk1")
    saved = json.loads(Path(save_file).read_text())
    assert [so["name"] for so in saved["storage_objects"]] == ["disk1"]
    assert [t["wwn"] for t in saved["targets"]] == [TARGET_IQN]


def test_save_one_storage_object_merges(rtsroot, fileio, save_file):
    rtsroot.save_to_file()
    ram = RDMCPStorageObject("ram1", size=4096)
    fileio.set_attribute("block_size", 4096)
    rtsroot.save_to_file(so_path="/backstores/ramdisk/ram1")
    saved = json.loads(Path(save_file).read_text())
    by_name = {so["name"]: so for so in saved["storage_objects"]}
    assert sorted(by_name) == ["disk1", "ram1"]
    # Only the given storage object is updated
    assert by_name["disk1"]["attributes"]["block_size"] == 512
    ram.delete(save=True)
    saved = json.loads(Path(save_file).read_text())
    assert [so["name"] for so in saved["storage_objects"]] == ["disk1"]


@pytest.mark.usefixtures("fileio")
def test_save_unreadable_file(rtsroot, tmp_path):
    path = tmp_path / "dir.json"
    path.mkdir()
    with pytest.raises(OSError, match="Could not open"):
        rtsroot.save_to_file(str(path), so_path="/backstores/fileio/disk1")


def _saved_luns(save_file):
    saved = json.loads(Path(save_file).read_text())
    wwns = [t["wwn"] for t in saved["targets"]]
    assert len(wwns) == len(set(wwns))
    return {
        t["wwn"]: sorted((lun["index"], lun["storage_object"]) for lun in t["tpgs"][0]["luns"])
        for t in saved["targets"]
    }


def test_delete_with_save_keeps_other_luns(rtsroot, backing_file, save_file):
    a = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    b = RDMCPStorageObject("b", size=4096)
    tpg = TPG(Target(FabricModule("iscsi"), TARGET_IQN), 1)
    LUN(tpg, 0, a)
    LUN(tpg, 1, b)
    MappedLUN(NodeACL(tpg, INITIATOR_IQN), 0, 0)
    rtsroot.save_to_file()
    b.delete(save=True)
    saved = json.loads(Path(save_file).read_text())
    (target,) = saved["targets"]
    assert [lun["index"] for lun in target["tpgs"][0]["luns"]] == [0]
    (acl,) = target["tpgs"][0]["node_acls"]
    assert acl["node_wwn"] == INITIATOR_IQN
    assert [so["name"] for so in saved["storage_objects"]] == ["a"]


def test_delete_with_save_updates_every_target(rtsroot, backing_file, save_file):
    """A storage object exported by several targets."""
    _two_targets(rtsroot, backing_file)
    a = FileIOStorageObject("a")
    shared = RDMCPStorageObject("shared", size=4096)
    for t in rtsroot.targets:
        LUN(TPG(t, 1), 1, shared)
    rtsroot.save_to_file()
    shared.delete(save=True)
    assert _saved_luns(save_file) == {
        TARGET_IQN: [(0, "/backstores/fileio/a")],
        "iqn.2003-01.org.example:other": [(0, "/backstores/ramdisk/b")],
    }
    assert a.exists


def test_delete_with_save_removes_deleted_target(rtsroot, backing_file, save_file):
    _two_targets(rtsroot, backing_file)
    rtsroot.save_to_file()
    Target(FabricModule("iscsi"), "iqn.2003-01.org.example:other").delete()
    RDMCPStorageObject("b").delete(save=True)
    assert _saved_luns(save_file) == {TARGET_IQN: [(0, "/backstores/fileio/a")]}


def test_save_storage_object_keeps_other_saved_targets(rtsroot, backing_file, save_file):
    """Only the targets using the storage object are updated."""
    _two_targets(rtsroot, backing_file)
    rtsroot.save_to_file()
    other = TPG(Target(FabricModule("iscsi"), "iqn.2003-01.org.example:other"), 1)
    LUN(other, 1, FileIOStorageObject("a"))
    LUN(TPG(Target(FabricModule("iscsi"), TARGET_IQN), 1), 0).delete()
    rtsroot.save_to_file(so_path="/backstores/ramdisk/b")
    assert _saved_luns(save_file) == {
        TARGET_IQN: [(0, "/backstores/fileio/a")],
        "iqn.2003-01.org.example:other": [
            (0, "/backstores/ramdisk/b"),
            (1, "/backstores/fileio/a"),
        ],
    }


def test_save_storage_object_added_to_saved_target(rtsroot, backing_file, save_file):
    """The target is updated, not saved a second time."""
    _two_targets(rtsroot, backing_file)
    rtsroot.save_to_file()
    new = RDMCPStorageObject("new", size=4096)
    LUN(TPG(Target(FabricModule("iscsi"), TARGET_IQN), 1), 1, new)
    rtsroot.save_to_file(so_path="/backstores/ramdisk/new")
    assert _saved_luns(save_file) == {
        TARGET_IQN: [(0, "/backstores/fileio/a"), (1, "/backstores/ramdisk/new")],
        "iqn.2003-01.org.example:other": [(0, "/backstores/ramdisk/b")],
    }


def test_default_save_file_used(rtsroot, save_file):
    assert rtslib.root.default_save_file == save_file
    rtsroot.save_to_file()
    assert Path(save_file).exists()
