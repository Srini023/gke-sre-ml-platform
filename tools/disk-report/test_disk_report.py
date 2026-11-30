import json
import subprocess

import disk_report as dr

DF_SAMPLE = """\
Filesystem     1024-blocks      Used Available Capacity Mounted on
/dev/sda1         51474912  46327420   5147492      90% /
tmpfs              8165000         0   8165000       0% /dev/shm
/dev/sdb1        103081248  20616250  82464998      20% /data
/dev/sdc1         10255636   8204508   2051128      80% /mnt/my backups
overlay           51474912  46327420   5147492      90% /var/lib/docker/overlay2/abc/merged
"""


def test_parse_handles_spaces_in_mountpoint():
    mounts = dr.parse_df(DF_SAMPLE)
    assert [m.mountpoint for m in mounts][3] == "/mnt/my backups"
    assert mounts[0].use_pct == 90 and mounts[0].size_kb == 51474912


def test_parse_skips_malformed_and_dash_lines():
    text = "Filesystem 1024-blocks Used Available Capacity Mounted on\ngarbage\nremote:/x - - - - /net\n"
    assert dr.parse_df(text) == []


def test_evaluate_filters_pseudo_and_sorts_by_usage():
    mounts = dr.evaluate(dr.parse_df(DF_SAMPLE), threshold=85)
    assert [m.mountpoint for m in mounts] == ["/", "/mnt/my backups", "/data"]
    assert [m.over_threshold for m in mounts] == [True, False, False]


def test_include_all_keeps_pseudo():
    assert len(dr.evaluate(dr.parse_df(DF_SAMPLE), 85, include_all=True)) == 5


def test_threshold_is_inclusive():
    mounts = dr.evaluate(dr.parse_df(DF_SAMPLE), threshold=80)
    assert sum(m.over_threshold for m in mounts) == 2


def test_main_json_and_exit_code(capsys):
    rc = dr.main(["--json", "--threshold", "85"], df=lambda: DF_SAMPLE)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["alerts"] == 1 and out["mounts"][0]["mountpoint"] == "/"


def test_main_returns_0_when_all_ok(capsys):
    assert dr.main(["--threshold", "95"], df=lambda: DF_SAMPLE) == 0
    assert "STATUS" in capsys.readouterr().out


def test_main_returns_1_when_df_fails(capsys):
    def broken():
        raise subprocess.CalledProcessError(1, ["df"])

    assert dr.main([], df=broken) == 1
    assert "could not run df" in capsys.readouterr().err


def test_human_units():
    assert dr.human(512) == "512K"
    assert dr.human(2048) == "2M"
    assert dr.human(5 * 1024 * 1024) == "5G"


def test_snap_mounts_are_skipped():
    text = ("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            "snapfuse 65408 65408 0 100% /snap/core20/2922\n"
            "/dev/sdd 1055762868 9437184 992596820 1% /\n")
    mounts = dr.evaluate(dr.parse_df(text), threshold=85)
    assert [m.mountpoint for m in mounts] == ["/"]


def test_table_columns_align_with_long_mountpoints():
    mounts = dr.evaluate(dr.parse_df(DF_SAMPLE), threshold=85)
    lines = dr.render_table(mounts).splitlines()
    assert all(line.find("%") == lines[1].find("%") for line in lines[1:])
