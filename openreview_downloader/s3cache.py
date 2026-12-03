"""Optional private S3 read-through / write-through cache for ordl.

The cache stores two kinds of objects in an S3 (or S3-compatible) bucket:

* PDFs, keyed by OpenReview note id and PDF revision (a hash of the note's
  ``pdf`` field, which changes whenever a new PDF is uploaded). PDFs of
  world-readable notes live in a shared ``public/`` area; everything else is
  scoped to the OpenReview principal that fetched it.
* OpenReview metadata (the submission lists for one ``venueid`` query),
  always scoped by principal and only reused while younger than a TTL.

Trust boundary: the S3 credential is the only access control. Anyone who
can read the bucket/prefix can read every principal's entries. Principal
scoping (a hash of the OpenReview username) is organizational only: it keeps
one account's view of OpenReview from being *served* to another account by
ordl, but it is not authentication and the username is not verified against
OpenReview on a cache hit. Only share cache credentials with people who may
see everything any of the cache's OpenReview accounts can see.

Every cache failure is non-fatal: ordl falls back to OpenReview and keeps
going. Credentials come from the standard AWS chain (environment, profile,
instance role) or from ``ORDL_S3_CACHE_*`` environment variables; nothing is
hardcoded and no secret is accepted on the command line. Only bytes fetched
from OpenReview in the current run (and confirmed to match the note's current
PDF revision) are uploaded; local files are never uploaded.
"""

import gzip
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

CACHE_LAYOUT_VERSION = "v1"
METADATA_FORMAT = "ordl-metadata"
METADATA_FORMAT_VERSION = 2
DEFAULT_PREFIX = "ordl-cache"
DEFAULT_METADATA_TTL = 6 * 3600
ANONYMOUS_PRINCIPAL = "anonymous"
# Consecutive non-"not found" failures before the cache disables itself.
MAX_CONSECUTIVE_FAILURES = 3
# Clock skew tolerated when a metadata entry claims to come from the future.
FUTURE_SKEW_SECONDS = 300

ENV_BUCKET = "ORDL_S3_CACHE_BUCKET"
ENV_PREFIX = "ORDL_S3_CACHE_PREFIX"
ENV_ENDPOINT_URL = "ORDL_S3_CACHE_ENDPOINT_URL"
ENV_REGION = "ORDL_S3_CACHE_REGION"
ENV_PROFILE = "ORDL_S3_CACHE_PROFILE"
ENV_METADATA_TTL = "ORDL_S3_CACHE_METADATA_TTL"
ENV_ACCESS_KEY_ID = "ORDL_S3_CACHE_ACCESS_KEY_ID"
ENV_SECRET_ACCESS_KEY = "ORDL_S3_CACHE_SECRET_ACCESS_KEY"
ENV_SESSION_TOKEN = "ORDL_S3_CACHE_SESSION_TOKEN"
ENV_CACHE_FILE = "ORDL_CACHE_FILE"
CACHE_FILE_NAME = "cache.json"
# Only non-secret settings may live in the per-user cache file.
FILE_STRING_KEYS = ("bucket", "prefix", "endpoint_url", "region", "profile")
FILE_KEYS = FILE_STRING_KEYS + ("metadata_ttl",)
# Settings that only make sense for the bucket they were written for.
BUCKET_BOUND_KEYS = ("prefix", "endpoint_url", "region", "profile")

NOT_FOUND_CODES = {"NoSuchKey", "404", "NotFound", "NoSuchVersion"}
DENIED_CODES = {"AccessDenied", "403", "Forbidden", "AllAccessDisabled"}
FATAL_CODES = {
    "NoSuchBucket",
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "ExpiredToken",
    "InvalidToken",
    "AuthorizationHeaderMalformed",
    "PermanentRedirect",
}
FATAL_EXCEPTION_NAMES = {
    "NoCredentialsError",
    "PartialCredentialsError",
    "ProfileNotFound",
    "InvalidEndpointError",
    "NoRegionError",
}

