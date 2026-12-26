"""What `python corpus/build.py` throws away before it builds: `--reset` removes SQL Server's data only, because Postgres
holds the engagements' control databases, which only `--reset-postgres` removes (#222's follow-up).

The tests run in the toolbox, which has no Docker, so Docker is a stand-in that removes what Docker would."""
import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location("corpus_build_reset", ROOT / "corpus" / "build.py")
assert _spec is not None and _spec.loader is not None
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)

PROJECT = "data-migration-sandbox"
SERVERS = {"sqlserver": "sqlserver-data", "postgres": "postgres-data"}
CONTROL_DATABASE = "engagement_retail_demo"


class Docker:
    """The two servers, their containers and their data volumes, as far as `build.py` can change them."""

    def __init__(self, built: bool = True):
        self.volumes = {f"{PROJECT}_sqlserver-data": ["RetailSample"],
                        f"{PROJECT}_postgres-data": [CONTROL_DATABASE]} if built else {}
        self.containers = set(SERVERS) if built else set()

    def data(self, server: str) -> list[str]:
        return self.volumes[f"{PROJECT}_{SERVERS[server]}"]

    def __call__(self, cmd, **kwargs):
        cmd = [str(part) for part in cmd]
        out = ""
        if cmd[:3] == ["docker", "volume", "rm"]:
            name = cmd[-1]
            users = [s for s in self.containers if name == f"{PROJECT}_{SERVERS[s]}"]
            assert not users, f"Docker refuses to remove {name}, which {users} uses"
            if name not in self.volumes and "--force" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout=out)
            self.volumes.pop(name, None)
        elif cmd[:2] == ["docker", "compose"]:
            args = cmd[4:]                                          # after `docker compose -f <file>`
            if args[:2] == ["--profile", "tools"]:
                args = args[2:]
            named = [a for a in args[1:] if a in SERVERS]
            if args[0] == "down":
                self.containers.clear()
                if "--volumes" in args or "-v" in args:             # every volume the compose file declares
                    self.volumes.clear()
            elif args[0] == "rm":
                assert "--stop" in args, "a running container is not removed without --stop"
                self.containers -= set(named or SERVERS)
            elif args[0] == "config":
                out = json.dumps({"name": PROJECT, "volumes": {v: {"name": f"{PROJECT}_{v}"} for v in SERVERS.values()}})
            elif args[0] == "up":
                for server in named:
                    self.containers.add(server)
                    self.volumes.setdefault(f"{PROJECT}_{SERVERS[server]}", [])
            else:
                assert args[0] in ("build", "run"), cmd
        else:
            assert cmd[:2] == ["docker", "pull"], cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=out)


def _build(monkeypatch, tmp_path, docker: Docker, *flags: str) -> None:
    monkeypatch.setattr(build.subprocess, "run", docker)
    monkeypatch.setattr(build, "ensure_env", lambda: None)
    monkeypatch.setattr(build, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(build, "DIAGNOSTICS", tmp_path / "diagnostics")
    monkeypatch.setattr(sys, "argv", ["build.py", "--skip-public", "--skip-smoke", *flags])
    build.main()


def test_reset_leaves_a_postgres_control_database_in_place(monkeypatch, tmp_path):
    docker = Docker()
    _build(monkeypatch, tmp_path, docker, "--reset")
    assert docker.data("postgres") == [CONTROL_DATABASE]
    assert docker.data("sqlserver") == []


@pytest.mark.parametrize("flags, sqlserver, postgres", [
    ((), ["RetailSample"], [CONTROL_DATABASE]),
    (("--reset-postgres",), ["RetailSample"], []),
    (("--reset", "--reset-postgres"), [], []),
], ids=["no-flag", "reset-postgres", "both"])
def test_each_server_loses_its_data_only_when_its_own_option_says_so(monkeypatch, tmp_path, flags, sqlserver, postgres):
    docker = Docker()
    _build(monkeypatch, tmp_path, docker, *flags)
    assert (docker.data("sqlserver"), docker.data("postgres")) == (sqlserver, postgres)


def test_reset_on_a_machine_with_no_sandbox_yet_builds_it(monkeypatch, tmp_path):
    docker = Docker(built=False)
    _build(monkeypatch, tmp_path, docker, "--reset", "--reset-postgres")
    assert docker.containers == set(SERVERS)
