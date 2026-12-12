"""Reconcile a workstation checkout with an isolated copy of the GitHub branch."""

import fcntl
import os
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .archive import atomic_write, competition_number, encode, read_catalog, scan
from .config import load as load_config

CATALOG = "catalog.json"


@contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another bot or refresh is using this checkout") from None
        yield


def git(directory, *args):
    result = subprocess.run(  # noqa: S603  # The subprocess runs fixed Git commands with separate arguments.
        ["git", "-C", directory, *args],  # noqa: S607  # The subprocess runs fixed Git commands with separate arguments.
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        # Git stderr may include a credential-bearing remote URL.
        raise RuntimeError(f"Git {args[0]} failed. Check the remote, credentials and branch, then retry.")
    return result.stdout.strip()


@dataclass
class Refresh:
    entries: dict
    device: dict
    added: int
    changed: int
    device_only: int
    from_remote: int
    different: int
    github_changed: bool


def reconcile(repo, archive, remote="", branch="main", publish=False, first_number=0, runtime=None):
    if runtime is None:
        runtime = load_config(repo).runtime
    with exclusive(runtime / "refresh.lock"):
        previous = read_catalog(runtime / CATALOG, first_number)
        seed = read_catalog(repo / CATALOG, first_number)
        device = scan(archive, runtime / "challenges", first_number)
        merged = previous | seed | device
        device_only = imported = different = 0
        pushed = False
        if remote:
            url = git(repo, "remote", "get-url", "--", remote)
            with tempfile.TemporaryDirectory(prefix="upstream-", dir=runtime) as temporary:
                stage = Path(temporary)
                git(
                    repo,
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--single-branch",
                    "--branch",
                    branch,
                    "--",
                    url,
                    str(stage),
                )
                snapshot = stage / CATALOG
                historical = read_catalog(snapshot)
                upstream = {k: v for k, v in historical.items() if competition_number(k[0]) >= first_number}
                device_only = len(device.keys() - upstream.keys())
                imported = len(upstream.keys() - device.keys())
                different = sum(device[k] != upstream[k] for k in device.keys() & upstream.keys())
                merged = previous | seed | upstream | device
                if publish and merged != upstream:
                    atomic_write(snapshot, encode(historical | merged))
                    git(stage, "add", "--", CATALOG)
                    git(
                        stage,
                        "-c",
                        "user.name=CTF Archive Bot",
                        "-c",
                        "user.email=ctf-archive@users.noreply.github.com",
                        "commit",
                        "-qm",
                        "Refresh competition challenge catalog",
                        "--",
                        CATALOG,
                    )
                    git(stage, "push", "origin", f"HEAD:refs/heads/{branch}")
                    pushed = True
        atomic_write(runtime / CATALOG, encode(merged))
        return Refresh(
            merged,
            device,
            len(merged.keys() - previous.keys()),
            sum(merged[k] != previous[k] for k in merged.keys() & previous.keys()),
            device_only,
            imported,
            different,
            pushed,
        )
