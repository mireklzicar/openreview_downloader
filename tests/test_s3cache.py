import argparse
import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openreview_downloader import cli, s3cache
from openreview_downloader.cli import LazyClient, download_papers, fetch_notes
from openreview_downloader.s3cache import (
    CacheConfigError,
    S3Cache,
    S3CacheConfig,
    config_from_sources,
    open_cache,
    parse_duration,
    principal_scope,
)

VENUE = "Test.cc/2026/Conference"


def pdf_bytes(label: str = "1") -> bytes:
    return f"%PDF-1.7\n% paper {label}\n1 0 obj << >> endobj\n%%EOF\n".encode()


class FakeClientError(Exception):
    """Mimics botocore.exceptions.ClientError's ``response`` shape."""

    def __init__(self, code: str):
        super().__init__(f"An error occurred ({code})")
        self.response = {"Error": {"Code": code}}


class NoCredentialsError(Exception):
    pass


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.gets = []
        self.puts = []
        self.get_error = None
        self.put_error = None

    def get_object(self, Bucket, Key):
        self.gets.append(Key)
        if self.get_error is not None:
            raise self.get_error
        if (Bucket, Key) not in self.objects:
            raise FakeClientError("NoSuchKey")
        body, metadata = self.objects[(Bucket, Key)]
        return {"Body": io.BytesIO(body), "Metadata": dict(metadata)}

    def put_object(self, Bucket, Key, Body, Metadata=None, **_extra):
        self.puts.append(Key)
        if self.put_error is not None:
            raise self.put_error
        self.objects[(Bucket, Key)] = (bytes(Body), dict(Metadata or {}))


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.text = content.decode("latin-1")

    def json(self):
        return json.loads(self.text)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requested_ids = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.requested_ids.append(params["id"])
        return self.responses.pop(0)


def make_note(note_id="abc123", pdf_ref="/pdf/aaaa.pdf", public=True, number=1):
    content = {
        "venueid": {"value": VENUE},
        "venue": {"value": "Test 2026 oral"},
        "title": {"value": f"Paper {note_id}"},
    }
    if pdf_ref:
        content["pdf"] = {"value": pdf_ref}
    return SimpleNamespace(
        id=note_id,
        number=number,
        content=content,
        readers=["everyone"] if public else ["Test.cc/2026/Conference", "~Ada1"],
    )


def make_cache(fake=None, ttl=3600, warnings=None, clock=None):
    config = S3CacheConfig(bucket="bucket", prefix="team/ordl", metadata_ttl=ttl)
    kwargs = {"warn": (warnings.append if warnings is not None else lambda _m: None)}
    if clock is not None:
        kwargs["clock"] = clock
    return S3Cache(config, fake or FakeS3(), **kwargs)


def quiet():
    """Silence stdout/stderr (tqdm bars and per-paper lines)."""
    stack = [redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())]

    class _Both:
        def __enter__(self):
            for ctx in stack:
                ctx.__enter__()

        def __exit__(self, *exc):
            for ctx in reversed(stack):
                ctx.__exit__(*exc)

    return _Both()


