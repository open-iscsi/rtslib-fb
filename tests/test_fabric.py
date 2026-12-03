"""
Tests of the fabric modules (rtslib.fabric), including the WWN discovery
from (emulated) sysfs.
"""

import pytest

from rtslib import FabricModule
from rtslib.fabric import (
    ISCSIFabricModule,
    LoopbackFabricModule,
    XenPvScsiFabricModule,
    fabric_modules,
)
from rtslib.utils import RTSLibError

# -- registry and features ----------------------------------------------------


def test_factory():
    assert isinstance(FabricModule("iscsi"), ISCSIFabricModule)
    assert isinstance(FabricModule("loopback"), LoopbackFabricModule)
    with pytest.raises(KeyError):
        FabricModule("nosuchfabric")


@pytest.mark.parametrize(
    ("name", "dirname", "module"),
    [
        ("iscsi", "iscsi", "iscsi_target_mod"),
        ("loopback", "loopback", "tcm_loop"),
        ("tcm_fc", "fc", "tcm_fc"),
        ("xen-pvscsi", "xen-pvscsi", "xen-scsiback"),
        ("srpt", "srpt", "ib_srpt"),
    ],
)
def test_paths_and_modules(cfs, name, dirname, module):
    fm = FabricModule(name)
    assert fm.path == str(cfs.path(dirname))
    assert fm.kernel_module == module
    assert fm.name == name


def test_features():
    iscsi = FabricModule("iscsi")
    assert iscsi.has_feature("discovery_auth")
    assert iscsi.has_feature("acls_auth")  # renamed feature
    loop = FabricModule("loopback")
    assert loop.has_feature("nexus")
    assert not loop.has_feature("acls")


def test_all_skips_xen_outside_xen():
    names = [fm.name for fm in FabricModule.all()]
    assert "iscsi" in names
    assert "xen-pvscsi" not in names
    assert len(names) == len(fabric_modules) - 1


def test_all_lists_existing_xen(cfs):
    """A fabric that exists in configfs is listed even if "unavailable"."""
    cfs.path("xen-pvscsi").mkdir()
    assert "xen-pvscsi" in [fm.name for fm in FabricModule.all()]


@pytest.mark.parametrize(("content", "available"), [("xen", True), ("kvm", False)])
def test_xen_available(sysfs, content, available):
    sysfs.write("hypervisor/type", f"{content}\n")
    assert XenPvScsiFabricModule().available is available


def test_xen_not_available_without_hypervisor():
    assert XenPvScsiFabricModule().available is False


def test_list_registered_drivers(sysfs):
    assert FabricModule.list_registered_drivers() == []
    sysfs.write("module/target_core_mod/holders/iscsi_target_mod/refcnt", "1")
    sysfs.write("module/target_core_mod/holders/tcm_loop/refcnt", "1")
    assert sorted(FabricModule.list_registered_drivers()) == ["iscsi_target_mod", "tcm_loop"]


def test_exists_and_load(cfs):
    fm = FabricModule("iscsi")
    assert not fm.exists
    assert list(fm.targets) == []
    fm._check_self()
    assert fm.exists
    assert cfs.modprobe_calls == []


def test_load_module_on_demand(cfs):
    cfs.loaded.discard("tcm_loop")
    fm = FabricModule("loopback")
    fm._check_self()
    assert cfs.modprobe_calls == ["tcm_loop"]
    assert fm.exists


def test_version():
    fm = FabricModule("iscsi")
    fm._check_self()
    assert fm.version == "Datera Inc. iSCSI Target v4.1.0"


def test_version_attribute():
    fm = FabricModule("loopback")
    fm._check_self()
    assert fm.version == "TCM Loopback Fabric module v2.1-rc2 on Linux/x86_64 on 6.19.0"


def test_version_missing(monkeypatch):
    fm = FabricModule("loopback")
    fm._check_self()
    monkeypatch.setattr(fm, "version_attributes", ("lio_version",))
    with pytest.raises(RTSLibError, match="Can't find version for fabric module loopback"):
        _ = fm.version


def test_version_not_loaded():
    assert FabricModule("iscsi").version is None


# -- WWN formats ------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "wwn", "fabric_wwn"),
    [
        ("qla2xxx", "naa.2100001b32812345", "21:00:00:1b:32:81:23:45"),
        ("efct", "naa.2100001b32812345", "21:00:00:1b:32:81:23:45"),
        ("tcm_fc", "naa.2100001b32812345", "21:00:00:1b:32:81:23:45"),
        ("srpt", "ib." + "fe80" * 8, "0x" + "fe80" * 8),
        ("sbp", "eui.0011223344556677", "0011223344556677"),
        ("iscsi", "iqn.2003-01.org.example:t", "iqn.2003-01.org.example:t"),
    ],
)
def test_wwn_conversion(name, wwn, fabric_wwn):
    fm = FabricModule(name)
    assert fm.to_fabric_wwn(wwn) == fabric_wwn
    assert fm.from_fabric_wwn(fabric_wwn) == wwn


def test_to_normalized_wwn():
    assert FabricModule("qla2xxx").to_normalized_wwn("21:00:00:1b:32:81:23:45") == (
        "naa.2100001b32812345",
        "naa",
    )
    with pytest.raises(RTSLibError):
        FabricModule("qla2xxx").to_normalized_wwn("iqn.2003-01.org.example:t")


def test_targets_are_listed_in_canonical_format():
    from rtslib import Target

    fm = FabricModule("qla2xxx")
    Target(fm, "naa.2100001b32812345")
    assert [t.wwn for t in fm.targets] == ["naa.2100001b32812345"]


