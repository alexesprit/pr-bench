"""Fetch into reusable bare repositories. Pin commits independently of moving refs."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

from .config import require


def out(*args, timeout=300, **kwargs):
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
    return subprocess.check_output(args, text=True, timeout=timeout, **kwargs).strip()


def git(path, *args):
    return out("git", "-C", path, *args)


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

    def commit(self, ref):
        try:
            return git(self.store, "rev-parse", "--verify", "-q", "--end-of-options", ref + "^{commit}")
        except subprocess.CalledProcessError:
            return None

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
            commit = self.commit(full)
            if not commit:
                self.fetch(f"{full}:refs/pins/{full}")
                commit = self.commit(full)
            require(commit == full, "local revision import failed")
        elif re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            commit = self.commit(sha)
            if not commit:
                self.fetch(f"{sha}:refs/pins/{sha.lower()}")
                commit = self.commit(sha)
        elif sha == "HEAD" or (sha.startswith("refs/") and not sha.startswith(("refs/heads/", "refs/tags/"))):
            self.fetch(f"+{sha}:refs/requested/{sha}")
            commit = self.commit("refs/requested/" + sha)
        else:
            # Resolve abbreviations against fetched history; refresh moving refs once per plan.
            if not self.updated:
                self.fetch("+refs/heads/*:refs/source/heads/*", "+refs/tags/*:refs/source/tags/*")
                self.updated = True
            if sha.startswith("refs/"):
                commit = self.commit("refs/source/" + sha[5:])
            else:
                choices = {self.commit(f"refs/source/{kind}/{sha}") for kind in ("heads", "tags")}
                choices.discard(None)
                require(len(choices) <= 1, f"ambiguous branch or tag {sha}, qualify with refs/")
                commit = next(iter(choices), None)
                if not commit and re.fullmatch("[0-9a-fA-F]{4,39}", sha):
                    commit = self.commit(sha)
        require(commit, f"unknown or ambiguous revision {sha} in {repo}")
        git(self.store, "update-ref", "refs/pins/" + commit, commit)
        self.refs[sha] = commit
        return commit
