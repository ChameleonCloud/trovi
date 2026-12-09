import re

import requests
from django.conf import settings
from django.db.models import Q
from github import Auth, Github, GithubException

from trovi.models import Artifact
from util.urn import ContentsUnavailable

# The GitHub repository of git contents, read the same way as the UI's parseGithubUrn
GITHUB_CONTENTS = re.compile(
    r"^urn:trovi:contents:git:https?://github\.com/([^/]+/[^/@]+?)(?:\.git)?"
    r"(?:/[^@]*)?@",
    re.IGNORECASE,
)


def fork_sources(contents_urn: str) -> list[Artifact]:
    """
    Returns the artifacts with contents in the GitHub repository that the one
    holding contents_urn was forked from, oldest first, then those in the root of
    its fork network. Returns none if contents_urn isn't in a fork on GitHub, and
    raises ContentsUnavailable if GitHub can't be reached.
    """
    match = GITHUB_CONTENTS.match(contents_urn)
    if not match:
        return []
    try:
        with Github(
            auth=Auth.Token(token) if (token := settings.GITHUB_ACCESS_TOKEN) else None,
            timeout=5,
            retry=None,
        ) as g:
            repo = g.get_repo(match[1])
            if not repo.fork:
                return []
            names = dict.fromkeys([repo.parent.full_name, repo.source.full_name])
    except (GithubException, requests.RequestException) as e:
        raise ContentsUnavailable(f"looking up {match[1]} on GitHub failed: {e}")

    sources = []
    for name in names:
        remote = f"urn:trovi:contents:git:https://github.com/{name}"
        sources += (
            Artifact.objects.filter(
                Q(versions__contents_urn__istartswith=f"{remote}.git@")
                | Q(versions__contents_urn__istartswith=f"{remote}@")
                | Q(versions__contents_urn__istartswith=f"{remote}/")
            )
            .distinct()
            .order_by("created_at")
        )
    return sources