# Only what the CLI reads is cached: note identity, visibility, and the
# content fields used for selection, search, listing and PDF revisions.
NOTE_FIELDS = ("id", "number", "readers", "nonreaders", "content")
CONTENT_FIELDS = (
    "title",
    "authors",
    "abstract",
    "keywords",
    "TLDR",
    "venue",
    "venueid",
    "decision",
    "pdf",
)
# Per-field visibility is kept so cached notes classify exactly like live ones.
CONTENT_FIELD_KEYS = ("value", "readers", "nonreaders")


class CacheConfigError(ValueError):
    """The S3 cache configuration is invalid."""


def parse_duration(raw: str) -> int:
    """Parse ``3600``, ``90s``, ``30m``, ``6h`` or ``2d`` into seconds."""
    text = str(raw).strip().lower()
    match = re.fullmatch(r"(\d+)\s*([smhd]?)", text)
    if not match:
        raise CacheConfigError(
            f"invalid duration {raw!r}; use seconds or a number with s/m/h/d"
        )
    value = int(match.group(1))
    factor = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    return value * factor


def normalize_prefix(prefix: Optional[str]) -> str:
    return "/".join(part for part in (prefix or "").split("/") if part)


class S3CacheConfig:
    def __init__(
        self,
        bucket: str,
        prefix: str = DEFAULT_PREFIX,
        endpoint_url: Optional[str] = None,
        region: Optional[str] = None,
        profile: Optional[str] = None,
        metadata_ttl: int = DEFAULT_METADATA_TTL,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        session_token: Optional[str] = None,
    ) -> None:
        self.bucket = bucket
        self.prefix = normalize_prefix(prefix)
        self.endpoint_url = endpoint_url or None
        self.region = region or None
        self.profile = profile or None
        self.metadata_ttl = metadata_ttl
        self.access_key_id = access_key_id or None
        self.secret_access_key = secret_access_key or None
        self.session_token = session_token or None

    @property
    def location(self) -> str:
        suffix = f"/{self.prefix}/" if self.prefix else "/"
        return f"s3://{self.bucket}{suffix}"

    def __repr__(self) -> str:  # never include credentials
        return (
            f"S3CacheConfig(location={self.location!r}, "
            f"endpoint_url={self.endpoint_url!r}, region={self.region!r}, "
            f"profile={self.profile!r}, metadata_ttl={self.metadata_ttl})"
        )


def _pick(cli_value, environ: Mapping[str, str], name: str) -> Optional[str]:
    if cli_value is not None and str(cli_value) != "":
        return str(cli_value)
    value = environ.get(name)
    return value if value else None


def cache_file_path(environ: Mapping[str, str]) -> Path:
    """``$ORDL_CACHE_FILE``, else ``$XDG_CONFIG_HOME`` (or ``~/.config``)
    ``/openreview_downloader/cache.json``."""
    override = environ.get(ENV_CACHE_FILE)
    if override:
        return Path(override).expanduser()
    base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "openreview_downloader" / CACHE_FILE_NAME


