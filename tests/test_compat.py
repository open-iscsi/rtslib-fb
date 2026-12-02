"""
Tests of the package's public names and the deprecated rtslib_fb alias.
"""

import importlib
import sys

import pytest

import rtslib


def test_public_names():
    for name in rtslib.__all__:
        assert hasattr(rtslib, name), name


@pytest.fixture
def fresh_rtslib_fb():
    """Import rtslib_fb as if for the first time."""
    saved = {k: v for k, v in sys.modules.items() if k == "rtslib_fb" or k.startswith("rtslib_fb.")}
    for k in saved:
        del sys.modules[k]
    yield
    for k in [k for k in sys.modules if k == "rtslib_fb" or k.startswith("rtslib_fb.")]:
        del sys.modules[k]
    sys.modules.update(saved)


@pytest.mark.usefixtures("fresh_rtslib_fb")
def test_rtslib_fb_is_deprecated():
    with pytest.warns(DeprecationWarning, match="import 'rtslib' instead"):
        importlib.import_module("rtslib_fb")


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.usefixtures("fresh_rtslib_fb")
def test_rtslib_fb_aliases_rtslib():
    rtslib_fb = importlib.import_module("rtslib_fb")
    assert rtslib_fb is rtslib
    utils = importlib.import_module("rtslib_fb.utils")
    assert utils is rtslib.utils
    assert utils.RTSLibError is rtslib.utils.RTSLibError
    from rtslib_fb.tcm import FileIOStorageObject

    assert FileIOStorageObject is rtslib.FileIOStorageObject
