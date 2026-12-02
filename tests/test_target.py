"""
Tests of rtslib.target: targets, TPGs, LUNs, network portals, node ACLs,
mapped LUNs and the NodeACL/MappedLUN groups.
"""

import errno

import pytest
from fakecfs import INITIATOR_IQN, TARGET_IQN

from rtslib import (
    LUN,
    TPG,
    FabricModule,
    FileIOStorageObject,
    MappedLUN,
    NetworkPortal,
    NodeACL,
    NodeACLGroup,
    PSCSIStorageObject,
    RDMCPStorageObject,
    Target,
)
from rtslib.utils import RTSLibBrokenLink, RTSLibError, RTSLibNotInCFSError

INITIATOR2_IQN = "iqn.1994-05.com.redhat:client2"
NAA = "naa.5001405abcdef012"


# -- Target -------------------------------------------------------------------


def test_target_create(iscsi, cfs):
    t = Target(iscsi, TARGET_IQN)
    assert t.path == str(cfs.path("iscsi", TARGET_IQN))
    assert t.wwn == TARGET_IQN
    assert t.wwn_type == "iqn"
    assert repr(t) == f"<Target iscsi/{TARGET_IQN}>"
    assert list(t.tpgs) == []


def test_target_generated_wwn(iscsi):
    t = Target(iscsi)
    assert t.wwn.startswith("iqn.2003-01.org.linux-iscsi.")
    assert t.wwn_type == "iqn"


def test_target_normalizes_wwn(iscsi):
    t = Target(iscsi, "IQN.2003-01.Org.Example:Target")
    assert t.wwn == "iqn.2003-01.org.example:target"


def test_target_invalid_wwn(iscsi):
    with pytest.raises(RTSLibError, match="WWN not valid"):
        Target(iscsi, "iqn.2003-01.org.example:has space")


def test_target_legacy_naa6_prefix():
    """Old versions generated naa.6 WWNs, they are read as naa.5."""
    t = Target(FabricModule("loopback"), "naa.6001405abcdef012")
    assert t.wwn == "naa.5001405abcdef012"


def test_target_modes(iscsi):
    with pytest.raises(RTSLibNotInCFSError):
        Target(iscsi, TARGET_IQN, mode="lookup")
    Target(iscsi, TARGET_IQN, mode="create")
    with pytest.raises(RTSLibError, match="already exists"):
        Target(iscsi, TARGET_IQN, mode="create")
    assert Target(iscsi, TARGET_IQN, mode="lookup").exists


def test_target_needs_wwn_from_hardware(sysfs):
    """Fabrics that list their WWNs cannot generate one."""
    sysfs.write("class/infiniband/mlx5_0/ports/1/gids/0", "fe80:0000:0000:0000:0002:c903:0031:7c71")
    srpt = FabricModule("srpt")
    with pytest.raises(RTSLibError, match="Fabric cannot generate WWN"):
        Target(srpt)


def test_target_loads_fabric_module(cfs):
    cfs.loaded.discard("iscsi_target_mod")
    Target(FabricModule("iscsi"), TARGET_IQN)
    assert cfs.modprobe_calls == ["iscsi_target_mod"]


def test_target_fabric_module_unavailable(cfs):
    cfs.loaded.discard("iscsi_target_mod")
    cfs.unavailable.add("iscsi_target_mod")
    with pytest.raises(RTSLibError, match="Could not load module iscsi_target_mod"):
        Target(FabricModule("iscsi"), TARGET_IQN)


def test_target_delete(target, tpg, lun, node_acl, cfs):
    tpg.network_portal("0.0.0.0", 3260)
    MappedLUN(node_acl, 0, lun)
    target.delete()
    assert not cfs.path("iscsi", TARGET_IQN).exists()
    # Storage objects are not part of the target
    assert FileIOStorageObject("disk1").exists


@pytest.mark.usefixtures("tpg")
def test_target_dump(target):
    d = target.dump()
    assert d["wwn"] == TARGET_IQN
    assert d["fabric"] == "iscsi"
    assert [t["tag"] for t in d["tpgs"]] == [1]


