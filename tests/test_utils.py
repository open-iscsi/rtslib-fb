"""
Tests of rtslib.utils: WWN handling, file helpers, auth attributes, kernel
module and configfs mount helpers, and the udev helpers.
"""

import errno
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import pyudev

from rtslib import utils
from rtslib.utils import RTSLibError

# -- fread / fwrite -----------------------------------------------------------


def test_fwrite_fread_roundtrip(tmp_path):
    path = tmp_path / "f"
    utils.fwrite(path, "hello\n")
    assert path.read_text() == "hello\n"
    assert utils.fread(path) == "hello"
    assert utils.fread(str(path)) == "hello"


def test_fwrite_converts_to_str(tmp_path):
    utils.fwrite(tmp_path / "f", 42)
    assert utils.fread(tmp_path / "f") == "42"


def test_fread_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        utils.fread(tmp_path / "missing")


# -- WWNs -------------------------------------------------------------------


@pytest.mark.parametrize("wwn_type", ["free", "unit_serial", "iqn", "naa", "eui"])
def test_generate_wwn_is_valid(wwn_type):
    wwn = utils.generate_wwn(wwn_type)
    assert utils.normalize_wwn([wwn_type], wwn) == (wwn, wwn_type)


def test_generate_wwn_case_insensitive_type():
    assert utils.generate_wwn("NAA").startswith("naa.5001405")


def test_generate_wwn_unknown_type():
    with pytest.raises(ValueError, match="Unknown WWN type"):
        utils.generate_wwn("fcp")


def test_generate_iqn_uses_host_and_arch(monkeypatch):
    monkeypatch.setattr(utils.socket, "gethostname", lambda: "My_Host.example.com")
    monkeypatch.setattr(utils.os, "uname", lambda: ("Linux", "h", "6.19", "#1", "x86_64"))
    wwn = utils.generate_wwn("iqn")
    assert re.fullmatch(r"iqn\.2003-01\.org\.linux-iscsi\.myhost\.x8664:sn\.[0-9a-f]{12}", wwn)


def test_generate_wwns_are_unique():
    assert utils.generate_wwn("naa") != utils.generate_wwn("naa")


def test_colonize():
    assert utils.colonize("20000024ff3a4b5c") == "20:00:00:24:ff:3a:4b:5c"
    assert utils.colonize("abc") == "ab:c"
    assert utils.colonize("") == ""


@pytest.mark.parametrize(
    ("types", "wwn", "expected"),
    [
        (["naa"], "naa.5001405123456789", ("naa.5001405123456789", "naa")),
        (["naa"], "0x5001405123456789", ("naa.5001405123456789", "naa")),
        (["naa"], "50:01:40:51:23:45:67:89", ("naa.5001405123456789", "naa")),
        (["naa"], "5001-4051-2345-6789", ("naa.5001405123456789", "naa")),
        (["naa"], "  NAA.5001405ABCDEF012 ", ("naa.5001405abcdef012", "naa")),
        (["eui"], "eui.0011223344556677", ("eui.0011223344556677", "eui")),
        (["eui"], "0011223344556677", ("eui.0011223344556677", "eui")),
        (["ib"], "0x" + "fe80" * 8, ("ib." + "fe80" * 8, "ib")),
        (["iqn"], "iqn.2003-01.org.example:disk1", ("iqn.2003-01.org.example:disk1", "iqn")),
        (["iqn"], "IQN.2003-01.ORG.Example:Disk1", ("iqn.2003-01.org.example:disk1", "iqn")),
        (
            ["unit_serial"],
            "b5c8e1a6-1b0a-4d77-9d6a-0f5b4bbd9a51",
            ("b5c8e1a6-1b0a-4d77-9d6a-0f5b4bbd9a51", "unit_serial"),
        ),
        (["free"], "anything at all", ("anything at all", "free")),
        # The first type that matches wins
        (["iqn", "naa", "eui"], "naa.5001405123456789", ("naa.5001405123456789", "naa")),
    ],
)
def test_normalize_wwn(types, wwn, expected):
    assert utils.normalize_wwn(types, wwn) == expected


