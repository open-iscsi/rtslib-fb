"""
Tests of the storage objects (rtslib.tcm) and their backstores.
"""

import errno
import fcntl
import os
import resource
from pathlib import Path
from types import SimpleNamespace

import pytest

from rtslib import (
    LUN,
    TPG,
    BlockStorageObject,
    FabricModule,
    FileIOStorageObject,
    PSCSIStorageObject,
    RDMCPStorageObject,
    StorageObjectFactory,
    Target,
    UserBackedStorageObject,
    tcm,
)
from rtslib.tcm import StorageObject
from rtslib.utils import RTSLibError, RTSLibNotInCFSError

WWN = "b5c8e1a6-1b0a-4d77-9d6a-0f5b4bbd9a51"

# Like targetcli, set up RTSRoot before any storage object: it sets the
# dbroot, which the kernel refuses to change once a device is enabled.
pytestmark = pytest.mark.usefixtures("rtsroot")


@pytest.fixture
def fake_udev(monkeypatch):
    """
    Stand-ins for the udev helpers rtslib.tcm imports. Tests fill in the
    tables; anything not listed is "not a block device" / "not in use".
    """
    state = SimpleNamespace(types={}, in_use=set(), sizes={}, disk_sizes={}, hctls={}, paths={})

    def hctl_of(path):
        if path not in state.hctls:
            raise RTSLibError("Could not convert scsi path to hctl")
        return list(state.hctls[path])

    def path_of(host, controller, target, lun):
        try:
            return state.paths[(host, controller, target, lun)]
        except KeyError:
            raise RTSLibError("Could not find path for SCSI hctl") from None

    monkeypatch.setattr(tcm, "get_blockdev_type", lambda path: state.types.get(str(path)))
    monkeypatch.setattr(tcm, "is_dev_in_use", lambda path: str(path) in state.in_use)
    monkeypatch.setattr(tcm, "get_size_for_blk_dev", lambda path: state.sizes[str(path)])
    monkeypatch.setattr(tcm, "get_size_for_disk_name", lambda name: state.disk_sizes[name])
    monkeypatch.setattr(tcm, "convert_scsi_path_to_hctl", hctl_of)
    monkeypatch.setattr(tcm, "convert_scsi_hctl_to_path", path_of)
    return state


@pytest.fixture
def block_dev(cfs, fake_udev, tmp_path):
    """A path that both udev and the emulated kernel see as a disk."""
    path = tmp_path / "sdb"
    path.write_text("")
    cfs.add_block_device(path, "sdb", major=8, minor=16)
    fake_udev.types[str(path)] = 0
    fake_udev.sizes[str(path)] = 2048
    fake_udev.disk_sizes["sdb"] = 2048
    return str(path)


def so_dir(cfs, so):
    return os.path.relpath(so.path, cfs.root)


# -- fileio -----------------------------------------------------------------


def test_fileio_create(cfs, backing_file):
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=1 << 20, wwn=WWN)
    base = "core/fileio_0/disk1"
    assert so.path == str(cfs.path(base))
    assert cfs.writes_to(base, "control") == [f"fd_dev_name={backing_file},fd_dev_size=1048576"]
    assert cfs.writes_to(base, "udev_path") == [str(backing_file)]
    assert cfs.writes_to(base, "enable") == ["1\n"]
    assert cfs.writes_to(base, "wwn/vpd_unit_serial") == [f"{WWN}\n"]

    assert so.name == "disk1"
    assert so.plugin == "fileio"
    assert so.wwn == WWN
    assert so.udev_path == str(backing_file)
    assert so.size == 1 << 20
    assert so.status == "deactivated"
    assert so.is_configured()
    assert so.write_back is False
    assert so.aio is False
    assert so.is_block is False
    assert so.version == "v5.0"
    assert repr(so) == "<FileIOStorageObject fileio/disk1>"


def test_fileio_generated_wwn(backing_file):
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096)
    assert len(so.wwn) == 36