# -- TPG ----------------------------------------------------------------------


def test_tpg_create(target, cfs):
    tpg = TPG(target, 3)
    assert tpg.path == str(cfs.path("iscsi", TARGET_IQN, "tpgt_3"))
    assert tpg.tag == 3
    assert tpg.parent_target is target
    assert repr(tpg) == "<TPG 3>"
    assert list(target.tpgs) == [tpg]


def test_tpg_tag_allocation(target):
    assert TPG(target).tag == 1
    TPG(target, 3)
    assert TPG(target).tag == 2
    assert sorted(t.tag for t in target.tpgs) == [1, 2, 3]


def test_tpg_invalid(target):
    with pytest.raises(RTSLibError, match="TPG Tag must be >=0"):
        TPG(target, -1)
    with pytest.raises(RTSLibError, match="Invalid parent Target"):
        TPG("not a target", 1)


def test_tpg_single_for_fabric_without_tpgts():
    target = Target(FabricModule("loopback"), NAA)
    TPG(target, 1)
    with pytest.raises(RTSLibError, match="Target cannot have multiple TPGs"):
        TPG(target, 2)
    assert TPG(target, 1, mode="lookup").exists


def test_tpg_enable(tpg, cfs):
    assert tpg.enable is False
    tpg.enable = True
    assert tpg.enable is True
    tpg.enable = True  # no change, no write
    assert cfs.writes_to(tpg.path, "enable") == ["1"]
    tpg.enable = False
    assert tpg.enable is False


def test_tpg_enable_rejected(tpg, cfs, monkeypatch):
    def refuse(_value):
        raise OSError(22, "Invalid argument")

    monkeypatch.setitem(cfs._store, str(cfs.path(tpg.path, "enable")), refuse)
    with pytest.raises(RTSLibError, match="Cannot change enable state"):
        tpg.enable = True


def test_tpg_without_enable_is_enabled():
    tpg = TPG(Target(FabricModule("loopback"), NAA), 1)
    assert tpg.enable is True
    tpg.enable = False  # ignored
    assert tpg.enable is True


def test_tpg_nexus(cfs):
    target = Target(FabricModule("loopback"), NAA)
    tpg = TPG(target, 1)
    # Created automatically, with the same WWN type as the target
    assert tpg.nexus.startswith("naa.5001405")
    assert cfs.writes_to(tpg.path, "nexus") == [tpg.nexus]
    with pytest.raises(RTSLibError, match="nexus initiator WWN is already set"):
        tpg.nexus = "naa.5001405000000001"
    # Looking it up does not create a new one
    assert TPG(target, 1, mode="lookup").nexus == tpg.nexus


def test_tpg_nexus_unsupported(tpg):
    assert tpg.nexus is None
    with pytest.raises(RTSLibError, match="does not use a nexus"):
        tpg.nexus = "iqn.2003-01.org.example:x"


def test_tpg_chap(tpg, cfs):
    assert tpg.chap_userid == ""
    tpg.chap_userid = "user"
    tpg.chap_password = "secret"
    assert tpg.authenticate_target is False
    tpg.chap_mutual_userid = "muser"
    tpg.chap_mutual_password = "msecret"
    assert (tpg.chap_userid, tpg.chap_password) == ("user", "secret")
    assert (tpg.chap_mutual_userid, tpg.chap_mutual_password) == ("muser", "msecret")
    assert tpg.authenticate_target is True
    d = tpg.dump()
    assert d["chap_userid"] == "user"
    assert d["chap_mutual_password"] == "msecret"
    tpg.chap_userid = ""
    assert cfs.writes_to(tpg.path, "auth", "userid") == ["user", "NULL"]
    assert tpg.authenticate_target is True  # only the mutual credentials count
    tpg.chap_mutual_password = ""
    assert tpg.authenticate_target is False


