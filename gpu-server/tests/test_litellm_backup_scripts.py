"""litellm/scripts/backup-postgres.sh and restore-postgres.sh, run for real
against fake `docker`, `rsync`, `ssh`, `curl` and `sleep` commands on PATH.

The fakes log every call. `rsync` and `ssh` act on a local directory that
stands in for the second host, so retention and the freshness file are checked
by their effect, not by the command text.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "litellm" / "scripts"
BACKUP = SCRIPTS / "backup-postgres.sh"
RESTORE = SCRIPTS / "restore-postgres.sh"

DB = "prod-db-container"
PROXY = "prod-proxy-container"
SECRET = "sk-must-never-be-printed"
ROW = f"{SECRET}\talias\n"


def sql_with_keys(count):
    return (
        'COPY public."LiteLLM_VerificationToken" (token, key_alias) FROM stdin;\n'
        + ROW * count
        + "\\.\n"
    )


GOOD_SQL = sql_with_keys(1)

# One program under several names. FAKE_FAIL is a JSON list of substrings: a
# call whose command line contains one fails (and leaks SECRET on stderr when
# it is pg_restore, as a real COPY error quotes the row).
FAKE = f"""#!{sys.executable}
import json, os, shutil, signal, subprocess, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
line = " ".join([name, *args])
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(line + "\\n")
# FAKE_SIGNAL "NAME:text": signal the calling script during calls containing text.
signal_name, _, during = os.environ.get("FAKE_SIGNAL", "").partition(":")
if signal_name and any(d in line for d in during.split(",")):
    os.kill(os.getppid(), getattr(signal, signal_name))
failed = any(f in line for f in json.loads(os.environ["FAKE_FAIL"]))
if name == "docker" and args[0] == "exec":
    if "pg_dump" in args:
        sys.stdout.write(os.environ["FAKE_DUMP"])
    elif "pg_restore" in args:
        sys.stdin.read()
        if failed:
            sys.stderr.write("CONTEXT: COPY row " + {SECRET!r})
        if "--dbname" not in line:
            sys.stdout.write(os.environ["FAKE_SQL"])
    elif "count(*)" in line:
        print(os.environ["FAKE_KEYS"])
    elif "key_alias" in line:
        print("sample key: alias=team models=chat max_parallel_requests=3")
if failed:
    sys.exit(1)
if name == "rsync":
    shutil.copy(args[-2], args[-1].split(":", 1)[1])
if name == "ssh":
    sys.exit(subprocess.run(["sh", "-c", args[-1]]).returncode)
