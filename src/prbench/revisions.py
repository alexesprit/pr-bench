"""Fetch into reusable bare repositories. Pin commits independently of moving refs."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

from .config import require


def out(*args, timeout=300, raw=False, **kwargs):
    if args[0] == "git":
        # A caller inside a Git hook may have exported a different checkout.
        inherited = {
            "GIT_DIR",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_WORK_TREE",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_PREFIX",
        }
        kwargs["env"] = {k: v for k, v in os.environ.items() if k not in inherited}
    if args[0] == "git":
        kwargs["stderr"] = subprocess.PIPE
    result = subprocess.check_output(args, text=not raw, timeout=timeout, **kwargs)
    return result if raw else result.strip()


def git(path, *args, raw=False):
    return out("git", "-C", path, *args, raw=raw)


def source(repo):
    if Path(repo).is_absolute():
        require(Path(repo).is_dir(), f"missing local Git repository {repo}")
        return repo
    return f"https://github.com/{repo}.git"


def store_path(root, repo):
    # Linked source worktrees share an object database, even with different HEADs.
    identity = repo
    if Path(repo).is_absolute():
        common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        identity = str(common)
    key = hashlib.sha256(identity.encode()).hexdigest()
    return root / "repositories" / f"{key}.git"


def commit_at(repo, ref):
    try:
        return git(repo, "rev-parse", "--verify", "-q", "--end-of-options", ref + "^{commit}")
    except subprocess.CalledProcessError:
        return None


def requested_ref(ref):
    if ref == "HEAD" or (ref.startswith("refs/") and not ref.startswith(("refs/heads/", "refs/tags/"))):
        return "refs/requested/" + ref
    return None


def cached_commit(store, ref):
    """Resolve a remote revision using the namespaces populated by the planner."""
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return commit_at(store, ref)
    if target := requested_ref(ref):
        return commit_at(store, target)
    if ref.startswith("refs/"):
        return commit_at(store, "refs/source/" + ref[5:])
    choices = {commit_at(store, f"refs/source/{kind}/{ref}") for kind in ("heads", "tags")} - {None}
    require(len(choices) <= 1, f"ambiguous branch or tag {ref}, qualify with refs/")
    if choices:
        return choices.pop()
    if re.fullmatch(r"[0-9a-fA-F]{4,39}", ref):
        return commit_at(store, ref)
    return None


def offline_revision(root, repo, ref):
    if Path(repo).is_absolute():
        path = Path(repo)
        commit = commit_at(path, ref)
        require(commit, f"unknown or ambiguous revision {ref} in {repo}")
    else:
        path = store_path(root, repo)
        commit = cached_commit(path, ref) if path.is_dir() else None
        require(commit, f"revision {ref} in {repo} is unavailable locally; import with plan")
    return path, commit


class Resolver:
    def __init__(self, root, repo):
        self.store = store_path(root, repo)
        self.source = source(repo)
        self.refs = {}
        self.updated = False
        require(self.store.resolve() == self.store, "unsafe repository cache path")
        if not self.store.exists():
            out("git", "init", "--bare", "-q", self.store, cwd=root)
        require(git(self.store, "rev-parse", "--is-bare-repository") == "true", "expected bare cache")

    def fetch(self, *refs):
        git(
            self.store,
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            "--prune",
            self.source,
            *refs,
        )

    def pin(self, repo, sha):
        if sha in self.refs:
            return self.refs[sha]
        if Path(repo).is_absolute():
            # Resolve detached HEAD and unpublished abbreviations in the read-only source.
            full = git(repo, "rev-parse", "--verify", "--end-of-options", sha + "^{commit}")
            commit = commit_at(self.store, full)
            if not commit:
                self.fetch(f"{full}:refs/pins/{full}")
                commit = commit_at(self.store, full)
            require(commit == full, "local revision import failed")
        elif re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            commit = cached_commit(self.store, sha)
            if not commit:
                self.fetch(f"{sha}:refs/pins/{sha.lower()}")
                commit = cached_commit(self.store, sha)
        else:
            if target := requested_ref(sha):
                self.fetch(f"+{sha}:{target}")
            elif not self.updated:
                # Refresh moving branches and tags once per plan.
                self.fetch("+refs/heads/*:refs/source/heads/*", "+refs/tags/*:refs/source/tags/*")
                self.updated = True
            commit = cached_commit(self.store, sha)
        require(commit, f"unknown or ambiguous revision {sha} in {repo}")
        git(self.store, "update-ref", "refs/pins/" + commit, commit)
        self.refs[sha] = commit
        return commit
