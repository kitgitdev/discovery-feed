"""Publish two public GitHub discovery feeds, using only the Python standard library."""
import argparse
import json
import os
import re
import sys
import time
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
WEEKLY_API = f"{GITHUB}/repos/ruanyf/weekly"
WEEKLY_RAW = "https://raw.githubusercontent.com/ruanyf/weekly"
WINDOW = timedelta(days=7)
# Topics are only ever read from GitHub, never guessed: a repository without topics stays
# unclassified on the client instead of being forced into a category by name keywords.
TOPIC = re.compile(r"[a-z0-9][a-z0-9-]{0,49}")
TOPICS_TTL = timedelta(hours=24)
TOPICS_BUDGET = 40
BOARDS = ("new-stars", "community")
LEGACY_COMMUNITIES = ("hacker-news", "hello-github", "linux-do")
COMMUNITIES = (*LEGACY_COMMUNITIES, "ruanyf-weekly")
REPO = re.compile(r"(?<![\w/])https?://(?:www\.)?github\.com/([\w-]+)/([\w.-]+)", re.I | re.ASCII)
NON_REPO = {"about", "apps", "collections", "features", "orgs", "settings", "sponsors", "topics", "users"}

# Trending boards (B9): star velocity from our own snapshots plus one narrow search per
# milestone tier. The official Trending page is deliberately not scraped.
SURGE_QUERY = "stars:>1000 fork:false"
MOVERS_QUERY = "stars:100..1000 fork:false"
POOL_PAGES = 5
POOL_PER_PAGE = 100
MILESTONE_THRESHOLDS = (1_000, 10_000, 50_000, 100_000)
MILESTONE_SPAN = 80
MILESTONE_PER_PAGE = 50
MILESTONE_ACTIVE_DAYS = 30
MOVERS_MIN_BASELINE = 10
TRENDING_BOARDS = ("surge", "movers", "milestone")
# 涨星基线最老可以到 14 天：客户端只接受 1–14 天的窗口，更老的快照一律不用。
TRENDING_BASELINE_MAX_DAYS = 14
# The client rejects a feed with more than 100 items.
BOARD_LIMIT = 100
# GitHub Search allows 30 requests per minute with a token and 10 anonymously. Running
# slowly is fine: the workflow has a generous timeout, and a late board beats a partial one.
# 2.5s ≈ 24/min (20% headroom under 30); 7s ≈ 8.6/min (14% headroom under 10) — 6.5s left
# only ~8% headroom, so a single retry could trip the anonymous limit.
SEARCH_INTERVAL = 2.5
ANONYMOUS_SEARCH_INTERVAL = 7.0
SEARCH_RETRIES = 2
SEARCH_TIMEOUT = 30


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


def topics_of(repo):
    """GitHub topics are lowercase slugs; anything else is not a topic and is dropped."""
    topics = repo.get("topics")
    if not isinstance(topics, list):
        return []
    return list(dict.fromkeys(
        topic for topic in topics if isinstance(topic, str) and TOPIC.fullmatch(topic)
    ))[:20]


def repo_data(repo):
    return {"id": repo["id"], "fullName": repo["full_name"],
            "url": f"https://github.com/{repo['full_name']}", "description": repo["description"],
            "language": repo["language"], "stars": repo["stargazers_count"],
            "createdAt": repo["created_at"], "topics": topics_of(repo)}


def repo_card(repo, rank):
    return {"rank": rank, **repo_data(repo)}