def test_tpg_without_auth():
    tpg = TPG(Target(FabricModule("loopback"), NAA), 1)
    assert tpg.chap_userid is None
    tpg.chap_userid = "ignored"
    assert tpg.authenticate_target is None
    assert "chap_userid" not in tpg.dump()


@pytest.mark.usefixtures("lun", "node_acl")
def test_tpg_dump(tpg):
    tpg.network_portal("0.0.0.0", 3260)
    d = tpg.dump()
    assert d["tag"] == 1
    assert d["enable"] is False
    assert [x["index"] for x in d["luns"]] == [0]
    assert [x["ip_address"] for x in d["portals"]] == ["0.0.0.0"]
    assert [x["node_wwn"] for x in d["node_acls"]] == [INITIATOR_IQN]
    assert "chap_userid" not in d


def test_tpg_delete(tpg, lun, node_acl, cfs):
    tpg.enable = True
    np = tpg.network_portal("0.0.0.0", 3260)
    np.iser = True
    MappedLUN(node_acl, 0, lun)
    tpg.delete()
    assert not tpg.exists
    assert cfs.writes_to(tpg.path, "enable")[-1] == "0"
    assert cfs.writes_to(np.path, "iser")[-1] == "0"


# -- LUN ----------------------------------------------------------------------


def test_lun_create(tpg, fileio, cfs):
    lun = LUN(tpg, 0, fileio, alias="mylink")
    assert lun.path == str(cfs.path(tpg.path, "lun", "lun_0"))
    assert lun.lun == 0
    assert lun.alias == "mylink"
    assert lun.storage_object == fileio
    assert lun.parent_tpg is tpg
    assert repr(lun) == "<LUN 0 (fileio/disk1)>"
    assert fileio.status == "activated"
    assert list(fileio.attached_luns) == [lun]


def test_lun_generated_alias_and_index(tpg, fileio):
    LUN(tpg, 0, fileio)
    lun = tpg.lun(None, fileio)
    assert lun.lun == 1
    assert len(lun.alias) == 10


def test_lun_lookup(lun, tpg):
    again = LUN(tpg, 0)
    assert again == lun
    assert again.alias == "lun0link"
    with pytest.raises(RTSLibNotInCFSError):
        LUN(tpg, 5)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"lun": -1}, "LUN must be 0 to 65535"),
        ({"lun": 65536}, "LUN must be 0 to 65535"),
        ({"lun": 0, "alias": "x"}, "alias parameter has no meaning"),
    ],
)
def test_lun_invalid(tpg, args, message):
    with pytest.raises(RTSLibError, match=message):
        LUN(tpg, **args)


def test_lun_invalid_parent():
    with pytest.raises(RTSLibError, match="Invalid parent TPG"):
        LUN("tpg", 0)


def test_lun_invalid_alias_rolls_back(tpg, fileio):
    with pytest.raises(RTSLibError, match="Invalid alias: a/b"):
        LUN(tpg, 0, fileio, alias="a/b")
    assert list(tpg.luns) == []


def test_lun_deleted_storage_object(tpg, fileio):
    so = FileIOStorageObject("disk1")
    fileio.delete()
    with pytest.raises(RTSLibError, match="storage_object does not exist"):
        LUN(tpg, 0, so)
    assert list(tpg.luns) == []


def test_lun_unconfigured_storage_object(tpg, cfs):
    """The kernel refuses to export a device that is not enabled."""
    cfs.path("core", "fileio_0").mkdir()
    cfs.path("core", "fileio_0", "half").mkdir()
    with pytest.raises(OSError, match=rf"^\[Errno {errno.ENODEV}\] "):
        LUN(tpg, 0, FileIOStorageObject("half"))
    assert list(tpg.luns) == []


def test_lun_broken(tpg, cfs):
    """A LUN directory without link, e.g. a half-done creation."""
    cfs.path(tpg.path, "lun", "lun_3").mkdir()
    lun = LUN(tpg, 3)
    with pytest.raises(RTSLibBrokenLink):
        lun.alias  # noqa: B018
    lun.delete()
    assert not lun.exists


