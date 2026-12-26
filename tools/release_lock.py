"""Check a release candidate's MODULE.bazel.lock against MODULE.bazel, and
write the refreshed lock to the working tree when they disagree."""

import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

# The archive ships HEAD's MODULE.bazel.lock, and a dependency update merges
# without refreshing it, so the preparation owns the refresh. It compares what
# is the same on every host: module resolution, the facts extensions record,
# and the digests that tie every extension result, for any host, to the
# module's usages and the extension's code (a Bun pin moves those of the
# per-host test Bun results). A host with no results recorded is fine, and the
# inputs an extension recorded from its host are not compared; Bazel rewrites
# the host's own results on its next run.
# Bazel's --lockfile_mode=error cannot stand in for this: it fails a current
# lock on any host whose own extension entries it lacks (this lock records one
# host, CI runs three), and it passes a lock whose facts are stale.
SECTIONS = ("registryFileHashes", "selectedYankedVersions", "facts", "factsVersions")
DIGESTS = ("bzlTransitiveDigest", "usagesDigest")
# A registry file hash no resolution uses, which Bazel drops whenever it writes
# the lock. Bazel logs a failed lockfile write without failing the command, so
# the marker still being there afterwards is how a failed refresh shows.
MARKER = "https://release-check.invalid/MODULE.bazel"


def digests(result: dict[str, Any]) -> list[Any]:
    return [result.get(digest) for digest in DIGESTS]


def current_digests(evaluated: dict[str, Any]) -> dict[str, list[Any]]:
    """Each extension's digests in a lock holding only what this run evaluated,
    where every result of one extension carries the same ones."""
    return {
        extension: digests(next(iter(results.values())))
        for extension, results in evaluated["moduleExtensions"].items()
        if results
    }


def obsolete(
    committed: dict[str, Any], current: dict[str, list[Any]]
) -> set[tuple[str, str]]:
    return {
        (extension, key)
        for extension, results in committed["moduleExtensions"].items()
        for key, result in results.items()
        if current.get(extension) != digests(result)
    }


def stale_sections(committed: dict[str, Any], evaluated: dict[str, Any]) -> list[str]:
    # Another format renames or drops sections, so nothing else is comparable.
    if committed["lockFileVersion"] != evaluated["lockFileVersion"]:
        return ["lockFileVersion"]
    stale = [key for key in SECTIONS if committed.get(key) != evaluated.get(key)]
    # `mod deps` evaluates every extension, so the host-independent results it
    # writes are the complete set on any host.
    general = {
        name
        for lock in (committed, evaluated)
        for name, results in lock["moduleExtensions"].items()
        if "general" in results
    }
    if obsolete(committed, current_digests(evaluated)) or any(
        "general" not in lock["moduleExtensions"].get(name, {})
        for lock in (committed, evaluated)
        for name in general
    ):
        stale.append("moduleExtensions")
    return stale


def run_refresh(
    command: list[str], root: Path, revision: str, lock: dict[str, Any]
) -> str:
    """The lock Bazel writes for an extraction of the candidate commit, the
    tree the archive holds, starting from `lock` with the marker added."""
    staged_lock = json.loads(json.dumps(lock))
    staged_lock.setdefault("registryFileHashes", {})[MARKER] = "0" * 64
    with tempfile.TemporaryDirectory(prefix="rules_archive_store-lock-") as temporary:
        staged = Path(temporary)
        source = subprocess.check_output(["git", "archive", revision], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(staged, filter="tar")
        (staged / "MODULE.bazel.lock").write_text(
            json.dumps(staged_lock, indent=2) + "\n"
        )
        try:
            subprocess.run(
                [*command, "mod", "deps", "--lockfile_mode=update"],
                cwd=staged,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            written = (staged / "MODULE.bazel.lock").read_text()
        finally:
            # The extraction's output base lives outside it, keyed by its path.
            subprocess.run(
                [*command, "clean", "--expunge"],
                cwd=staged,
                check=True,
                stdout=subprocess.DEVNULL,
            )
    # A lock in another format than the one staged was written by Bazel; in
    # the same format, the marker shows whether it was.
    result = json.loads(written)
    if result["lockFileVersion"] == lock.get("lockFileVersion") and MARKER in (
        result.get("registryFileHashes", {})
    ):
        raise SystemExit(
            "Bazel did not rewrite MODULE.bazel.lock (its log above says why), "
            "so the lock could not be checked"
        )
    return written


def check_pins(committed: dict[str, Any], refreshed: dict[str, Any]) -> None:
    # Bazel checks registry files against a lock in its own format, but reads
    # a lock in another format as empty, so there a file whose bytes changed
    # at a pinned URL would pass as part of the format change.
    pinned = committed.get("registryFileHashes", {})
    resolved = refreshed.get("registryFileHashes", {})
    changed = sorted(
        url for url in pinned.keys() & resolved if pinned[url] != resolved[url]
    )
    if changed:
        raise SystemExit(
            "registry files changed at URLs MODULE.bazel.lock pins, so the "
            "refreshed lock was not written: " + ", ".join(changed)
        )


def refresh_lock(command: list[str], root: Path, revision: str, release: bool) -> None:
    committed = json.loads(
        subprocess.check_output(
            ["git", "show", f"{revision}:MODULE.bazel.lock"], cwd=root, text=True
        )
    )
    # Without the per-host results, the refresh evaluates this host's afresh,
    # so the lock it writes holds only current results to judge the rest by.
    bare = json.loads(json.dumps(committed))
    for results in bare.get("moduleExtensions", {}).values():
        for key in [key for key in results if key != "general"]:
            del results[key]
    evaluated = json.loads(run_refresh(command, root, revision, bare))
    check_pins(committed, evaluated)
    stale = stale_sections(committed, evaluated)
    if not stale:
        return
    # The repair keeps every other host's results that are still current,
    # and Bazel writes it, so it is in Bazel's own form.
    keep = json.loads(json.dumps(committed))
    if committed["lockFileVersion"] == evaluated["lockFileVersion"]:
        for extension, key in obsolete(committed, current_digests(evaluated)):
            del keep["moduleExtensions"][extension][key]
    repaired = run_refresh(command, root, revision, keep)
    # Each refresh fetches again, so the lock written is checked itself.
    check_pins(committed, json.loads(repaired))
    (root / "MODULE.bazel.lock").write_text(repaired)
    message = (
        f"MODULE.bazel.lock ({', '.join(stale)}) does not match MODULE.bazel; "
        "the working tree now holds the refreshed lock: commit it with the "
        "release preparation"
    )
    # An untagged run is ordinary CI, where a dependency update is allowed to
    # leave the lock behind until the next release.
    if release:
        raise SystemExit(message)
    print(f"warning: {message}", file=sys.stderr, flush=True)