@pytest.mark.parametrize(
    ("types", "wwn"),
    [
        (["iqn"], "iqn.2003-01.org.example:disk 1"),  # space
        (["iqn"], "iqn.2003-01.org.example:disk_1"),  # underscore
        (["iqn"], "iqn.03-01.org.example:disk1"),  # bad date
        (["naa"], "naa.4001405123456789"),  # bad NAA type
        (["naa"], "naa.500140512345678"),  # too short
        (["eui"], "eui.00112233445566"),
        (["ib"], "ib.1234"),
        (["unit_serial"], "not-a-uuid"),
        (["iqn", "naa"], "eui.0011223344556677"),
    ],
)
def test_normalize_wwn_invalid(types, wwn):
    with pytest.raises(RTSLibError, match="WWN not valid as"):
        utils.normalize_wwn(types, wwn)


# -- small helpers ----------------------------------------------------------


def test_dict_remove():
    d = {"a": 1, "b": 2, "c": 3}
    utils.dict_remove(d, ("a", "c", "missing"))
    assert d == {"b": 2}


def test_ignored():
    with utils.ignored(KeyError):
        raise KeyError("x")
    with pytest.raises(ValueError, match="x"), utils.ignored(KeyError):
        raise ValueError("x")


class _Node:
    """Just enough of a CFSNode for the auth helpers."""

    def __init__(self, path):
        self.path = str(path)

    def _check_self(self):
        pass


@pytest.fixture
def auth_node(tmp_path):
    (tmp_path / "auth").mkdir()
    (tmp_path / "auth" / "userid").write_text("NULL\n")
    return _Node(tmp_path)


def test_get_auth_attr_null_is_empty(auth_node):
    assert utils._get_auth_attr(auth_node, "auth/userid") == ""


def test_get_auth_attr_value(auth_node):
    utils.fwrite(f"{auth_node.path}/auth/userid", "alice\n")
    assert utils._get_auth_attr(auth_node, "auth/userid") == "alice"


def test_get_auth_attr_missing(auth_node):
    with pytest.raises(FileNotFoundError):
        utils._get_auth_attr(auth_node, "auth/missing")
    assert utils._get_auth_attr(auth_node, "auth/missing", ignore=True) is None


def test_set_auth_attr(auth_node):
    utils._set_auth_attr(auth_node, "  bob  ", "auth/userid")
    assert utils.fread(f"{auth_node.path}/auth/userid") == "bob"
    utils._set_auth_attr(auth_node, "", "auth/userid")
    assert utils.fread(f"{auth_node.path}/auth/userid") == "NULL"


def test_set_auth_attr_rejects(auth_node):
    with pytest.raises(RTSLibError, match="not a permitted value"):
        utils._set_auth_attr(auth_node, "NULL", "auth/userid")
    with pytest.raises(RTSLibError, match="maximum length of 255"):
        utils._set_auth_attr(auth_node, "x" * 256, "auth/userid")
    utils._set_auth_attr(auth_node, "x" * 255, "auth/userid")


def test_set_auth_attr_missing(auth_node):
    with pytest.raises(FileNotFoundError):
        utils._set_auth_attr(auth_node, "x", "nodir/userid")
    utils._set_auth_attr(auth_node, "x", "nodir/userid", ignore=True)


def test_set_attributes_and_parameters_collect_errors():
    calls = []

    class Obj:
        def set_attribute(self, name, value):
            if name == "bad":
                raise RTSLibError(f"Cannot find attribute: {name}")
            calls.append((name, value))

        set_parameter = set_attribute

    errors = []
    utils.set_attributes(Obj(), {"good": 1, "bad": 2}, errors.append)
    utils.set_parameters(Obj(), {"p": "v"}, errors.append)
    assert calls == [("good", 1), ("p", "v")]
    assert errors == ["Cannot find attribute: bad"]


# -- kernel modules and configfs mount --------------------------------------


def test_list_loaded_kernel_modules(monkeypatch):
    proc_modules = (
        "target_core_mod 450560 3 iscsi_target_mod, Live 0x0\n"
        "iscsi_target_mod 380928 1 - Live 0x0\n"
    )
    monkeypatch.setattr(utils, "fread", lambda _path: proc_modules.strip())
    assert utils.list_loaded_kernel_modules() == ["target_core_mod", "iscsi_target_mod"]


@pytest.fixture
def loaded(monkeypatch):
    modules = ["target_core_mod", "xen_scsiback"]
    monkeypatch.setattr(utils, "list_loaded_kernel_modules", lambda: modules)
    return modules


@pytest.mark.parametrize("module", ["target_core_mod", "xen-scsiback"])
@pytest.mark.usefixtures("loaded")
def test_modprobe_already_loaded(monkeypatch, module):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: calls.append(cmd))
    utils.modprobe(module)
    assert calls == []


