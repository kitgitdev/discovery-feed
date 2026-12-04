"""Publish two public GitHub discovery feeds, using only the Python standard library."""
import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

GITHUB = "https://api.github.com"
OSS_RADAR = "https://ossradar.net/api/v1/trending"
HELLO_GITHUB = "https://hellogithub.com/rss"
LINUX_DO = "https://linux.do/latest.rss"
WINDOW = timedelta(days=7)
BOARDS = ("new-stars", "community")
REPO = re.compile(r"(?<![\w/])https?://(?:www\.)?github\.com/([\w-]+)/([\w.-]+)", re.I | re.ASCII)
NON_REPO = {"about", "apps", "collections", "features", "orgs", "settings", "sponsors", "topics", "users"}


def github_repo_names(text):
    return {
        f"{owner}/{name.removesuffix('.git')}".lower()
        for owner, name in REPO.findall(unescape(text))
        if owner.lower() not in NON_REPO
    }


def stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def date_of(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def public_url(url):
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname and parts.username is None


def article_key(url):
    parts = urlsplit(url)
    query = sorted((key, value) for key, value in parse_qsl(parts.query)
                   if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"})
    return urlunsplit(("https", parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), ""))


def public_repo(repo):
    return not (repo["private"] or repo["fork"] or repo["archived"])


def star_gain(repo, history, radar):
    before = history.get(str(repo["id"]))
    if before is not None:
        return {"value": repo["stargazers_count"] - before, "estimated": False, "source": "github-snapshots"}
    item = radar.get(repo["full_name"].lower())
    if item and type(item.get("starsGained7d")) is int and type(item.get("estimated")) is bool:
        return {"value": item["starsGained7d"], "estimated": item["estimated"], "source": "oss-radar",
                "url": item["ossradarUrl"]}
    return None


def build_feeds(now, new, repos, posts, history, radar, sources):
    since = now - WINDOW

    def envelope(kind, items, coverage):
        return {"schemaVersion": 1, "kind": kind, "generatedAt": stamp(now),
                "window": {"start": stamp(since), "end": stamp(now)}, "sources": coverage,
                "items": items}

    def card(repo, rank):
        return {"rank": rank, "id": repo["id"], "fullName": repo["full_name"],
                "url": f"https://github.com/{repo['full_name']}", "description": repo["description"],
                "language": repo["language"], "stars": repo["stargazers_count"],
                "createdAt": repo["created_at"]}

    fresh = sorted(
        (repo for repo in new if public_repo(repo) and since <= date_of(repo["created_at"]) <= now),
        key=lambda repo: (-repo["stargazers_count"], repo["full_name"].lower()),
    )[:20]

    mentions = defaultdict(dict)
    for source, entries in posts.items():
        for name, url, title, *origin in entries:
            if public_url(url):
                key = article_key(origin[0] if origin and public_url(origin[0]) else url)
                mentions[name].setdefault(key, {"source": source, "url": url, "title": title})

    # Aliases (e.g. a renamed repository) merge by GitHub's stable repository ID.
    seen = {}
    for name, evidence in mentions.items():
        repo = repos.get(name)
        if repo and public_repo(repo):
            _, grouped = seen.setdefault(repo["id"], (repo, {}))
            grouped.update(evidence)

    ranked = []
    for repo, grouped in seen.values():
        evidence = list(grouped.values())
        source_count = len({mention["source"] for mention in evidence})
        gain = star_gain(repo, history, radar)
        # Unknown/estimated gains never outrank observed gains in the same coverage group.
        key = (-source_count, gain is None or gain["estimated"],
               -(gain["value"] if gain else 0), -len(evidence), repo["full_name"].lower())
        ranked.append((key, repo, source_count, gain, evidence))

    discussed = [
        {**card(repo, rank), "communitySourceCount": count, "starsGained7d": gain, "mentions": evidence}
        for rank, (_, repo, count, gain, evidence) in enumerate(sorted(ranked)[:20], 1)
    ]
    return (
        envelope("new-stars", [card(repo, rank) for rank, repo in enumerate(fresh, 1)], {"github-search": "ok"}),
        envelope("community", discussed, sources),
    )


def rss_items(xml):
    tree = ElementTree.fromstring(xml)
    channel = tree.find("channel")
    if tree.tag != "rss" or channel is None:
        raise ValueError("expected an RSS feed")
    return channel.findall("item")


def rss_date(item):
    value = item.findtext("pubDate")
    if value:
        return parsedate_to_datetime(value)
    return None


def rss_mentions(xml, now):
    entries = []
    for item in rss_items(xml):
        published = rss_date(item)
        link = item.findtext("link", "")
        if published and now - WINDOW <= published <= now and public_url(link):
            body = " ".join(item.itertext())
            entries.extend((name, link, item.findtext("title", ""), link, published)
                           for name in sorted(github_repo_names(body)))
    return entries


def request(url, token=None):
    headers = {"User-Agent": "KitGit-Discovery-Feed/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=15) as response:
        payload = response.read(8 * 1024 * 1024 + 1)
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("response exceeds 8 MiB")
    return payload


def fetch_json(url, token=None):
    return json.loads(request(url, token))


def new_repositories(now, token, since=None):
    created = f">={stamp(now - WINDOW)}" if since is None else f"{stamp(since)}..{stamp(now)}"
    options = {
        "q": f"is:public fork:false archived:false created:{created}",
        "sort": "stars", "order": "desc", "per_page": 30,
    }
    result = fetch_json(f"{GITHUB}/search/repositories?{urlencode(options)}", token)
    if result["incomplete_results"]:
        raise ValueError("GitHub returned incomplete search results")
    return result["items"]


def hn_mentions(now):
    options = {"query": "github.com", "tags": "story", "hitsPerPage": 100,
               "numericFilters": f"created_at_i>={int((now - WINDOW).timestamp())}"}
    hits = fetch_json(f"https://hn.algolia.com/api/v1/search_by_date?{urlencode(options)}")["hits"]
    entries = []
    for hit in hits:
        target = hit.get("url") or ""
        thread = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        names = github_repo_names(f"{target} {hit.get('story_text') or ''}")
        # An article syndicated across sites is one mention; two different discussions
        # linking directly to the repo are separate posts (but the HN source counts once).
        origin = target if urlsplit(target).hostname != "github.com" else thread
        published = datetime.fromtimestamp(hit["created_at_i"], timezone.utc)
        entries.extend((name, thread, hit.get("title") or "", origin, published) for name in sorted(names))
    return entries


class HelloIssueLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.repos = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attributes = dict(attrs)
            href = attributes.get("href") or ""
            if {"block", "truncate"} <= set((attributes.get("class") or "").split()) and REPO.fullmatch(href):
                self.repos.update(github_repo_names(href))


def hello_mentions(now):
    entries = []
    for item in rss_items(request(HELLO_GITHUB)):
        published = rss_date(item)
        link = item.findtext("link", "")
        if not published or not now - WINDOW <= published <= now:
            continue
        if not re.fullmatch(r"https://hellogithub\.com/periodical/volume/\d+", link):
            continue
        page = HelloIssueLinks()
        page.feed(request(link).decode())
        if not page.repos:
            raise ValueError("HelloGitHub issue has no recognizable project links")
        entries.extend((name, link, item.findtext("title", ""), link, published) for name in sorted(page.repos))
    return entries


def radar_snapshot(now):
    result = fetch_json(OSS_RADAR)
    generated = date_of(result["generatedAt"])
    if not now - timedelta(days=2) <= generated <= now:
        raise ValueError("OSS Radar snapshot is stale or future-dated")
    return {
        item["fullName"].lower(): item for item in result["repos"]
        if public_url(item["ossradarUrl"]) and urlsplit(item["ossradarUrl"]).hostname == "ossradar.net"
    }


def capture(coverage, id, fetch):
    try:
        result = fetch()
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        coverage[id] = "unavailable"
        print(f"{id}: {error}", file=sys.stderr)
        return None
    coverage[id] = "ok"
    return result


def resolve_mentions(new, posts, radar, token, coverage):
    by_name = {repo["full_name"].lower(): repo for repo in new}
    source_counts = defaultdict(set)
    for source, entries in posts.items():
        for name, *_ in entries:
            source_counts[name].add(source)
    candidates = sorted(source_counts, key=lambda name: (
        -len(source_counts[name]), name not in radar, name,
    ))
    attempted, unavailable = 0, 0
    for name in candidates:
        if name in by_name or attempted == 25:
            continue
        attempted += 1
        try:
            repo = fetch_json(f"{GITHUB}/repos/{quote(name, safe='/')}", token)
            by_name[name] = repo
        except HTTPError as error:
            if error.code not in {404, 451}:
                unavailable += 1
                if error.code in {403, 429}:
                    break
        except (OSError, ValueError) as error:
            print(f"github-repository-metadata: {error}", file=sys.stderr)
            unavailable += 1
    missing = sum(name not in by_name for name in candidates)
    coverage["github-repository-metadata"] = (
        "unavailable" if unavailable and not any(name in by_name for name in candidates)
        else "partial" if missing else "ok"
    )
    return by_name


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def read_history(path, since):
    if not path.exists():
        return {}, None
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    observed = date_of(snapshot["observedAt"])
    if abs(observed - since) > timedelta(hours=6):
        return {}, None
    return snapshot["stars"], snapshot["observedAt"]


def archive_latest(base, board):
    """Preserve an existing published edition when the archive is enabled."""
    latest = base / f"{board}.json"
    if not latest.is_file():
        return
    feed = json.loads(latest.read_text(encoding="utf-8"))
    if feed.get("schemaVersion") != 1 or feed.get("kind") != board:
        return
    day = date_of(feed["generatedAt"]).astimezone(timezone.utc).date().isoformat()
    archived = base / "archive" / day / latest.name
    if not archived.exists():
        write_json(archived, feed)


def publish_index(base):
    archive = base / "archive"
    days = []
    if archive.is_dir():
        for entry in archive.iterdir():
            try:
                valid_day = date.fromisoformat(entry.name).isoformat() == entry.name
            except ValueError:
                valid_day = False
            if valid_day and entry.is_dir():
                days.append(entry)
    write_json(base / "index.json", {
        "schemaVersion": 1,
        "boards": {
            board: {
                "days": sorted(day.name for day in days if (day / f"{board}.json").is_file()),
                "months": [],
            }
            for board in BOARDS
        },
    })


def record_month_inputs(root, cutoff, search_observed, monthly, posts, repos, coverage):
    """Save pre-ranking observations with their original times, not the daily top 20."""
    month_start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    same_month = search_observed.date().replace(day=1) == month_start.date()
    new_repos = [
        repo for repo in (monthly or [])
        if same_month and public_repo(repo)
        and month_start <= date_of(repo["created_at"]) <= cutoff
    ]
    mentions = []
    for source, entries in posts.items():
        for name, url, title, origin, published in entries:
            repo = repos.get(name)
            if public_url(url) and published <= cutoff:
                mentions.append({
                    "repoId": repo["id"] if repo and public_repo(repo) else None,
                    "fullName": repo["full_name"] if repo and public_repo(repo) else name,
                    "source": source, "url": url, "title": title,
                    "articleKey": article_key(origin if public_url(origin) else url),
                    "publishedAt": stamp(published),
                })
    write_json(root / "monthly-inputs" / cutoff.strftime("%Y-%m") / f"{cutoff:%Y-%m-%dT%H%M%SZ}.json", {
        "cutoffAt": stamp(cutoff),
        "newRepoObservedAt": stamp(search_observed) if same_month and monthly is not None else None,
        "sources": {**coverage, "monthly-github-search": coverage["monthly-github-search"] if same_month else "unavailable"},
        "newRepos": [
            {"id": repo["id"], "fullName": repo["full_name"], "stars": repo["stargazers_count"],
             "description": repo["description"], "language": repo["language"], "createdAt": repo["created_at"]}
            for repo in new_repos
        ],
        "mentions": mentions,
    })


def publish(root, now, fresh, discussed, tracked):
    coverage = discussed["sources"]
    new_ready = fresh["sources"]["github-search"] == "ok"
    community_ready = (
        any(coverage[source] == "ok" for source in ("hacker-news", "hello-github", "linux-do"))
        and coverage["github-repository-metadata"] != "unavailable"
        and bool(discussed["items"] or not any(
            coverage[source] == "unavailable" for source in ("hacker-news", "hello-github", "linux-do")
        ))
    )
    base = root / "v1"
    for board, ready, feed in zip(BOARDS, (new_ready, community_ready), (fresh, discussed)):
        archive_latest(base, board)
        if ready:
            day = now.astimezone(timezone.utc).date().isoformat()
            write_json(base / "archive" / day / f"{board}.json", feed)
            write_json(base / f"{board}.json", feed)
    publish_index(base)
    if tracked:
        write_json(root / f"history/{now.date().isoformat()}.json", {
            "observedAt": stamp(now),
            "stars": {str(repo["id"]): repo["stargazers_count"] for repo in tracked if public_repo(repo)},
        })
    return new_ready, community_ready


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN")
    now = datetime.now(timezone.utc)
    since = now - WINDOW
    history, baseline = read_history(args.output / f"history/{since.date().isoformat()}.json", since)

    coverage = {}
    new = capture(coverage, "github-search", lambda: new_repositories(now, token))
    posts = {}
    for source, fetch in (
        ("hacker-news", lambda: hn_mentions(now)),
        ("hello-github", lambda: hello_mentions(now)),
        ("linux-do", lambda: rss_mentions(request(LINUX_DO), now)),
    ):
        posts[source] = capture(coverage, source, fetch) or []
    radar = capture(coverage, "oss-radar", lambda: radar_snapshot(now)) or {}
    repos = resolve_mentions(new or [], posts, radar, token, coverage)
    fresh, discussed = build_feeds(now, new or [], repos, posts, history, radar, coverage)
    fresh["sources"]["github-search"] = coverage["github-search"]
    for item in discussed["items"]:
        gain = item["starsGained7d"]
        if gain and gain["source"] == "github-snapshots":
            gain["baselineAt"] = baseline
    monthly_coverage = dict(coverage)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly = capture(monthly_coverage, "monthly-github-search", lambda: new_repositories(now, token, month_start))
    search_observed = datetime.now(timezone.utc)
    record_month_inputs(args.output, now, search_observed, monthly, posts, repos, monthly_coverage)
    fresh_ready, community_ready = publish(args.output, now, fresh, discussed, repos.values())
    for feed, ready in ((fresh, fresh_ready), (discussed, community_ready)):
        print(f"{feed['kind']}: {'published' if ready else 'kept previous'} "
              f"({len(feed['items'])} items); coverage={feed['sources']}")
    if not (fresh_ready or community_ready):
        print("::warning::No daily board refreshed; recorded collection coverage for this run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