# -- WWN discovery from sysfs -------------------------------------------------


def add_fc_host(sysfs, host, port_name, driver=None, subsystem=None):
    """
    Build what /sys/class/fc_host/hostN looks like: a link into the device
    tree, where the PCI device two levels up has driver and subsystem links.
    """
    pci = f"devices/pci0000:00/0000:00:0{host}.0"
    fc_host = f"{pci}/host{host}/fc_host/host{host}"
    sysfs.write(f"{fc_host}/port_name", f"{port_name}\n")
    if driver:
        sysfs.link(f"{pci}/driver", f"bus/pci/drivers/{driver}")
    if subsystem:
        sysfs.link(f"{pci}/subsystem", f"bus/{subsystem}")
    sysfs.link(f"class/fc_host/host{host}", fc_host)


def test_wwns_none_for_software_fabrics():
    assert FabricModule("iscsi").wwns is None
    assert not FabricModule("iscsi").needs_wwn()


def test_qla2xxx_wwns(sysfs):
    add_fc_host(sysfs, 1, "0x2100001b32812345", driver="qla2xxx")
    add_fc_host(sysfs, 2, "0x2100001b32899999", driver="lpfc")
    fm = FabricModule("qla2xxx")
    assert list(fm.wwns) == ["naa.2100001b32812345"]
    assert fm.needs_wwn()


def test_efct_wwns(sysfs):
    add_fc_host(sysfs, 1, "0x2100001b32812345", driver="qla2xxx")
    add_fc_host(sysfs, 2, "0x10000090fa000001", driver="efct")
    assert list(FabricModule("efct").wwns) == ["naa.10000090fa000001"]


def test_fcoe_wwns(sysfs):
    add_fc_host(sysfs, 1, "0x2000001b32812345", subsystem="fcoe")
    add_fc_host(sysfs, 2, "0x2100001b32899999", subsystem="pci")
    assert list(FabricModule("tcm_fc").wwns) == ["naa.2000001b32812345"]


def test_fc_wwns_skips_unreadable_hosts(sysfs):
    add_fc_host(sysfs, 1, "0x2100001b32812345")  # no driver link
    assert list(FabricModule("qla2xxx").wwns) == []


def test_srpt_wwns(sysfs):
    sysfs.write(
        "class/infiniband/mlx5_0/ports/1/gids/0",
        "fe80:0000:0000:0000:0002:c903:0031:7c71\n",
    )
    assert list(FabricModule("srpt").wwns) == ["ib.fe800000000000000002c90300317c71"]


def test_sbp_wwns(sysfs):
    sysfs.write("bus/firewire/devices/fw0/is_local", "0\n")
    sysfs.write("bus/firewire/devices/fw0/guid", "0x0011223344556600\n")
    sysfs.write("bus/firewire/devices/fw1/is_local", "1\n")
    sysfs.write("bus/firewire/devices/fw1/guid", "0x0011223344556677\n")
    assert list(FabricModule("sbp").wwns) == ["eui.0011223344556677"]


def test_ibmvscsis_wwns(sysfs):
    sysfs.write(
        "module/ibmvscsis/drivers/vio:ibmvscsis/30000002/devspec",
        "/vdevice/v-scsi-host@30000002\n",
    )
    assert list(FabricModule("ibmvscsis").wwns) == ["30000002"]


# -- discovery auth and other iSCSI attributes --------------------------------


def test_discovery_auth():
    fm = FabricModule("iscsi")
    assert fm.discovery_enable_auth is False
    fm.discovery_userid = "user"
    fm.discovery_password = "secret"
    assert fm.discovery_authenticate_target is False
    fm.discovery_mutual_userid = "muser"
    fm.discovery_mutual_password = "msecret"
    assert fm.discovery_authenticate_target is True
    fm.discovery_enable_auth = True
    assert fm.discovery_enable_auth is True
    assert fm.dump() == {
        "name": "iscsi",
        "discovery_userid": "user",
        "discovery_password": "secret",
        "discovery_mutual_userid": "muser",
        "discovery_mutual_password": "msecret",
        "discovery_enable_auth": True,
    }
    fm.clear_discovery_auth_settings()
    assert fm.discovery_enable_auth is False
    assert fm.discovery_authenticate_target is False
    assert fm.dump() == {"name": "iscsi", "discovery_enable_auth": False}


def test_discovery_auth_not_supported():
    fm = FabricModule("loopback")
    with pytest.raises(RTSLibError, match="does not implement the discovery_auth feature"):
        fm.discovery_userid  # noqa: B018
    with pytest.raises(RTSLibError, match="does not implement"):
        fm.discovery_enable_auth = True
    assert fm.dump() == {"name": "loopback"}


def test_cpus_allowed_list():
    fm = FabricModule("iscsi")
    assert fm.cpus_allowed_list == "0-3"
    fm.cpus_allowed_list = "0-1"
    assert fm.cpus_allowed_list == "0-1"
    with pytest.raises(RTSLibError, match="cpus_allowed_list feature"):
        FabricModule("loopback").cpus_allowed_list  # noqa: B018


def test_setup():
    fm = FabricModule("iscsi")
    errors = []
    fm.setup(
        {"name": "iscsi", "discovery_userid": "user", "discovery_enable_auth": True, "bogus": 1},
        errors.append,
    )
    assert fm.discovery_userid == "user"
    assert fm.discovery_enable_auth is True
    assert errors == []  # unknown keys are set as plain attributes
    loop = FabricModule("loopback")
    loop.setup({"name": "loopback", "discovery_userid": "user"}, errors.append)
    assert errors == ["Could not set fabric loopback attribute 'discovery_userid'"]