@pytest.mark.usefixtures("loaded")
def test_modprobe_loads(monkeypatch):
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    utils.modprobe("iscsi_target_mod")
    assert calls == [["modprobe", "iscsi_target_mod"]]


@pytest.mark.usefixtures("loaded")
def test_modprobe_fails(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda _cmd, **_kw: SimpleNamespace(
            returncode=1,
            stderr=b"modprobe: FATAL: Module foo not found.\n",
        ),
    )
    with pytest.raises(RTSLibError, match=r"Could not load module foo: .*not found\.$"):
        utils.modprobe("foo")


@pytest.mark.usefixtures("loaded")
def test_modprobe_missing_binary(monkeypatch):
    def run(_cmd, **_kwargs):
        raise FileNotFoundError(errno.ENOENT, "No such file", "modprobe")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RTSLibError, match="Could not load module foo"):
        utils.modprobe("foo")


@pytest.fixture
def mounted(monkeypatch):
    """Control whether /sys/kernel/config looks mounted."""
    state = {"mounted": False}
    orig = Path.is_mount

    def is_mount(path):
        if str(path) == "/sys/kernel/config":
            return state["mounted"]
        return orig(path)

    monkeypatch.setattr(Path, "is_mount", is_mount)
    return state


def test_mount_configfs_already_mounted(mounted, monkeypatch):
    mounted["mounted"] = True
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("ran mount"))
    utils.mount_configfs()


def test_mount_configfs_mounts(mounted, monkeypatch):
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        mounted["mounted"] = True
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    utils.mount_configfs()
    assert calls == [["mount", "-t", "configfs", "none", "/sys/kernel/config"]]


@pytest.mark.usefixtures("mounted")
def test_mount_configfs_fails(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda _cmd, **_kw: SimpleNamespace(returncode=32, stderr=b""),
    )
    with pytest.raises(RTSLibError, match="Cannot mount configfs"):
        utils.mount_configfs()


def test_mount_configfs_lost_race(mounted, monkeypatch):
    """mount fails because someone else mounted it meanwhile: fine."""

    def run(_cmd, **_kwargs):
        mounted["mounted"] = True
        return SimpleNamespace(returncode=32, stderr=b"already mounted")

    monkeypatch.setattr(subprocess, "run", run)
    utils.mount_configfs()


# -- udev helpers ---------------------------------------------------------


class FakeAttributes(dict):
    def asint(self, name):
        return int(self[name])


class FakeDevice:
    def __init__(
        self,
        subsystem="block",
        attributes=None,
        devtype="disk",
        parent=None,
        sys_name="sda",
        device_node="/dev/sda",
    ):
        self.subsystem = subsystem
        self.attributes = FakeAttributes(attributes or {})
        self._devtype = devtype
        self.parent = parent
        self.sys_name = sys_name
        self.device_node = device_node

    def __getitem__(self, key):
        assert key == "DEVTYPE"
        return self._devtype

    def find_parent(self, subsystem):  # noqa: ARG002 (called by keyword)
        return self.parent


@pytest.fixture
def udev(monkeypatch):
    """
    A fake udev database: maps device files and (subsystem, name) to
    FakeDevice objects.
    """
    db = SimpleNamespace(files={}, names={}, children={})

    def from_device_file(_context, path):
        if path not in db.files:
            raise pyudev.DeviceNotFoundByFileError(path)
        return db.files[path]

    def from_name(_context, subsystem, name):
        if (subsystem, name) not in db.names:
            raise pyudev.DeviceNotFoundByNameError(subsystem, name)
        return db.names[(subsystem, name)]

    monkeypatch.setattr(pyudev.Device, "from_device_file", from_device_file)
    monkeypatch.setattr(pyudev.Devices, "from_device_file", from_device_file)
    monkeypatch.setattr(pyudev.Device, "from_name", from_name)
    monkeypatch.setattr(
        utils._CONTEXT,
        "list_devices",
        lambda subsystem, parent: db.children.get(parent, []),  # noqa: ARG005 (called by keyword)
        raising=False,
    )
    return db


def test_get_blockdev_type(udev):
    udev.files["/dev/sda"] = FakeDevice(attributes={"device/type": "0"})
    udev.files["/dev/sr0"] = FakeDevice(attributes={"device/type": "5"})
    udev.files["/dev/vda"] = FakeDevice()  # no device/type: assume disk
    udev.files["/dev/tty0"] = FakeDevice(subsystem="tty")
    assert utils.get_blockdev_type("/dev/sda") == 0
    assert utils.get_blockdev_type("/dev/sr0") == 5
    assert utils.get_blockdev_type("/dev/vda") == 0
    assert utils.get_blockdev_type("/dev/tty0") is None
    assert utils.get_blockdev_type("/dev/missing") is None


