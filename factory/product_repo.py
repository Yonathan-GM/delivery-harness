"""The product repository: made, written and pushed by the harness, never by a person.

Where it lives, first that applies:
1. SIMHOURS_GIT_REMOTE (the sandbox): <remote>/<slug>.git, or the remote itself
   when it already names a .git repository.
2. HARNESS_GITHUB_TOKEN + HARNESS_GITHUB_OWNER (the bot account): a GitHub repo
   <owner>/<slug> made through the REST API; issues opened there.
3. Otherwise a local bare repository work/remotes/<slug>.git; issues are kept in
   ISSUES.jsonl in the repo itself (numbered from 1).

Every commit names its issue and run ("#3 run <run_id>: ..."), is made as the
harness bot and pushed. A release runs from a clean checkout of its commit
(releases/<version>), so the code that serves is exactly the commit recorded in
RELEASES.md. The token is passed to git through an extra header, never put in
a remote URL, a log line or an error message.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("factory.product_repo")
BOT_NAME = "trp2-harness-bot"
BOT_EMAIL = "trp2-harness-bot@users.noreply.github.com"
API = "https://api.github.com"


class RepoError(RuntimeError):
    pass


def slug_for(client_name: str, product_id: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (client_name or "product").lower()).strip("-")[:40]
    return f"{base or 'product'}-{product_id[-8:]}"


class ProductRepo:
    def __init__(self, workdir: str | Path, product_id: str, slug: str, env=None):
        env = os.environ if env is None else env
        self.workdir, self.product_id, self.slug = Path(workdir), product_id, slug
        self.root = self.workdir / "products" / product_id
        self.path = self.root / "repo"
        self.token = env.get("HARNESS_GITHUB_TOKEN") or ""
        self.owner = env.get("HARNESS_GITHUB_OWNER") or ""
        remote = env.get("SIMHOURS_GIT_REMOTE") or ""
        if remote:
            self.kind = "sandbox"
            self.remote = remote if remote.rstrip("/").endswith(".git") else \
                f"{remote.rstrip('/')}/{slug}.git"
            self.web_url = self.remote if self.remote.startswith("https://") else ""
        elif self.token and self.owner:
            self.kind = "github"
            self.remote = f"https://github.com/{self.owner}/{slug}.git"
            self.web_url = f"https://github.com/{self.owner}/{slug}"
        else:
            self.kind = "local"
            self.remote = str((self.workdir / "remotes" / f"{slug}.git").resolve())
            self.web_url = ""

    # ------------------------------------------------------------ git plumbing
    def _git_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "HARNESS_GITHUB"))}
        env.update(GIT_AUTHOR_NAME=BOT_NAME, GIT_AUTHOR_EMAIL=BOT_EMAIL,
                   GIT_COMMITTER_NAME=BOT_NAME, GIT_COMMITTER_EMAIL=BOT_EMAIL,
                   GIT_TERMINAL_PROMPT="0")
        if self.kind == "github":
            auth = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                       GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}")
        return env

    def git(self, *args, cwd: Path | None = None, check: bool = True) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd or self.path, env=self._git_env(),
                              capture_output=True, text=True, timeout=120)
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout).replace(self.token, "***") if self.token else (
                proc.stderr or proc.stdout)
            raise RepoError(f"git {args[0]} failed: {err.strip()[:300]}")
        return proc.stdout.strip()

    def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "User-Agent": BOT_NAME,
                                              "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise RepoError(f"GitHub {method} {path}: HTTP {e.code}") from None

    # ------------------------------------------------------------ lifecycle
    def ensure(self, description: str = "") -> None:
        """Remote and working copy exist (idempotent)."""
        if (self.path / ".git").exists():
            return
        if self.kind == "github":
            try:
                self._api("GET", f"/repos/{self.owner}/{self.slug}")
            except RepoError:
                self._api("POST", "/user/repos", {"name": self.slug, "private": False,
                                                  "description": description[:300],
                                                  "has_issues": True, "auto_init": False})
        elif self.kind == "local":
            bare = Path(self.remote)
            if not bare.exists():
                bare.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)],
                               check=True, capture_output=True)
        self.path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", self.remote)
        if self.git("ls-remote", "--heads", "origin", "main", check=False):
            self.git("fetch", "-q", "origin", "main")
            self.git("reset", "-q", "--hard", "origin/main")

    def open_issue(self, title: str, body: str) -> int:
        if self.kind == "github":
            return int(self._api("POST", f"/repos/{self.owner}/{self.slug}/issues",
                                 {"title": title[:200], "body": body[:60000]})["number"])
        path = self.path / "ISSUES.jsonl"
        n = (len(path.read_text().splitlines()) if path.exists() else 0) + 1
        with open(path, "a") as f:
            f.write(json.dumps({"number": n, "title": title, "body": body}) + "\n")
        return n

    def close_issue(self, number: int, comment: str = "") -> None:
        if self.kind != "github":
            return
        try:
            if comment:
                self._api("POST", f"/repos/{self.owner}/{self.slug}/issues/{number}/comments",
                          {"body": comment[:60000]})
            self._api("PATCH", f"/repos/{self.owner}/{self.slug}/issues/{number}",
                      {"state": "closed"})
        except RepoError as e:
            log.warning("issue %s not closed: %s", number, e)

    def write(self, files: dict[str, str]) -> None:
        for rel, text in files.items():
            p = self.path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def commit(self, message: str, push: bool = True) -> str:
        """Commit everything in the working copy (and push unless push=False: a change
        order pushes after report_change_live), return the sha."""
        self.git("add", "-A")
        if self.git("status", "--porcelain"):
            self.git("commit", "-q", "-m", message)
        elif not self.git("rev-parse", "--verify", "-q", "HEAD", check=False):
            self.git("commit", "-q", "--allow-empty", "-m", message)
        if push:
            self.push()
        return self.git("rev-parse", "HEAD")

    def push(self) -> None:
        self.git("push", "-q", "origin", "HEAD:main")

    def checkout(self, sha: str, version: str) -> Path:
        """A clean copy of commit sha at releases/<version> (what the version runs)."""
        dest = self.root / "releases" / version
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(self.path), str(dest)],
                       check=True, capture_output=True, timeout=120)
        subprocess.run(["git", "checkout", "-q", sha], cwd=dest, check=True,
                       capture_output=True, timeout=60)
        return dest
