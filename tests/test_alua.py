"""
Tests of ALUA target port groups (rtslib.alua).
"""

import pytest

from rtslib import ALUATargetPortGroup, UserBackedStorageObject
from rtslib.alua import alua_rw_params
from rtslib.utils import RTSLibALUANotSupportedError, RTSLibError


@pytest.fixture
def group(fileio):
    return ALUATargetPortGroup(fileio, "group1", 7)


def test_default_group(fileio):
    (default,) = fileio.alua_tpgs
    assert default.name == "default_tg_pt_gp"
    assert default.tg_pt_gp_id == 0
    assert repr(default) == "<ALUA TPG default_tg_pt_gp>"
    with pytest.raises(RTSLibError, match="Can not delete default_tg_pt_gp"):
        default.delete()


def test_create(group, fileio, cfs):
    assert group.path == str(cfs.path(fileio.path, "alua", "group1"))
    assert group.tg_pt_gp_id == 7
    assert sorted(g.name for g in fileio.alua_tpgs) == ["default_tg_pt_gp", "group1"]
    assert ALUATargetPortGroup(fileio, "group1").tg_pt_gp_id == 7


def test_lookup_missing(fileio):
    with pytest.raises(RTSLibError, match="No such ALUATargetPortGroup"):
        ALUATargetPortGroup(fileio, "nope")


@pytest.mark.usefixtures("group")
def test_create_existing(fileio):
    with pytest.raises(RTSLibError, match="already exists"):
        ALUATargetPortGroup(fileio, "group1", 8)


@pytest.mark.parametrize("tag", [0, 65536, -1])
def test_invalid_tag(fileio, tag):
    with pytest.raises(RTSLibError, match="TPG Tag must be between 1 and 65535"):
        ALUATargetPortGroup(fileio, "group1", tag)


@pytest.mark.usefixtures("group")
def test_duplicate_id_rolls_back(fileio, cfs):
    with pytest.raises(RTSLibError, match="Cannot set id to 7"):
        ALUATargetPortGroup(fileio, "group2", 7)
    assert not cfs.path(fileio.path, "alua", "group2").exists()


@pytest.mark.usefixtures("rtsroot")
def test_not_supported():
    so = UserBackedStorageObject("u", config="rbd/x", size=4096)
    with pytest.raises(RTSLibALUANotSupportedError):
        ALUATargetPortGroup(so, "group1", 2)


@pytest.mark.parametrize(
    ("prop", "value"),
    [
        ("alua_access_state", 2),
        ("alua_access_status", 1),
        ("alua_access_type", 2),
        ("preferred", 1),
        ("alua_write_metadata", 1),
        ("alua_support_active_nonoptimized", 0),
        ("alua_support_active_optimized", 0),
        ("alua_support_offline", 0),
        ("alua_support_unavailable", 0),
        ("alua_support_standby", 0),
        ("alua_support_transitioning", 0),
        ("trans_delay_msecs", 30),
        ("implicit_trans_secs", 5),
        ("nonop_delay_msecs", 10),
    ],
)
def test_properties(group, cfs, prop, value):
    setattr(group, prop, value)
    assert getattr(group, prop) == value
    assert cfs.writes_to(group.path, prop) == [str(value)]


def test_defaults(group):
    assert group.alua_access_state == 0
    assert group.alua_access_status == 0
    assert group.alua_access_type == 3
    assert group.nonop_delay_msecs == 100
    assert group.alua_support_lba_dependent == 0
    assert group.members == []


@pytest.mark.parametrize(
    ("prop", "value", "message"),
    [
        ("alua_access_state", 5, "Cannot change ALUA state"),
        ("alua_access_status", 3, "Cannot change ALUA status"),
        ("alua_access_type", 4, "Cannot change ALUA access type"),
    ],
)
def test_rejected_values(group, prop, value, message):
    with pytest.raises(RTSLibError, match=message):
        setattr(group, prop, value)


def test_state_needs_implicit_alua(group):
    group.alua_access_type = 2  # explicit only
    with pytest.raises(RTSLibError, match="Cannot change ALUA state"):
        group.alua_access_state = 1


def test_members(group, fileio, tpg):
    from rtslib import LUN

    lun0 = LUN(tpg, 0, fileio)
    lun1 = LUN(tpg, 1, fileio)
    lun0.alua_tg_pt_gp_name = "group1"
    lun1.alua_tg_pt_gp_name = "group1"
    target = tpg.parent_target.wwn
    assert group.members == [
        {"driver": "iscsi", "target": target, "tpgt": 1, "lun": 0},
        {"driver": "iscsi", "target": target, "tpgt": 1, "lun": 1},
    ]


def test_dump(group):
    group.alua_access_type = 1
    d = group.dump()
    assert d["name"] == "group1"
    assert d["tg_pt_gp_id"] == 7
    assert d["alua_access_type"] == 1
    assert set(alua_rw_params) <= set(d)


def test_setup(fileio):
    errors = []
    ALUATargetPortGroup.setup(fileio, {"name": "default_tg_pt_gp", "tg_pt_gp_id": 0}, errors.append)
    ALUATargetPortGroup.setup(
        fileio,
        {"name": "g", "tg_pt_gp_id": 3, "alua_access_type": 1, "preferred": 1},
        errors.append,
    )
    g = ALUATargetPortGroup(fileio, "g")
    assert (g.tg_pt_gp_id, g.alua_access_type, g.preferred) == (3, 1, 1)
    assert errors == []


def test_setup_bad_value(fileio):
    with pytest.raises(
        RTSLibError,
        match="Could not set attribute 'alua_access_type' for alua tpg 'g'",
    ):
        ALUATargetPortGroup.setup(
            fileio,
            {"name": "g", "tg_pt_gp_id": 3, "alua_access_type": 9},
            [].append,
        )


def test_delete_resets_luns(group, lun):
    lun.alua_tg_pt_gp_name = "group1"
    group.delete()
    assert not group.exists
    assert lun.alua_tg_pt_gp_name == "default_tg_pt_gp"