"""


@pytest.fixture(scope="session")
def fake_bin(tmp_path_factory):
    directory = tmp_path_factory.mktemp("bin")
    for name in ("docker", "rsync", "ssh", "curl", "sleep"):
        path = directory / name
        path.write_text(FAKE)
        path.chmod(0o755)
    return directory


class Host:
    def __init__(self, tmp_path, fake_bin):
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.local = tmp_path / "local"
        self.remote = tmp_path / "remote"
        self.metrics = tmp_path / "metrics"
        self.metrics.mkdir()
        self.prom = self.metrics / "litellm_backup.prom"
        self.dump = tmp_path / "some.dump"
        self.dump.write_text("PGDMP data")
        self.env = {
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "FAKE_LOG": str(self.log),
            "FAKE_FAIL": "[]",
            "FAKE_DUMP": "PGDMP new",
            "FAKE_SQL": GOOD_SQL,
            "FAKE_KEYS": "5",
            "LITELLM_RESTORE_WAIT_SECONDS": "4",
            "LITELLM_DB_CONTAINER": DB,
            "LITELLM_PROXY_CONTAINER": PROXY,
            "LITELLM_BACKUP_DIR": str(self.local),
            "LITELLM_BACKUP_REMOTE_HOST": "backup@second-host",
            "LITELLM_BACKUP_REMOTE_DIR": str(self.remote),
            "LITELLM_BACKUP_REMOTE_METRICS_DIR": str(self.metrics),
            # The scripts must neither need nor print this.
            "LITELLM_DB_PASSWORD": SECRET,
        }

    def run(self, script, *args, fail=(), unset=(), **env):
        full = {**self.env, "FAKE_FAIL": json.dumps(fail), **env}
        for name in unset:
            del full[name]
        result = subprocess.run(
            ["bash", str(script), *map(str, args)],
            env=full,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 127, result.stderr  # a command was not found
        assert SECRET not in result.stdout + result.stderr
        assert SECRET not in self.log.read_text()
        return result

    def calls(self):
        return self.log.read_text().splitlines()

    def seed(self, count):
        """Older good dumps on both hosts."""
        names = [f"litellm-202001{day:02d}T033000Z.dump" for day in range(1, count + 1)]
        for directory in (self.local, self.remote):
            directory.mkdir()
            for name in names:
                (directory / name).write_text("PGDMP old")
            (directory / "unrelated.txt").write_text("keep me")
        return names


@pytest.fixture
def host(tmp_path, fake_bin):
    return Host(tmp_path, fake_bin)


def dumps(directory):
    return sorted(p.name for p in directory.glob("*.dump"))


# --- backup -----------------------------------------------------------------


def test_backup_keeps_bounded_copies_on_both_hosts_and_writes_freshness(host):
    old = host.seed(4)
    result = host.run(
        BACKUP, LITELLM_BACKUP_KEEP_LOCAL="2", LITELLM_BACKUP_KEEP_REMOTE="3"
    )
    assert result.returncode == 0, result.stderr

    new = dumps(host.local)[-1]
    assert new not in old
    assert dumps(host.local) == [old[-1], new]
    assert dumps(host.remote) == [*old[-2:], new]
    assert (host.remote / new).read_text() == "PGDMP new"
    assert (host.local / "unrelated.txt").exists() and (host.remote / "unrelated.txt").exists()
    # Owner-only, on both hosts.
    assert host.local.stat().st_mode & 0o777 == 0o700
    assert host.remote.stat().st_mode & 0o777 == 0o700
    assert (host.local / new).stat().st_mode & 0o777 == 0o600

    samples = dict(
        line.split() for line in host.prom.read_text().splitlines() if line[0] != "#"
    )
    assert samples["litellm_backup_bytes"] == str(len("PGDMP new"))
    assert int(samples["litellm_backup_last_success_timestamp_seconds"]) > 0
    # Nothing half-written is left behind.
    assert not list(host.local.glob("*.partial")) + list(host.local.glob(".*.partial"))


@pytest.mark.parametrize(
    "broken",
    [
        {"fail": ["pg_dump"]},
        {"FAKE_DUMP": ""},
        {"fail": ["pg_restore"]},
        {"FAKE_SQL": sql_with_keys(0)},
    ],
    ids=["pg_dump-fails", "empty-file", "unreadable", "no-keys"],
)
def test_bad_dump_replaces_and_prunes_nothing(host, broken):
    old = host.seed(3)
    host.prom.write_text("previous\n")
    result = host.run(
        BACKUP, LITELLM_BACKUP_KEEP_LOCAL="1", LITELLM_BACKUP_KEEP_REMOTE="1", **broken
    )
    assert result.returncode != 0
    assert "backup-postgres:" in result.stderr
    assert dumps(host.local) == old and dumps(host.remote) == old
    assert host.prom.read_text() == "previous\n"
    assert not [c for c in host.calls() if c.startswith(("rsync", "ssh"))]


def test_sharp_key_drop_keeps_every_dump_and_fails_until_accepted(host):
    old = host.seed(3)
    first = host.run(BACKUP, FAKE_SQL=sql_with_keys(50))
    assert first.returncode == 0, first.stderr
    good, good_remote = dumps(host.local), dumps(host.remote)
    assert good[:3] == old
    host.prom.write_text("previous\n")
    host.log.write_text("")

    # Twice: a suspect dump must not set the count the next run compares with.
    for _ in range(2):
        for leftover in host.local.glob("*.suspect.dump"):
            leftover.unlink()  # both runs can fall in the same second
        result = host.run(
            BACKUP,
            FAKE_SQL=sql_with_keys(24),
            LITELLM_BACKUP_KEEP_LOCAL="1",
            LITELLM_BACKUP_KEEP_REMOTE="1",
        )
        assert result.returncode != 0
        assert "24" in result.stderr and "50" in result.stderr
        suspect = [p for p in host.local.glob("*.dump") if p.name not in good]
        assert [p.read_text() for p in suspect] == ["PGDMP new"]
        assert set(good) < set(dumps(host.local))
        assert dumps(host.remote) == good_remote
        assert host.prom.read_text() == "previous\n"
    assert not [c for c in host.calls() if c.startswith(("rsync", "ssh"))]


def test_key_count_of_half_the_last_good_dump_is_accepted(host):
    host.seed(1)
    (host.local / ".last-good-keys").write_text("50\n")
    result = host.run(BACKUP, FAKE_SQL=sql_with_keys(25))
    assert result.returncode == 0, result.stderr
    assert (host.local / ".last-good-keys").read_text() == "25\n"


@pytest.mark.parametrize("step", ["rsync", "ssh"])
def test_failed_offhost_copy_keeps_local_dump_and_old_freshness(host, step):
    old = host.seed(2)
    host.prom.write_text("previous\n")
    result = host.run(BACKUP, fail=[step], LITELLM_BACKUP_KEEP_REMOTE="1")
    assert result.returncode != 0
    assert len(dumps(host.local)) == 3
    assert dumps(host.remote) == old
    assert host.prom.read_text() == "previous\n"


def test_missing_metrics_directory_fails(host):
    host.metrics.rmdir()
    assert host.run(BACKUP).returncode != 0


@pytest.mark.parametrize(
    "name",
    [
        "LITELLM_DB_CONTAINER",
        "LITELLM_BACKUP_DIR",
        "LITELLM_BACKUP_REMOTE_HOST",
        "LITELLM_BACKUP_REMOTE_DIR",
        "LITELLM_BACKUP_REMOTE_METRICS_DIR",
    ],
)
def test_backup_names_the_missing_setting(host, name):
    result = host.run(BACKUP, unset=[name])
    assert result.returncode != 0 and name in result.stderr
    assert host.calls() == []


@pytest.mark.parametrize(
    "bad",
    [
        {"LITELLM_BACKUP_KEEP_LOCAL": "0"},
        {"LITELLM_BACKUP_KEEP_REMOTE": "all"},
        {"LITELLM_BACKUP_REMOTE_DIR": "/x; rm -rf /"},
        {"LITELLM_BACKUP_REMOTE_HOST": "-oProxyCommand=x"},
    ],
)
def test_backup_rejects_unsafe_settings(host, bad):
    result = host.run(BACKUP, **bad)
    assert result.returncode != 0 and next(iter(bad)) in result.stderr
    assert host.calls() == []


# --- restore ----------------------------------------------------------------


def scratch_name(calls):
    run = next(c for c in calls if c.startswith("docker run")).split()
    return run[run.index("--name") + 1]


def assert_production_untouched(host):
    log = host.log.read_text()
    assert DB not in log and PROXY not in log
    # The only container started has no mount and no network.
    for call in host.calls():
        if call.startswith("docker run"):
            assert "--network none" in call
            assert not {"-v", "--volume", "--mount", "--volumes-from"} & set(call.split())


def test_scratch_restore_reports_and_never_touches_production(host):
    result = host.run(RESTORE, host.dump)
    assert result.returncode == 0, result.stderr
    assert "virtual keys: 5" in result.stdout
    assert "max_parallel_requests=3" in result.stdout
    assert_production_untouched(host)
    name = scratch_name(host.calls())
    execs = [c for c in host.calls() if c.startswith("docker exec")]
    assert execs and all(f" {name} " in c for c in execs)
    assert host.calls()[-1].startswith("docker rm") and name in host.calls()[-1]


def test_scratch_restore_works_without_production_settings(host):
    result = host.run(
        RESTORE, host.dump, unset=["LITELLM_DB_CONTAINER", "LITELLM_PROXY_CONTAINER"]
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "broken",
    [
        {"fail": ["pg_restore"]},
        {"fail": ["pg_isready"]},
        {"fail": ["docker run"]},
        {"FAKE_KEYS": "0"},
    ],
    ids=["restore-fails", "never-ready", "run-fails", "no-keys"],
)
def test_failed_scratch_restore_exits_nonzero_and_cleans_up(host, broken):
    result = host.run(RESTORE, host.dump, **broken)
    assert result.returncode != 0
    assert_production_untouched(host)
    assert host.calls()[-1].startswith("docker rm")


@pytest.mark.parametrize(
    "args",
    [
        ["--into-prod", "DUMP"],
        ["--into-production=yes", "DUMP"],
        ["DUMP", DB],
        ["--into-production"],
        [],
    ],
)
def test_restore_refuses_anything_but_the_exact_flag(host, args):
    result = host.run(RESTORE, *[host.dump if a == "DUMP" else a for a in args])
    assert result.returncode == 2
    assert host.calls() == []


@pytest.mark.parametrize("content", ["", "not a dump"])
@pytest.mark.parametrize("flags", [[], ["--into-production"]])
def test_restore_refuses_a_file_that_is_not_a_dump(host, content, flags):
    host.dump.write_text(content)
    assert host.run(RESTORE, *flags, host.dump).returncode != 0
    assert host.calls() == []


def step(calls, text):
    return next(i for i, call in enumerate(calls) if text in call)


def test_production_restore_stops_swaps_restarts_and_checks_health(host):
    result = host.run(RESTORE, "--into-production", host.dump)
    assert result.returncode == 0, result.stderr
    calls = host.calls()
    order = [
        step(calls, f"docker stop {PROXY}"),
        step(calls, "createdb"),
        step(calls, "pg_restore"),
        step(calls, "count(*)"),
        step(calls, "RENAME"),
        step(calls, f"docker start {PROXY}"),
        step(calls, "curl"),
    ]
    assert order == sorted(order)
    assert not [c for c in calls if "docker run" in c or "docker rm" in c]
    # The replaced database is kept, never dropped.
    assert not [c for c in calls if "dropdb" in c]


@pytest.mark.parametrize(
    "broken",
    [{"fail": ["createdb"]}, {"fail": ["pg_restore"]}, {"FAKE_KEYS": "0"}, {"fail": ["RENAME"]}],
    ids=["createdb-fails", "restore-fails", "no-keys", "swap-fails"],
)
def test_failed_production_restore_keeps_live_database_and_restarts_proxy(host, broken):
    result = host.run(RESTORE, "--into-production", host.dump, **broken)
    assert result.returncode != 0
    calls = host.calls()
    if broken != {"fail": ["RENAME"]}:
        assert not [c for c in calls if "RENAME" in c]
    dropped = [c.split()[-1] for c in calls if "dropdb" in c]
    assert dropped and "litellm" not in dropped
    assert f"docker start {PROXY}" in calls


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_second_interrupt_during_cleanup_still_restarts_the_proxy(host, name):
    # First signal while restoring, second while cleanup drops the unfinished database.
    result = host.run(
        RESTORE, "--into-production", host.dump, FAKE_SIGNAL=f"{name}:pg_restore,dropdb"
    )
    assert result.returncode != 0
    assert [c for c in host.calls() if "dropdb" in c]
    assert host.calls()[-1] == f"docker start {PROXY}"


def test_production_restore_does_nothing_when_the_proxy_will_not_stop(host):
    result = host.run(RESTORE, "--into-production", host.dump, fail=["docker stop"])
    assert result.returncode != 0
    assert not [c for c in host.calls() if DB in c]


def test_production_restore_fails_when_the_proxy_stays_unhealthy(host):
    result = host.run(RESTORE, "--into-production", host.dump, fail=["curl"])
    assert result.returncode != 0


@pytest.mark.parametrize("name", ["LITELLM_DB_CONTAINER", "LITELLM_PROXY_CONTAINER"])
def test_production_restore_names_the_missing_setting(host, name):
    result = host.run(RESTORE, "--into-production", host.dump, unset=[name])
    assert result.returncode != 0 and name in result.stderr
    assert host.calls() == []