def load_cache_file(path: Path) -> Dict[str, object]:
    """Read the optional per-user cache file; {} if it does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise CacheConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise CacheConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CacheConfigError(f"{path} must contain a JSON object")
    unknown = sorted(set(data) - set(FILE_KEYS))
    if unknown:
        secretish = [k for k in unknown if re.search(r"secret|key|token|password", k, re.I)]
        hint = (
            " Credentials never belong in this file; use an AWS profile or "
            "environment variables."
            if secretish
            else f" Allowed keys: {', '.join(FILE_KEYS)}."
        )
        raise CacheConfigError(f"{path}: unsupported keys {', '.join(unknown)}.{hint}")
    for key in FILE_STRING_KEYS:
        if key in data and data[key] is not None and not isinstance(data[key], str):
            raise CacheConfigError(f"{path}: {key!r} must be a string")
    ttl = data.get("metadata_ttl")
    if ttl is not None:
        if isinstance(ttl, bool) or not isinstance(ttl, (int, str)):
            raise CacheConfigError(f"{path}: 'metadata_ttl' must be seconds or a duration like '6h'")
        try:
            parse_duration(str(ttl))
        except CacheConfigError as exc:
            raise CacheConfigError(f"{path}: metadata_ttl: {exc}") from exc
    return {k: v for k, v in data.items() if v not in (None, "")}


def config_from_sources(
    args, environ: Mapping[str, str], notices: Optional[List[str]] = None
) -> Optional[S3CacheConfig]:
    """Build the cache config: CLI flags, then environment, then cache file.

    Returns None when no bucket is configured or the cache is disabled.
    ``--no-s3-cache`` returns before the cache file is even read.
    """
    if getattr(args, "no_s3_cache", False):
        return None
    path = cache_file_path(environ)
    stored = load_cache_file(path)
    bucket = _pick(getattr(args, "s3_cache_bucket", None), environ, ENV_BUCKET)
    if bucket and stored.get("bucket") and bucket != stored["bucket"]:
        # Endpoint, region, profile and prefix were written for another
        # bucket (possibly another provider/account); don't apply them.
        dropped = [k for k in BUCKET_BOUND_KEYS if k in stored]
        stored = {k: v for k, v in stored.items() if k not in BUCKET_BOUND_KEYS}
        if dropped and notices is not None:
            notices.append(
                f"S3 cache: bucket {bucket!r} overrides {path} (bucket "
                f"{stored['bucket']!r}); ignoring its {', '.join(dropped)}."
            )
    bucket = bucket or stored.get("bucket")
    if not bucket:
        return None
    if "/" in bucket or bucket.startswith("s3:"):
        raise CacheConfigError(
            f"S3 cache bucket must be a bucket name, not a URL or path: {bucket!r}; "
            "use the prefix setting for sub-paths"
        )

    def pick(flag: str, env_name: str, key: str) -> Optional[str]:
        value = _pick(getattr(args, flag, None), environ, env_name)
        if value is None and key in stored:
            value = str(stored[key])
        return value

    prefix = pick("s3_cache_prefix", ENV_PREFIX, "prefix")
    ttl_raw = pick("metadata_ttl", ENV_METADATA_TTL, "metadata_ttl")
    ttl = DEFAULT_METADATA_TTL if ttl_raw is None else parse_duration(ttl_raw)

    access_key = environ.get(ENV_ACCESS_KEY_ID) or None
    secret_key = environ.get(ENV_SECRET_ACCESS_KEY) or None
    if bool(access_key) != bool(secret_key):
        raise CacheConfigError(
            f"set both {ENV_ACCESS_KEY_ID} and {ENV_SECRET_ACCESS_KEY}, or neither "
            "to use the standard AWS credential chain"
        )

    return S3CacheConfig(
        bucket=bucket,
        prefix=DEFAULT_PREFIX if prefix is None else prefix,
        endpoint_url=pick("s3_cache_endpoint_url", ENV_ENDPOINT_URL, "endpoint_url"),
        region=pick("s3_cache_region", ENV_REGION, "region"),
        profile=pick("s3_cache_profile", ENV_PROFILE, "profile"),
        metadata_ttl=ttl,
        access_key_id=access_key,
        secret_access_key=secret_key,
        session_token=environ.get(ENV_SESSION_TOKEN) or None,
    )


def create_s3_client(config: S3CacheConfig):
    """Create a boto3 S3 client; raises ImportError if boto3 is missing."""
    import boto3
    from botocore.config import Config

    session_kwargs = {}
    if config.profile:
        session_kwargs["profile_name"] = config.profile
    if config.access_key_id:
        session_kwargs["aws_access_key_id"] = config.access_key_id
        session_kwargs["aws_secret_access_key"] = config.secret_access_key
        if config.session_token:
            session_kwargs["aws_session_token"] = config.session_token
    session = boto3.session.Session(**session_kwargs)

    base = {
        "retries": {"max_attempts": 3, "mode": "standard"},
        "connect_timeout": 10,
        "read_timeout": 120,
    }
    try:
        # Newer botocore adds CRC checksums to every upload by default, which
        # several S3-compatible stores reject. Only send them when required.
        botocore_config = Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            **base,
        )
    except TypeError:
        botocore_config = Config(**base)

    client_kwargs = {"config": botocore_config}
    if config.endpoint_url:
        client_kwargs["endpoint_url"] = config.endpoint_url
    if config.region:
        client_kwargs["region_name"] = config.region
    return session.client("s3", **client_kwargs)


def principal_scope(username: Optional[str]) -> str:
    """Stable cache scope for an OpenReview user (organizational, not security).

    The hash keeps emails out of object keys; it is not secret (emails are
    guessable) and grants nothing: access is governed by the S3 credential.
    """
    if not username or not username.strip():
        return ANONYMOUS_PRINCIPAL
    normalized = username.strip().lower()
    digest = hashlib.sha256(f"openreview-user:{normalized}".encode("utf-8"))
    return f"user-{digest.hexdigest()[:32]}"


def _safe_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:80] or "x"


def _note_content(note) -> Dict:
    content = getattr(note, "content", None)
    return content if isinstance(content, dict) else {}


def note_pdf_ref(note) -> Optional[str]:
    """The note's PDF reference (e.g. ``/pdf/<hash>.pdf``), or None."""
    pdf_meta = _note_content(note).get("pdf", {})
    value = pdf_meta.get("value") if isinstance(pdf_meta, dict) else None
    return str(value) if value else None


