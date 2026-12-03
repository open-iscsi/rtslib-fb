"""
A small emulation of the LIO configfs tree, for unit tests.

The tree is a real directory (under pytest's tmp_path), so that symlinks,
realpath() and stat() behave as they do on configfs. On top of it, the
pathlib methods rtslib uses are hooked for paths under the emulated tree:

- mkdir() creates the files and default groups the kernel would create.
- rmdir() follows configfs rules: EPERM on default groups, EBUSY when an
  item is the target of a symlink, ENOTEMPTY when user-created groups or
  symlinks are left inside (also inside nested default groups).
- symlink_to() only works where the kernel allows links (LUN -> device,
  mapped LUN -> LUN), with the kernel's checks.
- read_text() renders the files whose content the kernel computes (info,
  vpd_unit_serial, alua_access_type, ...).
- write_text() refuses to create files (EACCES, configfs has no create),
  refuses to write read-only attributes, and passes writes to store
  handlers that validate them like the kernel does.

The formats and error codes follow drivers/target/ in Linux 6.19; the
function each one copies is named next to it.

Everything here is rtslib-agnostic on purpose: it emulates the kernel, so
that the tests catch rtslib writing what the kernel would not accept.
"""

from __future__ import annotations

import errno
import os
import re
import resource
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

TARGET_CORE_VERSION = "v5.0"  # include/target/target_core_base.h

# Test data shared by the fixtures and the tests. It lives here, not in
# conftest.py: importing conftest would load it a second time as a module.
INITIATOR_IQN = "iqn.1994-05.com.redhat:client1"
TARGET_IQN = "iqn.2003-01.org.linux-iscsi.test.x8664:sn.0123456789ab"
PAGE_SIZE = resource.getpagesize()
INQUIRY_VENDOR_LEN = 8
INQUIRY_VPD_SERIAL_LEN = 254
MAX_ACL_TAG_SIZE = 64

RO = 0o444
RW = 0o644
WO = 0o200

BACKENDS = ("fileio", "iblock", "rd_mcp", "pscsi", "user")
# Backends with TRANSPORT_FLAG_PASSTHROUGH_ALUA
PASSTHROUGH_ALUA = ("pscsi", "user")

# ALUA strings, drivers/target/target_core_alua.c
ALUA_STATUSES = ("None", "Altered by Explicit STPG", "Altered by Implicit ALUA")
ALUA_STATES = (0, 1, 2, 3, 4, 14, 15)


@dataclass(frozen=True)
class FabricSpec:
    """What the emulated fabric module creates in configfs."""

    module: str
    tpg_enable: bool = True  # tfo->fabric_enable_tpg
    nexus: bool = False  # tcm_loop, vhost, xen-scsiback, usb_gadget
    iscsi: bool = False  # iscsi_target_configfs.c attributes
    version: bool = False  # a "version" fabric attribute, like tcm_loop_wwn_attrs


# configfs directory name -> fabric
FABRICS = {
    "iscsi": FabricSpec("iscsi_target_mod", iscsi=True),
    "loopback": FabricSpec("tcm_loop", tpg_enable=False, nexus=True, version=True),
    "vhost": FabricSpec("tcm_vhost", tpg_enable=False, nexus=True),
    "xen-pvscsi": FabricSpec("xen_scsiback", tpg_enable=False, nexus=True),
    "usb_gadget": FabricSpec("tcm_usb_gadget", nexus=True),
    "qla2xxx": FabricSpec("tcm_qla2xxx"),
    "efct": FabricSpec("efct"),
    "srpt": FabricSpec("ib_srpt"),
    "fc": FabricSpec("tcm_fc"),
    "sbp": FabricSpec("sbp_target"),
    "ibmvscsis": FabricSpec("ibmvscsis"),
}

CORE_MODULES = ("configfs", "target_core_mod")


def _err(code, path=None):
    """An OSError for errno code, of the matching subclass."""
    if path is None:
        return OSError(code, os.strerror(code))
    return OSError(code, os.strerror(code), str(path))


def _key(path):
    return os.path.abspath(os.fspath(path))


@dataclass
class BlockDevice:
    """A block device known to the emulated kernel."""

    name: str
    major: int = 8
    minor: int = 0
    size: int = 1 << 30


@dataclass
class ScsiDevice:
    """A SCSI device known to the emulated kernel (for pscsi)."""

    vendor: str = "ATA"
    model: str = "FAKE DISK"
    rev: str = "1.0"
    serial: str = "fake-serial-0001"


@dataclass
class Device:
    """State of core/$HBA/$DEV."""

    path: str
    plugin: str
    hba_id: int
    dev_id: int
    params: dict = field(default_factory=dict)
    configured: bool = False
    serial: str = ""
    vendor: str = "LIO-ORG"
    firmware_serial: bool = False


@dataclass
class TgPtGp:
    """State of core/$HBA/$DEV/alua/$GROUP."""

    path: str
    device: Device
    gp_id: int | None = None
    access_state: int = 0
    access_status: int = 0
    access_type: int = 3  # TPGS_IMPLICIT_ALUA | TPGS_EXPLICIT_ALUA