def test_lun_alua(lun, fileio):
    from rtslib import ALUATargetPortGroup

    assert lun.alua_tg_pt_gp_name == "default_tg_pt_gp"
    group = ALUATargetPortGroup(fileio, "group1", 7)
    assert lun.alua_tg_pt_gp_name != "group1"
    lun.alua_tg_pt_gp_name = "group1"
    assert lun.alua_tg_pt_gp_name == "group1"
    assert group.members == [{"driver": "iscsi", "target": TARGET_IQN, "tpgt": 1, "lun": 0}]

    assert lun.alua_tg_pt_offline is False
    assert lun.alua_tg_pt_status == 0
    assert lun.alua_tg_pt_write_md is False
    assert LUN._set_alua_tg_pt_offline(lun, True) == 0
    assert lun.alua_tg_pt_offline is True
    assert LUN._set_alua_tg_pt_status(lun, LUN.ALUA_STATUS_ALTERED_BY_IMPLICIT_ALUA) == 0
    assert lun.alua_tg_pt_status == 2
    assert LUN._set_alua_tg_pt_status(lun, 7) == -1
    assert LUN._set_alua_tg_pt_write_md(lun, True) == 0
    assert lun.alua_tg_pt_write_md is True


def test_lun_alua_unknown_group(lun):
    assert LUN._set_alua_tg_pt_gp_name(lun, "nosuchgroup") == -1
    assert lun.alua_tg_pt_gp_name == "default_tg_pt_gp"


def test_lun_alua_group_deleted(lun, fileio):
    from rtslib import ALUATargetPortGroup

    group = ALUATargetPortGroup(fileio, "group1", 7)
    lun.alua_tg_pt_gp_name = "group1"
    group.delete()
    assert lun.alua_tg_pt_gp_name == "default_tg_pt_gp"


@pytest.fixture
def pscsi_lun(rtsroot, cfs, tpg, monkeypatch):  # noqa: ARG001 (dbroot is set first)
    from rtslib import tcm

    cfs.add_scsi_device((1, 0, 0, 0))
    monkeypatch.setattr(tcm, "convert_scsi_hctl_to_path", lambda *_hctl: "/dev/sdx")
    monkeypatch.setattr(tcm, "is_dev_in_use", lambda _path: False)
    so = PSCSIStorageObject("pt", dev="1:0:0:0")
    return LUN(tpg, 0, so)


def test_lun_alua_not_supported(pscsi_lun):
    assert pscsi_lun.alua_tg_pt_gp_name is None
    assert LUN._set_alua_tg_pt_gp_name(pscsi_lun, "default_tg_pt_gp") == -1
    assert pscsi_lun.alua_tg_pt_offline is None
    assert LUN._set_alua_tg_pt_offline(pscsi_lun, True) == -1
    assert pscsi_lun.alua_tg_pt_status is None
    assert LUN._set_alua_tg_pt_status(pscsi_lun, 1) == -1
    assert pscsi_lun.alua_tg_pt_write_md is None
    assert LUN._set_alua_tg_pt_write_md(pscsi_lun, True) == -1
    assert pscsi_lun.dump()["alua_tg_pt_gp_name"] is None


def test_lun_dump(lun):
    assert lun.dump() == {
        "storage_object": "/backstores/fileio/disk1",
        "index": 0,
        "alias": "lun0link",
        "alua_tg_pt_gp_name": "default_tg_pt_gp",
    }


def test_lun_delete_removes_mapped_luns(lun, node_acl, fileio):
    MappedLUN(node_acl, 0, lun)
    lun.delete()
    assert list(node_acl.mapped_luns) == []
    assert fileio.status == "deactivated"


# -- NetworkPortal --------------------------------------------------------


