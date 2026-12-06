import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from collect import HelloIssueLinks, build_feeds, github_repo_names, publish, publish_index, record_month_inputs, rss_mentions, star_gain


def repo(id, name, stars, created="2026-12-02T00:00:00Z"):
    return {
        "id": id, "full_name": name, "description": name, "language": None,
        "stargazers_count": stars, "created_at": created,
        "private": False, "fork": False, "archived": False,
    }


class RankingsTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 2, 23, tzinfo=timezone.utc)

    def test_keeps_new_and_discussed_rankings_distinct(self):
        new = repo(1, "A/New", 40)
        old = repo(2, "A/Old", 10000, "2023-01-01T00:00:00Z")
        solo = repo(3, "A/Solo", 15)
        posts = {
            "hacker-news": [
                ("a/old", "https://news.ycombinator.com/item?id=1", "Old"),
                ("a/solo", "https://news.ycombinator.com/item?id=2", "Solo"),
            ],
            "linux-do": [
                ("a/old", "https://linux.do/t/topic/1", "Old"),
                # Cross-post pointing to the same external article: one signal.
                ("a/solo", "https://news.ycombinator.com/item?id=2&utm_source=x", "Solo"),
            ],
        }
        fresh, discussed = build_feeds(self.now, [solo, old, new], {
            "a/old": old, "a/solo": solo,
        }, posts, {"2": 9980}, {}, {"hacker-news": "ok", "linux-do": "ok"})
        self.assertEqual([row["id"] for row in fresh["items"]], [1, 3])
        self.assertEqual([row["id"] for row in discussed["items"]], [2, 3])
        self.assertEqual(discussed["items"][0]["starsGained7d"]["value"], 20)
        self.assertEqual(len(discussed["items"][1]["mentions"]), 1)

    def test_minimal_history_does_not_fabricate_growth(self):
        self.assertIsNone(star_gain(repo(4, "X/Y", 4), {}, {}))
        self.assertEqual(star_gain(repo(4, "X/Y", 4), {"4": 7}, {})["value"], -3)
        self.assertTrue(star_gain(repo(4, "X/Y", 4), {}, {
            "x/y": {"starsGained7d": 5, "estimated": True, "ossradarUrl": "https://ossradar.net/repo/x/y"},
        })["estimated"])

    def test_only_extracts_repo_urls(self):
        text = "https://github.com/A/Repo.git https://github.com/B/Other/issues/4 https://github.com/topics/rust https://evil.example/github.com/X/Y https://github.com/A"
        self.assertEqual(github_repo_names(text), {"a/repo", "b/other"})

    def test_rss_requires_a_feed_and_only_keeps_current_mentions(self):
        xml = b"""<rss><channel>
          <item><title>New</title><link>https://linux.do/t/1</link><description>https://github.com/A/Repo</description><pubDate>Thu, 03 Dec 2026 12:00:00 GMT</pubDate></item>
          <item><link>https://linux.do/t/2</link><description>https://github.com/A/Stale</description><pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate></item>
        </channel></rss>"""
        self.assertEqual(rss_mentions(xml, self.now), [("a/repo", "https://linux.do/t/1", "New", "https://linux.do/t/1",
             datetime(2026, 12, 3, 12, tzinfo=timezone.utc))])
        with self.assertRaises(ValueError):
            rss_mentions(b"<html/>", self.now)

    def test_hello_github_uses_project_links_not_footer(self):
        page = HelloIssueLinks()
        page.feed("""<a class="block truncate" href="https://github.com/A/Featured">Featured</a>
          <a href="https://github.com/HelloGitHub-Team/HelloGitHub">Footer</a>""")
        self.assertEqual(page.repos, {"a/featured"})

    def test_month_inputs_preserve_pre_ranking_observations(self):
        old = repo(2, "A/Old", 3, "2026-11-30T00:00:00Z")
        candidates = [repo(i, f"A/Repo{i}", i) for i in range(10, 36)]
        published = datetime(2026, 11, 30, 22, tzinfo=timezone.utc)
        posts = {"hacker-news": [("a/old", "https://news.ycombinator.com/item?id=42",
                                  "Post", "https://example.com/story?utm_source=hn", published)]}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            record_month_inputs(root, self.now, self.now, [old, *candidates], posts,
                                {"a/old": old}, {"monthly-github-search": "ok"})
            path = root / "monthly-inputs/2026-12/2026-12-04T022300Z.json"
            observation = json.loads(path.read_text())
            self.assertEqual(len(observation["newRepos"]), 26)
            self.assertEqual(observation["mentions"][0]["publishedAt"], "2026-11-30T22:00:00Z")
            self.assertEqual(observation["mentions"][0]["articleKey"], "https://example.com/story")
            self.assertEqual(observation["mentions"][0]["repoId"], 2)
            record_month_inputs(root, self.now, datetime(2027, 1, 1, tzinfo=timezone.utc),
                                candidates, posts, {"a/old": old}, {"monthly-github-search": "ok"})
            observation = json.loads(path.read_text())
            self.assertEqual(observation["newRepos"], [])
            self.assertIsNone(observation["newRepoObservedAt"])

    def test_one_failed_board_keeps_its_last_good_snapshot(self):
        item = repo(1, "A/New", 40)
        sources = {id: "unavailable" for id in ("hacker-news", "hello-github", "linux-do")}
        sources["github-repository-metadata"] = "ok"
        new, community = build_feeds(self.now, [item], {}, {}, {}, {}, sources)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            last_community = root / "v1/community.json"
            last_community.parent.mkdir()
            last_community.write_text('{"last":"good"}', encoding="utf-8")
            self.assertEqual(publish(root, self.now, new, community, [item]), (True, False))
            self.assertEqual(last_community.read_text(encoding="utf-8"), '{"last":"good"}')
            self.assertTrue((root / "v1/new-stars.json").exists())
            self.assertTrue((root / "history/2026-12-04.json").exists())
            index = json.loads((root / "v1/index.json").read_text())
            self.assertEqual(index["boards"]["new-stars"]["days"], ["2026-12-04"])
            self.assertEqual(index["boards"]["community"]["days"], [])
            snapshot = root / "v1/archive/2026-12-04/new-stars.json"
            self.assertEqual(json.loads(snapshot.read_text()), new)
            new["items"][0]["stars"] = 41
            publish(root, self.now, new, community, [item])
            self.assertEqual(json.loads(snapshot.read_text())["items"][0]["stars"], 41)
            new["sources"]["github-search"] = "unavailable"
            publish(root, self.now, new, community, [item])
            self.assertEqual(json.loads(snapshot.read_text())["items"][0]["stars"], 41)


    def test_daily_movement_uses_previous_publication_and_streak_uses_utc_dates(self):
        days = [datetime(2026, 12, day, 2, tzinfo=timezone.utc) for day in (1, 2, 4, 5)]
        a, b, c = repo(1, "A/First", 20), repo(2, "A/B", 10), repo(3, "A/C", 5)
        for candidate in (a, b, c):
            candidate["created_at"] = "2026-11-30T00:00:00Z"
        coverage = dict.fromkeys(("hacker-news", "hello-github", "linux-do"), "ok")
        coverage["github-repository-metadata"] = "ok"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def edition(day, candidates):
                fresh, community = build_feeds(day, candidates, {}, {}, {}, {}, coverage)
                publish(root, day, fresh, community, [])
                return json.loads((root / "v1/new-stars.json").read_text())["items"]

            first = edition(days[0], [a, b])
            self.assertNotIn("rankChange", first[0])
            self.assertEqual(first[0]["streakDays"], 1)
            a.update(full_name="A/Renamed", stargazers_count=6)
            second = edition(days[1], [a, b, c])
            self.assertEqual([(item.get("rankChange"), item["streakDays"]) for item in second],
                             [(1, 2), (-1, 2), ("new", 1)])
            fourth = edition(days[2], [a, b])
            self.assertEqual([(item.get("rankChange"), item["streakDays"]) for item in fourth],
                             [(None, 1), (None, 1)])
            self.assertEqual(edition(days[2], [a, b]), fourth)
            (root / "v1/archive/2026-12-04/new-stars.json").write_text("corrupt")
            fifth = edition(days[3], [a, b, c])
            self.assertTrue(all("rankChange" not in item and item["streakDays"] == 1 for item in fifth))

    def test_published_weekly_uses_first_publication_not_latest_edit_or_submission(self):
        from unittest.mock import patch
        from collect import weekly_mentions, WEEKLY_API, WEEKLY_RAW

        original = "2026-12-04T00:15:07Z"
        commits = [
            {"sha": "a" * 40, "commit": {"committer": {"date": "2026-12-04T08:15:07Z"}}},
            {"sha": "b" * 40, "commit": {"committer": {"date": original}}},
        ]
        index = "- 第 422 期：[Official](docs/issue-422.md)\n- [Submission](https://github.com/ruanyf/weekly/issues/42)"
        contents = "# Official\n[Weekly](https://github.com/ruanyf/weekly) [One](https://github.com/A/One) [Again](https://github.com/A/One)"
        with patch("collect.request", side_effect=lambda url: (
            index if url.endswith("README.md") else contents
        ).encode()) as raw, patch("collect.fetch_json", return_value=commits) as api:
            mentions = weekly_mentions(self.now, None)
            self.assertTrue(api.call_args.args[0].startswith(f"{WEEKLY_API}/commits?"))
            self.assertEqual(raw.call_args.args[0], f"{WEEKLY_RAW}/{'b' * 40}/docs/issue-422.md")
        self.assertEqual(mentions, [("a/one", "https://github.com/ruanyf/weekly/blob/master/docs/issue-422.md",
                                      "Official", "https://github.com/ruanyf/weekly/blob/master/docs/issue-422.md",
                                      datetime(2026, 12, 4, 0, 15, 7, tzinfo=timezone.utc))])

    def test_weekly_is_an_independent_source_without_changing_legacy_feed(self):
        item = repo(1, "A/New", 40)
        issue = "https://github.com/ruanyf/weekly/blob/master/docs/issue-422.md"
        base = dict.fromkeys(("hacker-news", "hello-github", "linux-do", "github-repository-metadata"), "ok")
        posts = {"hacker-news": [("a/new", "https://news.ycombinator.com/item?id=1", "Original")]}
        new, legacy = build_feeds(self.now, [item], {"a/new": item}, posts, {}, {}, base)
        _, enhanced = build_feeds(self.now, [item], {"a/new": item}, {
            **posts, "ruanyf-weekly": [("a/new", issue, "Weekly"), ("a/new", issue, "Weekly")],
        }, {}, {}, {**base, "ruanyf-weekly": "ok"})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            publish(root, self.now, new, legacy, [item], enhanced=enhanced)
            legacy = json.loads((root / "v1/community.json").read_text())
            enhanced = json.loads((root / "v2/community.json").read_text())
            self.assertEqual((legacy["schemaVersion"], enhanced["schemaVersion"]), (1, 2))
            self.assertEqual(legacy["items"][0]["communitySourceCount"], 1)
            self.assertEqual(enhanced["items"][0]["communitySourceCount"], 2)
            index = json.loads((root / "v1/index.json").read_text())
            self.assertEqual(index["boards"]["community"]["days"], ["2026-12-04"])

    def test_month_finalization_uses_observed_stars_and_timestamped_posts_not_daily_top_twenty(self):
        from collect import publish_months
        late = datetime(2026, 12, 30, 2, tzinfo=timezone.utc)
        january = datetime(2027, 1, 1, 2, tzinfo=timezone.utc)
        start = self.now
        a = repo(1, "A/OldName", 50)
        b = repo(2, "A/New", 30)
        c = [repo(id, f"C/Repo{id}", 27) for id in range(10, 35)]
        early_post = start.replace(month=11, day=30)
        url = "https://news.ycombinator.com/item?id=1"
        second_url = "https://linux.do/t/topic/2"
        coverage = dict.fromkeys(("hacker-news", "linux-do", "monthly-github-search", "github-repository-metadata"), "ok")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            record_month_inputs(root, start, start, [a, b, *c], {
                "hacker-news": [("a/oldname", url, "Same article", "https://example.com/story?utm_source=hn", start),
                                ("a/new", url, "November", url, early_post)],
            }, {"a/oldname": a, "a/new": b}, coverage)
            a.update(full_name="A/Renamed", stargazers_count=55)
            record_month_inputs(root, late, late, [b, a], {
                "hacker-news": [("a/renamed", url, "Same article", "https://example.com/story", start)],
                "linux-do": [("a/renamed", second_url, "Another article", second_url, late)],
            }, {"a/renamed": a}, {**coverage, "hacker-news": "unavailable"})
            a["stargazers_count"] = 9999
            record_month_inputs(root, january, january, [a], {}, {}, coverage)
            publish_months(root, january)
            new = json.loads((root / "v1/monthly/2026-12/new-stars.json").read_text())
            hot = json.loads((root / "v1/monthly/2026-12/community.json").read_text())
            self.assertEqual(new["items"][0]["stars"], 55)
            self.assertEqual(new["items"][0]["fullName"], "A/Renamed")
            self.assertEqual(len(new["items"]), 20)
            self.assertNotIn("starsGained7d", hot["items"][0])
            self.assertEqual(hot["items"][0]["stars"], 55)
            self.assertEqual(hot["items"][0]["communitySourceCount"], 2)
            self.assertEqual(len(hot["items"][0]["mentions"]), 2)
            self.assertEqual(hot["monthly"]["status"], "final")
            self.assertEqual(hot["monthly"]["coveredFrom"], "2026-12-04T02:23:00Z")
            self.assertEqual(hot["monthly"]["asOf"], "2026-12-30T02:00:00Z")
            self.assertEqual(hot["monthly"]["observedDays"], 2)
            self.assertEqual(hot["monthly"]["sourceDays"]["hacker-news"], 1)
            self.assertEqual(new["window"]["end"], "2027-01-01T00:00:00Z")
            current = json.loads((root / "v1/monthly/2027-01/new-stars.json").read_text())
            self.assertEqual(current["items"], [])
            self.assertEqual(current["monthly"]["status"], "collecting")
            publish_index(root / "v1")
            index = json.loads((root / "v1/index.json").read_text())
            self.assertEqual(index["boards"]["new-stars"]["months"], ["2026-12", "2027-01"])


if __name__ == "__main__":
    unittest.main()