def test_fileio_options(cfs, backing_file):
    so = FileIOStorageObject(
        "disk1",
        dev=str(backing_file),
        size=4096,
        write_back=True,
        aio=True,
        vendor_id="ACME",
    )
    assert cfs.writes_to(so.path, "control") == [
        f"fd_dev_name={backing_file},fd_dev_size=4096",
        "fd_buffered_io=1",
        "fd_async_io=1",
    ]
    assert so.write_back is True
    assert so.aio is True
    assert so.vendor_id == "ACME"


def test_fileio_lookup(fileio):
    so = FileIOStorageObject("disk1")
    assert so == fileio
    assert so.wwn == fileio.wwn
    assert so.size == fileio.size


def test_fileio_lookup_missing():
    with pytest.raises(RTSLibNotInCFSError, match="Storage object fileio/nope not found"):
        FileIOStorageObject("nope")


@pytest.mark.usefixtures("fileio")
def test_fileio_create_twice(backing_file):
    with pytest.raises(RTSLibError, match="Storage object fileio/disk1 exists"):
        FileIOStorageObject("disk1", dev=str(backing_file), size=4096)


@pytest.mark.parametrize("name", ["a/b", "a b", "a\tb", "a\nb"])
def test_invalid_name(backing_file, name):
    with pytest.raises(RTSLibError, match="name cannot contain"):
        FileIOStorageObject(name, dev=str(backing_file), size=4096)


def test_fileio_needs_size(cfs, backing_file):
    with pytest.raises(RTSLibError, match="Path is to a file, size needed"):
        FileIOStorageObject("disk1", dev=str(backing_file))
    assert list(cfs.path("core").glob("fileio_*")) == []


def test_fileio_directory(cfs, tmp_path):
    with pytest.raises(RTSLibError, match="Path not to a file or block device"):
        FileIOStorageObject("disk1", dev=str(tmp_path), size=4096)
    assert list(cfs.path("core").glob("fileio_*")) == []


def test_fileio_new_file(tmp_path):
    """The kernel creates the backing file, rtslib only passes the path."""
    so = FileIOStorageObject("disk1", dev=str(tmp_path / "new.img"), size=8192)
    assert so.size == 8192


def test_fileio_failure_rolls_back(cfs, backing_file):
    with pytest.raises(RTSLibError, match="Cannot set T10 Vendor ID"):
        FileIOStorageObject("disk1", dev=str(backing_file), size=4096, vendor_id="WAY TOO LONG")
    assert list(cfs.path("core").iterdir()) == [cfs.path("core", "alua")]
    assert tcm.bs_cache == {}


def test_fileio_block_device(cfs, block_dev):
    so = FileIOStorageObject("disk1", dev=block_dev, size=123)
    assert cfs.writes_to(so.path, "control") == [f"fd_dev_name={block_dev}"]
    assert so.is_block is True
    assert so.size == 2048 * 512


def test_fileio_block_device_not_disk(fake_udev, block_dev):
    fake_udev.types[block_dev] = 5
    with pytest.raises(RTSLibError, match="not a TYPE_DISK block device"):
        FileIOStorageObject("disk1", dev=block_dev)


def test_fileio_block_device_in_use(fake_udev, block_dev):
    fake_udev.in_use.add(block_dev)
    with pytest.raises(RTSLibError, match=f"Device {block_dev} is already in use"):
        FileIOStorageObject("disk1", dev=block_dev)


def test_fileio_dump(fileio, backing_file):
    d = fileio.dump()
    assert d["name"] == "disk1"
    assert d["plugin"] == "fileio"
    assert d["wwn"] == WWN
    assert d["dev"] == str(backing_file)
    assert d["size"] == 1 << 20
    assert d["write_back"] is False
    assert d["aio"] is False
    assert d["vendor_id"] == "LIO-ORG"
    assert d["attributes"]["block_size"] == 512
    assert [g["name"] for g in d["alua_tpgs"]] == ["default_tg_pt_gp"]


