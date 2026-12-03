import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openreview_downloader.cli import (
    auth_main,
    clear_saved_credentials,
    collect_selected,
    compile_regexes,
    download_heading,
    download_papers,
    paper_line,
    rate_limit_wait_seconds,
    filter_selected,
    load_saved_credentials,
    parse_decisions,
    paper_path,
    print_selected,
    resolve_credentials,
    sanitize_title,
    save_credentials,
    split_existing,
)


class CliSelectionTests(unittest.TestCase):
    def note(self, **overrides):
        defaults = {
            "id": "note-1",
            "number": 1,
            "content": {
                "venueid": {"value": "Test.cc/2026/Conference"},
                "venue": {"value": "Test 2026 poster"},
                "title": {"value": "Diffusion for Proteins"},
                "authors": {"value": ["Ada Lovelace", "Grace Hopper"]},
                "abstract": {
                    "value": "A graph diffusion method for protein design."
                },
                "pdf": {"value": "/pdf"},
            },
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def args(self, **overrides):
        defaults = {
            "venue_id": "Test.cc/2026/Conference",
            "decisions": ["accepted"],
            "search_terms": [],
            "regexes": [],
            "case_sensitive": False,
            "head": None,
            "format": "text",
            "list": True,
            "with_abstract": False,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_all_decision_expands_to_accepted_and_rejected(self):
        self.assertEqual(
            parse_decisions("oral,all,accepted"),
            ["oral", "accepted", "rejected"],
        )

    def test_search_and_regex_filter_selection(self):
        notes = [
            self.note(),
            self.note(
                id="note-2",
                number=2,
                content={
                    "venueid": {"value": "Test.cc/2026/Conference"},
                    "title": {"value": "Transformers Everywhere"},
                    "authors": {"value": ["Katherine Johnson"]},
                    "abstract": {"value": "Attention models."},
                    "pdf": {"value": "/pdf"},
                },
            ),
        ]
        selected = collect_selected(
            notes,
            [],
            "Test.cc/2026/Conference",
            ["accepted"],
            Path("/tmp/out"),
        )
        args = self.args(
            search_terms=["diffusion"],
            regexes=compile_regexes(["protein(s)?"], False),
        )

        filtered = filter_selected(selected, args)

        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0][0].id, "note-1")
        self.assertGreaterEqual(filtered[0][3]["hit_count"], 2)

    def test_split_existing_respects_skip_existing(self):
        note = self.note()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "accepted" / "paper.pdf"
            path.parent.mkdir()
            path.write_bytes(b"%PDF")
            selected = [(note, "accepted", path, None)]

            to_download, existing = split_existing(selected, True)

        self.assertEqual(to_download, [])
        self.assertEqual(existing, 1)

    def test_jsonl_output_starts_with_summary(self):
        note = self.note()
        selected = [(note, "accepted", Path("/tmp/out/accepted/paper.pdf"), None)]
        args = self.args(format="jsonl", head=1)
        output = io.StringIO()

        with redirect_stdout(output):
            print_selected(selected, total_before_head=10, args=args)

        first_line = output.getvalue().splitlines()[0]
        summary = json.loads(first_line)
        self.assertEqual(summary["type"], "summary")
        self.assertEqual(summary["matched_papers"], 10)
        self.assertEqual(summary["shown_papers"], 1)

    def test_sanitize_title_defaults_to_five_words(self):
        title = "Foundations of Equivariant Deep Learning Unifying Graph and Sheaf Neural Networks"
        self.assertEqual(
            sanitize_title(title), "Foundations_of_Equivariant_Deep_Learning"
        )

    def test_sanitize_title_respects_custom_max_words(self):
        title = "Foundations of Equivariant Deep Learning Unifying Graph"
        self.assertEqual(sanitize_title(title, max_words=2), "Foundations_of")

    def test_paper_path_truncates_title_to_max_filename_words(self):
        note = self.note(
            content={
                **self.note().content,
                "title": {"value": "One Two Three Four Five Six Seven"},
            }
        )
        path = paper_path(note, "accepted", Path("/tmp/out"), max_filename_words=3)
        self.assertEqual(path.name, "00001_One_Two_Three.pdf")