def test_network_portal(tpg, cfs):
    np = NetworkPortal(tpg, "192.168.0.1")
    assert np.path == str(cfs.path(tpg.path, "np", "192.168.0.1:3260"))
    assert (np.ip_address, np.port) == ("192.168.0.1", 3260)
    assert np.parent_tpg is tpg
    assert repr(np) == "<NetworkPortal 192.168.0.1 port 3260>"
    assert list(tpg.network_portals) == [np]


def test_network_portal_ipv6(tpg):
    np = tpg.network_portal("[::1]", 3261)
    (found,) = tpg.network_portals
    assert (found.ip_address, found.port) == ("[::1]", 3261)
    assert found == np


def test_network_portal_invalid(tpg):
    with pytest.raises(RTSLibError, match="Invalid port"):
        NetworkPortal(tpg, "0.0.0.0", "http")
    with pytest.raises(RTSLibError, match="Invalid parent TPG"):
        NetworkPortal("tpg", "0.0.0.0")
    with pytest.raises(RTSLibNotInCFSError):
        NetworkPortal(tpg, "0.0.0.0", mode="lookup")


def test_network_portal_iser_offload(tpg):
    np = tpg.network_portal("0.0.0.0", 3260)
    assert np.iser is False
    assert np.offload is False
    np.iser = True
    np.offload = True
    assert np.dump() == {"ip_address": "0.0.0.0", "port": 3260, "iser": True, "offload": True}


def test_network_portal_iser_rejected(tpg, cfs, monkeypatch):
    np = tpg.network_portal("0.0.0.0", 3260)

    def refuse(_value):
        raise OSError(19, "No such device")

    monkeypatch.setitem(cfs._store, str(cfs.path(np.path, "iser")), refuse)
    monkeypatch.setitem(cfs._store, str(cfs.path(np.path, "cxgbit")), refuse)
    with pytest.raises(RTSLibError, match="Cannot change iser"):
        np.iser = True
    with pytest.raises(RTSLibError, match="Cannot change offload"):
        np.offload = True


def test_network_portal_old_kernel(tpg, cfs):
    """Kernels without iser or cxgbit attributes."""
    np = tpg.network_portal("0.0.0.0", 3260)
    for name in ("iser", "cxgbit"):
        cfs.path(np.path, name).unlink()
    assert np.iser is False
    assert np.offload is False
    np.iser = True
    np.offload = True
    np.delete()


def test_network_portals_not_supported():
    tpg = TPG(Target(FabricModule("loopback"), NAA), 1)
    assert list(tpg.network_portals) == []


# -- NodeACL ----------------------------------------------------------------


def test_node_acl(tpg, cfs):
    acl = NodeACL(tpg, "IQN.1994-05.com.redhat:Client1")
    assert acl.node_wwn == INITIATOR_IQN
    assert acl.wwn_type == "iqn"
    assert acl.path == str(cfs.path(tpg.path, "acls", INITIATOR_IQN))
    assert acl.parent_tpg is tpg
    assert repr(acl) == f"<NodeACL {INITIATOR_IQN}>"
    assert list(tpg.node_acls) == [acl]


def test_node_acl_invalid(tpg):
    with pytest.raises(RTSLibError, match="WWN not valid"):
        NodeACL(tpg, "not an iqn")
    with pytest.raises(RTSLibError, match="Invalid parent TPG"):
        NodeACL("tpg", INITIATOR_IQN)


def test_node_acl_fabric_wwn_format():
    """qla2xxx stores WWNs with colons in configfs."""
    target = Target(FabricModule("qla2xxx"), "naa.2100001b32812345")
    tpg = TPG(target, 1)
    acl = tpg.node_acl("naa.2100001b32800001")
    assert acl.path.endswith("/acls/21:00:00:1b:32:80:00:01")
    assert [a.node_wwn for a in tpg.node_acls] == ["naa.2100001b32800001"]


def test_node_acl_tcq_depth(node_acl):
    assert node_acl.tcq_depth == "64"
    node_acl.tcq_depth = 128
    assert node_acl.tcq_depth == "128"


