"""Run under system Python with the installed skill. No live Anki access."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import desktop as d


class Desktop(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(d.add, "BASE", folder))
        self.enterContext(patch.object(d.anki_exit, "STATE", folder / "daily"))
        self.enterContext(patch.object(d.daily, "guard"))
        self.enterContext(patch.object(d, "validate"))
        self.enterContext(patch.object(d, "download"))
        self.codex = self.enterContext(patch.object(d.codex_card, "generate"))
        self.start = self.enterContext(patch.object(d, "start", return_value=False))
        self.sync = self.enterContext(patch.object(d, "sync"))
        self.add = self.enterContext(patch.object(d.add, "add", return_value={"status": "added"}))
        self.check = self.enterContext(
            patch.object(d.add, "check", return_value={"status": "available", "related": []})
        )
        self.close = self.enterContext(patch.object(d.anki_exit, "finish"))
        self.q = Mock()
        self.job = {
            "id": str(uuid4()),
            "payload": {"fields": {"Word": "to jump"}, "photo": {"url": "u"}},
        }
        self.q.claim.side_effect = [self.job, None]

    def test_empty(self):
        self.q.claim.side_effect = [None]
        d.run(self.q)
        self.start.assert_not_called()
        self.codex.assert_not_called()

    def test_draft_duplicate_costs_nothing(self):
        self.job["payload"] = {"draft": {"Word": "to jump", "Russian": ""}}
        self.check.return_value = {"status": "duplicate"}
        d.run(self.q)
        self.codex.assert_not_called()
        self.q.complete.assert_called_once_with(self.job, "duplicate")

    def test_draft_created_once(self):
        prepared = self.job["payload"]
        draft = {"Word": "to jump", "Russian": "прыгать"}
        self.job["payload"] = {"draft": draft}
        self.q.prepare.return_value = {**prepared, "fields": draft}
        d.run(self.q)
        self.codex.assert_called_once_with(draft)
        self.add.assert_called_once()
        self.q.complete.assert_called_once_with(self.job, "added")

    def test_photo_retry_reuses_generated_card(self):
        self.q.prepare.return_value = self.job["payload"]
        self.job["payload"] = {
            "draft": {"Word": "to jump", "Russian": ""},
            "generated": {"Word": "to jump"},
        }
        d.run(self.q)
        self.codex.assert_not_called()
        self.add.assert_called_once()

    def test_no_api_fallback(self):
        import subprocess

        with patch.object(subprocess, "run", return_value=Mock(stdout="API key", stderr="")) as run:
            with self.assertRaises(d.codex_card.GenerationError):
                real_generate({"Word": "jump", "Russian": ""})
            self.assertEqual(run.call_count, 1)
            self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])
            self.assertNotIn("ANKI_WORKER_TOKEN", run.call_args.kwargs["env"])

    def test_daily_still_active(self):
        d.anki_exit.STATE.touch()
        d.run(self.q)
        self.q.claim.assert_not_called()

    def test_already_running(self):
        d.run(self.q)
        self.sync.assert_called_once()
        self.q.complete.assert_called_once_with(self.job, "added")
        self.close.assert_not_called()

    def test_duplicate(self):
        self.check.return_value["related"] = ["jump"]
        d.run(self.q)
        self.add.assert_not_called()
        self.q.complete.assert_called_once_with(self.job, "duplicate")

    def test_initial_sync_failed(self):
        self.start.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            d.run(self.q)
        self.add.assert_not_called()
        self.close.assert_not_called()

    def test_sync_failure_recovery(self):
        self.sync.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            d.run(self.q)
        self.q.complete.assert_called_once_with(self.job, "retry")
        self.q.claim.side_effect = [self.job, None]
        self.sync.side_effect = None
        self.check.return_value = {"status": "duplicate"}
        d.run(self.q)
        self.add.assert_called_once()
        self.q.complete.assert_called_with(self.job, "added")

    def test_isolated_photo_failure(self):
        second = dict(self.job, id=str(uuid4()))
        self.q.claim.side_effect = [self.job, second, None]
        d.download.side_effect = [d.PhotoUnavailable(), None]
        d.run(self.q)
        self.q.complete.assert_any_call(self.job, "retry")
        self.q.complete.assert_any_call(second, "added")
        self.sync.assert_called_once()

    def test_safe_close_after_sync(self):
        def launch():
            d.anki_exit.STATE.touch()
            return True

        self.start.side_effect = launch
        d.run(self.q)
        self.sync.assert_called_once()
        self.close.assert_called_once()

    def test_bad_host(self):
        with self.assertRaises(ValueError):
            real_download("https://images.unsplash.com@other.example/x", None)


real_download = d.download
real_generate = d.codex_card.generate
if __name__ == "__main__":
    unittest.main()
