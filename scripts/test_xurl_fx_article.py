"""Offline regression tests for FxTwitter Article rendering and stored evidence."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import xurl_fx as fx


def atomic(key):
    return {"type": "atomic", "text": " ", "entityRanges": [{"key": key}]}


def entity(key, kind, text=None):
    return {"key": key, "value": {"type": kind, "data": {"markdown": text}}}


def article(blocks, entities):
    return {"id": "72", "title": "Test", "content": {"blocks": blocks, "entityMap": entities}}


class ArticleTest(unittest.TestCase):
    def test_markdown_in_block_order(self):
        code = "```python\nif True:\n    print('hi')\n```"
        shell = "```shell\necho ok\n```"
        data = article([{"text": "Intro"}, atomic(7), atomic("9"), {"text": "End"}],
                       [entity("9", "MARKDOWN", shell), entity("7", "MARKDOWN", code)])
        self.assertEqual(fx._article_text(data, "72"), ("Test", f"Intro\n\n{code}\n\n{shell}\n\nEnd", []))
        self.assertEqual(fx._article_text(article([atomic(7)], data["content"]["entityMap"]), "72")[1], code)

    def test_non_text_and_ambiguous_keys(self):
        data = article([{"text": "Intro"}, atomic(0), atomic(1), atomic(2), atomic(None),
                        atomic(True), atomic(8), atomic(9), atomic(10)],
                       [entity("0", "MEDIA"), entity("1", "TWEET"), entity("2", "DIVIDER"),
                        entity("None", "MARKDOWN", "wrong"), entity("True", "MARKDOWN", "wrong"),
                        entity("8", "MARKDOWN", "wrong"), entity(8, "MARKDOWN", "wrong"),
                        entity("9", "MARKDOWN", "")])
        _, text, issues = fx._article_text(data, "72")
        self.assertEqual(text, "Intro\n\n[MEDIA]\n\n[TWEET]\n\n---" + "\n\n[UNAVAILABLE]" * 5)
        self.assertEqual(issues, ["article_entity_unavailable", "article_non_text"])

    def test_missing_truncated_or_oversized(self):
        for data in (article([atomic(1)], [entity("1", "MEDIA")]),
                     article([atomic(1)], []), article([{"text": 12}], []),
                     dict(article([{"text": "Preview"}, atomic(1)], []), preview_text="Preview")):
            with self.assertRaises(ValueError):
                fx._article_text(data, "72")
        data = article([atomic(0)] * 10, [entity("0", "MARKDOWN", "中文")])
        with patch.object(fx, "_MAX_RESPONSE", 48), self.assertRaisesRegex(ValueError, "too_large"):
            fx._article_text(data, "72")
        data["content"]["truncated"] = True
        with self.assertRaises(ValueError):
            fx._article_text(data, "72")

    def test_new_and_legacy_cache(self):
        user = dict(id="12", screen_name="Alice", name="Alice", protected=False)
        url = "https://x.com/i/article/72"
        raw = dict(text=url, facets=[dict(type="url", original=url, replacement=url)])
        data = article([{"text": "Intro"}, atomic(3)], [entity("3", "MARKDOWN", "code")])
        row = dict(id="41", type="status", provider="twitter", author=user, raw_text=raw,
                   created_at="Thu, 01 Jan 1970 00:00:01 +0000", created_timestamp=1,
                   is_note_tweet=False, article=data)
        doc = dict(code=200, author=user, status=row)
        tweet = fx.post(doc, "41")
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "articles/41.json"
            returned = fx.save_article(tmp, tweet, doc)
            saved = json.loads(file.read_bytes())
            self.assertEqual(returned, saved)
            self.assertEqual(saved["text"], "Intro\n\ncode")
            self.assertFalse(saved["partial"])
            self.assertEqual(fx.read_article(tmp, tweet), saved)
            for bad in (dict(saved, text="Intro\n\n "), dict(saved, issues=["edited"]),
                        dict(saved, partial=True), dict(saved, author_id="99")):
                file.write_text(json.dumps(bad))
                self.assertIsNone(fx.read_article(tmp, tweet))
            legacy = {k: v for k, v in saved.items() if k not in ("partial", "issues", "text_version")}
            legacy["text"] = "Intro\n\n "
            file.write_text(json.dumps(legacy))
            before = file.read_bytes()
            self.assertEqual(fx.read_article(tmp, tweet), saved)
            self.assertEqual(file.read_bytes(), before)
            file.write_text(json.dumps(dict(legacy, text="edited")))
            self.assertIsNone(fx.read_article(tmp, tweet))

    def test_fetch_many_passes_env_and_noproxy_to_curl(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text('{"code":200,"user":{"id":"1"}}', encoding="utf-8")
            return type("P", (), {"returncode": 0, "stdout": b"200"})()

        custom_env = {"HTTPS_PROXY": "socks5h://127.0.0.1:1082"}
        with patch.object(fx.subprocess, "run", side_effect=fake_run):
            docs, errors = fx.fetch_many("profile", ["1"], seconds=5, env=custom_env, noproxy="")
        self.assertEqual(errors, {})
        self.assertIn("1", docs)
        self.assertEqual(captured["env"], custom_env)
        idx = captured["cmd"].index("--noproxy")
        self.assertEqual(captured["cmd"][idx + 1], "")


if __name__ == "__main__":
    unittest.main()