@pytest.mark.xfail(
    raises=TypeError,
    reason="bug #244: _set_tcq_depth() indexes the OSError (msg[1]) instead of raising RTSLibError",
)
def test_node_acl_tcq_depth_rejected(node_acl, cfs, monkeypatch):
    def refuse(_value):
        raise OSError(22, "Invalid argument")

    monkeypatch.setitem(cfs._store, str(cfs.path(node_acl.path, "cmdsn_depth")), refuse)
    with pytest.raises(RTSLibError, match="Cannot set tcq_depth"):
        node_acl.tcq_depth = 0


def test_node_acl_tag(node_acl, cfs):
    assert node_acl.tag is None
    node_acl.tag = "group1"
    assert node_acl.tag == "group1"
    node_acl.tag = None
    assert cfs.writes_to(node_acl.path, "tag")[-1] == "NULL"
    assert node_acl.tag is None


def test_node_acl_tag_too_long_is_ignored(node_acl):
    node_acl.tag = "x" * 64
    assert node_acl.tag is None


def test_node_acl_chap(node_acl):
    node_acl.chap_userid = "user"
    node_acl.chap_password = "secret"
    assert node_acl.authenticate_target is False
    node_acl.chap_mutual_userid = "muser"
    node_acl.chap_mutual_password = "msecret"
    assert node_acl.authenticate_target is True
    d = node_acl.dump()
    assert {k: v for k, v in d.items() if k.startswith("chap_")} == {
        "chap_userid": "user",
        "chap_password": "secret",
        "chap_mutual_userid": "muser",
        "chap_mutual_password": "msecret",
    }


SESSION_INFO = (
    # iscsi_target_configfs.c: lio_target_nacl_info_show()
    "InitiatorName: iqn.1994-05.com.redhat:client1\n"
    "InitiatorAlias: client1\n"
    "LIO Session ID: 4   ISID: 0x80 00 00 00 00 00  TSIH: 3  SessionType: Normal\n"
    "Session State: TARG_SESS_STATE_LOGGED_IN\n"
    "---------------------[iSCSI Session Values]-----------------------\n"
    "  CmdSN/WR  :  CmdSN/WC  :  ExpCmdSN  :  MaxCmdSN  :     ITT    :     TTT\n"
    " 0x00000040   0x00000040   0x0000001d   0x0000005c   0xffffffff   0xffffffff\n"
    "----------------------[iSCSI Connections]-------------------------\n"
    "CID: 0  Connection State: TARG_CONN_STATE_LOGGED_IN\n"
    "   Address 192.168.0.10 TCP  StatSN: 0x00000015\n"
    "CID: 1  Connection State: TARG_CONN_STATE_IN_LOGOUT\n"
    "   Address fe80::1 TCP  StatSN: 0x00000002\n"
)


def test_node_acl_no_session(node_acl):
    assert node_acl.session is None


def test_node_acl_session(node_acl, cfs, rtsroot):
    cfs.sessions[node_acl.path] = SESSION_INFO
    assert node_acl.session == {
        "parent_nodeacl": node_acl,
        "alias": "client1",
        "id": 4,
        "type": "Normal",
        "state": "LOGGED_IN",
        "connections": [
            {"cid": 0, "cstate": "LOGGED_IN", "address": "192.168.0.10", "transport": "TCP"},
            {"cid": 1, "cstate": "IN_LOGOUT", "address": "fe80::1", "transport": "TCP"},
        ],
    }
    assert [s["id"] for s in rtsroot.sessions] == [4]


def test_node_acl_session_unsupported():
    """Fabrics other than iSCSI have no info file."""
    tpg = TPG(Target(FabricModule("qla2xxx"), "naa.2100001b32812345"), 1)
    assert tpg.node_acl("naa.2100001b32800001").session is None


def test_node_acls_not_supported():
    tpg = TPG(Target(FabricModule("loopback"), NAA), 1)
    assert list(tpg.node_acls) == []
    assert tpg.node_acl_groups is None


