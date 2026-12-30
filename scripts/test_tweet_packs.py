"""Offline regression checks for the unified daily view."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tweet_packs as t

DAY = "2026-12-31"
START = t.datetime(2026, 12, 30, 6, 15, tzinfo=t.BJ)
ID = (int(START.timestamp() * 1000) - 1288834974657) << 22


def post(i):
    return dict(id=str(ID+i), username="example", kind="post", text="示例😀\n" * 100,
                text_status="visible")


def payload(rows):
    return dict(profile="crypto", report_date=DAY, list_id="123", tweets=rows,
                coverage=dict(window_total_seen=len(rows), stop="boundary", gaps="test"))


class PackTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name).resolve()
        self.args = self.root, "crypto", DAY
        self.path = t.target(*self.args)
        self.api = self.root / "crypto-daily-xurl" / DAY
        self.api.mkdir(parents=True)

    def submit(self, rows):
        return t.ingest(*self.args, "123", payload(rows))

    def api_snapshot(self, rows):
        data = json.dumps(rows).encode()
        (self.api / "tweets.json").write_bytes(data)
        manifest = dict(profile="crypto", report_date=DAY, merged_unique_tweets=len(rows),
                        tweets_file="tweets.json", tweets_sha256=hashlib.sha256(data).hexdigest(),
                        run_status="complete", window_start_bj=START.isoformat(),
                        cutoff_bj=(START + t.timedelta(days=1)).isoformat())
        (self.api / "manifest.json").write_text(json.dumps(manifest))

    def test_full_window(self):
        rows = [post(i) for i in range(600)]
        rows[0].update(text=None, text_status="media_only")
        rows[1].update(text=None, text_status="unavailable", username=None)
        rows[2].update(text="链上" * 12000, text_status="truncated")
        self.submit(rows)
        pack = t.read(self.path, "tweet-pack-v1", "crypto", DAY)
        self.assertEqual([r["text"] for r in reversed(pack["tweets"])], [r["text"] for r in rows])
        self.assertEqual(pack["count"], 600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            self.submit([post(1)])

    def test_anonymous_permalink(self):
        self.submit([dict(post(0), username="i")])
        self.assertIsNone(t.refresh(*self.args)["tweets"][0]["username"])
        url = f"https://x.com/example/status/{ID}"
        self.api_snapshot([dict(post(0), url=url)])
        row = t.refresh(*self.args)["tweets"][0]
        self.assertEqual((row["username"], row["url"]), ("example", url))

    def test_guardrails(self):
        for rows in ([], [post(-1)], [post(86400000 << 22)], [post(0)]*2,
                     [dict(post(1), text=None)], [dict(post(1), id=123)]):
            with self.subTest(size=len(rows)), self.assertRaises((ValueError, TypeError)):
                self.submit(rows)
        for bad in (dict(list_id="4"), dict(profile="ai"), dict(report_date="2027-01-01"),
                    dict(coverage=dict(stop="timeout", gaps="oops", window_total_seen=3))):
            with self.assertRaises(ValueError):
                t.ingest(*self.args, "123", {**payload([post(1)]), **bad})
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            t.refresh(self.root, "crypto", "2026-12-30")

    def test_refresh_and_rotation(self):
        self.submit([dict(post(1), text_status="truncated"), post(2)])
        self.api_snapshot([dict(id=str(ID+1), text="完整"), post(3)])
        article = self.api / "articles" / f"{ID+1}.json"
        article.parent.mkdir()
        article.write_text(json.dumps(dict(post_id=str(ID+1), text="long", partial=True)))
        with ThreadPoolExecutor(max_workers=3) as pool:
            packs = list(pool.map(lambda _: t.refresh(*self.args), range(3)))
        self.assertEqual(packs[0], packs[-1])
        pack = packs[0]
        self.assertEqual(pack["count"], 3)
        r = pack["tweets"][-1]
        self.assertEqual(r["text"], "完整")
        self.assertEqual(r["sources"], ["sidebar", "xurl"])
        self.assertTrue(r["article"]["partial"])
        before = self.path.read_bytes()
        (self.api / "tweets.json").write_text("[]")
        t.refresh(*self.args)
        self.assertEqual(self.path.read_bytes(), before)
        (self.api / "manifest.json").unlink()
        t.refresh(*self.args)
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(before.replace(b"example", b"fake"))
        with self.assertRaises(ValueError):
            t.refresh(*self.args)

    def test_malformed_or_shadow_source(self):
        for name in ("grok", "grok_partial"):
            p = self.root / "bad.json"
            p.write_text('{"environment":"shadow","bundle_version":3}')
            with self.assertRaises(ValueError):
                t.source(p, name, "crypto", DAY)
        self.api_snapshot([post(1)])
        p = self.api / "manifest.json"
        m = json.loads(p.read_bytes())
        for bad in (dict(profile="ai"), dict(tweets_file="../escape.json"),
                    dict(report_date="2027-01-01"), dict(run_id="v2_fake")):
            p.write_text(json.dumps({**m, **bad}))
            with self.assertRaises(ValueError):
                t.refresh(*self.args)

    def test_cli_hook(self):
        import xurl_daily as x
        profile = dict(name="crypto", work_root=self.api.parent)
        now = START + t.timedelta(days=1)
        with patch.object(t, "ROOT", self.root), patch.object(x, "DATA_ROOT", self.root), \
                patch.object(t, "refresh") as call:
            for cmd in ("fetch", "merge", "fetch-articles", "collect"):
                args = argparse.Namespace(cmd=cmd, date=DAY, cutoff=None)
                x._refresh_tweet_pack(profile, args, now)
                call.assert_called_once_with(*self.args)
                call.reset_mock()
            for key in ("out_dir", "offline_only", "dry_run", "profile_file", "data_root"):
                x._refresh_tweet_pack(profile, argparse.Namespace(cmd="fetch", **{key: True}), now)
            x._refresh_tweet_pack(profile, args, START)
            call.assert_not_called()
            call.side_effect = ValueError("derived layer unavailable")
            x._refresh_tweet_pack(profile, args, now)


if __name__ == "__main__":
    unittest.main()
