"""Picks the provider (GitHub or GitLab) and its API client.

Order: `--provider`, the `CI_PULSE_PROVIDER` variable, the host in `-R` (when it is a
URL) and finally the host of the current repository's `origin` remote. Hosts with
"github" in the name use `gh`; hosts with "gitlab" in the name use `glab`. For a
self-managed instance with another name, pass `--provider gitlab` (or github).
"""

from __future__ import annotations

import os

from .api import git_remote_url, parse_remote
from .github import Gh
from .gitlab import Glab

PROVIDERS = ("github", "gitlab")


def guess(host: str | None) -> str | None:
    if not host:
        return None
    host = host.lower()
    if "github" in host:
        return "github"
    if "gitlab" in host:
        return "gitlab"
    return None


def split_repo(repo: str | None) -> tuple[str | None, str | None]:
    """`-R` takes `owner/repo` or a URL (`https://gitlab.example.com/group/sub/proj`)."""
    if not repo:
        return None, None
    if "://" in repo or repo.startswith("git@") or "." in repo.split("/", 1)[0]:
        parsed = parse_remote(repo)
        if parsed:
            return parsed
    return None, repo.strip("/")


def resolve(provider: str | None = None, repo: str | None = None,
            hostname: str | None = None) -> tuple[str, str | None, str | None]:
    """Returns (provider, host or None, repo or None)."""
    host, repo = split_repo(repo)
    hostname = hostname or host
    remote_host = None
    if not repo:
        parsed = parse_remote(git_remote_url() or "")
        remote_host = parsed[0] if parsed else None
    provider = (provider or os.environ.get("CI_PULSE_PROVIDER") or guess(hostname)
                or guess(remote_host) or "github").lower()
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider} (use github or gitlab)")
    if not hostname and remote_host and provider == "gitlab" and remote_host != "gitlab.com":
        hostname = remote_host  # self-managed instance: glab needs the host
    if hostname in ("github.com", "gitlab.com"):
        hostname = None  # each CLI's default
    return provider, hostname, repo


def client(provider: str, hostname: str | None = None, conditional: bool = True):
    cls = Glab if provider == "gitlab" else Gh
    return cls(conditional=conditional, hostname=hostname)