def pdf_revision(pdf_ref: str) -> str:
    return hashlib.sha256(pdf_ref.encode("utf-8")).hexdigest()[:32]


def _world_readable(readers, nonreaders) -> bool:
    if not isinstance(readers, (list, tuple)) or "everyone" not in readers:
        return False
    # Any nonreaders entry (or a malformed one) means "not everyone".
    return not nonreaders


def note_is_public(note) -> bool:
    """True only when both the note and its PDF field are world-readable.

    Anything restricted or ambiguous (missing readers, nonreaders on the note
    or on the ``pdf`` field, field readers without ``everyone``) is private.
    """
    if not _world_readable(
        getattr(note, "readers", None), getattr(note, "nonreaders", None)
    ):
        return False
    pdf_meta = _note_content(note).get("pdf")
    if not isinstance(pdf_meta, dict):
        return False
    if pdf_meta.get("nonreaders"):
        return False
    if "readers" in pdf_meta:
        return _world_readable(pdf_meta.get("readers"), None)
    return True


def pdf_problem(data: Optional[bytes], require_eof: bool = True) -> Optional[str]:
    """Return why ``data`` is not a usable PDF, or None if it looks fine."""
    if not data:
        return "empty response"
    if b"%PDF-" not in data[:1024]:
        return "not a PDF (missing %PDF header)"
    if require_eof and b"%%EOF" not in data[-2048:]:
        return "truncated PDF (missing %%EOF marker)"
    return None


class CachedNote:
    """Lightweight stand-in for ``openreview.api.Note`` loaded from the cache."""

    def __init__(self, **fields) -> None:
        for name in NOTE_FIELDS:
            setattr(self, name, fields.get(name))
        if self.content is None:
            self.content = {}

    def __repr__(self) -> str:
        return f"CachedNote(id={self.id!r}, number={self.number!r})"


def _field_world_readable(value) -> bool:
    if not isinstance(value, dict) or value.get("nonreaders"):
        return False
    if "readers" in value:
        return _world_readable(value.get("readers"), None)
    return True


def public_note_dict(note) -> Optional[Dict]:
    """The world-readable part of a note, or None if the note is restricted.

    This is what an anonymous OpenReview request would show: the note must be
    readable by ``everyone`` without ``nonreaders``, and every content field
    restricted to fewer readers is dropped.
    """
    record = note_to_dict(note)
    if not _world_readable(record.get("readers"), record.get("nonreaders")):
        return None
    record["content"] = {
        field: value
        for field, value in record["content"].items()
        if _field_world_readable(value)
    }
    return record


def note_to_dict(note) -> Dict:
    """Serialize only the fields the CLI needs; drop all other content."""
    record = {"id": getattr(note, "id", None)}
    number = getattr(note, "number", None)
    if number is not None:
        record["number"] = number
    for name in ("readers", "nonreaders"):
        value = getattr(note, name, None)
        if value:
            record[name] = list(value)
    content = {}
    for field in CONTENT_FIELDS:
        raw = _note_content(note).get(field)
        if raw is None:
            continue
        if isinstance(raw, dict):
            kept = {key: raw[key] for key in CONTENT_FIELD_KEYS if key in raw}
        else:  # API v1 style plain values
            kept = {"value": raw}
        if kept:
            content[field] = kept
    record["content"] = content
    return record