def test_fileio_aio_old_kernel(fileio, cfs, monkeypatch):
    """Kernels without "Async:" in info: aio is off."""
    monkeypatch.setattr(cfs, "_show_fileio", lambda _d: "File: x  Size: 1\n")
    assert fileio.aio is False


# -- wwn and vendor_id ------------------------------------------------------


def test_set_wwn(fileio):
    fileio.wwn = "new-serial"
    assert fileio.wwn == "new-serial"


@pytest.mark.usefixtures("lun")
def test_set_wwn_while_exported(fileio):
    with pytest.raises(OSError, match=rf"^\[Errno {errno.EINVAL}\] "):
        fileio.wwn = "new-serial"


def test_vendor_id(fileio, cfs):
    fileio.vendor_id = " ACME "
    assert fileio.vendor_id == "ACME"
    assert cfs.writes_to(fileio.path, "wwn", "vendor_id") == ["ACME"]


@pytest.mark.parametrize("vendor", ["NINECHARS", "bad\x01"])
def test_vendor_id_rejected(fileio, vendor):
    with pytest.raises(RTSLibError, match="Cannot set T10 Vendor ID"):
        fileio.vendor_id = vendor


@pytest.mark.usefixtures("lun")
def test_vendor_id_while_exported(fileio):
    with pytest.raises(RTSLibError, match="Cannot set T10 Vendor ID"):
        fileio.vendor_id = "ACME"


def test_vendor_id_unsupported_kernel(cfs, backing_file):
    cfs.features["vendor_id"] = False
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096)
    assert so.vendor_id is None
    assert "vendor_id" not in so.dump()
    with pytest.raises(RTSLibError, match="Cannot set T10 Vendor ID"):
        so.vendor_id = "ACME"


def test_wwn_of_unconfigured(cfs):
    cfs.path("core", "fileio_0").mkdir()
    cfs.path("core", "fileio_0", "half").mkdir()
    so = FileIOStorageObject("half")
    assert not so.is_configured()
    with pytest.raises(RTSLibError, match="Cannot read a T10 WWN"):
        so.wwn  # noqa: B018
    with pytest.raises(RTSLibError, match="Cannot write a T10 WWN"):
        so.wwn = WWN


# -- ramdisk ------------------------------------------------------------------


def test_ramdisk(cfs):
    so = RDMCPStorageObject("ram1", size=1 << 20, wwn=WWN)
    page = resource.getpagesize()
    assert so.path == str(cfs.path("core", "rd_mcp_0", "ram1"))
    assert so.plugin == "ramdisk"
    assert cfs.writes_to(so.path, "control") == [f"rd_pages={(1 << 20) // page}"]
    assert so.page_size == page
    assert so.pages == (1 << 20) // page
    assert so.size == 1 << 20
    assert so.nullio is False
    d = so.dump()
    assert d["size"] == 1 << 20
    assert "nullio" not in d
    assert d["wwn"] == WWN


def test_ramdisk_nullio_and_rounding(cfs):
    so = RDMCPStorageObject("ram1", size=1, nullio=True, vendor_id="ACME")
    assert cfs.writes_to(so.path, "control") == ["rd_pages=1", "rd_nullio=1"]
    assert so.nullio is True
    assert so.dump()["nullio"] is True
    assert so.vendor_id == "ACME"


def test_ramdisk_lookup():
    RDMCPStorageObject("ram1", size=4096)
    assert RDMCPStorageObject("ram1").size == resource.getpagesize()


# -- block --------------------------------------------------------------------


def test_block(cfs, block_dev):
    so = BlockStorageObject("blk1", dev=block_dev, wwn=WWN)
    assert so.path == str(cfs.path("core", "iblock_0", "blk1"))
    assert so.plugin == "block"
    assert cfs.writes_to(so.path, "control") == [
        f"udev_path={block_dev}",
        "readonly=0",
        "exclusive=1",
    ]
    assert so.udev_path == block_dev
    assert so.major == 8
    assert so.minor == 16
    assert so.size == 2048 * 512
    assert so.readonly is False
    assert so.exclusive is True
    assert so.write_back is False
    d = so.dump()
    assert d["dev"] == block_dev
    assert d["readonly"] is False
    assert d["exclusive"] is True
    assert d["wwn"] == WWN