def test_get_blockdev_type_regular_file(tmp_path):
    """Real pyudev: a regular file is not a block device."""
    path = tmp_path / "file"
    path.write_text("x")
    assert utils.get_blockdev_type(str(path)) is None


def test_get_size_for_dev():
    disk = FakeDevice(attributes={"size": "2048", "queue/logical_block_size": "4096"})
    assert utils._get_size_for_dev(disk) == 2048 * 512 // 4096
    part = FakeDevice(attributes={"size": "1024"}, devtype="partition", parent=disk)
    assert utils._get_size_for_dev(part) == 1024 * 512 // 4096
    assert utils._get_size_for_dev(FakeDevice(attributes={})) == 0
    assert utils._get_size_for_dev(FakeDevice(attributes={"size": "8"})) == 0


def test_get_size_for_blk_dev(udev, tmp_path):
    link = tmp_path / "by-id"
    link.symlink_to("/dev/sda")
    udev.files["/dev/sda"] = FakeDevice(
        attributes={"size": "4096", "queue/logical_block_size": "512"},
    )
    assert utils.get_size_for_blk_dev(link) == 4096
    assert utils.get_block_size is utils.get_size_for_blk_dev


def test_get_size_for_disk_name(udev):
    udev.names[("block", "cciss!c0d0")] = FakeDevice(
        attributes={"size": "100", "queue/logical_block_size": "512"},
    )
    assert utils.get_size_for_disk_name("cciss/c0d0") == 100
    with pytest.raises(pyudev.DeviceNotFoundError):
        utils.get_size_for_disk_name("nvme0n1p1")
    with pytest.raises(pyudev.DeviceNotFoundError):
        utils.get_size_for_disk_name("mapper!x")


def test_convert_scsi_path_to_hctl(udev):
    scsi = FakeDevice(subsystem="scsi", sys_name="2:0:1:3")
    udev.files["/dev/sdb"] = FakeDevice(parent=scsi)
    assert utils.convert_scsi_path_to_hctl("/dev/sdb") == [2, 0, 1, 3]
    with pytest.raises(RTSLibError, match="Could not convert scsi path to hctl"):
        utils.convert_scsi_path_to_hctl("/dev/missing")


def test_convert_scsi_hctl_to_path(udev):
    scsi = FakeDevice(subsystem="scsi", sys_name="2:0:1:3")
    udev.names[("scsi", "2:0:1:3")] = scsi
    udev.children[scsi] = [FakeDevice(device_node="/dev/sdb")]
    assert utils.convert_scsi_hctl_to_path(2, 0, "1", 3) == "/dev/sdb"
    with pytest.raises(RTSLibError, match="must be integers"):
        utils.convert_scsi_hctl_to_path("a", 0, 0, 0)
    with pytest.raises(RTSLibError, match="Could not find path"):
        utils.convert_scsi_hctl_to_path(9, 9, 9, 9)


def test_convert_scsi_hctl_to_path_no_block_device(udev):
    scsi = FakeDevice(subsystem="scsi", sys_name="2:0:0:0")
    udev.names[("scsi", "2:0:0:0")] = scsi
    assert utils.convert_scsi_hctl_to_path(2, 0, 0, 0) == ""


def test_is_dev_in_use(udev, tmp_path, monkeypatch):
    dev = tmp_path / "sdz"
    dev.write_text("")
    udev.files[str(dev)] = FakeDevice()
    assert utils.is_dev_in_use(dev) is False

    flags = []
    real_open = os.open

    def busy_open(_path, flag, *_args):
        flags.append(flag)
        raise OSError(errno.EBUSY, "busy")

    monkeypatch.setattr(utils.os, "open", busy_open)
    assert utils.is_dev_in_use(dev) is True
    assert flags == [os.O_EXCL | os.O_NDELAY]

    udev.files[str(dev)] = FakeDevice(subsystem="scsi_generic")
    flags.clear()
    assert utils.is_dev_in_use(dev) is True
    assert flags == [os.O_EXCL | os.O_NDELAY | os.O_RDWR]
    monkeypatch.setattr(utils.os, "open", real_open)


def test_is_dev_in_use_missing_device(udev):
    udev.files["/dev/gone"] = FakeDevice()
    assert utils.is_dev_in_use("/dev/gone") is True