def _is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def record_problem(record) -> Optional[str]:
    """Why a cached note record is malformed, or None if it is usable."""
    if not isinstance(record, dict):
        return "note is not an object"
    if set(record) - set(NOTE_FIELDS):
        return "unexpected note fields"
    if not isinstance(record.get("id"), str) or not record["id"]:
        return "missing note id"
    number = record.get("number")
    if number is not None and (isinstance(number, bool) or not isinstance(number, int)):
        return "invalid note number"
    for name in ("readers", "nonreaders"):
        if name in record and not _is_str_list(record[name]):
            return f"invalid {name}"
    content = record.get("content")
    if not isinstance(content, dict):
        return "invalid content"
    for field, value in content.items():
        if field not in CONTENT_FIELDS or not isinstance(value, dict):
            return f"invalid content field {field!r}"
        if set(value) - set(CONTENT_FIELD_KEYS):
            return f"unexpected keys in content field {field!r}"
        for name in ("readers", "nonreaders"):
            if name in value and not _is_str_list(value[name]):
                return f"invalid {name} on content field {field!r}"
    pdf = content.get("pdf")
    if pdf is not None and not isinstance(pdf.get("value"), str):
        return "invalid pdf reference"
    return None


def notes_from_dicts(records: List[Dict]) -> List[CachedNote]:
    """Rebuild notes; raise ValueError if any record is malformed."""
    notes = []
    for index, record in enumerate(records):
        problem = record_problem(record)
        if problem:
            raise ValueError(f"note {index}: {problem}")
        notes.append(CachedNote(**record))
    return notes


def _error_code(exc: Exception) -> Optional[str]:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code is not None:
            return str(code)
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if status is not None:
            return str(status)
    return None