def test_node_acl_delete(node_acl, lun):
    MappedLUN(node_acl, 0, lun)
    MappedLUN(node_acl, 1, lun)
    node_acl.delete()
    assert not node_acl.exists


# -- MappedLUN --------------------------------------------------------------


def test_mapped_lun(node_acl, lun, cfs):
    mlun = MappedLUN(node_acl, 5, lun, write_protect=True, alias="mlink")
    assert mlun.path == str(cfs.path(node_acl.path, "lun_5"))
    assert mlun.mapped_lun == 5
    assert mlun.tpg_lun == lun
    assert mlun.write_protect is True
    assert mlun.alias == "mlink"
    assert mlun.node_wwn == INITIATOR_IQN
    assert mlun.parent_nodeacl is node_acl
    assert repr(mlun) == f"<MappedLUN {INITIATOR_IQN} lun 5 -> tpg1 lun 0>"
    assert list(lun.mapped_luns) == [mlun]
    assert mlun.dump() == {"write_protect": True, "index": 5, "tpg_lun": 0, "alias": "mlink"}


def test_mapped_lun_by_index(node_acl, lun):
    mlun = node_acl.mapped_lun(0, 0)
    assert mlun.tpg_lun == lun
    assert mlun.write_protect is False
    mlun.write_protect = True
    assert MappedLUN(node_acl, 0).write_protect is True


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"mapped_lun": "x"}, "must be an integer value"),
        ({"mapped_lun": -1}, "Mapped LUN must be >= 0"),
        ({"mapped_lun": 0, "write_protect": True}, "no meaning without the tpg_lun"),
        ({"mapped_lun": 0, "tpg_lun": "x"}, "must be either an integer or a LUN"),
        ({"mapped_lun": 0, "tpg_lun": 9}, "LUN 9 does not exist in this TPG"),
    ],
)
@pytest.mark.usefixtures("lun")
def test_mapped_lun_invalid(node_acl, args, message):
    with pytest.raises(RTSLibError, match=message):
        MappedLUN(node_acl, **args)
    assert list(node_acl.mapped_luns) == []


def test_mapped_lun_invalid_parent(node_acl, lun):
    with pytest.raises(RTSLibError, match="must be a NodeACL object"):
        MappedLUN("acl", 0, lun)
    node_acl.delete()
    with pytest.raises(RTSLibError, match="parent_nodeacl does not exist"):
        MappedLUN(node_acl, 0, lun)


def test_mapped_lun_lookup_missing(node_acl):
    with pytest.raises(RTSLibNotInCFSError):
        MappedLUN(node_acl, 0)


def test_mapped_lun_broken(node_acl, cfs):
    cfs.path(node_acl.path, "lun_0").mkdir()
    mlun = MappedLUN(node_acl, 0)
    with pytest.raises(RTSLibBrokenLink):
        mlun.tpg_lun  # noqa: B018
    mlun.delete()
    assert not mlun.exists


# -- NodeACLGroup and MappedLUNGroup --------------------------------------


@pytest.fixture
def group(tpg):
    group = NodeACLGroup(tpg, "servers")
    group.add_acl(INITIATOR_IQN)
    return group


def test_group_name(tpg):
    with pytest.raises(RTSLibError, match=r"'\.' not permitted"):
        NodeACLGroup(tpg, "a.b")
    assert repr(NodeACLGroup(tpg, "g")) == "<NodeACLGroup g>"


def test_group_empty(tpg):
    group = NodeACLGroup(tpg, "empty")
    assert not group.exists
    assert list(group.wwns) == []
    assert list(group.mapped_lun_groups) == []
    with pytest.raises(IndexError, match="Group is empty"):
        group.tcq_depth  # noqa: B018


def test_group_add_acl(group, tpg):
    assert group.exists
    assert list(group.wwns) == [INITIATOR_IQN]
    assert NodeACL(tpg, INITIATOR_IQN).tag == "servers"
    assert [g.name for g in tpg.node_acl_groups] == ["servers"]
    group.add_acl(INITIATOR_IQN)  # already a member
    assert list(group.wwns) == [INITIATOR_IQN]