class FakeConfigFS:
    """
    Emulated /sys/kernel/config with target_core_mod loaded.

    @param base: directory that stands for "/" of the emulated system.
    """

    def __init__(self, base):
        self.base = Path(base).resolve()
        self.config_dir = self.base / "sys" / "kernel" / "config"
        self.root = self.config_dir / "target"
        self.default_dbroot = self.base / "var" / "target"
        self.config_dir.mkdir(parents=True)
        self.default_dbroot.mkdir(parents=True)

        # Kernel state
        self.loaded = set(CORE_MODULES) | {f.module for f in FABRICS.values()}
        self.unavailable = set()
        self.mounted = True
        self.dbroot = str(self.default_dbroot)
        self.devices = {}
        self.tg_pt_gps = {}
        self.lun_gps = {}
        self.sessions = {}
        self.block_devices = {}
        self.scsi_devices = {}
        # Kernel features that depend on the version
        self.features = {"vendor_id": True, "iblock_exclusive": True}

        # What tests look at
        self.writes = []
        self.modprobe_calls = []
        self.mount_calls = 0

        self._defaults = set()
        self._show = {}
        self._store = {}
        self._orig = {}
        self._make_root()

    # -- Public helpers for tests ---------------------------------------

    def install(self, monkeypatch):
        """Hook the pathlib methods, undone by monkeypatch at teardown."""

        def make(hook):
            # A plain function, so that it binds to the Path like a method
            def method(path, *args, **kwargs):
                return hook(path, *args, **kwargs)

            return method

        for name in ("mkdir", "rmdir", "read_text", "write_text", "symlink_to"):
            self._orig[name] = getattr(Path, name)
            monkeypatch.setattr(Path, name, make(getattr(self, f"_hook_{name}")))

    def path(self, *parts):
        """Absolute path of a configfs entry, given relative to target/."""
        return self.root.joinpath(*parts)

    def writes_to(self, *parts):
        """
        All values written to one configfs file, in order. The file is given
        relative to target/, or as an absolute path.
        """
        rel = self._rel(_key(self.path(*parts)))
        return [value for path, value in self.writes if path == rel]

    def read(self, *parts):
        """Read a configfs file the way userspace would see it."""
        return self.path(*parts).read_text()

    def poke(self, value, *parts):
        """Set a file's content directly, as the kernel would (no checks)."""
        key = _key(self.path(*parts))
        mode = os.stat(key).st_mode
        os.chmod(key, mode | stat.S_IWUSR)
        with open(key, "w") as f:
            f.write(value)
        os.chmod(key, mode)

    def add_block_device(self, dev_path, name, **kwargs):
        """Make a path resolve to a block device the kernel can open."""
        self.block_devices[os.path.realpath(dev_path)] = BlockDevice(name, **kwargs)

    def add_scsi_device(self, hctl, **kwargs):
        """Make a SCSI H:C:T:L exist for pscsi."""
        self.scsi_devices[tuple(hctl)] = ScsiDevice(**kwargs)

    def unload(self, module):
        """Simulate a module that is not loaded (modprobe can load it)."""
        self.loaded.discard(module)
        if module == "target_core_mod" and self.root.exists():
            shutil.rmtree(self.root)
            self._forget(_key(self.root))

    def modprobe(self, module):
        """Stand-in for rtslib.utils.modprobe."""
        from rtslib.utils import RTSLibError

        self.modprobe_calls.append(module)
        name = module.replace("-", "_")
        if name in self.loaded:
            return
        if name in self.unavailable:
            raise RTSLibError(f"Could not load module {module}: not found")
        self.loaded.add(name)
        if name == "target_core_mod":
            self._make_root()

    def mount_configfs(self):
        """Stand-in for rtslib.utils.mount_configfs."""
        from rtslib.utils import RTSLibError

        self.mount_calls += 1
        if self.mounted:
            return
        if "configfs" not in self.loaded:
            raise RTSLibError("Cannot mount configfs")
        self.mounted = True

    # -- Tree building ----------------------------------------------------

    def _inside(self, key):
        root = _key(self.root)
        return key == root or key.startswith(root + os.sep)

    def _rel(self, key):
        return os.path.relpath(key, _key(self.root))

    def _parts(self, key):
        rel = self._rel(key)
        return () if rel == "." else tuple(rel.split(os.sep))

    def _group(self, key, default=True):
        os.mkdir(key, 0o755)
        if default:
            self._defaults.add(key)
        return key

    def _attr(self, key, value="", mode=RW, show=None, store=None):
        with open(key, "w") as f:
            f.write(value)
        os.chmod(key, mode)
        self._defaults.add(key)
        if show is not None:
            self._show[key] = show
        if store is not None:
            self._store[key] = store

    def _attrs(self, parent, names, value="0", mode=RW):
        for name in names:
            self._attr(os.path.join(parent, name), value, mode)

    def _make_root(self):
        if "target_core_mod" not in self.loaded or self.root.exists():
            return
        # target_core_configfs.c: target_core_item_attrs + default groups
        root = self._group(_key(self.root))
        self._attr(
            os.path.join(root, "version"),
            f"Target Engine Core ConfigFS Infrastructure {TARGET_CORE_VERSION}"
            " on Linux/x86_64 on 6.19.0\n",
            RO,
        )
        self._attr(
            os.path.join(root, "dbroot"),
            show=lambda: f"{self.dbroot}\n",
            store=self._store_dbroot,
        )
        core = self._group(os.path.join(root, "core"))
        alua = self._group(os.path.join(core, "alua"))
        lu_gps = self._group(os.path.join(alua, "lu_gps"))
        self._group(os.path.join(lu_gps, "default_lu_gp"))

    def _forget(self, key):
        prefix = key + os.sep
        for table in (
            self._show,
            self._store,
            self.devices,
            self.tg_pt_gps,
            self.lun_gps,
            self.sessions,
        ):
            for k in [k for k in table if k == key or k.startswith(prefix)]:
                del table[k]
        self._defaults = {k for k in self._defaults if k != key and not k.startswith(prefix)}

    # -- pathlib hooks ------------------------------------------------------

    def _hook_mkdir(self, path, mode=0o777, parents=False, exist_ok=False, **kwargs):
        key = _key(path)
        if not self._inside(key):
            # kwargs: e.g. parent_mode, new in Python 3.15
            return self._orig["mkdir"](path, mode, parents, exist_ok, **kwargs)
        if os.path.lexists(key):
            if exist_ok and os.path.isdir(key):
                return None
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), key)
        if not os.path.isdir(os.path.dirname(key)):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), key)
        self._make_item(key)
        return None

    def _hook_rmdir(self, path):
        key = _key(path)
        if not self._inside(key) or os.path.islink(key) or not os.path.isdir(key):
            return self._orig["rmdir"](path)
        # fs/configfs/dir.c: configfs_rmdir()
        if key == _key(self.root) or key in self._defaults:
            raise _err(errno.EPERM, key)
        if any(True for _ in self._links_to(key)):
            raise _err(errno.EBUSY, key)
        self._detach_prep(key)
        self._drop_item(key)
        shutil.rmtree(key)
        self._forget(key)
        return None

    def _hook_symlink_to(self, path, target, target_is_directory=False):
        key = _key(path)
        if not self._inside(key):
            return self._orig["symlink_to"](path, target, target_is_directory)
        parent = os.path.dirname(key)
        target_key = os.path.realpath(os.path.join(parent, os.fspath(target)))
        kind = self._classify(self._parts(parent))
        if kind == "lun":
            self._link_lun(parent, target_key)
        elif kind == "mapped_lun":
            self._link_mapped_lun(parent, target_key)
        else:
            raise _err(errno.EPERM, key)
        os.symlink(target_key, key)
        return None

    def _hook_read_text(self, path, *args, **kwargs):
        key = _key(path)
        if not self._inside(key) or not os.path.isfile(key):
            return self._orig["read_text"](path, *args, **kwargs)
        if not os.stat(key).st_mode & stat.S_IRUSR:
            raise _err(errno.EACCES, key)
        show = self._show.get(key)
        if show is not None:
            return show()
        return self._orig["read_text"](path, *args, **kwargs)

    def _hook_write_text(self, path, data, *args, **kwargs):
        key = _key(path)
        if not self._inside(key):
            return self._orig["write_text"](path, data, *args, **kwargs)
        if not os.path.lexists(key):
            # configfs has no ->create: userspace cannot add files
            raise _err(errno.EACCES, key)
        if os.path.isdir(key):
            raise _err(errno.EISDIR, key)
        if not os.stat(key).st_mode & stat.S_IWUSR:
            raise _err(errno.EACCES, key)
        self.writes.append((self._rel(key), data))
        store = self._store.get(key)
        if store is not None:
            store(data)
        else:
            with open(key, "w") as f:
                f.write(data)
        return len(data)

    # -- configfs semantics ---------------------------------------------

    def _links(self):
        """All symlinks in the tree, as (link, resolved target)."""
        for dirpath, dirnames, filenames in os.walk(_key(self.root)):
            for name in dirnames + filenames:
                link = os.path.join(dirpath, name)
                if os.path.islink(link):
                    yield link, os.path.realpath(link)

    def _links_to(self, key):
        for link, target in self._links():
            if target == key:
                yield link

    def _detach_prep(self, key):
        # fs/configfs/dir.c: configfs_detach_prep()
        with os.scandir(key) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.path not in self._defaults:
                    raise _err(errno.ENOTEMPTY, key)
                if entry.is_dir():
                    self._detach_prep(entry.path)

    def _classify(self, parts):
        n = len(parts)
        if not parts:
            return None
        if parts[0] == "core":
            if n == 2:
                return "hba"
            if n == 3:
                return "device"
            if n == 5 and parts[3] == "alua":
                return "tg_pt_gp"
            return None
        kinds = {1: "fabric", 2: "wwn", 3: "tpg"}
        if n in kinds:
            return kinds[n]
        if n == 5 and parts[3] in ("lun", "acls", "np"):
            return {"lun": "lun", "acls": "nacl", "np": "np"}[parts[3]]
        if n == 6 and parts[3] == "acls":
            return "mapped_lun"
        return None

    def _make_item(self, key):
        parts = self._parts(key)
        kind = self._classify(parts)
        if kind is None:
            raise _err(errno.EPERM, key)
        getattr(self, f"_make_{kind}")(key, parts)

    def _drop_item(self, key):
        parts = self._parts(key)
        if self._classify(parts) == "tg_pt_gp":
            # core_alua_free_tg_pt_gp(): members go back to the default group
            name = parts[-1]
            for lun, gp in self.lun_gps.items():
                if gp == name and self._lun_device(lun) is self.tg_pt_gps[key].device:
                    self.lun_gps[lun] = "default_tg_pt_gp"

    # -- core/ -----------------------------------------------------------

    def _make_hba(self, key, parts):
        # target_core_configfs.c: target_core_call_addhbatotarget()
        m = re.fullmatch(r"(.+)_(\d+)", parts[1])
        if not m or m.group(1) not in BACKENDS:
            raise _err(errno.EINVAL, key)
        self._group(key, default=False)
        self._attr(
            os.path.join(key, "hba_info"),
            f"HBA Index: {m.group(2)} plugin: {m.group(1)} version: {TARGET_CORE_VERSION}\n",
            RO,
        )
        self._attr(os.path.join(key, "hba_mode"), "0\n")

    def _make_device(self, key, parts):
        plugin, hba_id = parts[1].rsplit("_", 1)
        siblings = [
            d for d in self.devices.values() if d.hba_id == int(hba_id) and d.plugin == plugin
        ]
        dev = Device(key, plugin, int(hba_id), len(siblings))
        self.devices[key] = dev
        self._group(key, default=False)

        # target_core_configfs.c: target_core_dev_attrs
        self._attr(os.path.join(key, "info"), mode=RO, show=lambda: self._show_info(dev))
        self._attr(
            os.path.join(key, "control"),
            mode=WO,
            store=lambda v: self._store_control(dev, v),
        )
        self._attr(
            os.path.join(key, "enable"),
            show=lambda: f"{int(dev.configured)}\n",
            store=lambda v: self._store_enable(dev, v),
        )
        self._attr(os.path.join(key, "alias"))
        self._attr(os.path.join(key, "udev_path"))
        self._attr(os.path.join(key, "alua_lu_gp"))
        self._attr(os.path.join(key, "lba_map"))

        attrib = self._group(os.path.join(key, "attrib"))
        passthrough = plugin in PASSTHROUGH_ALUA
        if plugin == "pscsi":
            # passthrough_attrib_attrs
            self._attrs(
                attrib,
                ("hw_pi_prot_type", "hw_block_size", "hw_max_sectors", "hw_queue_depth"),
                "0",
                RO,
            )
        else:
            # sbc_attrib_attrs (a subset)
            self._attrs(
                attrib,
                (
                    "emulate_write_cache",
                    "emulate_tpu",
                    "emulate_tpws",
                    "emulate_caw",
                    "emulate_3pc",
                    "enforce_pr_isids",
                    "is_nonrot",
                    "unmap_granularity",
                ),
                "0",
            )
            self._attr(os.path.join(attrib, "block_size"), "512")
            self._attr(os.path.join(attrib, "queue_depth"), "128")
            self._attr(os.path.join(attrib, "max_unmap_lba_count"), "0")
            self._attr(os.path.join(attrib, "hw_block_size"), "512", RO)
            self._attr(
                os.path.join(attrib, "hw_max_sectors"),
                "128" if plugin == "user" else "16384",
                RO,
            )
        self._attr(os.path.join(attrib, "alua_support"), "0" if passthrough else "1", RO)
        self._attr(os.path.join(attrib, "pgr_support"), "0" if plugin == "pscsi" else "1", RO)

        # target_core_configfs.c: target_core_dev_pr_attrs
        pr = self._group(os.path.join(key, "pr"))
        self._attrs(
            pr,
            (
                "res_holder",
                "res_pr_all_tgt_pts",
                "res_pr_generation",
                "res_pr_holder_tg_port",
                "res_pr_registered_i_pts",
                "res_pr_type",
                "res_type",
                "res_aptpl_active",
            ),
            "",
            RO,
        )
        self._attr(
            os.path.join(pr, "res_aptpl_metadata"),
            store=lambda v: self._store_aptpl_metadata(dev, v),
        )

        # target_core_configfs.c: target_core_dev_wwn_attrs
        wwn = self._group(os.path.join(key, "wwn"))
        self._attr(
            os.path.join(wwn, "vpd_unit_serial"),
            show=lambda: f"T10 VPD Unit Serial Number: {self._serial(dev)}\n",
            store=lambda v: self._store_unit_serial(dev, v),
        )
        if self.features["vendor_id"]:
            self._attr(
                os.path.join(wwn, "vendor_id"),
                show=lambda: f"{dev.vendor}\n",
                store=lambda v: self._store_vendor_id(dev, v),
            )
        self._attrs(wwn, ("product_id", "revision", "company_id"), "")
        self._attrs(
            wwn,
            (
                "vpd_protocol_identifier",
                "vpd_assoc_logical_unit",
                "vpd_assoc_target_port",
                "vpd_assoc_scsi_target_device",
            ),
            "",
            RO,
        )

        self._group(os.path.join(key, "statistics"))
        # target_core_make_subdev(): alua/default_tg_pt_gp, ID 0
        alua = self._group(os.path.join(key, "alua"))
        gp = self._tg_pt_gp(os.path.join(alua, "default_tg_pt_gp"), dev, default=True)
        gp.gp_id = 0

    def _make_tg_pt_gp(self, key, parts):
        dev = self.devices[_key(self.path(*parts[:3]))]
        self._tg_pt_gp(key, dev, default=False)

    def _tg_pt_gp(self, key, dev, default):
        gp = TgPtGp(key, dev)
        self.tg_pt_gps[key] = gp
        self._group(key, default=default)
        j = os.path.join
        # target_core_configfs.c: target_core_alua_tg_pt_gp_attrs
        self._attr(
            j(key, "alua_access_state"),
            show=lambda: f"{gp.access_state}\n",
            store=lambda v: self._store_access_state(gp, v),
        )
        self._attr(
            j(key, "alua_access_status"),
            show=lambda: f"{ALUA_STATUSES[gp.access_status]}\n",
            store=lambda v: self._store_access_status(gp, v),
        )
        self._attr(
            j(key, "alua_access_type"),
            show=lambda: self._show_access_type(gp),
            store=lambda v: self._store_access_type(gp, v),
        )
        self._attrs(
            key,
            (
                "alua_support_transitioning",
                "alua_support_offline",
                "alua_support_unavailable",
                "alua_support_standby",
                "alua_support_active_optimized",
                "alua_support_active_nonoptimized",
            ),
            "1",
        )
        self._attr(j(key, "alua_support_lba_dependent"), "0")
        self._attr(j(key, "alua_write_metadata"), "0")
        self._attr(j(key, "nonop_delay_msecs"), "100")
        self._attr(j(key, "trans_delay_msecs"), "0")
        self._attr(j(key, "implicit_trans_secs"), "0")
        self._attr(j(key, "preferred"), "0")
        self._attr(
            j(key, "tg_pt_gp_id"),
            show=lambda: "" if gp.gp_id is None else f"{gp.gp_id}\n",
            store=lambda v: self._store_tg_pt_gp_id(gp, v),
        )
        self._attr(j(key, "members"), mode=RO, show=lambda: self._show_members(gp))
        return gp

    # -- fabrics ------------------------------------------------------------

    def _fabric(self, parts):
        return FABRICS[parts[0]]

    def _make_fabric(self, key, parts):
        # target_core_configfs.c: target_core_register_fabric()
        spec = FABRICS.get(parts[0])
        if spec is None:
            raise _err(errno.EINVAL, key)
        if spec.module not in self.loaded:
            raise _err(errno.ENODEV, key)
        self._group(key, default=False)
        if spec.version:
            self._attr(
                os.path.join(key, "version"),
                "TCM Loopback Fabric module v2.1-rc2 on Linux/x86_64 on 6.19.0\n",
                RO,
            )
        if spec.iscsi:
            # iscsi_target_configfs.c: lio_target_wwn_attrs, discovery_auth
            self._attr(os.path.join(key, "lio_version"), "Datera Inc. iSCSI Target v4.1.0\n", RO)
            self._attr(os.path.join(key, "cpus_allowed_list"), "0-3\n")
            auth = self._group(os.path.join(key, "discovery_auth"))
            self._auth_attrs(auth)
            self._attr(
                os.path.join(auth, "enforce_discovery_auth"),
                "0",
                store=lambda v: self._store_bool(os.path.join(auth, "enforce_discovery_auth"), v),
            )

    def _make_wwn(self, key, _parts):
        self._group(key, default=False)
        self._group(os.path.join(key, "fabric_statistics"))
        self._attr(os.path.join(key, "cmd_completion_affinity"), "-1")

    def _make_tpg(self, key, parts):
        if not re.fullmatch(r"tpgt_\d+", parts[2]):
            raise _err(errno.EINVAL, key)
        spec = self._fabric(parts)
        self._group(key, default=False)
        for name in ("lun", "acls", "np", "attrib", "param", "auth"):
            self._group(os.path.join(key, name))
        # target_core_fabric_configfs.c: target_fabric_tpg_base_attrs
        self._attr(os.path.join(key, "rtpi"), "1")
        if spec.tpg_enable:
            path = os.path.join(key, "enable")
            self._attr(path, "0", store=lambda v: self._store_bool(path, v))
        if spec.nexus:
            path = os.path.join(key, "nexus")
            self._attr(path, "", store=lambda v: self._store_nexus(path, v))
        if spec.iscsi:
            # iscsi_target_configfs.c: lio_target_tpg_attrib_attrs and friends
            self._attr(os.path.join(key, "dynamic_sessions"), "", RO)
            attrib = os.path.join(key, "attrib")
            self._attrs(
                attrib,
                (
                    "authentication",
                    "generate_node_acls",
                    "cache_dynamic_acls",
                    "demo_mode_write_protect",
                    "prod_mode_write_protect",
                    "demo_mode_discovery",
                    "default_erl",
                    "t10_pi",
                    "fabric_prot_type",
                ),
                "0",
            )
            self._attr(os.path.join(attrib, "login_timeout"), "15")
            self._attr(os.path.join(attrib, "netif_timeout"), "2")
            self._attr(os.path.join(attrib, "default_cmdsn_depth"), "64")
            param = os.path.join(key, "param")
            for name, value in (
                ("AuthMethod", "CHAP,None"),
                ("HeaderDigest", "CRC32C,None"),
                ("DataDigest", "CRC32C,None"),
                ("MaxConnections", "1"),
                ("TargetAlias", "LIO Target"),
                ("InitialR2T", "Yes"),
                ("ImmediateData", "Yes"),
                ("MaxBurstLength", "262144"),
            ):
                self._attr(os.path.join(param, name), f"{value}\n")
            self._auth_attrs(os.path.join(key, "auth"))

    def _auth_attrs(self, auth):
        # iscsi_target_configfs.c: __DEF_NACL_AUTH_STR() and the TPG and
        # discovery variants. A value starting with "NULL" clears the
        # credential, anything else sets it, and authenticate_target is 1
        # while both mutual credentials are set.
        mutual = set()

        def store(name):
            path = os.path.join(auth, name)

            def handler(value):
                with open(path, "w") as f:
                    f.write(value)
                if name.endswith("_mutual"):
                    if value.startswith("NULL"):
                        mutual.discard(name)
                    else:
                        mutual.add(name)

            return handler

        for name in ("userid", "password", "userid_mutual", "password_mutual"):
            self._attr(os.path.join(auth, name), "", store=store(name))
        self._attr(
            os.path.join(auth, "authenticate_target"),
            "0\n",
            RO,
            show=lambda: f"{int(len(mutual) == 2)}\n",
        )

    def _make_lun(self, key, parts):
        m = re.fullmatch(r"lun_(\d+)", parts[4])
        if not m:
            raise _err(errno.EINVAL, key)
        self._group(key, default=False)
        self._group(os.path.join(key, "statistics"))
        # target_core_fabric_configfs.c: target_fabric_port_attrs
        self._attr(
            os.path.join(key, "alua_tg_pt_gp"),
            show=lambda: self._show_lun_gp(key),
            store=lambda v: self._store_lun_gp(key, v),
        )
        values = {}
        for name in ("alua_tg_pt_offline", "alua_tg_pt_status", "alua_tg_pt_write_md"):
            values[name] = 0
            self._attr(
                os.path.join(key, name),
                show=lambda n=name: self._show_lun_alua(key, values, n),
                store=lambda v, n=name: self._store_lun_alua(key, values, n, v),
            )

    def _make_nacl(self, key, parts):
        spec = self._fabric(parts)
        self._group(key, default=False)
        for name in ("attrib", "auth", "param", "fabric_statistics"):
            self._group(os.path.join(key, name))
        tag = {"value": ""}
        # target_core_fabric_configfs.c: target_fabric_nacl_base_tag_*
        self._attr(
            os.path.join(key, "tag"),
            show=lambda: tag["value"],
            store=lambda v: self._store_acl_tag(key, tag, v),
        )
        if spec.iscsi:
            # iscsi_target_configfs.c: lio_target_nacl_attrs
            self._attr(
                os.path.join(key, "info"),
                mode=RO,
                show=lambda: self.sessions.get(
                    key,
                    f"No active iSCSI Session for Initiator Endpoint: {parts[4]}\n",
                ),
            )
            self._attr(os.path.join(key, "cmdsn_depth"), "64")
            attrib = os.path.join(key, "attrib")
            self._attrs(
                attrib,
                (
                    "dataout_timeout",
                    "dataout_timeout_retries",
                    "default_erl",
                    "nopin_timeout",
                    "nopin_response_timeout",
                    "random_datain_pdu_offsets",
                    "authentication",
                ),
                "0",
            )
            self._auth_attrs(os.path.join(key, "auth"))
            self._attr(os.path.join(key, "param", "MaxConnections"), "1\n", RO)

    def _make_mapped_lun(self, key, parts):
        if not re.fullmatch(r"lun_\d+", parts[5]):
            raise _err(errno.EINVAL, key)
        self._group(key, default=False)
        self._group(os.path.join(key, "statistics"))
        self._attr(os.path.join(key, "write_protect"), "0")

    def _make_np(self, key, parts):
        spec = self._fabric(parts)
        if not spec.iscsi:
            raise _err(errno.EINVAL, key)
        # iscsi_target_configfs.c: lio_target_call_addnptotpg()
        if not re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[^:]+):\d+", parts[4]):
            raise _err(errno.EINVAL, key)
        self._group(key, default=False)
        self._attrs(key, ("iser", "cxgbit"), "0")

    # -- links ------------------------------------------------------------

    def _link_lun(self, lun, target):
        # target_core_fabric_configfs.c: target_fabric_port_link()
        dev = self.devices.get(target)
        if dev is None:
            raise _err(errno.EINVAL, target)
        if not dev.configured:
            raise _err(errno.ENODEV, target)
        if self._lun_device(lun) is not None:
            raise _err(errno.EEXIST, lun)
        self.lun_gps[lun] = None if dev.plugin in PASSTHROUGH_ALUA else "default_tg_pt_gp"

    def _link_mapped_lun(self, mapped_lun, target):
        # target_core_fabric_configfs.c: target_fabric_mappedlun_link()
        parts = self._parts(target)
        mparts = self._parts(mapped_lun)
        if self._classify(parts) != "lun" or parts[:3] != mparts[:3]:
            raise _err(errno.EINVAL, target)
        if any(os.path.islink(os.path.join(mapped_lun, n)) for n in os.listdir(mapped_lun)):
            raise _err(errno.EEXIST, mapped_lun)

    def _lun_device(self, lun):
        for name in os.listdir(lun):
            link = os.path.join(lun, name)
            if os.path.islink(link):
                return self.devices.get(os.path.realpath(link))
        return None

    def _export_count(self, dev):
        return sum(
            1
            for link, target in self._links()
            if target == dev.path and self._classify(self._parts(os.path.dirname(link))) == "lun"
        )

    # -- show handlers --------------------------------------------------

    def _show_info(self, dev):
        # target_core_configfs.c: target_dev_info_show()
        # target_core_transport.c: transport_dump_dev_state()
        p = dev.params
        status = "ACTIVATED" if self._export_count(dev) else "DEACTIVATED"
        queue_depth = 128 if dev.configured else 0
        hw_max_sectors = p.get("hw_max_sectors", 128 if dev.plugin == "user" else 16384)
        s = (
            f"Status: {status}  Max Queue Depth: {queue_depth}"
            f"  SectorSize: 512  HwMaxSectors: {hw_max_sectors}\n        "
        )
        return s + getattr(self, f"_show_{dev.plugin}")(dev)

    def _show_fileio(self, dev):
        # target_core_file.c: fd_show_configfs_dev_params()
        p = dev.params
        name = p.get("fd_dev_name", "")
        bdev = self.block_devices.get(os.path.realpath(name)) if name else None
        size = bdev.size if bdev and dev.configured else int(p.get("fd_dev_size", 0))
        mode = "Buffered-WCE" if int(p.get("fd_buffered_io", 0)) else "O_DSYNC"
        aio = 1 if int(p.get("fd_async_io", 0)) else 0
        return (
            f"TCM FILEIO ID: {dev.dev_id}        File: {name}  Size: {size}"
            f"  Mode: {mode} Async: {aio}\n"
        )

    def _show_iblock(self, dev):
        # target_core_iblock.c: iblock_show_configfs_dev_params()
        p = dev.params
        bdev = None
        if dev.configured:
            bdev = self.block_devices.get(os.path.realpath(p["udev_path"]))
        s = ""
        if bdev:
            s += f"iBlock device: {bdev.name}"
        if "udev_path" in p:
            s += f"  UDEV PATH: {p['udev_path']}"
        s += f"  readonly: {int(p.get('readonly', 0))}\n"
        if self.features["iblock_exclusive"]:
            s += f"  exclusive: {int(p.get('exclusive', 1))}\n"
        s += "        "
        if bdev:
            s += f"Major: {bdev.major} Minor: {bdev.minor}  CLAIMED: IBLOCK\n"
        else:
            s += "Major: 0 Minor: 0\n"
        return s

    def _show_rd_mcp(self, dev):
        # target_core_rd.c: rd_show_configfs_dev_params()
        p = dev.params
        pages = int(p.get("rd_pages", 0)) if dev.configured else 0
        return (
            f"TCM RamDisk ID: {dev.dev_id}  RamDisk Makeup: rd_mcp\n"
            f"        PAGES/PAGE_SIZE: {pages}*{PAGE_SIZE}"
            f"  SG_table_count: {1 if pages else 0}"
            f"  nullio: {int(p.get('rd_nullio', 0))} dummy: 0\n"
        )

    def _show_pscsi(self, dev):
        # target_core_pscsi.c: pscsi_show_configfs_dev_params()
        p = dev.params
        host = p.get("scsi_host_id", "PHBA Mode")
        s = (
            "SCSI Device Bus Location:"
            f" Channel ID: {p.get('scsi_channel_id', 0)}"
            f" Target ID: {p.get('scsi_target_id', 0)}"
            f" LUN: {p.get('scsi_lun_id', 0)} Host ID: {host}\n"
        )
        sd = self._scsi_device(dev) if dev.configured else None
        if sd:
            s += f"        Vendor: {sd.vendor:<8.8} Model: {sd.model:<16.16} Rev: {sd.rev:<4.4}\n"
        return s

    def _show_user(self, dev):
        # target_core_user.c: tcmu_show_configfs_dev_params()
        p = dev.params
        return (
            f"Config: {p.get('dev_config') or 'NULL'} "
            f"Size: {p.get('dev_size', 0)} "
            f"MaxDataAreaMB: {p.get('max_data_area_mb', 1024)} "
            f"DataPagesPerBlk: {p.get('data_pages_per_blk', 1)} "
            f"CmdRingSizeMB: {p.get('cmd_ring_size_mb', 8)}\n"
        )

    def _serial(self, dev):
        if dev.firmware_serial:
            return self._scsi_device(dev).serial
        return dev.serial

    def _scsi_device(self, dev):
        p = dev.params
        hctl = tuple(
            int(p.get(k, 0))
            for k in ("scsi_host_id", "scsi_channel_id", "scsi_target_id", "scsi_lun_id")
        )
        return self.scsi_devices.get(hctl)

    def _show_access_type(self, gp):
        # target_core_alua.c: core_alua_show_access_type()
        return {3: "Implicit and Explicit", 1: "Implicit", 2: "Explicit", 0: "None"}[
            gp.access_type
        ] + "\n"

    def _show_members(self, gp):
        # target_core_configfs.c: target_tg_pt_gp_members_show()
        name = os.path.basename(gp.path)
        lines = []
        for lun, lun_gp in sorted(self.lun_gps.items()):
            if lun_gp == name and self._lun_device(lun) is gp.device:
                fabric, wwn, tpgt, _, lun_dir = self._parts(lun)
                lines.append(f"{fabric}/{wwn}/{tpgt}/{lun_dir}\n")
        return "".join(lines)

    def _show_lun_gp(self, lun):
        # target_core_fabric_configfs.c: target_fabric_port_alua_tg_pt_gp_show()
        # target_core_alua.c: core_alua_show_tg_pt_gp_info()
        dev = self._lun_device(lun)
        if dev is None:
            raise _err(errno.ENODEV, lun)
        name = self.lun_gps.get(lun)
        if name is None:
            return ""
        gp = self.tg_pt_gps[os.path.join(dev.path, "alua", name)]
        return (
            f"TG Port Alias: {name}\nTG Port Group ID: {gp.gp_id}\n"
            f"TG Port Primary Access State: Active/Optimized\n"
            f"TG Port Primary Access Status: {ALUA_STATUSES[gp.access_status]}\n"
            f"TG Port Secondary Access State: None\n"
            f"TG Port Secondary Access Status: None\n"
        )

    # -- store handlers -------------------------------------------------

    @staticmethod
    def _int(value, path):
        try:
            return int(str(value).strip(), 0)
        except ValueError:
            raise _err(errno.EINVAL, path) from None

    def _store_dbroot(self, value):
        # target_core_configfs.c: target_core_item_dbroot_store()
        if any(d.configured for d in self.devices.values()):
            raise _err(errno.EINVAL, "dbroot")
        new = value.removesuffix("\n")
        if not new or not os.path.isdir(new):
            raise _err(errno.EINVAL, "dbroot")
        self.dbroot = new

    def _store_control(self, dev, value):
        # The backends' set_configfs_dev_params(): comma separated key=value,
        # unknown keys are ignored.
        for item in value.strip().split(","):
            name, sep, val = item.partition("=")
            if not sep:
                continue
            if dev.configured and name in (
                "fd_dev_name",
                "fd_dev_size",
                "udev_path",
                "rd_pages",
                "dev_config",
                "dev_size",
            ):
                raise _err(errno.EINVAL, dev.path)
            if name == "exclusive" and not self.features["iblock_exclusive"]:
                continue
            dev.params[name] = val
            if name == "hw_block_size":
                self.poke(val, *self._parts(os.path.join(dev.path, "attrib", name)))

    def _store_enable(self, dev, value):
        # target_core_configfs.c: target_dev_enable_store()
        # target_core_device.c: target_configure_device()
        # The kernel looks for a "1" anywhere (strstr), so "10" also enables
        if "1" not in value:
            raise _err(errno.EINVAL, dev.path)
        if dev.configured:
            raise _err(errno.EEXIST, dev.path)
        p = dev.params
        required = {
            "fileio": ("fd_dev_name",),
            "iblock": ("udev_path",),
            "rd_mcp": ("rd_pages",),
            "pscsi": ("scsi_channel_id", "scsi_target_id", "scsi_lun_id"),
            "user": ("dev_size",),
        }[dev.plugin]
        if any(k not in p for k in required):
            raise _err(errno.EINVAL, dev.path)
        if dev.plugin == "fileio":
            name = p["fd_dev_name"]
            if os.path.realpath(name) not in self.block_devices and "fd_dev_size" not in p:
                raise _err(errno.EINVAL, dev.path)
        if dev.plugin == "iblock" and os.path.realpath(p["udev_path"]) not in self.block_devices:
            raise _err(errno.ENOENT, p["udev_path"])
        if dev.plugin == "pscsi":
            sd = self._scsi_device(dev)
            if sd is None:
                raise _err(errno.ENODEV, dev.path)
            dev.firmware_serial = bool(sd.serial)
        dev.configured = True

    def _store_unit_serial(self, dev, value):
        # target_core_configfs.c: target_wwn_vpd_unit_serial_store()
        if dev.firmware_serial:
            raise _err(errno.EOPNOTSUPP, dev.path)
        if len(value) > INQUIRY_VPD_SERIAL_LEN:
            raise _err(errno.EOVERFLOW, dev.path)
        if self._export_count(dev):
            raise _err(errno.EINVAL, dev.path)
        dev.serial = value.strip()

    def _store_aptpl_metadata(self, dev, value):
        # target_core_configfs.c: target_pr_res_aptpl_metadata_store(),
        # unknown tokens are ignored
        if self._export_count(dev):
            raise _err(errno.EINVAL, dev.path)
        fields = dict(token.partition("=")[::2] for token in value.strip().split(","))
        if not all(fields.get(key) for key in ("initiator_node", "target_node", "sa_res_key")):
            raise _err(errno.EINVAL, dev.path)
        try:
            res_type = int(fields.get("res_type", "0"))  # match_int() fails: -EINVAL
        except ValueError:
            raise _err(errno.EINVAL, dev.path) from None
        if fields.get("res_holder", "0") != "0" and not res_type:
            raise _err(errno.EINVAL, dev.path)

    def _store_vendor_id(self, dev, value):
        # target_core_configfs.c: target_wwn_vendor_id_store()
        stripped = value.strip()
        if len(stripped) > INQUIRY_VENDOR_LEN:
            raise _err(errno.EOVERFLOW, dev.path)
        if any(not 0x20 <= ord(c) <= 0x7E for c in stripped):
            raise _err(errno.EINVAL, dev.path)
        if self._export_count(dev):
            raise _err(errno.EINVAL, dev.path)
        dev.vendor = stripped

    def _store_access_state(self, gp, value):
        # target_core_configfs.c: target_tg_pt_gp_alua_access_state_store()
        state = self._int(value, gp.path)
        if gp.gp_id is None or state not in ALUA_STATES:
            raise _err(errno.EINVAL, gp.path)
        if not gp.access_type & 1:  # implicit ALUA needed
            raise _err(errno.EINVAL, gp.path)
        gp.access_state = state

    def _store_access_status(self, gp, value):
        # target_core_configfs.c: target_tg_pt_gp_alua_access_status_store()
        status = self._int(value, gp.path)
        if gp.gp_id is None or status not in (0, 1, 2):
            raise _err(errno.EINVAL, gp.path)
        gp.access_status = status

    def _store_access_type(self, gp, value):
        # target_core_alua.c: core_alua_store_access_type()
        access_type = self._int(value, gp.path)
        if access_type not in (0, 1, 2, 3):
            raise _err(errno.EINVAL, gp.path)
        gp.access_type = access_type

    def _store_tg_pt_gp_id(self, gp, value):
        # target_core_alua.c: core_alua_set_tg_pt_gp_id()
        gp_id = self._int(value, gp.path)
        if gp.gp_id is not None or not 0 <= gp_id <= 0xFFFF:
            raise _err(errno.EINVAL, gp.path)
        if gp_id == 0:
            gp_id = 1 + max(g.gp_id or 0 for g in self.tg_pt_gps.values() if g.device is gp.device)
        if any(g.gp_id == gp_id for g in self.tg_pt_gps.values() if g.device is gp.device):
            raise _err(errno.EINVAL, gp.path)
        gp.gp_id = gp_id

    def _store_lun_gp(self, lun, value):
        # target_core_alua.c: core_alua_store_tg_pt_gp_info()
        dev = self._lun_device(lun)
        if dev is None or dev.plugin in PASSTHROUGH_ALUA:
            raise _err(errno.ENODEV, lun)
        name = value.strip()
        if name == "NULL":
            name = "default_tg_pt_gp"
        gp = self.tg_pt_gps.get(os.path.join(dev.path, "alua", name))
        if gp is None or gp.gp_id is None:
            raise _err(errno.ENODEV, lun)
        self.lun_gps[lun] = name

    def _show_lun_alua(self, lun, values, name):
        # target_core_fabric_configfs.c: target_fabric_port_alua_tg_pt_*_show()
        if self._lun_device(lun) is None:
            raise _err(errno.ENODEV, lun)
        return f"{values[name]}\n"

    def _store_lun_alua(self, lun, values, name, value):
        # target_core_fabric_configfs.c: target_fabric_port_alua_tg_pt_*_store()
        dev = self._lun_device(lun)
        if dev is None or dev.plugin in PASSTHROUGH_ALUA:
            raise _err(errno.ENODEV, lun)
        val = self._int(value, lun)
        limit = 2 if name.endswith("status") else 1
        if not 0 <= val <= limit:
            raise _err(errno.EINVAL, lun)
        values[name] = val

    def _store_acl_tag(self, nacl, tag, value):
        # target_core_tpg.c: core_tpg_set_initiator_node_tag()
        if len(value) >= MAX_ACL_TAG_SIZE:
            raise _err(errno.EINVAL, nacl)
        tag["value"] = "" if value.startswith("NULL") else value

    def _store_bool(self, path, value):
        val = self._int(value, path)
        if val not in (0, 1):
            raise _err(errno.EINVAL, path)
        self.poke(f"{val}\n", *self._parts(path))

    def _store_nexus(self, path, value):
        # tcm_loop_tpg_nexus_store() and friends: one nexus per TPG
        if self.read(*self._parts(path)).strip():
            raise _err(errno.EEXIST, path)
        self.poke(f"{value.strip()}\n", *self._parts(path))


class FakeSysfs:
    """
    Redirects the /sys paths read by rtslib.fabric into a directory, for the
    hardware discovery of fabric WWNs and the hypervisor type.
    """

    def __init__(self, base):
        self.base = Path(base).resolve()
        self.sys = self.base / "sys"
        self.sys.mkdir(parents=True, exist_ok=True)

    def remap(self, path):
        s = os.fspath(path)
        if s == "/sys" or s.startswith("/sys/"):
            return str(self.base) + s
        return s

    def path(self, *args):
        """Stand-in for pathlib.Path in rtslib.fabric."""
        return Path(self.remap(Path(*args)))

    def fread(self, path):
        """Stand-in for rtslib.utils.fread in rtslib.fabric."""
        from rtslib.utils import fread

        return fread(self.remap(path))

    def write(self, rel, value):
        """Create a file at /sys/<rel>."""
        path = self.sys / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    def link(self, rel, target):
        """Create a symlink at /sys/<rel> pointing at /sys/<target>."""
        path = self.sys / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(self.sys / target, path)
        return path
