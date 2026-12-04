import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from collect import HelloIssueLinks, build_feeds, github_repo_names, publish, record_month_inputs, rss_mentions, star_gain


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


if __name__ == "__main__":
    unittest.main()