def test_block_readonly_shared(fake_udev, block_dev):
    fake_udev.in_use.add(block_dev)  # does not matter when not exclusive
    so = BlockStorageObject("blk1", dev=block_dev, readonly=True, exclusive=False)
    assert so.readonly is True
    assert so.exclusive is False


def test_block_shared_unsupported(cfs, block_dev):
    """Kernels before 6.17 have no "exclusive" and always claim the device."""
    cfs.features["iblock_exclusive"] = False
    with pytest.raises(RTSLibError, match="exclusive=false not supported"):
        BlockStorageObject("blk1", dev=block_dev, exclusive=False)
    assert tcm.bs_cache == {}
    assert BlockStorageObject("blk1", dev=block_dev).exclusive is True


def test_block_in_use(fake_udev, block_dev):
    fake_udev.in_use.add(block_dev)
    with pytest.raises(RTSLibError, match=f"device {block_dev} is already in use"):
        BlockStorageObject("blk1", dev=block_dev)


def test_block_not_a_disk(fake_udev, block_dev):
    fake_udev.types[block_dev] = None
    with pytest.raises(RTSLibError, match="is not a TYPE_DISK block device"):
        BlockStorageObject("blk1", dev=block_dev)


# -- pscsi --------------------------------------------------------------------


@pytest.fixture
def scsi_dev(cfs, fake_udev):
    cfs.add_scsi_device(
        (3, 0, 1, 2),
        vendor="QEMU",
        model="QEMU HARDDISK",
        rev="2.5+",
        serial="QM00005",
    )
    fake_udev.hctls["/dev/sdc"] = (3, 0, 1, 2)
    fake_udev.paths[(3, 0, 1, 2)] = "/dev/sdc"
    return "/dev/sdc"


@pytest.mark.parametrize("dev", ["/dev/sdc", "3:0:1:2"])
@pytest.mark.usefixtures("scsi_dev")
def test_pscsi(cfs, dev):
    so = PSCSIStorageObject("pt1", dev=dev)
    assert so.path == str(cfs.path("core", "pscsi_0", "pt1"))
    assert cfs.writes_to(so.path, "control") == [
        "scsi_host_id=3,scsi_channel_id=0,scsi_target_id=1,scsi_lun_id=2",
    ]
    assert cfs.writes_to(so.path, "wwn", "vpd_unit_serial") == []
    assert so.udev_path == "/dev/sdc"
    assert (so.host_id, so.channel_id, so.target_id, so.lun) == (3, 0, 1, 2)
    assert so.vendor == "QEMU"
    assert so.model == "QEMU HARDDISK"
    assert so.revision == "2.5+"
    assert so.wwn == "QM00005"
    assert so.alua_supported is False
    assert list(so.alua_tpgs) == []
    d = so.dump()
    assert d["dev"] == "/dev/sdc"
    assert d["alua_tpgs"] == []


def test_pscsi_set_wwn_is_ignored(scsi_dev):
    so = PSCSIStorageObject("pt1", dev=scsi_dev)
    so.wwn = WWN
    assert so.wwn == "QM00005"


@pytest.mark.usefixtures("scsi_dev")
def test_pscsi_bad_dev():
    with pytest.raises(RTSLibError, match="not in H:C:T:L format: /dev/nope"):
        PSCSIStorageObject("pt1", dev="/dev/nope")


def test_pscsi_in_use(fake_udev, scsi_dev):
    fake_udev.in_use.add(scsi_dev)
    with pytest.raises(RTSLibError, match=r"device /dev/sdc \(SCSI 3:0:1:2\) is already in use"):
        PSCSIStorageObject("pt1", dev=scsi_dev)