def test_group_new_member_takes_config(group, tpg, lun):
    group.mapped_lun_group(3, lun, write_protect=True)
    group.set_attribute("dataout_timeout", 7)
    other = NodeACL(tpg, INITIATOR2_IQN)
    MappedLUN(other, 9, lun)  # dropped when joining
    group.add_acl(INITIATOR2_IQN)

    assert sorted(group.wwns) == [INITIATOR_IQN, INITIATOR2_IQN]
    assert [(m.mapped_lun, m.write_protect) for m in other.mapped_luns] == [(3, True)]
    assert other.get_attribute("dataout_timeout") == "7"


def test_group_properties(group, tpg):
    group.add_acl(INITIATOR2_IQN)
    group.tcq_depth = 16
    assert group.tcq_depth == "16"
    assert {a.tcq_depth for a in tpg.node_acls} == {"16"}
    assert group.authenticate_target is False
    assert group.get_attribute("dataout_timeout") == "0"
    assert "dataout_timeout" in group.list_attributes()
    assert group.list_parameters(writable=True) == []
    assert group.has_feature("acls")
    assert group.parent_tpg is tpg


@pytest.mark.usefixtures("tpg")
def test_group_chap(group):
    group.add_acl(INITIATOR2_IQN)
    group.set_userids("everyone")
    group.set_passwords("one", wwn=INITIATOR_IQN)
    group.set_mutual_userids("m")
    group.set_mutual_passwords("mp")
    assert dict(group.get_userids()) == {INITIATOR_IQN: "everyone", INITIATOR2_IQN: "everyone"}
    assert dict(group.get_passwords()) == {INITIATOR_IQN: "one", INITIATOR2_IQN: ""}
    assert dict(group.get_mutual_userids())[INITIATOR2_IQN] == "m"
    assert dict(group.get_mutual_passwords())[INITIATOR_IQN] == "mp"


def test_group_rename(group, tpg):
    group.name = "renamed"
    assert group.name == "renamed"
    assert NodeACL(tpg, INITIATOR_IQN).tag == "renamed"
    with pytest.raises(RTSLibError, match=r"'\.' not permitted"):
        group.name = "a.b"


def test_group_sessions(group, cfs):
    acl = next(iter(group._node_acls))
    cfs.sessions[acl.path] = SESSION_INFO
    assert [s["id"] for s in group.sessions] == [4]


def test_group_remove_and_delete(group, tpg):
    group.add_acl(INITIATOR2_IQN)
    group.remove_acl(INITIATOR_IQN)
    assert list(group.wwns) == [INITIATOR2_IQN]
    group.delete()
    assert list(tpg.node_acls) == []


def test_mapped_lun_group(group, tpg, lun):
    group.add_acl(INITIATOR2_IQN)
    mlg = group.mapped_lun_group(2, lun)
    assert repr(mlg) == "<MappedLUNGroup servers:lun 2>"
    assert mlg.mapped_lun == 2
    assert mlg.parent_nodeaclgroup is group
    assert mlg.tpg_lun == lun
    assert mlg.write_protect is False
    mlg.write_protect = True
    assert {m.write_protect for a in tpg.node_acls for m in a.mapped_luns} == {True}
    assert [g.mapped_lun for g in group.mapped_lun_groups] == [2]
    mlg.delete()
    assert not mlg.exists
    assert [list(a.mapped_luns) for a in tpg.node_acls] == [[], []]


# -- misc ---------------------------------------------------------------------


@pytest.mark.usefixtures("rtsroot")
def test_lun_with_ramdisk_and_storage_object_lookup(tpg):
    so = RDMCPStorageObject("ram1", size=4096)
    lun = LUN(tpg, 0, so)
    assert LUN(tpg, 0).storage_object == so
    assert isinstance(LUN(tpg, 0).storage_object, RDMCPStorageObject)
    assert lun.dump()["storage_object"] == "/backstores/ramdisk/ram1"