class CliAuthTests(unittest.TestCase):
    def test_environment_credentials_take_precedence(self):
        env = {
            "OPENREVIEW_USERNAME": "env@example.com",
            "OPENREVIEW_PASSWORD": "env-password",
        }

        with patch.dict(os.environ, env, clear=False):
            username, password, source = resolve_credentials(allow_prompt=False)

        self.assertEqual(username, "env@example.com")
        self.assertEqual(password, "env-password")
        self.assertEqual(source, "environment")

    def test_credentials_prompt_when_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            auth_file = Path(tmp_dir) / "auth.json"
            fake_stdin = SimpleNamespace(
                isatty=lambda: True,
                readline=lambda: "prompt@example.com\n",
            )
            with patch.dict(
                os.environ,
                {
                    "ORDL_AUTH_FILE": str(auth_file),
                    "OPENREVIEW_USERNAME": "",
                    "OPENREVIEW_PASSWORD": "",
                },
            ):
                with patch("sys.stdin", fake_stdin):
                    with patch("sys.stderr", io.StringIO()):
                        with patch(
                            "getpass.getpass",
                            return_value="prompt-password",
                        ):
                            username, password, source = resolve_credentials()

        self.assertEqual(username, "prompt@example.com")
        self.assertEqual(password, "prompt-password")
        self.assertEqual(source, "prompt")

    def test_saved_credentials_round_trip_without_keyring(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            auth_file = Path(tmp_dir) / "auth.json"
            with patch.dict(os.environ, {"ORDL_AUTH_FILE": str(auth_file)}):
                with patch("openreview_downloader.cli.load_keyring", return_value=None):
                    storage = save_credentials("saved@example.com", "secret")
                    username, password, source = load_saved_credentials()
                    removed = clear_saved_credentials()

        self.assertEqual(storage, "file")
        self.assertEqual(username, "saved@example.com")
        self.assertEqual(password, "secret")
        self.assertEqual(source, "file")
        self.assertTrue(removed)
        self.assertFalse(auth_file.exists())

    def test_auth_status_reports_saved_credentials(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            auth_file = Path(tmp_dir) / "auth.json"
            output = io.StringIO()
            with patch.dict(os.environ, {"ORDL_AUTH_FILE": str(auth_file)}):
                with patch("openreview_downloader.cli.load_keyring", return_value=None):
                    save_credentials("saved@example.com", "secret")
                    with redirect_stdout(output):
                        auth_main(["status"])

        text = output.getvalue()
        self.assertIn("OpenReview credentials: file", text)
        self.assertIn("Username: saved@example.com", text)


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None, body=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self._body = body
        self.text = json.dumps(body) if body is not None else content.decode("latin-1")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requested_ids = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.requested_ids.append(params["id"])
        return self.responses.pop(0)


QUOTA_HEADERS = {
    "ratelimit-limit": "2",
    "ratelimit-remaining": "1",
    "ratelimit-policy": "2;w=3600",
}


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.client = SimpleNamespace(baseurl="https://api.example", headers={})
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def item(self, note_id):
        note = SimpleNamespace(id=note_id, content={"pdf": {"value": "/pdf"}})
        return (note, "accepted", Path(self.tmp.name) / f"{note_id}.pdf", None)

    def rate_limited(self):
        return FakeResponse(
            429,
            headers={"retry-after": "3", **QUOTA_HEADERS, "ratelimit-remaining": "0"},
            body={"name": "RateLimitError", "status": 429},
        )

    def test_waits_for_quota_reset_and_retries_same_paper(self):
        session = FakeSession(
            [
                FakeResponse(200, b"%PDF-1\n%%EOF\n", headers=QUOTA_HEADERS),
                self.rate_limited(),
                FakeResponse(200, b"%PDF-2\n%%EOF\n", headers=QUOTA_HEADERS),
            ]
        )
        sleeps = []
        items = [self.item("a"), self.item("b")]
        with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
            saved = download_papers(
                self.client, items, session=session, sleep=sleeps.append
            )

        self.assertEqual(saved, 2)
        self.assertEqual(session.requested_ids, ["a", "b", "b"])
        self.assertEqual(len(sleeps), 3 + 5 + 1)
        self.assertEqual(items[1][2].read_bytes(), b"%PDF-2\n%%EOF\n")

    def test_exit_mode_stops_with_resume_hint(self):
        session = FakeSession([self.rate_limited()])
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                download_papers(
                    self.client, [self.item("a")], session=session, on_rate_limit="exit"
                )
        self.assertIn("re-run the same command", str(ctx.exception.code))

    def test_challenge_error_aborts_instead_of_failing_every_paper(self):
        session = FakeSession(
            [FakeResponse(403, body={"name": "ChallengeRequiredError", "status": 403})]
        )
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                download_papers(
                    self.client, [self.item("a"), self.item("b")], session=session
                )
        self.assertIn("ordl auth", str(ctx.exception.code))
        self.assertEqual(session.requested_ids, ["a"])

    def test_prints_one_line_per_saved_pdf(self):
        session = FakeSession(
            [
                FakeResponse(200, b"%PDF-1\n%%EOF\n", headers=QUOTA_HEADERS),
                FakeResponse(200, b"%PDF-2\n%%EOF\n", headers=QUOTA_HEADERS),
            ]
        )
        output = io.StringIO()
        with redirect_stdout(output), patch("sys.stderr", io.StringIO()):
            download_papers(
                self.client, [self.item("a"), self.item("b")], session=session
            )
        self.assertEqual(output.getvalue().splitlines(), ["[accepted] a.pdf", "[accepted] b.pdf"])

    def test_wait_seconds_falls_back_to_reset_time(self):
        response = FakeResponse(
            429, body={"details": {"resetTime": "2026-08-31T08:59:25.212Z"}}
        )
        from datetime import datetime, timezone

        now = datetime(2026, 8, 31, 7, 59, 25, tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(rate_limit_wait_seconds(response, now=now), 3600.212, 2)



class OutputFormatTests(unittest.TestCase):
    def test_download_heading(self):
        self.assertEqual(
            download_heading(5, ["oral"], "NeurIPS.cc/2026/Conference"),
            "Downloading 5 accepted oral submissions from NeurIPS 2026",
        )
        self.assertEqual(
            download_heading(1, ["accepted", "rejected"], "ICLR.cc/2026/Conference", 3),
            "Downloading 1 accepted and rejected submission from ICLR 2026 "
            "(3 already downloaded)",
        )

    def test_paper_line_truncates_to_terminal_width(self):
        path = Path("downloads/neurips2026/oral/35260_PhaseLoRA_Control-Regime.pdf")
        self.assertEqual(
            paper_line("oral", path), "[oral] 35260_PhaseLoRA_Control-Regime.pdf"
        )
        line = paper_line("oral", path, width=30)
        self.assertEqual(len(line), 30)
        self.assertTrue(line.endswith("\u2026.pdf"))


if __name__ == "__main__":
    unittest.main()