# -- user (tcmu) --------------------------------------------------------------


def test_user(cfs):
    so = UserBackedStorageObject(
        "rbd1",
        config="rbd/pool/image",
        size=1 << 30,
        hw_max_sectors=1024,
        control="max_data_area_mb=64",
        wwn=WWN,
    )
    assert so.path == str(cfs.path("core", "user_0", "rbd1"))
    assert cfs.writes_to(so.path, "control") == [
        "dev_config=rbd/pool/image",
        f"dev_size={1 << 30}",
        "hw_max_sectors=1024",
        "max_data_area_mb=64",
    ]
    assert so.config == "rbd/pool/image"
    assert so.size == 1 << 30
    assert so.hw_max_sectors == 1024
    assert so.control_tuples == "max_data_area_mb=64,hw_block_size=512,data_pages_per_blk=1"
    assert so.alua_supported is False
    d = so.dump()
    assert d["config"] == "rbd/pool/image"
    assert d["control"] == so.control_tuples
    assert d["hw_max_sectors"] == 1024
    assert d["wwn"] == WWN


def test_user_restore_roundtrip():
    """dump() output is accepted by the constructor (as restore() does)."""
    so = UserBackedStorageObject(
        "rbd1",
        config="rbd/pool/image",
        size=4096,
        control="hw_block_size=4096",
    )
    d = so.dump()
    so.delete()
    for key in ("attributes", "plugin", "alua_tpgs"):
        d.pop(key)
    again = UserBackedStorageObject(**d)
    assert (
        again.dump()["control"] == "max_data_area_mb=1024,hw_block_size=4096,data_pages_per_blk=1"
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"size": 4096}, "'size' and 'config' must be set"),
        ({"size": 4096, "config": "nohandler"}, "must contain a '/'"),
        ({"size": 4096, "config": "rbd/a:b"}, "':' not allowed"),
    ],
)
def test_user_invalid(cfs, kwargs, message):
    with pytest.raises(RTSLibError, match=message):
        UserBackedStorageObject("rbd1", **kwargs)
    assert list(cfs.path("core").glob("user_*")) == []


# -- StorageObject class methods and the factory ----------------------------


def test_all_and_so_from_path(backing_file, block_dev):
    a = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    b = RDMCPStorageObject("b", size=4096)
    c = BlockStorageObject("c", dev=block_dev)
    found = sorted(StorageObject.all(), key=lambda so: so.name)
    assert found == [a, b, c]
    assert [type(so) for so in found] == [
        FileIOStorageObject,
        RDMCPStorageObject,
        BlockStorageObject,
    ]
    assert StorageObject.so_from_path(b.path) == b


def test_equality_ignores_index(backing_file):
    a = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert a == FileIOStorageObject("a", index=0)
    assert a != RDMCPStorageObject("a", size=4096)
    assert hash(a) == hash(FileIOStorageObject("a"))


def test_factory_file(backing_file):
    so = StorageObjectFactory(str(backing_file))
    assert isinstance(so, FileIOStorageObject)
    assert so.name == "disk.img"
    assert so.size == 4096


def test_factory_block(block_dev, monkeypatch):
    monkeypatch.setattr(tcm.Path, "is_block_device", lambda p: str(p) == block_dev)
    so = StorageObjectFactory(block_dev)
    assert isinstance(so, BlockStorageObject)
    assert so.name == "sdb"


def test_factory_missing(tmp_path):
    with pytest.raises(RTSLibError, match="Can't create storageobject from path"):
        StorageObjectFactory(str(tmp_path / "missing"))


# -- deletion -------------------------------------------------------------


def test_delete(fileio, cfs):
    fileio.delete()
    assert not fileio.exists
    assert not cfs.path("core", "fileio_0").exists()
    assert tcm.bs_cache == {}


def test_delete_removes_luns(fileio, tpg):
    LUN(tpg, 0, fileio)
    LUN(tpg, 1, fileio)
    assert fileio.status == "activated"
    assert len(list(fileio.attached_luns)) == 2
    fileio.delete()
    assert list(tpg.luns) == []


