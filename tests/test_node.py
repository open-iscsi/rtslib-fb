"""
Tests of the CFSNode base class, through small and real subclasses.
"""

import pytest

from rtslib.node import CFSNode
from rtslib.utils import RTSLibError, RTSLibNotInCFSError


class Node(CFSNode):
    """A CFSNode at an arbitrary configfs path."""

    def __init__(self, *parts, mode=None):
        super().__init__()
        self._path = f"{self.configfs_dir}/{'/'.join(parts)}"
        if mode:
            self._create_in_cfs_ine(mode)


def test_root_path(cfs):
    node = CFSNode()
    assert node.path == str(cfs.root)
    assert node.exists


@pytest.mark.parametrize("mode", ["any", "create"])
def test_create(cfs, mode):
    node = Node("iscsi", mode=mode)
    assert node.exists
    assert cfs.path("iscsi").is_dir()


def test_any_on_existing():
    Node("iscsi", mode="create")
    assert Node("iscsi", mode="any").exists


def test_lookup_missing():
    with pytest.raises(RTSLibNotInCFSError, match="No such Node in configfs"):
        Node("iscsi", mode="lookup")


def test_create_existing():
    Node("iscsi", mode="create")
    with pytest.raises(RTSLibError, match="This Node already exists in configFS"):
        Node("iscsi", mode="create")


def test_invalid_mode():
    with pytest.raises(RTSLibError, match="Invalid mode: bogus"):
        Node("iscsi", mode="bogus")


def test_create_refused_by_kernel():
    """The kernel's mkdir error is wrapped in an RTSLibError."""
    with pytest.raises(RTSLibError, match="Could not create Node in configFS"):
        Node("nosuchfabric", mode="create")


def test_check_self_after_delete():
    node = Node("iscsi", mode="create")
    node.delete()
    assert not node.exists
    with pytest.raises(RTSLibNotInCFSError, match="does not exist in configFS"):
        node.list_attributes()
    node.delete()  # nothing to do


def test_equality_and_hash():
    a, b, c = Node("iscsi"), Node("iscsi"), Node("loopback")
    assert a == b
    assert a != c
    assert hash(a) == hash(b)
    assert len({a, b, c}) == 2


def test_list_attributes(fileio):
    all_attrs = fileio.list_attributes()
    assert "block_size" in all_attrs
    assert all_attrs == sorted(all_attrs)
    ro = fileio.list_attributes(writable=False)
    rw = fileio.list_attributes(writable=True)
    assert {"hw_block_size", "hw_max_sectors", "alua_support", "pgr_support"} == set(ro)
    assert set(ro) | set(rw) == set(all_attrs)
    assert not set(ro) & set(rw)
    assert fileio.list_attributes(readable=True) == all_attrs
    assert fileio.list_attributes(readable=False) == []


def test_list_parameters(tpg):
    assert "AuthMethod" in tpg.list_parameters()
    assert tpg.list_parameters(writable=False) == []


def test_list_parameters_without_param_group(fileio):
    assert fileio.list_parameters() == []


def test_get_set_attribute(fileio, cfs):
    assert fileio.get_attribute("block_size") == "512"
    fileio.set_attribute("block_size", 4096)
    assert fileio.get_attribute("block_size") == "4096"
    assert cfs.writes_to("core/fileio_0/disk1/attrib/block_size") == ["4096"]


def test_get_missing_attribute(fileio):
    with pytest.raises(RTSLibError, match="Cannot find attribute: nope"):
        fileio.get_attribute("nope")
    with pytest.raises(RTSLibError, match="Cannot find attribute: nope"):
        fileio.set_attribute("nope", 1)


def test_set_read_only_attribute(fileio):
    with pytest.raises(RTSLibError, match="Cannot set attribute hw_block_size"):
        fileio.set_attribute("hw_block_size", 4096)


def test_get_set_parameter(tpg, cfs):
    assert tpg.get_parameter("TargetAlias") == "LIO Target"
    tpg.set_parameter("TargetAlias", "mine")
    assert tpg.get_parameter("TargetAlias") == "mine"
    # Parameters are written with a newline
    assert cfs.writes_to(tpg.path, "param", "TargetAlias") == ["mine\n"]


def test_get_missing_parameter(tpg):
    with pytest.raises(RTSLibError, match="Cannot find RFC-3720 parameter: Nope"):
        tpg.get_parameter("Nope")
    with pytest.raises(RTSLibError, match="Cannot find parameter: Nope"):
        tpg.set_parameter("Nope", "x")


def test_set_read_only_parameter(node_acl):
    with pytest.raises(RTSLibError, match="Cannot set parameter MaxConnections"):
        node_acl.set_parameter("MaxConnections", "2")


def test_dump_attributes_and_parameters(tpg):
    tpg.set_parameter("TargetAlias", "mine")
    d = CFSNode.dump(tpg)
    assert d["attributes"]["login_timeout"] == 15
    assert d["parameters"]["TargetAlias"] == "mine"
    assert d["parameters"]["MaxBurstLength"] == "262144"  # parameters stay strings


def test_dump_skips_read_only(fileio):
    d = CFSNode.dump(fileio)
    assert "hw_block_size" not in d["attributes"]
    assert "parameters" not in d


def test_dump_empty():
    assert Node("iscsi", mode="create").dump() == {}
