import importlib.util
import pathlib

import pytest

SPEC = importlib.util.spec_from_file_location(
    "check_versions", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check_versions.py")
cv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cv)


@pytest.mark.parametrize("required,actual,ok", [
    ("1.0.0", "1.0.0", True),
    ("1.0.0", "1.4.2", True),
    ("1.2.0", "1.1.9", False),
    ("1.0.0", "2.0.0", False),   # a new major version can break the app
    ("2.0.0", "1.9.9", False),
])
def test_compatible(required, actual, ok):
    assert cv.compatible(required, actual) is ok


def test_rejects_garbage():
    with pytest.raises(ValueError):
        cv.parse("latest")