def test_attached_luns_other_lun_deleted_concurrently(fileio, tpg, monkeypatch):
    """Another process deletes another storage object with its LUN."""
    mine = LUN(tpg, 0, fileio)
    theirs = LUN(tpg, 1, RDMCPStorageObject("ram1", size=4096))
    real_listdir = os.listdir
    pending = [theirs.storage_object]

    def listdir(path):
        if os.fspath(path) == theirs.path and pending:
            pending.pop().delete()
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    assert list(fileio.attached_luns) == [mine]
    assert not theirs.exists


def test_attached_luns_link_deleted_concurrently(fileio, tpg, monkeypatch):
    """Another LUN is deleted between finding its link and following it."""
    mine = LUN(tpg, 0, fileio)
    theirs = LUN(tpg, 1, RDMCPStorageObject("ram1", size=4096))
    real_islink = os.path.islink
    pending = [theirs.storage_object]

    def islink(path):
        result = real_islink(path)
        if os.fspath(path).startswith(theirs.path + "/") and result and pending:
            pending.pop().delete()
        return result

    monkeypatch.setattr(os.path, "islink", islink)
    assert list(fileio.attached_luns) == [mine]
    assert not pending


def test_attached_luns_target_deleted_concurrently(fileio, target, tpg, monkeypatch):
    """Another process deletes the target: the walk must not create it again."""
    lun = LUN(tpg, 0, fileio)
    real_stat = os.stat
    pending = [target]

    def stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if os.fspath(path).startswith(lun.path) and pending:
            pending.pop().delete()
        return result

    monkeypatch.setattr(os, "stat", stat)
    assert list(fileio.attached_luns) == []
    assert not target.exists


def test_attached_luns_single_tpg_target_deleted_concurrently(fileio, monkeypatch):
    """Without tpgts, TPG() lists the target directory, which may be gone."""
    target = Target(FabricModule("loopback"))
    LUN(TPG(target, 1), 0, fileio)
    real_init = Target.__init__
    pending = [target]

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        if pending:
            pending.pop().delete()

    monkeypatch.setattr(Target, "__init__", init)
    assert list(fileio.attached_luns) == []
    assert not pending


def test_delete_removes_user_alua_groups(fileio, cfs):
    from rtslib import ALUATargetPortGroup

    ALUATargetPortGroup(fileio, "group1", 5)
    fileio.delete()
    assert not cfs.path("core", "fileio_0").exists()


@pytest.mark.usefixtures("fileio")
def test_delete_and_save(rtsroot, save_file):
    rtsroot.save_to_file()
    other = RDMCPStorageObject("ram1", size=4096)
    rtsroot.save_to_file()
    other.delete(save=True)
    import json

    saved = json.loads(Path(save_file).read_text())
    assert [so["name"] for so in saved["storage_objects"]] == ["disk1"]


# -- backstore index allocation -------------------------------------------


def test_backstore_indexes(cfs, backing_file):
    a = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    b = FileIOStorageObject("b", dev=str(backing_file), size=4096)
    r = RDMCPStorageObject("r", size=4096)
    assert so_dir(cfs, a) == "core/fileio_0/a"
    assert so_dir(cfs, b) == "core/fileio_1/b"
    # Indexes are shared between backstore types
    assert so_dir(cfs, r) == "core/rd_mcp_2/r"
    a.delete()
    c = FileIOStorageObject("c", dev=str(backing_file), size=4096)
    assert so_dir(cfs, c) == "core/fileio_0/c"


def test_backstore_cache_is_loaded_from_configfs(cfs, backing_file):
    FileIOStorageObject("a", dev=str(backing_file), size=4096, index=7)
    tcm.bs_cache.clear()
    so = FileIOStorageObject("a")
    assert so_dir(cfs, so) == "core/fileio_7/a"
    assert tcm.bs_cache == {"fileio/a": 7}
    b = FileIOStorageObject("b", dev=str(backing_file), size=4096)
    assert so_dir(cfs, b) == "core/fileio_0/b"