class HermeticHome:
    """Point Path.home() at an empty temp dir so no real cache.json is read."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patcher = patch.object(Path, "home", return_value=Path(self.home.name))
        patcher.start()
        self.addCleanup(patcher.stop)


class ConfigTests(HermeticHome, unittest.TestCase):
    def args(self, **overrides):
        defaults = dict(
            no_s3_cache=False,
            s3_cache_bucket=None,
            s3_cache_prefix=None,
            s3_cache_endpoint_url=None,
            s3_cache_region=None,
            s3_cache_profile=None,
            metadata_ttl=None,
        )
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_disabled_without_bucket(self):
        self.assertIsNone(config_from_sources(self.args(), {}))

    def test_environment_configuration(self):
        env = {
            "ORDL_S3_CACHE_BUCKET": "papers",
            "ORDL_S3_CACHE_PREFIX": "/shared/ordl/",
            "ORDL_S3_CACHE_ENDPOINT_URL": "https://fsn1.your-objectstorage.com",
            "ORDL_S3_CACHE_REGION": "fsn1",
            "ORDL_S3_CACHE_METADATA_TTL": "2h",
        }
        config = config_from_sources(self.args(), env)
        self.assertEqual(config.bucket, "papers")
        self.assertEqual(config.prefix, "shared/ordl")
        self.assertEqual(config.endpoint_url, "https://fsn1.your-objectstorage.com")
        self.assertEqual(config.region, "fsn1")
        self.assertEqual(config.metadata_ttl, 7200)
        self.assertEqual(config.location, "s3://papers/shared/ordl/")

    def test_flags_override_environment_and_defaults_apply(self):
        env = {"ORDL_S3_CACHE_BUCKET": "env-bucket", "ORDL_S3_CACHE_REGION": "eu"}
        config = config_from_sources(
            self.args(s3_cache_bucket="flag-bucket", s3_cache_region="us-east-1"), env
        )
        self.assertEqual(config.bucket, "flag-bucket")
        self.assertEqual(config.region, "us-east-1")
        self.assertEqual(config.prefix, s3cache.DEFAULT_PREFIX)
        self.assertEqual(config.metadata_ttl, s3cache.DEFAULT_METADATA_TTL)

    def test_no_s3_cache_flag_wins(self):
        env = {"ORDL_S3_CACHE_BUCKET": "papers"}
        self.assertIsNone(config_from_sources(self.args(no_s3_cache=True), env))

    def test_rejects_bucket_urls_and_partial_keys(self):
        with self.assertRaises(CacheConfigError):
            config_from_sources(self.args(s3_cache_bucket="s3://papers/x"), {})
        with self.assertRaises(CacheConfigError):
            config_from_sources(
                self.args(s3_cache_bucket="papers"),
                {"ORDL_S3_CACHE_ACCESS_KEY_ID": "AKIDONLY"},
            )

    def test_credentials_are_not_in_repr(self):
        env = {
            "ORDL_S3_CACHE_BUCKET": "papers",
            "ORDL_S3_CACHE_ACCESS_KEY_ID": "AKIDEXAMPLE",
            "ORDL_S3_CACHE_SECRET_ACCESS_KEY": "super-secret-value",
        }
        config = config_from_sources(self.args(), env)
        self.assertEqual(config.secret_access_key, "super-secret-value")
        self.assertNotIn("super-secret-value", repr(config))
        self.assertNotIn("AKIDEXAMPLE", repr(config))

    def test_parse_duration(self):
        self.assertEqual(parse_duration("0"), 0)
        self.assertEqual(parse_duration("90"), 90)
        self.assertEqual(parse_duration("30m"), 1800)
        self.assertEqual(parse_duration("1d"), 86400)
        with self.assertRaises(CacheConfigError):
            parse_duration("soon")

    def test_cli_rejects_invalid_ttl(self):
        with patch("sys.argv", ["ordl", "oral", "--s3-cache-bucket", "b", "--metadata-ttl", "x"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parse_args()

    def test_missing_boto3_falls_back_without_cache(self):
        warnings = []

        def factory(_config):
            raise ImportError("No module named boto3")

        cache = open_cache(S3CacheConfig(bucket="b"), warn=warnings.append, client_factory=factory)
        self.assertIsNone(cache)
        self.assertIn("openreview_downloader[s3]", warnings[0])


class CacheFileTests(HermeticHome, unittest.TestCase):
    FULL = {
        "bucket": "file-bucket",
        "prefix": "file/prefix",
        "endpoint_url": "https://fsn1.your-objectstorage.com",
        "region": "fsn1",
        "profile": "hetzner",
        "metadata_ttl": "2h",
    }

    def args(self, **overrides):
        return ConfigTests.args(self, **overrides)

    def write(self, data, path=None):
        path = path or Path(self.home.name) / ".config" / "openreview_downloader" / "cache.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def test_missing_file_keeps_cache_off(self):
        self.assertIsNone(config_from_sources(self.args(), {}))

    def test_default_file_enables_cache_without_env(self):
        self.write(self.FULL)
        config = config_from_sources(self.args(), {})
        self.assertEqual(
            (config.bucket, config.prefix, config.endpoint_url, config.region,
             config.profile, config.metadata_ttl),
            ("file-bucket", "file/prefix", "https://fsn1.your-objectstorage.com",
             "fsn1", "hetzner", 7200),
        )
        self.assertIsNone(config.access_key_id)

    def test_xdg_config_home_and_ordl_cache_file(self):
        xdg = Path(self.home.name) / "xdg"
        self.write({"bucket": "xdg-bucket"}, xdg / "openreview_downloader" / "cache.json")
        self.assertEqual(config_from_sources(self.args(), {"XDG_CONFIG_HOME": str(xdg)}).bucket, "xdg-bucket")
        explicit = self.write({"bucket": "explicit"}, Path(self.home.name) / "elsewhere.json")
        env = {"XDG_CONFIG_HOME": str(xdg), "ORDL_CACHE_FILE": str(explicit)}
        self.assertEqual(config_from_sources(self.args(), env).bucket, "explicit")

    def test_cli_beats_env_beats_file(self):
        self.write(self.FULL)
        env = {"ORDL_S3_CACHE_REGION": "env-region", "ORDL_S3_CACHE_PREFIX": "env/prefix"}
        config = config_from_sources(self.args(s3_cache_prefix="cli/prefix"), env)
        self.assertEqual(config.prefix, "cli/prefix")
        self.assertEqual(config.region, "env-region")
        self.assertEqual(config.profile, "hetzner")
        self.assertEqual(config.metadata_ttl, 7200)

    def test_different_bucket_drops_bucket_bound_file_settings(self):
        self.write(self.FULL)
        notices = []
        config = config_from_sources(self.args(), {"ORDL_S3_CACHE_BUCKET": "aws-bucket"}, notices)
        self.assertEqual(config.bucket, "aws-bucket")
        self.assertIsNone(config.endpoint_url)
        self.assertIsNone(config.profile)
        self.assertIsNone(config.region)
        self.assertEqual(config.prefix, s3cache.DEFAULT_PREFIX)
        self.assertEqual(config.metadata_ttl, 7200)  # not bucket-specific
        self.assertEqual(len(notices), 1)
        self.assertIn("endpoint_url", notices[0])
        # Explicit settings for the new bucket still apply.
        config = config_from_sources(
            self.args(s3_cache_bucket="aws-bucket", s3_cache_profile="aws"), {}
        )
        self.assertEqual(config.profile, "aws")

    def test_same_bucket_from_env_keeps_file_settings(self):
        self.write(self.FULL)
        notices = []
        config = config_from_sources(self.args(), {"ORDL_S3_CACHE_BUCKET": "file-bucket"}, notices)
        self.assertEqual(config.endpoint_url, "https://fsn1.your-objectstorage.com")
        self.assertEqual(notices, [])

    def test_no_s3_cache_does_not_read_file(self):
        self.write("{ not json")
        self.assertIsNone(config_from_sources(self.args(no_s3_cache=True), {}))

    def test_malformed_files_are_rejected(self):
        cases = {
            "{ not json": "not valid JSON",
            "[]": "JSON object",
            json.dumps({"bucket": "b", "buckt": "typo"}): "unsupported keys buckt",
            json.dumps({"bucket": "b", "secret_access_key": "x"}): "Credentials never belong",
            json.dumps({"bucket": "b", "aws_access_key_id": "x"}): "Credentials never belong",
            json.dumps({"bucket": 3}): "'bucket' must be a string",
            json.dumps({"bucket": "b", "metadata_ttl": "soon"}): "metadata_ttl",
            json.dumps({"bucket": "b", "metadata_ttl": True}): "metadata_ttl",
            json.dumps({"bucket": "s3://b/x"}): "bucket name",
        }
        for text, message in cases.items():
            path = self.write(text)
            with self.assertRaises(CacheConfigError, msg=text) as ctx:
                config_from_sources(self.args(), {})
            self.assertIn(message, str(ctx.exception), text)
            if "bucket name" not in message:
                self.assertIn(str(path), str(ctx.exception))

    def test_cli_reports_malformed_file(self):
        path = self.write("{ not json")
        with patch("sys.argv", ["ordl", "oral"]), patch.dict(os.environ, {"ORDL_CACHE_FILE": str(path)}):
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                cli.parse_args()
        self.assertIn("not valid JSON", err.getvalue())


class KeyTests(unittest.TestCase):
    def test_principal_scope_is_stable_and_hides_username(self):
        scope = principal_scope("Ada@Example.com ")
        self.assertEqual(scope, principal_scope("ada@example.com"))
        self.assertTrue(scope.startswith("user-"))
        self.assertNotIn("ada", scope)
        self.assertNotEqual(scope, principal_scope("grace@example.com"))
        self.assertEqual(principal_scope(None), "anonymous")

    def test_public_pdfs_are_shared_and_private_pdfs_are_scoped(self):
        cache = make_cache()
        alice, bob = principal_scope("alice@x"), principal_scope("bob@x")
        public = make_note(public=True)
        private = make_note(public=False)

        self.assertEqual(cache.pdf_key(public, alice), cache.pdf_key(public, bob))
        self.assertTrue(cache.pdf_key(public, alice).startswith("team/ordl/v1/public/pdf/abc123/"))
        self.assertNotEqual(cache.pdf_key(private, alice), cache.pdf_key(private, bob))
        self.assertIn(f"/principals/{alice}/pdf/", cache.pdf_key(private, alice))

    def test_restricted_pdf_field_is_not_public(self):
        note = make_note(public=True)
        note.content["pdf"]["readers"] = ["Test.cc/2026/Conference/Reviewers"]
        self.assertFalse(s3cache.note_is_public(note))
        note_without_readers = SimpleNamespace(id="x", content={"pdf": {"value": "/pdf/x.pdf"}})
        self.assertFalse(s3cache.note_is_public(note_without_readers))

    def test_new_pdf_revision_changes_key(self):
        cache = make_cache()
        old = make_note(pdf_ref="/pdf/1111.pdf")
        new = make_note(pdf_ref="/pdf/2222.pdf")
        self.assertNotEqual(cache.pdf_key(old, "anonymous"), cache.pdf_key(new, "anonymous"))

    def test_metadata_is_always_principal_scoped(self):
        cache = make_cache()
        query = {"api": cli.API_BASEURL, "content": {"venueid": VENUE}}
        alice = cache.metadata_key(query, principal_scope("alice@x"))
        anon = cache.metadata_key(query, "anonymous")
        self.assertNotEqual(alice, anon)
        self.assertIn("/principals/anonymous/metadata/Test.cc_2026_Conference-", anon)


class PdfCacheTests(unittest.TestCase):
    def test_round_trip_with_checksum(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note()
        self.assertIsNone(cache.get_pdf(note, "anonymous"))
        self.assertTrue(cache.put_pdf(note, "anonymous", pdf_bytes()))
        (_bucket, key), (_body, metadata) = next(iter(fake.objects.items()))
        self.assertEqual(metadata["sha256"], hashlib.sha256(pdf_bytes()).hexdigest())
        self.assertEqual(cache.get_pdf(note, "anonymous"), pdf_bytes())
        self.assertEqual(cache.stats["pdf_hits"], 1)

    def test_refuses_to_store_invalid_pdf(self):
        fake = FakeS3()
        cache = make_cache(fake)
        self.assertFalse(cache.put_pdf(make_note(), "anonymous", b"<html>login</html>"))
        self.assertFalse(cache.put_pdf(make_note(), "anonymous", b"%PDF-1.7 truncated"))
        self.assertEqual(fake.objects, {})

    def test_ignores_corrupt_cached_objects(self):
        fake = FakeS3()
        warnings = []
        cache = make_cache(fake, warnings=warnings)
        note = make_note()
        key = cache.pdf_key(note, "anonymous")
        fake.objects[("bucket", key)] = (b"<html>oops</html>", {})
        self.assertIsNone(cache.get_pdf(note, "anonymous"))
        fake.objects[("bucket", key)] = (pdf_bytes("x"), {"sha256": "0" * 64})
        self.assertIsNone(cache.get_pdf(note, "anonymous"))
        self.assertEqual(cache.stats["pdf_invalid"], 2)
        self.assertTrue(any("checksum mismatch" in w for w in warnings))

    def test_repeated_errors_disable_cache(self):
        fake = FakeS3()
        fake.get_error = FakeClientError("InternalError")
        warnings = []
        cache = make_cache(fake, warnings=warnings)
        for index in range(5):
            self.assertIsNone(cache.get_pdf(make_note(f"n{index}"), "anonymous"))
        self.assertEqual(len(fake.gets), s3cache.MAX_CONSECUTIVE_FAILURES)
        self.assertFalse(cache.read_enabled)
        self.assertTrue(any("disabled" in w for w in warnings))

    def test_missing_objects_do_not_count_as_failures(self):
        fake = FakeS3()
        cache = make_cache(fake)
        for index in range(10):
            cache.get_pdf(make_note(f"n{index}"), "anonymous")
        self.assertTrue(cache.read_enabled)
        self.assertEqual(len(fake.gets), 10)

    def test_write_denied_keeps_reading(self):
        fake = FakeS3()
        fake.put_error = FakeClientError("AccessDenied")
        cache = make_cache(fake)
        self.assertFalse(cache.put_pdf(make_note("a"), "anonymous", pdf_bytes()))
        self.assertFalse(cache.write_enabled)
        self.assertTrue(cache.read_enabled)
        cache.put_pdf(make_note("b"), "anonymous", pdf_bytes())
        self.assertEqual(len(fake.puts), 1)

    def test_missing_credentials_disable_immediately(self):
        fake = FakeS3()
        fake.get_error = NoCredentialsError("Unable to locate credentials")
        cache = make_cache(fake)
        cache.get_pdf(make_note(), "anonymous")
        self.assertFalse(cache.read_enabled)
        self.assertFalse(cache.write_enabled)


class MetadataCacheTests(unittest.TestCase):
    query = {"api": cli.API_BASEURL, "content": {"venueid": VENUE}}

    def test_round_trip_within_ttl_and_expiry(self):
        now = [1_000_000.0]
        fake = FakeS3()
        cache = make_cache(fake, ttl=600, clock=lambda: now[0])
        note = make_note()
        note.mdate = 123
        cache.put_metadata(self.query, "anonymous", [note])

        now[0] += 599
        notes, age = cache.get_metadata(self.query, "anonymous")
        self.assertEqual(age, 599)
        self.assertEqual(notes[0].id, "abc123")
        self.assertEqual(notes[0].number, 1)
        self.assertEqual(notes[0].readers, ["everyone"])
        self.assertFalse(hasattr(notes[0], "mdate"))  # not needed, not cached
        self.assertEqual(s3cache.note_pdf_ref(notes[0]), "/pdf/aaaa.pdf")

        now[0] += 2
        self.assertIsNone(cache.get_metadata(self.query, "anonymous"))

    def test_zero_ttl_never_reads_but_still_writes(self):
        fake = FakeS3()
        cache = make_cache(fake, ttl=0)
        cache.put_metadata(self.query, "anonymous", [make_note()])
        self.assertIsNone(cache.get_metadata(self.query, "anonymous"))
        self.assertIsNone(cache.get_stale_metadata(self.query, "anonymous"))
        self.assertEqual(fake.gets, [])
        # The principal entry plus the world-readable snapshot.
        self.assertEqual(len(fake.puts), 2)
        self.assertIn(cache.public_metadata_key(self.query), fake.puts)

    def test_other_principal_and_corrupt_entries_miss(self):
        fake = FakeS3()
        warnings = []
        cache = make_cache(fake, warnings=warnings)
        cache.put_metadata(self.query, principal_scope("alice@x"), [make_note()])
        self.assertIsNone(cache.get_metadata(self.query, principal_scope("bob@x")))
        # Without a sign-in, the world-readable snapshot Alice published is used.
        notes, _age = cache.get_metadata(self.query, "anonymous")
        self.assertEqual([n.id for n in notes], ["abc123"])
        del fake.objects[("bucket", cache.public_metadata_key(self.query))]

        key = cache.metadata_key(self.query, "anonymous")
        fake.objects[("bucket", key)] = (b"not gzip", {})
        self.assertIsNone(cache.get_metadata(self.query, "anonymous"))
        bad = {"format": "ordl-metadata", "version": 1, "fetched_at": 0,
               "query": {"other": True}, "notes": []}
        fake.objects[("bucket", key)] = (gzip.compress(json.dumps(bad).encode()), {})
        self.assertIsNone(cache.get_metadata(self.query, "anonymous"))
        self.assertEqual(len(warnings), 2)


class PublicSnapshotTests(unittest.TestCase):
    query = {"api": cli.API_BASEURL, "content": {"venueid": VENUE}}

    def test_snapshot_keeps_only_world_readable_notes_and_fields(self):
        fake = FakeS3()
        cache = make_cache(fake)
        public = make_note("pub")
        public.content["authors"] = {"value": ["Ada"], "readers": ["Test.cc/2026/Conference"]}
        public.content["abstract"] = {"value": "x", "nonreaders": ["~Bob1"]}
        private = make_note("priv", public=False)
        hidden = make_note("hidden")
        hidden.nonreaders = ["~Bob1"]
        cache.put_metadata(self.query, principal_scope("alice@x"), [public, private, hidden])

        notes, _age = cache.get_metadata(self.query, "anonymous")
        self.assertEqual([n.id for n in notes], ["pub"])
        self.assertNotIn("authors", notes[0].content)
        self.assertNotIn("abstract", notes[0].content)
        self.assertIn("title", notes[0].content)
        self.assertEqual(s3cache.note_pdf_ref(notes[0]), "/pdf/aaaa.pdf")
        # Alice herself still gets her full view.
        full, _age = cache.get_metadata(self.query, principal_scope("alice@x"))
        self.assertEqual([n.id for n in full], ["pub", "priv", "hidden"])
        self.assertTrue(cache.public_metadata_key(self.query).startswith("team/ordl/v1/public/metadata/"))

    def test_signed_in_runs_never_read_the_public_snapshot(self):
        cache = make_cache()
        cache.put_metadata(self.query, "anonymous", [make_note()])
        self.assertIsNone(cache.get_metadata(self.query, principal_scope("bob@x")))
        self.assertIsNone(cache.get_stale_metadata(self.query, principal_scope("bob@x")))

    def test_stale_snapshot_is_returned_regardless_of_ttl(self):
        now = [1_000_000.0]
        cache = make_cache(ttl=60, clock=lambda: now[0])
        cache.put_metadata(self.query, principal_scope("alice@x"), [make_note()])
        now[0] += 86_400
        self.assertIsNone(cache.get_metadata(self.query, "anonymous"))
        notes, age = cache.get_stale_metadata(self.query, "anonymous")
        self.assertEqual(age, 86_400)
        self.assertEqual([n.id for n in notes], ["abc123"])


class FakeOpenReview:
    baseurl = "https://api.example"
    headers = {}

    def __init__(self, notes_by_venueid):
        self.notes_by_venueid = notes_by_venueid
        self.queries = []

    def get_all_notes(self, content):
        self.queries.append(content["venueid"])
        return list(self.notes_by_venueid.get(content["venueid"], []))

    def get_note(self, note_id):
        self.queries.append(f"note:{note_id}")
        for notes in self.notes_by_venueid.values():
            for note in notes:
                if note.id == note_id:
                    return note
        raise KeyError(note_id)


class CurrentNotes:
    """Fake client whose get_note returns the note's current revision."""

    baseurl = "https://api.example"
    headers = {}

    def __init__(self):
        self.current = {}
        self.lookups = []

    def get_note(self, note_id):
        self.lookups.append(note_id)
        return self.current[note_id]


