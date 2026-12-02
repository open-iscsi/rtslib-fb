"""
Shared fixtures.

Every test runs against an emulated configfs (see fakecfs.py) and can never
touch the host: no subprocess, no real /sys, /etc/target or /var/run.
"""

import os
import subprocess
from pathlib import Path

import pytest
from fakecfs import INITIATOR_IQN, TARGET_IQN, FakeConfigFS, FakeSysfs

import rtslib.fabric
import rtslib.root
import rtslib.targetctl
import rtslib.tcm
from rtslib import (
    LUN,
    TPG,
    FabricModule,
    FileIOStorageObject,
    NodeACL,
    RTSRoot,
    Target,
)
from rtslib.node import CFSNode


def pytest_report_header():
    return f"rtslib: {Path(rtslib.__file__).parent}"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """
    Point every host path rtslib uses into tmp_path and install the
    configfs emulation.
    """

    def no_subprocess(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess call: {args} {kwargs}")

    monkeypatch.setattr(subprocess, "run", no_subprocess)

    sysroot = tmp_path / "sysroot"
    cfs = FakeConfigFS(sysroot)
    cfs.install(monkeypatch)
    monkeypatch.setattr(CFSNode, "configfs_dir", str(cfs.root))
    monkeypatch.setattr(rtslib.root, "mount_configfs", cfs.mount_configfs)
    monkeypatch.setattr(rtslib.root, "modprobe", cfs.modprobe)
    monkeypatch.setattr(rtslib.fabric, "modprobe", cfs.modprobe)

    sysfs = FakeSysfs(sysroot)
    monkeypatch.setattr(rtslib.fabric, "Path", sysfs.path)
    monkeypatch.setattr(rtslib.fabric, "fread", sysfs.fread)

    run = sysroot / "run"
    run.mkdir()
    monkeypatch.setattr(rtslib.tcm, "lock_file", str(run / "rtslib_backstore.lock"))

    etc_target = sysroot / "etc" / "target"
    for sub in ("pr", "alua", "backup"):
        (etc_target / sub).mkdir(parents=True)
    monkeypatch.setattr(RTSRoot, "_default_dbroot", str(cfs.default_dbroot))
    monkeypatch.setattr(RTSRoot, "_preferred_dbroot", str(etc_target))
    save_file = str(etc_target / "saveconfig.json")
    monkeypatch.setattr(rtslib.root, "default_save_file", save_file)
    monkeypatch.setattr(rtslib.targetctl, "default_save_file", save_file)

    # Module-level cache, imported by name in rtslib.root: clear, never rebind
    rtslib.tcm.bs_cache.clear()
    umask = os.umask(0o022)
    os.umask(umask)

    yield cfs, sysfs

    os.umask(umask)
    rtslib.tcm.bs_cache.clear()


@pytest.fixture
def cfs(_isolate):
    """The emulated configfs."""
    return _isolate[0]


@pytest.fixture
def sysfs(_isolate):
    """The emulated /sys used for fabric hardware discovery."""
    return _isolate[1]


@pytest.fixture
def dbroot():
    """The preferred dbroot (stands for /etc/target)."""
    return RTSRoot._preferred_dbroot


@pytest.fixture
def save_file():
    return rtslib.root.default_save_file


@pytest.fixture
def rtsroot():
    return RTSRoot()


@pytest.fixture
def backing_file(tmp_path):
    """A regular file to back fileio storage objects."""
    path = tmp_path / "disk.img"
    path.write_bytes(b"\0" * 4096)
    return path


@pytest.fixture
def fileio(rtsroot, backing_file):  # noqa: ARG001 (dbroot is set first)
    """
    A configured fileio storage object. Like targetcli, RTSRoot is set up
    first (it sets the dbroot, which the kernel refuses once a storage
    object is enabled).
    """
    return FileIOStorageObject(
        "disk1",
        dev=str(backing_file),
        size=1 << 20,
        wwn="b5c8e1a6-1b0a-4d77-9d6a-0f5b4bbd9a51",
    )


@pytest.fixture
def iscsi():
    return FabricModule("iscsi")


@pytest.fixture
def target(iscsi):
    return Target(iscsi, TARGET_IQN)


@pytest.fixture
def tpg(target):
    return TPG(target, 1)


@pytest.fixture
def lun(tpg, fileio):
    return LUN(tpg, 0, fileio, alias="lun0link")


@pytest.fixture
def node_acl(tpg):
    return NodeACL(tpg, INITIATOR_IQN)