class S3Cache:
    """Best-effort S3 cache; every failure degrades to a cache miss."""

    def __init__(
        self,
        config: S3CacheConfig,
        client,
        warn: Callable[[str], None] = print,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.client = client
        self.warn = warn
        self.clock = clock
        self.read_enabled = True
        self.write_enabled = True
        self._failures = 0
        self._warned = set()
        self.stats = {
            "pdf_hits": 0,
            "pdf_misses": 0,
            "pdf_invalid": 0,
            "pdf_uploads": 0,
            "metadata_hits": 0,
            "metadata_misses": 0,
            "metadata_uploads": 0,
            "metadata_stale_hits": 0,
            "public_metadata_uploads": 0,
        }

    # ---- keys -----------------------------------------------------------

    def _key(self, *parts: str) -> str:
        joined = "/".join((CACHE_LAYOUT_VERSION,) + parts)
        return f"{self.config.prefix}/{joined}" if self.config.prefix else joined

    def pdf_key(self, note, principal: str) -> Optional[str]:
        pdf_ref = note_pdf_ref(note)
        note_id = getattr(note, "id", None)
        if not pdf_ref or not note_id:
            return None
        name = f"{_safe_component(str(note_id))}/{pdf_revision(pdf_ref)}.pdf"
        if note_is_public(note):
            return self._key("public", "pdf", name)
        return self._key("principals", _safe_component(principal), "pdf", name)

    @staticmethod
    def _metadata_name(query: Dict) -> str:
        canonical = json.dumps(query, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        label = _safe_component(str((query.get("content") or {}).get("venueid", "query")))
        return f"{label}-{digest}.json.gz"

    def metadata_key(self, query: Dict, principal: str) -> str:
        return self._key(
            "principals",
            _safe_component(principal),
            "metadata",
            self._metadata_name(query),
        )

    def public_metadata_key(self, query: Dict) -> str:
        """World-readable snapshot of a query, usable without signing in."""
        return self._key("public", "metadata", self._metadata_name(query))

    # ---- error handling ---------------------------------------------------

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self.warn(message)

    def _disable(self, reason: str) -> None:
        if self.read_enabled or self.write_enabled:
            self.warn(
                f"S3 cache disabled for the rest of this run: {reason}. "
                "Continuing with OpenReview only."
            )
        self.read_enabled = False
        self.write_enabled = False

    def _handle_error(self, exc: Exception, operation: str, writing: bool) -> None:
        code = _error_code(exc)
        name = type(exc).__name__
        if name in FATAL_EXCEPTION_NAMES or code in FATAL_CODES:
            self._disable(f"{operation} failed ({code or name})")
            return
        if code in DENIED_CODES:
            if writing:
                self.write_enabled = False
                self._warn_once(
                    "write-denied",
                    "S3 cache: access denied when writing; continuing read-only.",
                )
            else:
                self._warn_once(
                    "read-denied",
                    f"S3 cache: access denied when reading ({operation}); "
                    "treating as a cache miss. Without s3:ListBucket, S3 also "
                    "reports missing objects as access denied.",
                )
            return
        self._failures += 1
        self._warn_once(
            f"error-{operation}",
            f"S3 cache: {operation} failed ({code or name}: {exc}); "
            "falling back to OpenReview.",
        )
        if self._failures >= MAX_CONSECUTIVE_FAILURES:
            self._disable(f"{self._failures} consecutive errors")

    def _get(self, key: str, operation: str) -> Optional[Tuple[bytes, Dict]]:
        if not self.read_enabled:
            return None
        try:
            response = self.client.get_object(Bucket=self.config.bucket, Key=key)
            body = response["Body"].read()
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) in NOT_FOUND_CODES:
                self._failures = 0
                return None
            self._handle_error(exc, operation, writing=False)
            return None
        self._failures = 0
        metadata = response.get("Metadata") or {}
        return body, {str(k).lower(): v for k, v in metadata.items()}

    def _put(self, key: str, body: bytes, operation: str, **extra) -> bool:
        if not self.write_enabled:
            return False
        try:
            self.client.put_object(Bucket=self.config.bucket, Key=key, Body=body, **extra)
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc, operation, writing=True)
            return False
        self._failures = 0
        return True

    # ---- PDFs -------------------------------------------------------------

    def get_pdf(self, note, principal: str) -> Optional[bytes]:
        key = self.pdf_key(note, principal)
        if key is None:
            return None
        result = self._get(key, "PDF read")
        if result is None:
            self.stats["pdf_misses"] += 1
            return None
        data, metadata = result
        expected = metadata.get("sha256")
        problem = pdf_problem(data)
        if problem is None and expected and hashlib.sha256(data).hexdigest() != expected:
            problem = "checksum mismatch"
        if problem:
            self.stats["pdf_invalid"] += 1
            self.stats["pdf_misses"] += 1
            self.warn(
                f"S3 cache: ignoring cached PDF for {getattr(note, 'id', '?')} "
                f"({problem}); fetching from OpenReview."
            )
            return None
        self.stats["pdf_hits"] += 1
        return data

    def put_pdf(self, note, principal: str, data: bytes) -> bool:
        key = self.pdf_key(note, principal)
        if key is None:
            return False
        problem = pdf_problem(data)
        if problem:
            self._warn_once(
                f"skip-pdf-{getattr(note, 'id', '?')}",
                f"S3 cache: not caching PDF for {getattr(note, 'id', '?')} ({problem}).",
            )
            return False
        stored = self._put(
            key,
            data,
            "PDF write",
            ContentType="application/pdf",
            Metadata={
                "sha256": hashlib.sha256(data).hexdigest(),
                "ordl-note-id": _safe_component(str(getattr(note, "id", ""))),
                "ordl-pdf-revision": pdf_revision(note_pdf_ref(note) or ""),
            },
        )
        if stored:
            self.stats["pdf_uploads"] += 1
        return stored

    # ---- metadata -----------------------------------------------------------

    def _metadata_keys(self, query: Dict, principal: str) -> List[str]:
        keys = [self.metadata_key(query, principal)]
        if principal == ANONYMOUS_PRINCIPAL:
            # Without a sign-in, the world-readable snapshot that any signed-in
            # run publishes is exactly what OpenReview would show anonymously.
            keys.append(self.public_metadata_key(query))
        return keys

    def _read_metadata(
        self, key: str, query: Dict
    ) -> Optional[Tuple[List[CachedNote], float]]:
        """Return (notes, age_seconds) for a well-formed entry, else None."""
        result = self._get(key, "metadata read")
        if result is None:
            return None
        body, _metadata = result
        try:
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            payload = json.loads(body.decode("utf-8"))
            if (
                payload.get("format") != METADATA_FORMAT
                or payload.get("version") != METADATA_FORMAT_VERSION
                or payload.get("query") != query
                or not isinstance(payload.get("notes"), list)
            ):
                raise ValueError("unexpected cache entry format")
            fetched_at = float(payload["fetched_at"])
            notes = notes_from_dicts(payload["notes"])
        except Exception as exc:  # noqa: BLE001
            self.warn(f"S3 cache: ignoring unreadable metadata entry ({exc}).")
            return None
        age = self.clock() - fetched_at
        if age < -FUTURE_SKEW_SECONDS:
            return None
        return notes, max(0.0, age)

    def get_metadata(
        self, query: Dict, principal: str
    ) -> Optional[Tuple[List[CachedNote], float]]:
        """Return (notes, age_seconds) for a fresh entry, else None."""
        if self.config.metadata_ttl <= 0:
            return None
        for key in self._metadata_keys(query, principal):
            entry = self._read_metadata(key, query)
            if entry is not None and entry[1] <= self.config.metadata_ttl:
                self.stats["metadata_hits"] += 1
                return entry
        self.stats["metadata_misses"] += 1
        return None

    def get_stale_metadata(
        self, query: Dict, principal: str
    ) -> Optional[Tuple[List[CachedNote], float]]:
        """Newest well-formed entry regardless of age, for when OpenReview
        cannot be asked (no sign-in). ``metadata_ttl`` 0 opts out."""
        if self.config.metadata_ttl <= 0:
            return None
        entries = [
            entry
            for entry in (
                self._read_metadata(key, query)
                for key in self._metadata_keys(query, principal)
            )
            if entry is not None
        ]
        if not entries:
            return None
        self.stats["metadata_stale_hits"] += 1
        return min(entries, key=lambda entry: entry[1])

    def put_metadata(self, query: Dict, principal: str, notes) -> bool:
        payload = {
            "format": METADATA_FORMAT,
            "version": METADATA_FORMAT_VERSION,
            "fetched_at": self.clock(),
            "query": query,
            "notes": [note_to_dict(note) for note in notes],
        }
        try:
            body = gzip.compress(
                json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
            )
        except Exception as exc:  # noqa: BLE001
            self.warn(f"S3 cache: could not serialize metadata ({exc}).")
            return False
        stored = self._put(
            self.metadata_key(query, principal),
            body,
            "metadata write",
            # Opaque gzip object (no Content-Encoding), so no client, proxy or
            # S3-compatible store decompresses it behind our back.
            ContentType="application/gzip",
        )
        if stored:
            self.stats["metadata_uploads"] += 1
        public_notes = [
            record
            for record in (public_note_dict(note) for note in notes)
            if record is not None
        ]
        public_payload = dict(payload, notes=public_notes)
        try:
            public_body = gzip.compress(
                json.dumps(public_payload, sort_keys=True, default=str).encode("utf-8")
            )
        except Exception as exc:  # noqa: BLE001
            self.warn(f"S3 cache: could not serialize public metadata ({exc}).")
            return stored
        if self._put(
            self.public_metadata_key(query),
            public_body,
            "metadata write",
            ContentType="application/gzip",
        ):
            self.stats["public_metadata_uploads"] += 1
        return stored


def open_cache(
    config: Optional[S3CacheConfig],
    warn: Callable[[str], None] = print,
    client_factory: Optional[Callable[[S3CacheConfig], object]] = None,
) -> Optional[S3Cache]:
    """Create the cache, or warn and return None if the client can't be built."""
    if config is None:
        return None
    try:
        client = (client_factory or create_s3_client)(config)
    except ImportError:
        warn(
            "S3 cache is configured but boto3 is not installed; install "
            "`openreview_downloader[s3]`. Continuing without the cache."
        )
        return None
    except Exception as exc:  # noqa: BLE001
        warn(
            f"S3 cache could not be initialised ({type(exc).__name__}: {exc}). "
            "Continuing without the cache."
        )
        return None
    return S3Cache(config, client, warn=warn)
