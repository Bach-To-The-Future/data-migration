"""Rebuild the sandbox SQL Server and the corpus with one command.

    python corpus/build.py                  build everything
    python corpus/build.py --differences    also run the T-SQL versus Spark difference tests
    python corpus/build.py --reset          throw the SQL Server data volume away first
    python corpus/build.py --reset-postgres throw the Postgres data volume, every control database, away first

Needs Docker and Python 3.9+ on the host, nothing else. The work happens in
the sandbox tools container (see sandbox/docker-compose.yml).
"""
import argparse
import hashlib
import http.client
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "sandbox"
CACHE = ROOT / "corpus" / "public" / ".cache"
BACKUPS = ROOT / "corpus" / "public" / "backups.json"
DIAGNOSTICS = ROOT / "corpus" / "public" / ".diagnostics"
COMPOSE = ["docker", "compose", "-f", str(SANDBOX / "docker-compose.yml")]


def run(cmd, **kwargs):
    print("$ " + " ".join(str(c) for c in cmd), flush=True)
    code = subprocess.run(cmd, **kwargs).returncode
    if code:
        sys.exit(code)


# Secrets sandbox/.env must hold, each generated on first need. Upper case, lower case,
# digit and symbol, as SQL Server's password policy asks.
GENERATED_SECRETS = ("MSSQL_SA_PASSWORD", "MIGRT_EXTRACTOR_PASSWORD", "MIGRT_PG_PASSWORD")


def ensure_env():
    """Create sandbox/.env from the example, or add any secret an older .env lacks."""
    env = SANDBOX / ".env"
    created = not env.exists()
    text = (SANDBOX / ".env.example").read_text(encoding="utf-8") if created else env.read_text(encoding="utf-8")
    lines = text.splitlines()
    present = {line.split("=", 1)[0] for line in lines if "=" in line and not line.startswith("#")}
    added = []
    for name in GENERATED_SECRETS:
        value = "Sb1!" + secrets.token_hex(12)
        if f"{name}=change-me" in lines:
            lines[lines.index(f"{name}=change-me")] = f"{name}={value}"
            added.append(name)
        elif name not in present:
            lines.append(f"{name}={value}")
            added.append(name)
    if added:
        env.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        verb = "Created" if created else "Updated"
        print(f"{verb} {env.relative_to(ROOT)} with generated {', '.join(added)}")


def sha256_of(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Waits before each retry of a failed download: a server error or a dropped connection
# from GitHub's release storage is usually brief. A client error (404, 403) is not retried.
DOWNLOAD_RETRY_WAITS = (15, 60, 180, 420)


def download(url, target):
    """Download url to target, retrying server errors and dropped connections with backoff."""
    partial = target.with_suffix(".part")
    for attempt, wait in enumerate((*DOWNLOAD_RETRY_WAITS, None), start=1):
        try:
            with urllib.request.urlopen(url, timeout=120) as response, partial.open("wb") as out:
                shutil.copyfileobj(response, out, length=1 << 20)
            partial.replace(target)
            return
        except (OSError, http.client.HTTPException) as error:
            partial.unlink(missing_ok=True)
            retryable = not isinstance(error, urllib.error.HTTPError) or error.code >= 500 or error.code == 429
            if wait is None or not retryable:
                raise
            print(f"Download attempt {attempt} failed ({error}); retrying in {wait} s", flush=True)
            time.sleep(wait)


def fetch_backups():
    """Download the public sample backups once and check them against backups.json."""
    spec = json.loads(BACKUPS.read_text(encoding="utf-8"))
    CACHE.mkdir(parents=True, exist_ok=True)
    changed = False
    for backup in spec["backups"]:
        target = CACHE / backup["file"]
        if not target.exists():
            print(f"Downloading {backup['file']}", flush=True)
            download(backup["url"], target)
        actual = sha256_of(target)
        if backup["sha256"] is None:
            backup["sha256"] = actual
            changed = True
        elif backup["sha256"] != actual:
            sys.exit(f"{target} does not match the sha256 in {BACKUPS.name}; delete it and rebuild.")
    if changed:
        BACKUPS.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8", newline="\n")


def report_restores(diagnostics):
    """Show what build_db.py recorded about failed restores, so a repaired one is not silent."""
    report = diagnostics / "restore-report.md"
    if not report.exists():
        return
    text = report.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.removeprefix("- ")
        print(f"::warning::{line}" if os.environ.get("GITHUB_ACTIONS") else line, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"### Public database restores\n\n{text}\n")


def remove_data(service, volume):
    """Remove one server's data: its container, then its data volume. The other server and its data are left alone."""
    config = subprocess.run(COMPOSE + ["config", "--format", "json"], stdout=subprocess.PIPE, text=True, check=True)
    name = json.loads(config.stdout)["volumes"][volume]["name"]     # the project's name is part of it
    run(COMPOSE + ["rm", "--stop", "--force", service])
    run(["docker", "volume", "rm", "--force", name])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="remove the SQL Server data volume first")
    parser.add_argument("--reset-postgres", action="store_true",
                        help="remove the Postgres data volume first: every control database is lost")
    parser.add_argument("--skip-public", action="store_true", help="skip AdventureWorks and WideWorldImporters")
    parser.add_argument("--force-restore", action="store_true", help="restore the public databases again")
    parser.add_argument("--skip-smoke", action="store_true", help="do not run the sample artefacts")
    parser.add_argument("--differences", action="store_true", help="also run the difference tests")
    args = parser.parse_args()

    ensure_env()
    if not args.skip_public:
        fetch_backups()
    CACHE.mkdir(parents=True, exist_ok=True)

    if args.reset:
        remove_data("sqlserver", "sqlserver-data")
    if args.reset_postgres:
        remove_data("postgres", "postgres-data")
    run(COMPOSE + ["up", "--detach", "sqlserver", "postgres"])
    # CI pulls the toolbox from GitHub's container registry (TOOLBOX_IMAGE, issue #156) instead
    # of building it; anywhere else it is built here, as before.
    if os.environ.get("TOOLBOX_IMAGE"):
        run(["docker", "pull", "--quiet", os.environ["TOOLBOX_IMAGE"]])
    else:
        run(COMPOSE + ["--profile", "tools", "build", "--quiet", "tools"])

    tool = COMPOSE + ["--profile", "tools", "run", "--rm", "tools", "python"]
    build_args = [flag for flag, on in (("--skip-public", args.skip_public),
                                        ("--force-restore", args.force_restore),
                                        ("--skip-smoke", args.skip_smoke)) if on]
    # Made here because the container writes as root, and the host must be able to empty it.
    DIAGNOSTICS.mkdir(parents=True, exist_ok=True)
    for old in DIAGNOSTICS.glob("*"):
        old.unlink()
    try:
        run(tool + ["corpus/tools/build_db.py"] + build_args)
    finally:
        report_restores(DIAGNOSTICS)
    run(tool + ["sandbox/grant_extractor.py"] + (["RetailSample"] if args.skip_public else []))
    if args.differences:
        run(tool + ["corpus/tools/differences.py"])


if __name__ == "__main__":
    main()