def test_invalidate_caches(rtsroot, backing_file):
    FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert tcm.bs_cache
    rtsroot.invalidate_caches()
    assert tcm.bs_cache == {}
    assert FileIOStorageObject("a").name == "a"


def test_backstore_lock(monkeypatch, backing_file):
    """
    Index allocation holds an exclusive flock on the lock file, which
    other processes see, and releases it.
    """
    calls = []
    real_flock = fcntl.flock

    def flock(fd, op):
        calls.append(op)
        real_flock(fd, op)
        if op == fcntl.LOCK_EX:
            # A different open file description cannot get the lock now
            with Path(tcm.lock_file).open() as other, pytest.raises(BlockingIOError):
                real_flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    monkeypatch.setattr(tcm.fcntl, "flock", flock)
    FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert calls == [fcntl.LOCK_EX, fcntl.LOCK_UN]


def test_backstore_lock_not_needed_with_index(monkeypatch, backing_file):
    monkeypatch.setattr(tcm.fcntl, "flock", lambda _fd, _op: pytest.fail("locked"))
    FileIOStorageObject("a", dev=str(backing_file), size=4096, index=3)


def test_no_free_backstore_index(monkeypatch, backing_file):
    calls = []
    real_flock = fcntl.flock

    def flock(fd, op):
        calls.append(op)
        real_flock(fd, op)

    monkeypatch.setattr(tcm.fcntl, "flock", flock)
    # Shrink the index space to two entries, both in use
    monkeypatch.setattr(tcm, "range", lambda _n: range(2), raising=False)
    tcm.bs_cache.update({"fileio/x": 0, "fileio/y": 1})
    with pytest.raises(RTSLibError, match="No available backstore index"):
        FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert calls == [fcntl.LOCK_EX, fcntl.LOCK_UN]


def test_failed_create_does_not_leak_cache_entry(cfs, backing_file):
    """Another process takes the HBA after the cache was loaded."""
    tcm.bs_cache["block/other"] = 1
    cfs.path("core", "fileio_0").mkdir()
    cfs.path("core", "fileio_0", "x").mkdir()
    with pytest.raises(RTSLibError, match="already exists"):
        FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert tcm.bs_cache == {"block/other": 1}


def test_stale_hba_taken_concurrently(cfs, backing_file, monkeypatch):
    """Another process creates a storage object in the stale HBA first."""
    cfs.path("core", "fileio_0").mkdir()

    def rmdir(path):
        raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), str(path))

    monkeypatch.setattr(Path, "rmdir", rmdir)
    with pytest.raises(RTSLibError, match="already exists"):
        FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert tcm.bs_cache == {}


def test_stale_hba_is_reused(cfs, backing_file):
    """An HBA without device is left behind, e.g. by a crash."""
    cfs.path("core", "fileio_0").mkdir()
    so = FileIOStorageObject("a", dev=str(backing_file), size=4096)
    assert so_dir(cfs, so) == "core/fileio_0/a"


# -- persistent reservations (APTPL) ----------------------------------------