def build_feeds(now, new, repos, posts, history, radar, sources):
    since = now - WINDOW

    def envelope(kind, items, coverage):
        return {"schemaVersion": 1, "kind": kind, "generatedAt": stamp(now),
                "window": {"start": stamp(since), "end": stamp(now)}, "sources": coverage,
                "items": items}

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
        {**repo_card(repo, rank), "communitySourceCount": count, "starsGained7d": gain, "mentions": evidence}
        for rank, (_, repo, count, gain, evidence) in enumerate(sorted(ranked)[:20], 1)
    ]
    return (
        envelope("new-stars", [repo_card(repo, rank) for rank, repo in enumerate(fresh, 1)], {"github-search": "ok"}),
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


_last_search = None


def search_slot(token):
    """Space out Search requests; a rate-limited run is retried, never thinned out."""
    global _last_search
    interval = SEARCH_INTERVAL if token else ANONYMOUS_SEARCH_INTERVAL
    if _last_search is not None:
        wait = (_last_search + timedelta(seconds=interval) - datetime.now(timezone.utc)).total_seconds()
        if wait > 0:
            time.sleep(wait)
    _last_search = datetime.now(timezone.utc)


def retry_delay(error):
    headers = getattr(error, "headers", None) or {}
    retry_after = headers.get("Retry-After")
    if retry_after and retry_after.isdigit():
        return min(max(int(retry_after), 5), 120)
    reset = headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        return min(max(int(reset) - int(time.time()), 5), 120)
    return 30


def search_json(url, token=None):
    headers = {"User-Agent": "KitGit-Discovery-Feed/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(SEARCH_RETRIES + 1):
        search_slot(token)
        try:
            with urlopen(Request(url, headers=headers), timeout=SEARCH_TIMEOUT) as response:
                payload = response.read(8 * 1024 * 1024 + 1)
            if len(payload) > 8 * 1024 * 1024:
                raise ValueError("response exceeds 8 MiB")
            return json.loads(payload)
        except HTTPError as error:
            if error.code in {403, 429} and attempt < SEARCH_RETRIES:
                time.sleep(retry_delay(error))
                continue
            raise


def search_repositories(query, token, *, pages=1, per_page=POOL_PER_PAGE, sort="stars", order="desc"):
    """Serial repository search.

    A partial page set is never returned: a silently shorter board moves every rank down
    without anyone noticing, which is worse than failing the whole board.
    """
    items, seen = [], set()
    for page in range(1, pages + 1):
        options = {"q": query, "sort": sort, "order": order, "per_page": per_page, "page": page}
        result = search_json(f"{GITHUB}/search/repositories?{urlencode(options)}", token)
        if result.get("incomplete_results"):
            raise ValueError(f"GitHub returned incomplete search results ({query!r} page {page})")
        for repo in result.get("items") or []:
            # Walking pages one at a time can return the same repository twice when the
            # index shifts between requests; the first occurrence is the higher rank.
            key = repo.get("id") or repo.get("full_name")
            if key in seen:
                continue
            seen.add(key)
            items.append(repo)
    return items


def pool_repositories(query, token):
    return [repo for repo in search_repositories(query, token, pages=POOL_PAGES) if public_repo(repo)]


def milestone_repositories(now, token):
    """One narrow search per tier, covering only the band that has not crossed the line yet.

    A tier that fails is reported instead of hidden: a board that silently covers three of
    four tiers reads as complete coverage.
    """
    active = stamp(now - timedelta(days=MILESTONE_ACTIVE_DAYS))
    repos, failed = {}, []
    for threshold in MILESTONE_THRESHOLDS:
        query = f"stars:{threshold - MILESTONE_SPAN}..{threshold - 1} pushed:>{active} fork:false"
        try:
            found = search_repositories(query, token, pages=1, per_page=MILESTONE_PER_PAGE)
        except (OSError, ValueError, KeyError, TypeError, HTTPError) as error:
            failed.append(threshold)
            print(f"milestone {threshold}: {error}", file=sys.stderr)
            continue
        for repo in found:
            if public_repo(repo):
                repos.setdefault(repo["id"], repo)
    return repos, failed


def next_threshold(stars):
    for threshold in MILESTONE_THRESHOLDS:
        if stars < threshold:
            return threshold
    return None


def attempt(label, fetch):
    try:
        return fetch()
    except (OSError, ValueError, KeyError, TypeError, HTTPError) as error:
        print(f"{label}: {error}", file=sys.stderr)
        return None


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
        if now - WINDOW <= published <= now:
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


def weekly_mentions(now, token):
    """Read published issues, never GitHub Issues submissions or update timestamps."""
    index = request(f"{WEEKLY_RAW}/master/README.md").decode()
    issues = re.findall(r"^- 第 (\d+) 期：\[(.+?)\]\(docs/issue-\1\.md\)$", index, re.M)
    if not issues:
        raise ValueError("weekly archive has no recognizable published issues")
    entries = []
    for number, title in issues[:3]:
        path = f"docs/issue-{number}.md"
        query = urlencode({"path": path, "per_page": 100})
        commits = fetch_json(f"{WEEKLY_API}/commits?{query}", token)
        if not commits or len(commits) == 100:
            raise ValueError(f"could not determine first publication of weekly issue {number}")
        initial = commits[-1]
        published = date_of(initial["commit"]["committer"]["date"])
        if not now - WINDOW <= published <= now:
            continue
        revision = initial["sha"]
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("invalid weekly publication revision")
        # Use the original publication, so projects added by later edits are not backdated.
        original_index = request(f"{WEEKLY_RAW}/{revision}/README.md").decode()
        if not re.search(rf"^- 第 {number} 期：\[.+?\]\({re.escape(path)}\)$", original_index, re.M):
            raise ValueError(f"weekly issue {number} was not indexed in its initial revision")
        contents = request(f"{WEEKLY_RAW}/{revision}/{path}").decode()
        issue = f"https://github.com/ruanyf/weekly/blob/master/{path}"
        entries.extend((name, issue, title, issue, published)
                       for name in sorted(github_repo_names(contents) - {"ruanyf/weekly"}))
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


def resolve_mentions(new, posts, radar, token, coverage, known=None):
    by_name = {repo["full_name"].lower(): repo for repo in new}
    by_name.update(known or {})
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


def read_topics_cache(path, now):
    """Only entries younger than TOPICS_TTL count; an unreadable cache is simply empty."""
    if not path.is_file():
        return {}
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    except (OSError, ValueError, TypeError, KeyError):
        return {}
    fresh = {}
    for name, entry in entries.items():
        try:
            if now - date_of(entry["fetchedAt"]) < TOPICS_TTL and isinstance(entry["topics"], list):
                fresh[name] = entry
        except (KeyError, TypeError, ValueError):
            continue
    return fresh


def backfill_topics(feeds, token, cache_path, now):
    """Give every ranked repository its topics so the client can classify deterministically.

    Search results usually already carry topics; the rest cost one API call each, cached for
    24 hours and capped per run so a rate limit cannot fail the whole publication.
    """
    cache = read_topics_cache(cache_path, now)
    budget = TOPICS_BUDGET if token else 0
    for feed in feeds:
        for item in feed["items"]:
            if item.get("topics"):
                continue
            name = item["fullName"].lower()
            cached = cache.get(name)
            if cached is not None:
                item["topics"] = cached["topics"]
                continue
            if budget <= 0:
                continue
            budget -= 1
            try:
                repo = fetch_json(f"{GITHUB}/repos/{quote(name, safe='/')}", token)
            except HTTPError as error:
                # Out of budget or rate limited: stop asking, publish what we have.
                if error.code in {403, 429}:
                    budget = 0
                continue
            except (OSError, ValueError) as error:
                print(f"github-topics: {error}", file=sys.stderr)
                continue
            topics = topics_of(repo)
            cache[name] = {"topics": topics, "fetchedAt": stamp(now)}
            item["topics"] = topics
    write_json(cache_path, {"schemaVersion": 1, "entries": cache})


def read_history(path, since):
    if not path.exists():
        return {}, None
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    observed = date_of(snapshot["observedAt"])
    if abs(observed - since) > timedelta(hours=6):
        return {}, None
    return snapshot["stars"], snapshot["observedAt"]


def read_trending_baseline(root, now, since):
    """Trending 涨星基线：优先用正好一周前的快照，没有就退到 1–14 天内最接近的那一份。

    采集端刚启用时历史只有一两天，硬要求「正好 7 天前」会让 surge / movers 永远空着
    （空榜不覆盖，等于一直不发布）。客户端按 gainWindowDays 照实展示窗口，所以回退到
    更短的窗口是诚实的；超过 14 天就不发了，客户端也会拒收。
    """
    exact, baseline = read_history(root / f"trending-history/{since.date().isoformat()}.json", since)
    if exact:
        return exact, baseline
    candidates = []
    for path in sorted((root / "trending-history").glob("*.json")):
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            observed = date_of(snapshot["observedAt"])
            stars = snapshot["stars"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        age = (now - observed).total_seconds() / 86400
        if 1 <= age <= TRENDING_BASELINE_MAX_DAYS and stars:
            candidates.append((abs(age - 7), observed, stars, snapshot["observedAt"]))
    if not candidates:
        return {}, None
    candidates.sort(key=lambda row: row[:2])
    return candidates[0][2], candidates[0][3]


def archive_latest(base, board):
    """Preserve an existing published edition when the archive is enabled."""
    latest = base / f"{board}.json"
    if not latest.is_file():
        return
    try:
        feed = json.loads(latest.read_text(encoding="utf-8"))
        day = date_of(feed["generatedAt"]).astimezone(timezone.utc).date().isoformat()
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return
    if snapshot_ranks(feed, board, day, 1 if base.name == "v1" else 2) is None:
        return
    archived = base / "archive" / day / latest.name
    if not archived.exists():
        write_json(archived, feed)


def period_files(base, board, monthly=False):
    directory = base / ("monthly" if monthly else "archive")
    if not directory.is_dir():
        return []
    periods = []
    for entry in directory.iterdir():
        value = entry.name
        day = value + "-01" if monthly else value
        try:
            valid = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if valid and (entry / f"{board}.json").is_file():
            periods.append(value)
    return sorted(periods)


def snapshot_ranks(feed, board, day, version):
    """A malformed prior edition is unknown, not an empty top 20."""
    try:
        generated = date_of(feed["generatedAt"])
        start, end = (date_of(feed["window"][limit]) for limit in ("start", "end"))
        if (generated.tzinfo is None or generated.astimezone(timezone.utc).date().isoformat() != day
                or start >= end or end != generated
                or feed["schemaVersion"] != version or feed["kind"] != board
                or not isinstance(feed["items"], list) or len(feed["items"]) > 20):
            return None
        ranks = {}
        for expected, item in enumerate(feed["items"], 1):
            id, rank = item["id"], item["rank"]
            if (type(id) is not int or id < 1 or type(rank) is not int
                    or rank != expected or id in ranks):
                return None
            ranks[id] = rank
        return ranks
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def mark_movement(base, day, feed, fallback=None):
    board = feed["kind"]
    current = day.isoformat()
    editions = set(period_files(base, board))
    legacy_days = set(period_files(fallback, board)) if fallback else set()
    previous = sorted(value for value in editions | legacy_days if value < current)
    cache = {}

    def ranks(value):
        if value not in cache:
            legacy = value not in editions and value in legacy_days
            path = (fallback if legacy else base) / "archive" / value / f"{board}.json"
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                document = None
            cache[value] = snapshot_ranks(document, board, value, 1 if legacy else feed["schemaVersion"])
        return cache[value]

    prior = ranks(previous[-1]) if previous else None
    running = {item["id"]: 1 for item in feed["items"]}
    yesterday = day - timedelta(days=1)
    present = set(running)
    while present:
        edition = ranks(yesterday.isoformat())
        if not edition:
            break
        present.intersection_update(edition)
        for id in present:
            running[id] += 1
        yesterday -= timedelta(days=1)
    for item in feed["items"]:
        id = item["id"]
        item["streakDays"] = running[id]
        # The same day's previous successful run is not a comparison edition.
        item.pop("rankChange", None)
        if prior is not None:
            if id not in prior:
                item["rankChange"] = "new"
            elif prior[id] != item["rank"]:
                item["rankChange"] = prior[id] - item["rank"]
    return feed


def publish_index(base):
    write_json(base / "index.json", {
        "schemaVersion": 1,
        "boards": {
            board: {
                "days": period_files(base, board),
                "months": period_files(base, board, monthly=True),
                **({"enhancedDays": period_files(base.parent / "v2", board)} if board == "community" else {}),
            }
            for board in (*BOARDS, *TRENDING_BOARDS)
        },
    })


def record_month_inputs(root, cutoff, search_observed, monthly, posts, repos, coverage,
                        community_observed=None):
    """Save pre-ranking observations with their original times, not the daily top 20."""
    month_start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    same_month = search_observed.date().replace(day=1) == month_start.date()
    community_observed = community_observed or cutoff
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
        "communityObservedAt": stamp(community_observed),
        "sources": {**coverage, "monthly-github-search": coverage["monthly-github-search"] if same_month else "unavailable"},
        "newRepos": [repo_data(repo) for repo in new_repos],
        "repoObservations": [repo_data(repo) for repo in
                             {repo["id"]: repo for repo in repos.values() if public_repo(repo)}.values()],
        "mentions": mentions,
    })


def month_bounds(month):
    start = datetime.fromisoformat(f"{month}-01T00:00:00+00:00")
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


def read_month_inputs(directory, start, end, now):
    inputs = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            cutoff = date_of(record["cutoffAt"])
            if start <= cutoff < end and cutoff <= now:
                inputs.append((cutoff, record))
        except (OSError, ValueError, TypeError, KeyError) as error:
            print(f"{path}: {error}", file=sys.stderr)
    return inputs


def monthly_feed(board, now, start, end, inputs):
    community = board == "community"
    sources = (*COMMUNITIES, "github-repository-metadata") if community else ("monthly-github-search",)
    observed = {}
    mentions = defaultdict(dict)
    source_states = defaultdict(dict)
    board_days = set()
    first = last = None

    for cutoff, record in inputs:
        states = record["sources"]
        day = cutoff.date()
        observation = record.get("communityObservedAt" if community else "newRepoObservedAt")
        at = date_of(observation) if observation else None
        within_month = at is not None and start <= at < end and at <= now
        for source in sources:
            status = states.get(source, "unavailable") if within_month else "unavailable"
            previous = source_states[source].get(day, "unavailable")
            if previous != "ok" and (previous != "partial" or status == "ok"):
                source_states[source][day] = status
        if community:
            for mention in record["mentions"]:
                if mention["repoId"] is not None and start <= date_of(mention["publishedAt"]) <= cutoff:
                    item = {key: mention[key] for key in ("source", "url", "title")}
                    mentions[mention["repoId"]].setdefault(mention["articleKey"], item)
            ready = (any(states.get(source) == "ok" for source in COMMUNITIES)
                     and states.get("github-repository-metadata") != "unavailable")
        else:
            ready = states.get("monthly-github-search") == "ok"
        if not (within_month and ready):
            continue
        board_days.add(day)
        first = min(first, cutoff) if first else cutoff
        last = max(last, at) if last else at
        for repo in record.get("repoObservations" if community else "newRepos", []):
            created = date_of(repo["createdAt"])
            if created > at or (not community and created < start):
                continue
            id = repo["id"]
            if id not in observed or at >= observed[id][0]:
                observed[id] = (at, repo)

    if not board_days:
        return None
    ranked = []
    for id, (_, repo) in observed.items():
        item = {key: repo[key] for key in ("id", "fullName", "description", "language", "stars", "createdAt")}
        item["topics"] = repo.get("topics") or []
        item["url"] = f"https://github.com/{item['fullName']}"
        if community:
            evidence = list(mentions[id].values())
            if not evidence:
                continue
            by_source = {mention["source"]: mention for mention in reversed(evidence)}
            # Keep a link for every source; the full observation set determines ranking.
            visible = list(by_source.values())
            visible.extend(mention for mention in evidence if mention not in by_source.values())
            item.update(communitySourceCount=len(by_source), mentionCount=len(evidence), mentions=visible[:20])
            key = (-len(by_source), -len(evidence), item["fullName"].lower(), id)
        else:
            key = (-repo["stars"], item["fullName"].lower(), id)
        ranked.append((key, item))
    items = [{**item, "rank": rank}
             for rank, (_, item) in enumerate(sorted(ranked)[:20], 1)]
    status = "final" if now >= end else "collecting"
    expected_days = (end.date() - start.date()).days if status == "final" else (last.date() - start.date()).days + 1
    source_days = {source: sum(state == "ok" for state in days.values()) for source, days in source_states.items()}
    coverage = {
        source: ("ok" if source_days[source] == expected_days else
                 "partial" if any(value != "unavailable" for value in days.values()) else "unavailable")
        for source, days in source_states.items()
    }
    return {"schemaVersion": 1, "kind": board, "generatedAt": stamp(now),
            "window": {"start": stamp(start), "end": stamp(end)}, "sources": coverage, "items": items,
            "monthly": {"status": status, "coveredFrom": stamp(first), "asOf": stamp(last),
                        "observedDays": len(board_days), "sourceDays": source_days}}


def publish_months(root, now):
    inputs = root / "monthly-inputs"
    if not inputs.is_dir():
        return
    for directory in sorted(inputs.iterdir()):
        if not directory.is_dir() or not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", directory.name):
            continue
        try:
            start, end = month_bounds(directory.name)
        except (ValueError, OverflowError) as error:
            print(f"{directory}: {error}", file=sys.stderr)
            continue
        records = None
        for board in BOARDS:
            path = root / "v1" / "monthly" / directory.name / f"{board}.json"
            try:
                if now >= end and path.is_file():
                    previous = json.loads(path.read_text(encoding="utf-8"))
                    if previous["monthly"]["status"] == "final":
                        continue
                if records is None:
                    records = read_month_inputs(directory, start, end, now)
                feed = monthly_feed(board, now, start, end, records)
                if feed is not None:
                    write_json(path, feed)
            except (OSError, ValueError, TypeError, KeyError) as error:
                # A broken monthly input must not prevent today's daily publication.
                print(f"{path}: {error}", file=sys.stderr)


def ready_community(feed, source_names):
    coverage = feed["sources"]
    return (any(coverage.get(source) == "ok" for source in source_names)
            and coverage["github-repository-metadata"] != "unavailable"
            and bool(feed["items"] or not any(coverage.get(source) == "unavailable" for source in source_names)))


def snapshot_gain(repo, history):
    """Trending boards only ever use our own snapshots; no external estimate is mixed in."""
    before = history.get(str(repo["id"]))
    if before is None:
        return None, None
    return repo["stargazers_count"] - before, before


def gain_window_days(now, baseline):
    if not baseline:
        return None
    return max(1, round((now - date_of(baseline)).total_seconds() / 86400))


def trending_envelope(kind, items, now, window_start, *, source, degraded=False, window_days=None):
    feed = {
        "schemaVersion": 1,
        "kind": kind,
        "generatedAt": stamp(now),
        "window": {"start": stamp(window_start), "end": stamp(now)},
        "sources": {"github-search": "ok"},
        "source": source,
        "items": items,
    }
    if degraded:
        feed["degraded"] = True
    if window_days is not None:
        feed["gainWindowDays"] = window_days
    return feed


def build_surge(now, pool, history, baseline):
    ranked = []
    for repo in pool:
        gain, _ = snapshot_gain(repo, history)
        if gain is None:
            continue
        ranked.append((-gain, repo["full_name"].lower(), repo, gain))
    ranked.sort(key=lambda row: row[:2])
    items = [
        {**repo_card(repo, rank),
         "starsGained7d": {"value": gain, "estimated": False, "source": "github-snapshots",
                           "baselineAt": baseline}}
        for rank, (_, _, repo, gain) in enumerate(ranked[:BOARD_LIMIT], 1)
    ]
    return trending_envelope("surge", items, now, date_of(baseline) if baseline else now - WINDOW, source="github-snapshots",
                             window_days=gain_window_days(now, baseline))


def build_movers(now, pool, history, baseline):
    ranked = []
    for repo in pool:
        gain, before = snapshot_gain(repo, history)
        # A baseline of a few stars turns one star into a huge percentage: pure noise.
        if gain is None or before < MOVERS_MIN_BASELINE:
            continue
        pct = round(gain / max(before, 1) * 100, 1)
        ranked.append((-pct, repo["full_name"].lower(), repo, gain, before, pct))
    ranked.sort(key=lambda row: row[:2])
    items = [
        {**repo_card(repo, rank),
         "starsGained7d": {"value": gain, "estimated": False, "source": "github-snapshots",
                           "baselineAt": baseline},
         "baselineStars": before,
         "growthPct": pct}
        for rank, (_, _, repo, gain, before, pct) in enumerate(ranked[:BOARD_LIMIT], 1)
    ]
    return trending_envelope("movers", items, now, date_of(baseline) if baseline else now - WINDOW, source="github-snapshots",
                             window_days=gain_window_days(now, baseline))


def build_milestone(now, repos, failed):
    ranked = []
    for repo in repos.values():
        target = next_threshold(repo["stargazers_count"])
        if target is None:
            continue
        ranked.append((target - repo["stargazers_count"], repo["full_name"].lower(), repo, target))
    ranked.sort(key=lambda row: row[:2])
    items = [
        {**repo_card(repo, rank), "milestoneTarget": target, "starsToTarget": remaining}
        for rank, (remaining, _, repo, target) in enumerate(ranked[:BOARD_LIMIT], 1)
    ]
    return trending_envelope("milestone", items, now, now - timedelta(days=MILESTONE_ACTIVE_DAYS),
                             source="github-search", degraded=bool(failed))


def publish_trending(root, now, feeds):
    """Trending boards carry no rank-movement fields on purpose.

    snapshot_ranks only accepts editions of 20 items or fewer, so routing a 100-item board
    through mark_movement would stamp a fake streakDays of 1 on every row.
    """
    base = root / "v1"
    day = now.astimezone(timezone.utc).date()
    published = []
    for board, feed in feeds.items():
        # An empty board must never overwrite a good one.
        if feed is None or not feed["items"]:
            continue
        write_json(base / "archive" / day.isoformat() / f"{board}.json", feed)
        write_json(base / f"{board}.json", feed)
        published.append(board)
    return published


def write_trending_history(root, now, pools):
    stars = {}
    for pool in pools:
        for repo in pool or ():
            if public_repo(repo):
                stars[str(repo["id"])] = repo["stargazers_count"]
    if stars:
        write_json(root / f"trending-history/{now.date().isoformat()}.json",
                   {"observedAt": stamp(now), "stars": stars})


def collect_trending(root, now, since, token):
    """Collect and publish the trending boards; never blocks the daily boards."""
    history, baseline = read_trending_baseline(root, now, since)
    if not baseline:
        print("trending-surge/movers: 没有 1–14 天内的涨星基线快照，本次不发布这两张榜", file=sys.stderr)
    surge_pool = attempt("trending-surge-pool", lambda: pool_repositories(SURGE_QUERY, token))
    movers_pool = attempt("trending-movers-pool", lambda: pool_repositories(MOVERS_QUERY, token))
    milestone_repos, milestone_failed = None, []
    try:
        milestone_repos, milestone_failed = milestone_repositories(now, token)
        if len(milestone_failed) == len(MILESTONE_THRESHOLDS):
            raise ValueError("every milestone tier failed")
    except (OSError, ValueError, KeyError, TypeError, HTTPError) as error:
        print(f"trending-milestone: {error}", file=sys.stderr)
        milestone_repos = None
    feeds = {}
    if surge_pool is not None:
        feeds["surge"] = build_surge(now, surge_pool, history, baseline)
    if movers_pool is not None:
        feeds["movers"] = build_movers(now, movers_pool, history, baseline)
    if milestone_repos is not None:
        feeds["milestone"] = build_milestone(now, milestone_repos, milestone_failed)
    published = publish_trending(root, now, feeds)
    for board, feed in feeds.items():
        if board not in published:
            print(f"trending-{board}: 没有可发布的条目（基线里没有这些仓库的快照），保留上一期", file=sys.stderr)
    write_trending_history(root, now, (surge_pool, movers_pool))
    return published


def publish(root, now, fresh, discussed, tracked, *, enhanced=None, monthly_at=None):
    new_ready = fresh["sources"]["github-search"] == "ok"
    community_ready = ready_community(discussed, LEGACY_COMMUNITIES)
    base = root / "v1"
    day = now.astimezone(timezone.utc).date()

    def daily(version, ready, feed, fallback=None):
        board = feed["kind"]
        archive_latest(version, board)
        if ready:
            write_json(version / "archive" / day.isoformat() / f"{board}.json", mark_movement(version, day, feed, fallback))
            write_json(version / f"{board}.json", feed)

    daily(base, new_ready, fresh)
    daily(base, community_ready, discussed)
    if enhanced is not None:
        enhanced["schemaVersion"] = 2
        daily(root / "v2", community_ready or ready_community(enhanced, COMMUNITIES), enhanced, base)
    publish_months(root, monthly_at or now)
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
    enhanced_coverage = dict(coverage)
    weekly = capture(enhanced_coverage, "ruanyf-weekly", lambda: weekly_mentions(now, token)) or []
    enhanced_posts = {**posts, "ruanyf-weekly": weekly}
    # Weekly lookups do not displace a legacy candidate from its metadata budget.
    all_repos = resolve_mentions(new or [], {"ruanyf-weekly": weekly}, radar, token,
                                 enhanced_coverage, known=repos)
    metadata = "github-repository-metadata"
    old, added = coverage[metadata], enhanced_coverage[metadata]
    if weekly and old != added:
        enhanced_coverage[metadata] = "partial"
    elif not weekly:
        enhanced_coverage[metadata] = old
    _, enhanced = build_feeds(now, new or [], all_repos, enhanced_posts, history, radar, enhanced_coverage)
    backfill_topics([fresh, discussed, enhanced], token, args.output / "topics-cache.json", now)
    community_observed = datetime.now(timezone.utc)
    for feed in (discussed, enhanced):
        for item in feed["items"]:
            gain = item["starsGained7d"]
            if gain and gain["source"] == "github-snapshots":
                gain["baselineAt"] = baseline
    monthly_coverage = dict(enhanced_coverage)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly = capture(monthly_coverage, "monthly-github-search", lambda: new_repositories(now, token, month_start))
    search_observed = datetime.now(timezone.utc)
    record_month_inputs(args.output, now, search_observed, monthly, enhanced_posts, all_repos, monthly_coverage,
                        community_observed)
    try:
        trending_published = collect_trending(args.output, now, since, token)
        print(f"trending: published {trending_published or 'nothing'}")
    except (OSError, ValueError, KeyError, TypeError, HTTPError) as error:
        print(f"::warning::trending boards skipped: {error}")
    fresh_ready, community_ready = publish(args.output, now, fresh, discussed, all_repos.values(),
                                           enhanced=enhanced, monthly_at=search_observed)
    for feed, ready in ((fresh, fresh_ready), (discussed, community_ready)):
        print(f"{feed['kind']}: {'published' if ready else 'kept previous'} "
              f"({len(feed['items'])} items); coverage={feed['sources']}")
    if not (fresh_ready or community_ready):
        print("::warning::No daily board refreshed; recorded collection coverage for this run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
