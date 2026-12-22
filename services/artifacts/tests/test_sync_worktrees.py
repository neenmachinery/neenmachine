import json
import os
import runpy
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[3] / "web/public/sync/cli"
OLD = time.time_ns() - 30 * 86_400 * 10**9  # older than WORKTREE_AFTER_DAYS
FAST_SLEEP = (
    "import runpy, sys, time; "
    "time.sleep = lambda _delay: None; "
    "sys.argv = sys.argv[1:]; "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}


class Repos:
    """Temp repos with a bare origin, a temp HOME and ZETA_HOME, and a git shim."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.zeta = tmp_path / "zeta"
        (self.zeta / "scratch").mkdir(parents=True)
        self.home.mkdir()
        self.log = tmp_path / "git-argv.log"
        shim = tmp_path / "bin/git"
        shim.parent.mkdir()
        shim.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.log}"\n'
            f'exec "{shutil.which("git")}" "$@"\n'
        )
        shim.chmod(0o755)
        self.env = {
            **os.environ,
            **GIT_ENV,
            "HOME": str(self.home),
            "ZETA_HOME": str(self.zeta),
            "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}",
        }

    def git(self, cwd, *args):
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", *args],
            cwd=cwd,
            env={**self.env, "PATH": os.environ["PATH"]},  # setup is not logged
            check=True,
            capture_output=True,
        )

    def repo(self, name, scope="git"):
        """A repo whose main is pushed to a bare origin, registered as a project."""
        origin = self.tmp / f"{name}-origin.git"
        root = self.tmp / name
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        self.git(self.tmp, "init", "-q", "-b", "main", str(root))
        (root / "a.txt").write_text("a\n")
        (root / ".gitignore").write_text("*.log\n")
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "init")
        self.git(root, "remote", "add", "origin", str(origin))
        self.git(root, "push", "-q", "origin", "main")
        if scope:
            project = self.zeta / "projects" / name / "project.json"
            project.parent.mkdir(parents=True)
            project.write_text(
                json.dumps({"canonical_integration_root": str(root), "scope": scope})
            )
        return root

    def worktree(self, root, rel, *, idle=True):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        self.git(root, "worktree", "add", "-q", "-b", path.name + "-br", str(path))
        if idle:
            self.idle(path)
        return path

    def gitdir(self, path):
        return Path(
            subprocess.run(
                ["git", "-C", path, "rev-parse", "--absolute-git-dir"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

    def idle(self, path):
        gitdir = self.gitdir(path)
        for target in (path, gitdir / "HEAD", gitdir / "index", gitdir / "logs/HEAD"):
            os.utime(target, ns=(OLD, OLD))

    def lsof(self, script):
        """Put an lsof shim that runs this shell script first on PATH."""
        shim = self.tmp / "bin/lsof"
        shim.write_text(f"#!/bin/sh\n{script}\n")
        shim.chmod(0o755)

    def configure(self):
        config = self.home / ".config/nm-sync/config.json"
        config.parent.mkdir(parents=True)
        with socket.socket() as closed:  # the worktree pass needs no server
            closed.bind(("127.0.0.1", 0))
            server = f"http://127.0.0.1:{closed.getsockname()[1]}"
        config.write_text(
            json.dumps(
                {
                    "server": server,
                    "machine": "mini",
                    "scratch": str(self.zeta / "scratch"),
                }
            )
        )

    def cli(self, *args):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-c", FAST_SLEEP, str(CLI), "--json", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.stderr = proc.stderr
        return proc.returncode, json.loads(proc.stdout)


@pytest.fixture
def repos(tmp_path):
    return Repos(tmp_path)


def by_path(entries, key):
    return {os.path.realpath(entry["path"]): entry[key] for entry in entries}


def test_worktree_pass_removes_only_clean_pushed_idle_worktrees(repos, tmp_path):
    root = repos.repo("machine")
    clean = repos.worktree(root, ".worktrees/clean")
    (clean / "build.log").write_text("ignored files do not keep a worktree\n")
    repos.idle(clean)

    dirty = repos.worktree(root, ".worktrees/dirty")
    (dirty / "a.txt").write_text("changed\n")
    repos.idle(dirty)
    untracked = repos.worktree(root, ".worktrees/untracked")
    (untracked / "new.txt").write_text("new\n")
    repos.idle(untracked)
    unpushed = repos.worktree(root, ".worktrees/unpushed")
    (unpushed / "b.txt").write_text("b\n")
    repos.git(unpushed, "add", ".")
    repos.git(unpushed, "commit", "-qm", "local only")
    repos.idle(unpushed)
    locked = repos.worktree(root, ".worktrees/locked")
    repos.git(root, "worktree", "lock", str(locked))
    repos.idle(locked)
    prunable = repos.worktree(root, ".worktrees/prunable")
    shutil.rmtree(prunable)
    deploy = repos.worktree(root, ".worktrees/deploy")
    nested = repos.worktree(root, ".worktrees/group/nested")
    outside = repos.worktree(root, "../elsewhere")
    young = repos.worktree(root, ".worktrees/young")  # only its gitdir is recent
    os.utime(repos.gitdir(young) / "index")
    linked = repos.worktree(root, "../far/linked")  # listed as .worktrees/linked
    (root / ".worktrees/linked").symlink_to(linked)
    (repos.gitdir(linked) / "gitdir").write_text(f"{root}/.worktrees/linked/.git\n")
    busy = repos.worktree(root, ".worktrees/busy")
    submodule = repos.worktree(root, ".worktrees/submodule")
    repos.git(submodule, "submodule", "add", "-q", str(tmp_path / "machine-origin.git"))
    repos.git(submodule, "commit", "-qm", "add submodule")
    repos.git(submodule, "push", "-q", "origin", "HEAD:refs/heads/submodule-br")
    repos.idle(submodule)

    other = repos.repo("other")
    other_clean = repos.worktree(other, ".worktrees/clean")
    local = repos.repo("local", scope="local")  # not a git-scoped project
    local_clean = repos.worktree(local, ".worktrees/clean")
    gone = repos.repo("gone")  # a deleted repo must not fail every run
    shutil.rmtree(gone)
    repos.configure()

    expected_kept = {
        root: "main",
        other: "main",
        dirty: "dirty",
        untracked: "dirty",
        unpushed: "unpushed",
        locked: "locked",
        prunable: "prunable",
        deploy: "deploy",
        nested: "not_direct_child",
        outside: "not_direct_child",
        linked: "not_direct_child",
        gone: "missing_repo",
        young: "young",
        busy: "in_use",
        submodule: "submodule",
    }
    expected_kept = {os.path.realpath(p): rule for p, rule in expected_kept.items()}
    candidates = {os.path.realpath(clean), os.path.realpath(other_clean)}
    gone_paths = {os.path.realpath(prunable), os.path.realpath(gone)}
    kept_dirs = [p for p in expected_kept if p not in gone_paths]

    child = subprocess.Popen(["sleep", "600"], cwd=busy)
    try:
        code, report = repos.cli("run", "--dry-run")
        assert code == 1 and "cannot reach" in report["error"]  # no server here
        assert not report["failed"]
        dry = report["worktrees"]
        assert by_path(dry["kept"], "rule") == expected_kept
        assert by_path(dry["removed"], "bytes").keys() == candidates
        assert all(size > 0 for size in by_path(dry["removed"], "bytes").values())
        assert all(Path(p).exists() for p in [*kept_dirs, *candidates])
        assert "worktree remove" not in repos.log.read_text()

        code, report = repos.cli("run")
        assert code == 1
        done = report["worktrees"]
        assert by_path(done["kept"], "rule") == expected_kept
        assert by_path(done["removed"], "bytes").keys() == candidates
    finally:
        child.kill()
        child.wait()

    assert not clean.exists() and not other_clean.exists()
    assert local_clean.exists() and all(Path(p).exists() for p in kept_dirs)
    removes = [
        line for line in repos.log.read_text().splitlines() if "worktree remove" in line
    ]
    assert removes == [
        f"-C {os.path.realpath(root)} worktree remove {clean}",
        f"-C {os.path.realpath(other)} worktree remove {other_clean}",
    ]
    branches = subprocess.run(
        ["git", "-C", root, "branch", "--list", "clean-br"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "clean-br" in branches  # local branches are untouched
    last = repos.cli("status")[1]["last_run"]["worktrees"]
    assert len(last["removed"]) == 2 and len(last["kept"]) == len(expected_kept)


@pytest.mark.parametrize(
    "lsof",
    ["exit 0", "printf 'p1\\nn/\\n'; exit 1"],
    ids=["empty", "failed"],
)
def test_an_empty_or_failed_lsof_keeps_every_worktree(repos, lsof):
    root = repos.repo("machine")
    clean = repos.worktree(root, ".worktrees/clean")
    repos.configure()
    repos.lsof(lsof)
    report = repos.cli("run", "--dry-run")[1]["worktrees"]
    assert by_path(report["kept"], "rule")[os.path.realpath(clean)] == "in_use"
    assert not report["removed"]


def test_only_upload_removes_no_worktree_and_only_worktrees_needs_no_server(repos):
    root = repos.repo("machine")
    clean = repos.worktree(root, ".worktrees/clean")
    repos.configure()
    code, report = repos.cli("run", "--only", "upload")
    assert code == 1 and clean.exists() and not report["worktrees"]["removed"]
    code, report = repos.cli("run", "--only", "worktrees")
    assert code == 0 and report["error"] is None and not clean.exists()


def test_health_sizes_only_retained_direct_managed_worktrees(repos, monkeypatch):
    cli = runpy.run_path(str(CLI))
    root = repos.repo("private-repo")
    removed = repos.worktree(root, ".worktrees/cold")
    kept = [repos.worktree(root, f".worktrees/kept-{i}", idle=False) for i in range(6)]
    repos.worktree(root, ".worktrees/group/nested")
    (root / ".worktrees/unregistered").mkdir()
    report = {"worktrees": {"kept": [], "removed": []}, "failed": []}
    worktree_pass = cli["worktree_pass"]
    monkeypatch.setitem(worktree_pass.__globals__, "process_cwds", lambda: {Path("/")})
    managed = worktree_pass({"scratch": str(repos.zeta / "scratch")}, False, report)
    assert not removed.exists() and not report["failed"]
    assert managed == {p.resolve() for p in kept}

    sizes = cli["worktrees_health"]
    aggregate = sizes(managed, False)
    named = sizes(managed, True)
    assert aggregate == {**named, "largest": []}
    assert named["count"] == 6 and named["bytes"] > 0
    labels = [row["path"] for row in named["largest"]]
    assert len(labels) == 5 and set(labels) <= {
        f"$REPO/.worktrees/{p.name}" for p in kept
    }
    assert str(root) not in json.dumps(named) and root.name not in json.dumps(named)
    with pytest.raises(ValueError, match="inventory unavailable"):
        sizes(
            {Path(f"/never-stat-{i}") for i in range(cli["MAX_HEALTH_WORKTREES"] + 1)},
            True,
        )


def test_unavailable_worktree_size_does_not_keep_an_eligible_worktree(repos):
    root = repos.repo("machine")
    clean = repos.worktree(root, ".worktrees/clean")
    repos.configure()
    repos.lsof("printf 'p1\\nn/\\n'")
    du = repos.tmp / "bin/du"
    du.write_text("#!/bin/sh\nprintf 'malformed size output\\n'\n")
    du.chmod(0o755)
    code, report = repos.cli("run", "--only", "worktrees")
    assert code == 0 and not clean.exists() and report["ok"]
    assert report["worktrees"]["removed"][0]["bytes"] is None
    assert "removed_worktree_size_unavailable" in repos.stderr
    assert "malformed size output" not in repos.stderr
