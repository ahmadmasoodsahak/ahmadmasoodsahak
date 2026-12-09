"""Publish aggregate language and authored-commit data without private repo names."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

API = "https://api.github.com"
COLORS = ("#58A6FF", "#1F6FEB", "#79C0FF", "#388BFD", "#A5D6FF")


def get_json(path: str, token: str, scope: str) -> tuple[object, dict[str, str]]:
    request = Request(
        API + path,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "profile-aggregate-cards",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response), dict(response.headers.items())
    except HTTPError as error:
        if error.code == 409 and "/commits?" in path:
            return [], {}
        raise RuntimeError(f"GitHub {scope} request failed (HTTP {error.code})") from None
    except (URLError, TimeoutError):
        raise RuntimeError(f"GitHub {scope} request failed (network)") from None


def list_repositories(path: str, token: str, scope: str) -> list[dict]:
    repositories: list[dict] = []
    for page in range(1, 21):
        separator = "&" if "?" in path else "?"
        payload, _ = get_json(f"{path}{separator}per_page=100&page={page}", token, scope)
        if not isinstance(payload, list):
            raise RuntimeError(f"Unexpected {scope} repository response")
        repositories.extend(repo for repo in payload if isinstance(repo, dict) and not repo.get("fork"))
        if len(payload) < 100:
            return repositories
    raise RuntimeError(f"{scope} repository listing exceeded 2000 entries")


def authored_default_branch_commits(full_name: str, username: str, token: str, scope: str) -> int:
    path = f"/repos/{quote(full_name, safe='/')}/commits?{urlencode({'author': username, 'per_page': 1})}"
    payload, headers = get_json(path, token, scope)
    if not isinstance(payload, list):
        raise RuntimeError(f"Unexpected {scope} commit response")
    if not payload:
        return 0
    links = headers.get("Link", headers.get("link", ""))
    last = re.search(r"[?&]page=(\d+)[^>]*>;\s*rel=\"last\"", links)
    return int(last.group(1)) if last else len(payload)


def repository_languages(full_name: str, token: str, scope: str) -> dict[str, int]:
    payload, _ = get_json(f"/repos/{quote(full_name, safe='/')}/languages", token, scope)
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected {scope} language response")
    return {name: size for name, size in payload.items() if isinstance(name, str) and isinstance(size, int) and size > 0}


def aggregate(username: str, organization: str, own_token: str, org_token: str) -> tuple[int, int, Counter[str], int, int]:
    own = list_repositories("/user/repos?affiliation=owner&visibility=all", own_token, "personal")
    org = list_repositories(f"/orgs/{quote(organization)}/repos?type=all", org_token, "organization")
    if not any(repo.get("private") for repo in own):
        raise RuntimeError("Personal token cannot see private personal repositories")
    if not any(repo.get("private") for repo in org):
        raise RuntimeError("Organization token cannot see private organization repositories; approval may be pending")

    seen: set[int] = set()
    language_counts: Counter[str] = Counter()
    total_commits = 0
    included = 0
    for scope, token, repos in (("personal", own_token, own), ("organization", org_token, org)):
        for repo in repos:
            repo_id = repo.get("id")
            full_name = repo.get("full_name")
            if not isinstance(repo_id, int) or not isinstance(full_name, str):
                raise RuntimeError(f"Unexpected {scope} repository metadata")
            if repo_id in seen:
                continue
            seen.add(repo_id)
            count = authored_default_branch_commits(full_name, username, token, scope)
            if count == 0:
                continue
            total_commits += count
            included += 1
            language_counts.update(repository_languages(full_name, token, scope).keys())
    if included == 0 or not language_counts:
        raise RuntimeError("No authored commits or project languages found in accessible repositories")
    return total_commits, included, language_counts, len(own), len(org)


def update_stats_svg(path: Path, total_commits: int, contributed_repos: int) -> bytes:
    namespace = "http://www.w3.org/2000/svg"
    ET.register_namespace("", namespace)
    tree = ET.parse(path)
    root = tree.getroot()
    labels = {"Public Stats": "GitHub Stats", "Stats": "GitHub Stats", "Public Commits:": "Repo Commits:", "Total Commits:": "Repo Commits:"}
    for node in root.iter(f"{{{namespace}}}text"):
        if node.text in labels:
            node.text = labels[node.text]
        if node.get("x") == "130" and node.get("y") == "39.2":
            node.text = f"{total_commits:,}"
        if node.get("x") == "130" and node.get("y") == "114.8":
            node.text = f"{contributed_repos:,}"
    text_nodes = [node.text for node in root.iter(f"{{{namespace}}}text")]
    if (
        "Repo Commits:" not in text_nodes
        or "Contributed to:" not in text_nodes
        or f"{total_commits:,}" not in text_nodes
        or f"{contributed_repos:,}" not in text_nodes
    ):
        raise RuntimeError("Unexpected stats SVG format")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def render_languages_svg(languages: Counter[str]) -> bytes:
    import math
    from xml.sax.saxutils import escape

    top = languages.most_common(5)
    total = sum(languages.values())
    if len(languages) > 5:
        top = languages.most_common(4)
        top.append(("Other", total - sum(amount for _, amount in top)))
    radius = 60
    angle = -math.pi / 2
    segments = []
    legend = []

    def rim_point(theta: float) -> str:
        return f"{245 + radius * math.cos(theta):.6f} {119 + radius * math.sin(theta):.6f}"

    for index, (name, amount) in enumerate(top):
        fraction = amount / total
        next_angle = angle + math.tau * fraction
        color = COLORS[index]
        if len(top) > 1:
            # A slight overlap avoids antialiasing gaps at scaled image sizes.
            overlap = min(0.003, (next_angle - angle) / 4, (math.tau - next_angle + angle) / 4)
            start_angle = angle - overlap
            end_angle = next_angle + overlap
            large_arc = int(end_angle - start_angle > math.pi)
            segments.append(
                f'<path d="M 245 119 L {rim_point(start_angle)} '
                f'A {radius} {radius} 0 {large_arc} 1 {rim_point(end_angle)} Z" fill="{color}" />'
            )
        angle = next_angle
        y = 77 + index * 22
        legend.append(
            f'<rect x="29" y="{y - 10}" width="11" height="11" fill="{color}" />'
            f'<text x="47" y="{y}" fill="#E6EDF3" font-size="12">{escape(name[:16])}</text>'
            f'<text x="171" y="{y}" text-anchor="end" fill="#8B949E" font-size="11">{fraction:.0%}</text>'
        )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="340" height="200" viewBox="0 0 340 200">'
        '<rect x="1" y="1" width="338" height="198" rx="5" fill="#161B22" stroke="#30363D" />'
        '<g font-family="Segoe UI, Ubuntu, sans-serif">'
        '<text x="29" y="40" fill="#58A6FF" font-size="20">Project Languages</text>'
        + "".join(legend)
        + f'<circle cx="245" cy="119" r="{radius}" fill="{COLORS[0]}" />'
        + "".join(segments)
        + '<circle cx="245" cy="119" r="36" fill="#161B22" />'
        + '</g></svg>'
    )
    ET.fromstring(svg)
    return svg.encode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", required=True)
    parser.add_argument("--organization", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    own_token = os.environ.get("PROFILE_OWN_TOKEN", "")
    org_token = os.environ.get("PROFILE_ORG_TOKEN", "")
    if not own_token or not org_token:
        raise RuntimeError("PROFILE_OWN_TOKEN and PROFILE_ORG_TOKEN must both be configured")
    commits, contributed_repos, languages, own_count, org_count = aggregate(
        args.username, args.organization, own_token, org_token
    )
    stats_path = args.output_dir / "3-stats.svg"
    language_path = args.output_dir / "project-languages.svg"
    updated_stats = update_stats_svg(stats_path, commits, contributed_repos)
    updated_languages = render_languages_svg(languages)
    stats_path.write_bytes(updated_stats)
    language_path.write_bytes(updated_languages)
    print(f"Published aggregate commit and language cards from {own_count} personal and {org_count} organization repositories")


if __name__ == "__main__":
    main()

