from pathlib import Path

import pytest

from graynet.tools.network import _read_cgroup_v1


@pytest.mark.parametrize("layout", ["cpu,cpuacct", "cpuacct,cpu", "split"])
@pytest.mark.parametrize("quota,expected", [("-1", "max"), ("25000", "25000")])
def test_v1_telemetry_uses_the_correct_controller_and_converts_units(
    tmp_path, layout, quota, expected
):
    cpu = tmp_path / ("cpu" if layout == "split" else layout)
    accounting = tmp_path / ("cpuacct" if layout == "split" else layout)
    cpu.mkdir()
    accounting.mkdir(exist_ok=True)
    (cpu / "cpu.cfs_quota_us").write_text(quota)
    (cpu / "cpu.cfs_period_us").write_text("100000")
    (cpu / "cpu.stat").write_text("nr_periods 12\nnr_throttled 3\nthrottled_time 5000000\n")
    (accounting / "cpuacct.usage").write_text("73000000")

    assert _read_cgroup_v1(tmp_path, "cpu.max") == f"{expected} 100000\n"
    values = dict(line.split() for line in _read_cgroup_v1(tmp_path, "cpu.stat").splitlines())
    assert values == {
        "usage_usec": "73000",
        "nr_periods": "12",
        "nr_throttled": "3",
        "throttled_usec": "5000",
    }


def test_missing_accounting_data_remains_an_error(tmp_path):
    cpu = tmp_path / "cpu"
    cpu.mkdir()
    (cpu / "cpu.stat").write_text("nr_periods 12\n")
    with pytest.raises(FileNotFoundError) as failure:
        _read_cgroup_v1(tmp_path, "cpu.stat")
    assert Path(failure.value.filename) == tmp_path / "cpuacct/cpuacct.usage"