class FetchNotesTests(unittest.TestCase):
    def test_second_fetch_makes_no_openreview_calls(self):
        fake = FakeS3()
        cache = make_cache(fake)
        upstream = FakeOpenReview({VENUE: [make_note("a")], f"{VENUE}/Rejected_Submission": [make_note("r")]})
        factory_calls = []

        def factory():
            factory_calls.append(1)
            return upstream

        first = fetch_notes(LazyClient(factory), VENUE, True, cache=cache, principal="anonymous")
        self.assertEqual(len(upstream.queries), 3)

        client = LazyClient(factory)
        ages = []
        accepted, rejected = fetch_notes(client, VENUE, True, cache=cache, principal="anonymous", cache_ages=ages)
        self.assertEqual(len(upstream.queries), 3)
        self.assertFalse(client.initialized)
        self.assertEqual(factory_calls, [1])
        self.assertEqual(len(ages), 3)
        self.assertEqual([n.id for n in accepted], [n.id for n in first[0]])
        self.assertEqual([n.id for n in rejected], ["r"])

    def test_other_principal_fetches_its_own_metadata(self):
        cache = make_cache()
        upstream = FakeOpenReview({VENUE: [make_note("a")]})
        fetch_notes(upstream, VENUE, False, cache=cache, principal=principal_scope("alice@x"))
        fetch_notes(upstream, VENUE, False, cache=cache, principal=principal_scope("bob@x"))
        self.assertEqual(upstream.queries, [VENUE, VENUE])


class DownloadWithCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = CurrentNotes()

    def item(self, note):
        self.client.current.setdefault(note.id, note)
        return (note, "oral", Path(self.tmp.name) / f"{note.id}.pdf", None)

    def test_miss_writes_through_then_warm_run_makes_no_requests(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note("a")
        session = FakeSession([FakeResponse(200, pdf_bytes("a"))])
        with quiet():
            saved = download_papers(self.client, [self.item(note)], session=session, cache=cache)
        self.assertEqual(saved, 1)
        self.assertEqual(session.requested_ids, ["a"])
        self.assertEqual(cache.stats["pdf_uploads"], 1)

        self.item(note)[2].unlink()
        factory_calls = []
        lazy = LazyClient(lambda: factory_calls.append(1) or self.client)
        warm = make_cache(fake)
        empty_session = FakeSession([])
        with quiet():
            saved = download_papers(lazy, [self.item(note)], session=empty_session, cache=warm)
        self.assertEqual(saved, 1)
        self.assertEqual(empty_session.requested_ids, [])
        self.assertEqual(factory_calls, [])
        self.assertEqual(warm.stats["pdf_hits"], 1)
        self.assertEqual(self.item(note)[2].read_bytes(), pdf_bytes("a"))

    def test_new_revision_is_downloaded_not_served_stale(self):
        fake = FakeS3()
        cache = make_cache(fake)
        old = make_note("a", pdf_ref="/pdf/old.pdf")
        cache.put_pdf(old, "anonymous", pdf_bytes("old"))
        new = make_note("a", pdf_ref="/pdf/new.pdf")
        session = FakeSession([FakeResponse(200, pdf_bytes("new"))])
        with quiet():
            download_papers(self.client, [self.item(new)], session=session, cache=cache)
        self.assertEqual(session.requested_ids, ["a"])
        self.assertEqual(self.item(new)[2].read_bytes(), pdf_bytes("new"))
        self.assertEqual(cache.get_pdf(new, "anonymous"), pdf_bytes("new"))
        self.assertEqual(cache.get_pdf(old, "anonymous"), pdf_bytes("old"))

    def test_invalid_upstream_pdf_is_not_saved_or_cached(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note("a")
        session = FakeSession([FakeResponse(200, b"<html>Please sign in</html>")])
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            saved = download_papers(self.client, [self.item(note)], session=session, cache=cache)
        self.assertEqual(saved, 0)
        self.assertFalse(self.item(note)[2].exists())
        self.assertEqual(fake.objects, {})
        self.assertIn("not a PDF", output.getvalue())

    def test_cache_hits_are_saved_before_rate_limit_wait(self):
        fake = FakeS3()
        cache = make_cache(fake)
        miss, hit = make_note("miss"), make_note("hit")
        cache.put_pdf(hit, "anonymous", pdf_bytes("hit"))
        hit_path = self.item(hit)[2]
        seen_before_wait = []

        def sleep(_seconds):
            if not seen_before_wait:
                seen_before_wait.append(hit_path.exists())

        session = FakeSession([
            FakeResponse(429, b'{"name": "RateLimitError"}', headers={"retry-after": "1"}),
            FakeResponse(200, pdf_bytes("miss")),
        ])
        with quiet():
            saved = download_papers(
                self.client, [self.item(miss), self.item(hit)], session=session, cache=cache, sleep=sleep
            )
        self.assertEqual(saved, 2)
        self.assertEqual(seen_before_wait, [True])
        self.assertEqual(session.requested_ids, ["miss", "miss"])

    def test_rechecks_cache_after_rate_limit_wait(self):
        fake = FakeS3()
        cache = make_cache(fake)
        first, second = make_note("first"), make_note("second")
        other_worker = make_cache(fake)

        def sleep(_seconds):
            # Another ordl run sharing the bucket stores both papers meanwhile.
            other_worker.put_pdf(first, "anonymous", pdf_bytes("first"))
            other_worker.put_pdf(second, "anonymous", pdf_bytes("second"))

        session = FakeSession([
            FakeResponse(429, b'{"name": "RateLimitError"}', headers={"retry-after": "1"}),
        ])
        with quiet():
            saved = download_papers(
                self.client, [self.item(first), self.item(second)], session=session, cache=cache, sleep=sleep
            )
        self.assertEqual(saved, 2)
        self.assertEqual(session.requested_ids, ["first"])
        self.assertEqual(self.item(second)[2].read_bytes(), pdf_bytes("second"))

    def test_broken_cache_falls_back_to_openreview(self):
        fake = FakeS3()
        fake.get_error = FakeClientError("InternalError")
        fake.put_error = FakeClientError("InternalError")
        cache = make_cache(fake)
        notes = [make_note(f"n{i}") for i in range(4)]
        session = FakeSession([FakeResponse(200, pdf_bytes(n.id)) for n in notes])
        with quiet():
            saved = download_papers(self.client, [self.item(n) for n in notes], session=session, cache=cache)
        self.assertEqual(saved, 4)
        self.assertEqual(session.requested_ids, [n.id for n in notes])
        self.assertFalse(cache.read_enabled)

    def test_private_pdf_is_not_visible_to_other_principal(self):
        fake = FakeS3()
        alice, bob = principal_scope("alice@x"), principal_scope("bob@x")
        note = make_note("secret", public=False)
        session = FakeSession([FakeResponse(200, pdf_bytes("s")), FakeResponse(200, pdf_bytes("s"))])
        with quiet():
            download_papers(self.client, [self.item(note)], session=session, cache=make_cache(fake), principal=alice)
            self.item(note)[2].unlink()
            download_papers(self.client, [self.item(note)], session=session, cache=make_cache(fake), principal=bob)
        self.assertEqual(session.requested_ids, ["secret", "secret"])

    def test_sign_in_failure_aborts_once(self):
        def factory():
            raise RuntimeError("Invalid username or password")

        session = FakeSession([])
        with quiet(), self.assertRaises(SystemExit) as ctx:
            download_papers(
                LazyClient(factory), [self.item(make_note("a")), self.item(make_note("b"))],
                session=session, cache=make_cache(),
            )
        self.assertIn("Invalid username or password", str(ctx.exception.code))


class ReviewFixTests(unittest.TestCase):
    """Revision safety, field minimisation, validation, provenance."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = CurrentNotes()

    def item(self, note):
        return (note, "oral", Path(self.tmp.name) / f"{note.id}.pdf", None)

    def test_stale_listing_revision_is_not_uploaded(self):
        fake = FakeS3()
        cache = make_cache(fake)
        listed = make_note("a", pdf_ref="/pdf/old.pdf")
        self.client.current["a"] = make_note("a", pdf_ref="/pdf/new.pdf")
        session = FakeSession([FakeResponse(200, pdf_bytes("new"))])
        with quiet():
            saved = download_papers(self.client, [self.item(listed)], session=session, cache=cache)
        self.assertEqual(saved, 1)
        self.assertEqual(self.item(listed)[2].read_bytes(), pdf_bytes("new"))
        self.assertEqual(fake.puts, [])
        self.assertEqual(self.client.lookups, ["a"])

    def test_failed_revision_check_skips_upload(self):
        fake = FakeS3()
        cache = make_cache(fake)
        session = FakeSession([FakeResponse(200, pdf_bytes("a"))])
        with quiet():  # self.client.current is empty -> get_note raises
            saved = download_papers(self.client, [self.item(make_note("a"))], session=session, cache=cache)
        self.assertEqual(saved, 1)
        self.assertEqual(fake.puts, [])

    def test_upload_uses_current_note_visibility(self):
        fake = FakeS3()
        cache = make_cache(fake)
        listed = make_note("a", public=True)
        self.client.current["a"] = make_note("a", public=False)
        session = FakeSession([FakeResponse(200, pdf_bytes("a"))])
        with quiet():
            download_papers(self.client, [self.item(listed)], session=session, cache=cache, principal="user-x")
        self.assertEqual(len(fake.puts), 1)
        self.assertIn("/principals/user-x/pdf/a/", fake.puts[0])

    def test_warm_hit_needs_no_revision_check(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note("a")
        cache.put_pdf(note, "anonymous", pdf_bytes("a"))
        lazy = LazyClient(lambda: self.fail("must not contact OpenReview"))
        with quiet():
            saved = download_papers(lazy, [self.item(note)], session=FakeSession([]), cache=cache)
        self.assertEqual(saved, 1)
        self.assertFalse(lazy.initialized)

    def test_truncated_upstream_pdf_is_neither_saved_nor_cached(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note("a")
        self.client.current["a"] = note
        body = pdf_bytes("a")
        responses = [
            FakeResponse(200, body[:-8]),  # no %%EOF
            # Has %%EOF (e.g. an earlier incremental update) but is short.
            FakeResponse(200, body, headers={"content-length": str(len(body) + 64)}),
        ]
        for response in responses:
            session = FakeSession([response])
            with quiet():
                saved = download_papers(self.client, [self.item(note)], session=session, cache=cache)
            self.assertEqual(saved, 0)
            self.assertFalse(self.item(note)[2].exists())
            self.assertFalse(self.item(note)[2].with_suffix(".pdf.part").exists())
        self.assertEqual(fake.puts, [])

    def test_restricted_pdf_field_visibility_is_private(self):
        for pdf_meta in (
            {"value": "/pdf/a.pdf", "nonreaders": ["~Someone1"]},
            {"value": "/pdf/a.pdf", "readers": ["everyone"], "nonreaders": ["~Someone1"]},
            {"value": "/pdf/a.pdf", "readers": ["Venue/Authors"]},
            {"value": "/pdf/a.pdf", "readers": "everyone"},
        ):
            note = make_note("a")
            note.content["pdf"] = pdf_meta
            self.assertFalse(s3cache.note_is_public(note), pdf_meta)
        note = make_note("a")
        note.nonreaders = ["~Someone1"]
        self.assertFalse(s3cache.note_is_public(note))
        self.assertTrue(s3cache.note_is_public(make_note("a")))

    def test_metadata_keeps_only_needed_fields(self):
        note = make_note("a")
        note.content["pdf"]["readers"] = ["everyone"]
        note.content["authors"] = {"value": ["Ada"], "readers": ["Venue/Authors"]}
        note.content["reviewer_comments"] = {"value": "secret", "readers": ["Venue/PCs"]}
        note.content["supplementary_material"] = {"value": "/attachment/x.zip"}
        note.signatures = ["~Ada1"]
        note.writers = ["~Ada1"]
        note.mdate = 5
        record = s3cache.note_to_dict(note)
        self.assertEqual(set(record), {"id", "number", "readers", "content"})
        self.assertNotIn("reviewer_comments", record["content"])
        self.assertNotIn("supplementary_material", record["content"])
        self.assertEqual(record["content"]["authors"], {"value": ["Ada"], "readers": ["Venue/Authors"]})
        self.assertNotIn("secret", json.dumps(record))
        restored = s3cache.notes_from_dicts([record])[0]
        self.assertEqual(cli.content_value(restored, "authors"), "Ada")
        self.assertTrue(s3cache.note_is_public(restored))

    def test_malformed_metadata_records_fall_back_to_openreview(self):
        query = {"api": cli.API_BASEURL, "content": {"venueid": VENUE}}
        good = s3cache.note_to_dict(make_note("a"))
        bad_records = [
            {"number": 1, "content": {}},
            {**good, "id": ""},
            {**good, "number": "1"},
            {**good, "readers": "everyone"},
            {**good, "content": {"pdf": {"value": 42}}},
            {**good, "content": {"pdf": {"value": "/pdf/a.pdf", "readers": "everyone"}}},
            {**good, "content": {"title": "plain string"}},
            {**good, "content": {"secret": {"value": "x"}}},
            {**good, "signatures": ["~Ada1"]},
            "not-a-note",
        ]
        for bad in bad_records:
            fake = FakeS3()
            warnings = []
            cache = make_cache(fake, warnings=warnings)
            payload = {"format": "ordl-metadata", "version": s3cache.METADATA_FORMAT_VERSION,
                       "fetched_at": cache.clock(), "query": query, "notes": [good, bad]}
            key = cache.metadata_key(query, "anonymous")
            fake.objects[("bucket", key)] = (gzip.compress(json.dumps(payload).encode()), {})
            upstream = FakeOpenReview({VENUE: [make_note("live")]})
            accepted, _ = fetch_notes(upstream, VENUE, False, cache=cache, principal="anonymous")
            self.assertEqual([n.id for n in accepted], ["live"], bad)
            self.assertEqual(upstream.queries, [VENUE])
            self.assertTrue(any("unreadable metadata" in w for w in warnings), bad)

    def test_no_skip_existing_uploads_fresh_bytes_not_local_file(self):
        fake = FakeS3()
        cache = make_cache(fake)
        note = make_note("a")
        path = self.item(note)[2]
        path.write_bytes(pdf_bytes("local-unknown-provenance"))
        self.client.current["a"] = note
        session = FakeSession([FakeResponse(200, pdf_bytes("upstream"))])
        with quiet():
            download_papers(self.client, [self.item(note)], session=session, cache=cache)
        self.assertEqual(cache.get_pdf(note, "anonymous"), pdf_bytes("upstream"))
        self.assertEqual(path.read_bytes(), pdf_bytes("upstream"))


class MainWithCacheTests(unittest.TestCase):
    """End-to-end ``ordl oral`` runs with the cache configured via env."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out"
        self.fake_s3 = FakeS3()
        self.notes = [make_note("a", number=1), make_note("b", number=2)]
        self.build_calls = 0
        self.sessions = []

    def run_main(self, responses, extra_args=(), signed_in=True, prompt=None):
        """Run ``ordl oral``. ``signed_in=False`` means no environment or saved
        credentials; ``prompt`` then answers the interactive sign-in (TTY)."""
        upstream = FakeOpenReview({VENUE: self.notes})
        self.built_with = getattr(self, "built_with", [])

        class Anonymous(FakeOpenReview):
            def get_all_notes(self, content):
                self.queries.append(content["venueid"])
                raise RuntimeError("ChallengeRequiredError: verify you are human")

        anonymous = Anonymous({})

        def build_client(credentials):
            self.build_calls += 1
            self.built_with.append(credentials[2])
            return upstream if credentials[0] else anonymous

        session = FakeSession(responses)
        self.sessions.append(session)
        env = {
            "ORDL_S3_CACHE_BUCKET": "bucket",
            "ORDL_CACHE_FILE": str(Path(self.tmp.name) / "no-cache.json"),
            "ORDL_S3_CACHE_PREFIX": "ordl",
            "OPENREVIEW_USERNAME": "user@example.com",
            "OPENREVIEW_PASSWORD": "pw",
        }
        stdin = io.StringIO()
        stdin.isatty = lambda: prompt is not None
        self.prompts = getattr(self, "prompts", 0)

        def prompt_credentials():
            self.prompts += 1
            return prompt

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), \
                patch.object(cli, "build_client", build_client), \
                patch.object(cli, "build_pdf_session", lambda: session), \
                patch.object(cli, "load_saved_credentials", lambda: (None, None, None)), \
                patch.object(cli, "prompt_credentials", prompt_credentials), \
                patch.object(cli.sys, "stdin", stdin), \
                patch.object(s3cache, "create_s3_client", lambda _config: self.fake_s3), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            if not signed_in:
                del os.environ["OPENREVIEW_USERNAME"], os.environ["OPENREVIEW_PASSWORD"]
            cli.main(["oral", "--venue-id", VENUE, "--out-dir", str(self.out), *extra_args])
        self.stderr = stderr.getvalue()
        return stdout.getvalue(), upstream, session

    def clear_local(self):
        for path in (self.out / "oral").iterdir():
            path.unlink()

    def warm_up(self):
        self.run_main([FakeResponse(200, pdf_bytes("a")), FakeResponse(200, pdf_bytes("b"))])
        self.clear_local()
        self.build_calls = 0
        self.built_with = []

    def test_warm_cache_needs_no_sign_in_at_all(self):
        self.warm_up()
        output, upstream, session = self.run_main([], signed_in=False)
        self.assertEqual(self.build_calls, 0)
        self.assertEqual(self.prompts, 0)
        self.assertEqual(upstream.queries, [])
        self.assertEqual(session.requested_ids, [])
        self.assertIn("Saved 2 PDFs", output)
        self.assertIn("(2 from S3 cache)", output)
        self.assertFalse(any("/principals/anonymous/" in key for key in self.fake_s3.puts))

    def test_uncached_paper_requires_sign_in_after_saving_cached_ones(self):
        self.warm_up()
        pdf_b = next(key for _b, key in self.fake_s3.objects if "/pdf/b/" in key)
        del self.fake_s3.objects[("bucket", pdf_b)]
        challenge = FakeResponse(403, b'{"name": "ChallengeRequiredError"}')
        with self.assertRaises(SystemExit) as ctx:
            self.run_main([challenge], signed_in=False)
        self.assertIn("ordl auth", str(ctx.exception.code))
        self.assertEqual(self.built_with, ["anonymous"])
        self.assertEqual([int(p.name.split("_")[0]) for p in (self.out / "oral").iterdir()], [1])

    def test_stale_metadata_is_used_when_sign_in_is_impossible(self):
        self.warm_up()
        for (bucket, key), (body, meta) in list(self.fake_s3.objects.items()):
            if "/metadata/" in key:
                payload = json.loads(gzip.decompress(body))
                payload["fetched_at"] -= 7 * 86_400
                self.fake_s3.objects[(bucket, key)] = (gzip.compress(json.dumps(payload).encode()), meta)
        output, _upstream, session = self.run_main([], signed_in=False)
        self.assertIn("(2 from S3 cache)", output)
        self.assertIn("fetched 168h", self.stderr)
        self.assertIn("ordl auth", self.stderr)
        self.assertEqual(session.requested_ids, [])

    def test_sign_in_is_asked_only_when_needed_and_scopes_uploads(self):
        self.notes = [make_note("a", number=1, public=False)]
        output, upstream, session = self.run_main(
            [FakeResponse(200, pdf_bytes("a"))],
            signed_in=False,
            prompt=("ada@example.com", "pw"),
        )
        self.assertEqual(self.prompts, 1)
        self.assertEqual(self.built_with, ["prompt"])
        self.assertIn("Saved 1 PDF", output)
        ada = principal_scope("ada@example.com")
        keys = [key for _b, key in self.fake_s3.objects]
        self.assertTrue(any(f"/principals/{ada}/pdf/a/" in key for key in keys))
        self.assertTrue(any(f"/principals/{ada}/metadata/" in key for key in keys))
        self.assertFalse(any("/principals/anonymous/" in key for key in keys))

    def test_without_cache_credentials_are_still_asked_up_front(self):
        with self.assertRaises(SystemExit):
            self.run_main([], signed_in=False, prompt=(None, None), extra_args=["--no-s3-cache"])
        self.assertEqual(self.prompts, 1)

    def test_repeat_run_needs_no_openreview_requests(self):
        output, upstream, session = self.run_main(
            [FakeResponse(200, pdf_bytes("a")), FakeResponse(200, pdf_bytes("b"))]
        )
        self.assertEqual(session.requested_ids, ["a", "b"])
        self.assertEqual(upstream.queries, [VENUE, "note:a", "note:b"])
        self.assertEqual(self.build_calls, 1)
        self.assertIn("Saved 2 PDFs", output)

        for path in (self.out / "oral").iterdir():
            path.unlink()
        output, upstream, session = self.run_main([])
        self.assertEqual(self.build_calls, 1, "warm cache must not even log in")
        self.assertEqual(upstream.queries, [])
        self.assertEqual(session.requested_ids, [])
        self.assertIn("Saved 2 PDFs", output)
        self.assertIn("(2 from S3 cache)", output)
        principal = principal_scope("user@example.com")
        self.assertTrue(any(f"ordl/v1/principals/{principal}/metadata/" in key for _b, key in self.fake_s3.objects))
        self.assertFalse(any("user@example.com" in key for _b, key in self.fake_s3.objects))

    def test_existing_local_files_skip_cache_entirely(self):
        (self.out / "oral").mkdir(parents=True)
        for note in self.notes:
            cli.paper_path(note, "oral", self.out).write_bytes(b"%PDF-local")
        output, _upstream, session = self.run_main([])
        self.assertIn("Nothing to download", output)
        self.assertEqual(session.requested_ids, [])
        self.assertFalse(any("/pdf/" in key for key in self.fake_s3.gets))
        self.assertFalse(any("/pdf/" in key for key in self.fake_s3.puts))

    def test_metadata_ttl_zero_refreshes(self):
        self.run_main([FakeResponse(200, pdf_bytes("a")), FakeResponse(200, pdf_bytes("b"))])
        _output, upstream, _session = self.run_main([], extra_args=["--metadata-ttl", "0"])
        self.assertEqual(upstream.queries, [VENUE])

    def test_no_s3_cache_flag_bypasses_cache(self):
        self.run_main(
            [FakeResponse(200, pdf_bytes("a")), FakeResponse(200, pdf_bytes("b"))],
            extra_args=["--no-s3-cache"],
        )
        self.assertEqual(self.fake_s3.objects, {})


try:
    import boto3  # noqa: F401
    from moto import mock_aws
except ImportError:  # pragma: no cover - optional dev dependency
    mock_aws = None


@unittest.skipIf(mock_aws is None, "boto3/moto not installed")
class RealBoto3Tests(unittest.TestCase):
    """Exercise the real boto3 client (checksums, error codes) against moto."""

    def setUp(self):
        env = {
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_SESSION_TOKEN": "",
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        mocker = mock_aws()
        mocker.start()
        self.addCleanup(mocker.stop)

    def test_round_trip_and_missing_bucket(self):
        config = S3CacheConfig(bucket="ordl-test", prefix="cache", region="eu-central-1")
        client = s3cache.create_s3_client(config)
        client.create_bucket(
            Bucket="ordl-test",
            CreateBucketConfiguration={"LocationConstraint": "eu-central-1"},
        )
        warnings = []
        cache = S3Cache(config, client, warn=warnings.append)
        note = make_note("real")
        self.assertIsNone(cache.get_pdf(note, "anonymous"))
        self.assertTrue(cache.put_pdf(note, "anonymous", pdf_bytes("real")))
        self.assertEqual(cache.get_pdf(note, "anonymous"), pdf_bytes("real"))
        query = {"api": cli.API_BASEURL, "content": {"venueid": VENUE}}
        self.assertTrue(cache.put_metadata(query, "anonymous", [note]))
        notes, _age = cache.get_metadata(query, "anonymous")
        self.assertEqual(notes[0].id, "real")
        self.assertEqual(warnings, [])
        self.assertTrue(cache.read_enabled)

        missing = S3Cache(
            S3CacheConfig(bucket="does-not-exist", region="eu-central-1"),
            client,
            warn=warnings.append,
        )
        self.assertIsNone(missing.get_pdf(note, "anonymous"))
        self.assertFalse(missing.read_enabled)
        self.assertTrue(any("NoSuchBucket" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