APTPL = (
    # Written by the kernel: core_scsi3_update_aptpl_buf()
    "PR_REG_START: 0\n"
    "initiator_fabric=iSCSI\n"
    "initiator_node=iqn.1994-05.com.redhat:client1\n"
    "sa_res_key=1234\n"
    "res_holder=1\n"
    "res_type=0b\n"
    "res_scope=00\n"
    "res_all_tg_pt=0\n"
    "mapped_lun=0\n"
    "target_fabric=iSCSI\n"
    "target_node=iqn.2003-01.org.linux-iscsi.t:sn.1\n"
    "tpgt=1\n"
    "port_rtpi=1\n"
    "target_lun=0\n"
    "PR_REG_END: 0\n"
    "PR_REG_START: 1\n"
    "initiator_fabric=iSCSI\n"
    "initiator_node=iqn.1994-05.com.redhat:client2\n"
    "sa_res_key=5678\n"
    "res_holder=0\n"
    "res_all_tg_pt=0\n"
    "mapped_lun=0\n"
    "target_fabric=iSCSI\n"
    "target_node=iqn.2003-01.org.linux-iscsi.t:sn.1\n"
    "tpgt=1\n"
    "port_rtpi=1\n"
    "target_lun=0\n"
    "PR_REG_END: 1\n"
)


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("res_type=0b", "res_type=11"),
        ("res_scope=00", "res_scope=0"),
        ("res_type=5", "res_type=5"),
        ("res_type=zz", "res_type=zz"),
        ("sa_res_key=10", "sa_res_key=10"),
        ("PR_REG_START:", "PR_REG_START:"),
    ],
)
def test_aptpl_field(field, expected):
    assert StorageObject._aptpl_field(field) == expected


def test_aptpl_is_restored(cfs, dbroot, backing_file):
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(APTPL)
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    writes = cfs.writes_to(so.path, "pr", "res_aptpl_metadata")
    assert len(writes) == 2
    first = writes[0].split(",")
    assert "initiator_node=iqn.1994-05.com.redhat:client1" in first
    assert "res_type=11" in first
    assert "res_scope=0" in first
    assert first.index("sa_res_key=1234") < first.index("target_lun=0")
    second = writes[1].split(",")
    assert "initiator_node=iqn.1994-05.com.redhat:client2" in second
    assert "res_holder=0" in second


def test_aptpl_counters_are_not_restored(cfs, dbroot, backing_file):
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(APTPL)
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    for write in cfs.writes_to(so.path, "pr", "res_aptpl_metadata"):
        assert all("=" in field for field in write.split(","))


def test_aptpl_rejected_registration_is_skipped(cfs, dbroot, backing_file, caplog):
    """The kernel rejects a registration without sa_res_key."""
    broken = APTPL.replace("sa_res_key=1234\n", "")
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(broken)
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    assert so.exists
    writes = cfs.writes_to(so.path, "pr", "res_aptpl_metadata")
    assert len(writes) == 2
    assert "initiator_node=iqn.1994-05.com.redhat:client2" in writes[1].split(",")
    assert "skipping APTPL registration" in caplog.text
    assert "fileio/disk1" in caplog.text
    assert "initiator_node=iqn.1994-05.com.redhat:client1" in caplog.text


def test_aptpl_invalid_value_is_skipped(cfs, dbroot, backing_file, caplog):
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(APTPL.replace("res_type=0b", "res_type=zz"))
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    assert so.exists
    assert len(cfs.writes_to(so.path, "pr", "res_aptpl_metadata")) == 2
    assert "skipping APTPL registration" in caplog.text


def test_aptpl_lines_outside_registrations_are_ignored(cfs, dbroot, backing_file):
    """A broken file must not change or repeat an earlier registration."""
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(APTPL + "stray=1\nPR_REG_END: 1\n")
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    writes = cfs.writes_to(so.path, "pr", "res_aptpl_metadata")
    assert len(writes) == 2
    assert not any("stray" in write for write in writes)


@pytest.mark.parametrize("content", ["", "\n  \n"])
def test_aptpl_empty_file(cfs, dbroot, backing_file, content):
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text(content)
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    assert cfs.writes_to(so.path, "pr", "res_aptpl_metadata") == []


def test_aptpl_other_content_is_ignored(cfs, dbroot, backing_file):
    Path(dbroot, "pr", f"aptpl_{WWN}").write_text("garbage\n")
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    assert cfs.writes_to(so.path, "pr", "res_aptpl_metadata") == []


def test_aptpl_missing_file(cfs, backing_file):
    so = FileIOStorageObject("disk1", dev=str(backing_file), size=4096, wwn=WWN)
    assert cfs.writes_to(so.path, "pr", "res_aptpl_metadata") == []
