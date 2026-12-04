#!/usr/bin/env python3

import argparse
import getpass
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Pattern, Sequence, Tuple

from tqdm import tqdm

from . import s3cache

# Environment variables can override defaults.
DEFAULT_VENUE_ID = os.environ.get("VENUE_ID", "NeurIPS.cc/2025/Conference")
ALL_DECISIONS_TOKEN = "all"
VALID_DECISIONS = {"oral", "spotlight", "accepted", "rejected"}
REJECTED_SUFFIXES = ("Rejected_Submission", "Desk_Rejected")
SEARCHABLE_FIELDS = (
    "number",
    "id",
    "decision",
    "title",
    "authors",
    "abstract",
    "keywords",
    "venue",
    "venueid",
)
AUTH_SERVICE = "openreview_downloader"
AUTH_CONFIG_ENV = "ORDL_AUTH_FILE"
AUTH_CONFIG_FILENAME = "auth.json"
API_BASEURL = "https://api2.openreview.net"


def auth_config_path() -> Path:
    """Return the path used to remember the OpenReview username."""
    override = os.environ.get(AUTH_CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    base_dir = Path(
        os.environ.get(
            "XDG_CONFIG_HOME",
            Path.home() / ".config",
        )
    )
    return base_dir / "openreview_downloader" / AUTH_CONFIG_FILENAME


def load_auth_config() -> Dict[str, str]:
    path = auth_config_path()
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def write_auth_config(config: Dict[str, str]) -> None:
    path = auth_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def delete_auth_config() -> None:
    try:
        auth_config_path().unlink()
    except FileNotFoundError:
        pass


def load_keyring():
    try:
        import keyring
    except Exception:  # noqa: BLE001
        return None
    return keyring


def save_credentials(username: str, password: str) -> str:
    """Save credentials and return the storage backend name."""
    keyring = load_keyring()
    if keyring is not None:
        try:
            keyring.set_password(AUTH_SERVICE, username, password)
            write_auth_config(
                {"username": username, "password_storage": "keyring"}
            )
            return "keyring"
        except Exception:  # noqa: BLE001
            pass

    write_auth_config(
        {
            "username": username,
            "password": password,
            "password_storage": "file",
        }
    )
    return "file"


def load_saved_credentials() -> Tuple[Optional[str], Optional[str], Optional[str]]:
    config = load_auth_config()
    username = config.get("username")
    if not username:
        return None, None, None

    storage = config.get("password_storage", "file")
    if storage == "keyring":
        keyring = load_keyring()
        if keyring is None:
            return username, None, storage
        try:
            password = keyring.get_password(AUTH_SERVICE, username)
        except Exception:  # noqa: BLE001
            password = None
        return username, password, storage

    return username, config.get("password"), storage


def clear_saved_credentials() -> bool:
    username, _password, storage = load_saved_credentials()
    removed = bool(username)
    if username and storage == "keyring":
        keyring = load_keyring()
        if keyring is not None:
            try:
                keyring.delete_password(AUTH_SERVICE, username)
            except Exception:  # noqa: BLE001
                pass
    delete_auth_config()
    return removed


def prompt_input(label: str) -> str:
    print(label, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip()


def prompt_credentials() -> Tuple[Optional[str], Optional[str]]:
    if not sys.stdin.isatty():
        return None, None
    username = prompt_input("OpenReview email: ")
    password = getpass.getpass("OpenReview password: ", stream=sys.stderr)
    if not username or not password:
        return None, None
    return username, password


def resolve_credentials(
    *, allow_prompt: bool = True
) -> Tuple[Optional[str], Optional[str], str]:
    """Resolve OpenReview credentials in env, saved auth, then prompt order."""
    env_username = os.environ.get("OPENREVIEW_USERNAME")
    env_password = os.environ.get("OPENREVIEW_PASSWORD")
    if env_username and env_password:
        return env_username, env_password, "environment"

    if env_username or env_password:
        print(
            "Ignoring incomplete OpenReview environment credentials; set both "
            "OPENREVIEW_USERNAME and OPENREVIEW_PASSWORD.",
            file=sys.stderr,
        )

    username, password, storage = load_saved_credentials()
    if username and password:
        return username, password, storage or "saved"

    if username and not password:
        print(
            "Saved OpenReview username found, but the password could not be "
            "loaded. Run `ordl auth` to refresh credentials.",
            file=sys.stderr,
        )

    if allow_prompt:
        username, password = prompt_credentials()
        if username and password:
            return username, password, "prompt"

    return None, None, "anonymous"


def build_client(
    credentials: Optional[Tuple[Optional[str], Optional[str], str]] = None,
    *,
    allow_prompt: bool = True,
):
    """Return an OpenReview client, optionally authenticated."""
    import openreview

    username, password, _source = credentials or resolve_credentials(
        allow_prompt=allow_prompt
    )
    return openreview.api.OpenReviewClient(
        baseurl=API_BASEURL,
        username=username,
        password=password,
    )


class ClientInitError(Exception):
    """Creating (and signing in) the OpenReview client failed."""


class LazyClient:
    """Create the OpenReview client (and sign in) only when first needed.

    With a warm S3 cache a repeated run never talks to OpenReview at all, not
    even to log in.
    """

    def __init__(self, factory) -> None:
        self._factory = factory
        self._client = None
        self._error: Optional[ClientInitError] = None

    @property
    def initialized(self) -> bool:
        return self._client is not None

    def get(self):
        if self._client is None:
            if self._error is not None:
                raise self._error
            try:
                self._client = self._factory()
            except Exception as exc:  # noqa: BLE001
                self._error = ClientInitError(str(exc))
                raise self._error from exc
        return self._client

    def __getattr__(self, name: str):
        return getattr(self.get(), name)


def credentials_principal(
    credentials: Tuple[Optional[str], Optional[str], str]
) -> str:
    """Cache scope for the OpenReview identity that will fetch the data."""
    username, password, _source = credentials
    return s3cache.principal_scope(username if username and password else None)


class Identity:
    """Who this run talks to OpenReview as; may sign in partway through.

    With the S3 cache, ``ordl`` starts without prompting and only asks for
    credentials once something is not cached, so the cache scope (principal)
    can change during a run.
    """

    def __init__(self, credentials: Tuple[Optional[str], Optional[str], str]) -> None:
        self.set(credentials)

    def set(self, credentials: Tuple[Optional[str], Optional[str], str]) -> None:
        self.credentials = credentials
        self.principal = credentials_principal(credentials)

    @property
    def signed_in(self) -> bool:
        return self.principal != s3cache.ANONYMOUS_PRINCIPAL


def scope_of(principal) -> str:
    """The cache principal now, for a fixed string or a live ``Identity``."""
    return principal.principal if isinstance(principal, Identity) else principal


def needs_sign_in(exc: Exception) -> bool:
    """OpenReview refused the request because nobody is signed in."""
    return isinstance(exc, ClientInitError) or is_challenge_required(exc)


def conference_dir(venue_id: str) -> Path:
    """Pick a readable directory name from the venue id."""
    parts = venue_id.split("/")
    short_name = parts[0].split(".")[0] if parts else ""
    year = next((p for p in parts if p.isdigit()), "")
    if short_name and year:
        slug = f"{short_name}{year}".lower()
    else:
        slug = venue_id.replace("/", "_").lower()
    return Path("downloads") / slug


def sanitize_title(title: str, max_words: int = 5) -> str:
    cleaned = "".join(c for c in title if c.isalnum() or c in " _-")
    words = cleaned.split()[:max_words]
    cleaned = "_".join(words)
    return cleaned[:120] or "paper"


def stringify_value(value) -> str:
    if isinstance(value, (list, tuple, set)):
        return ", ".join(stringify_value(item) for item in value if item)
    if isinstance(value, dict):
        return ", ".join(
            f"{key}: {stringify_value(val)}" for key, val in value.items() if val
        )
    return str(value) if value else ""


def content_value(note, key: str) -> str:
    raw_value = note.content.get(key, "")
    if isinstance(raw_value, dict):
        raw_value = raw_value.get("value") or ""
    return stringify_value(raw_value)


def presentation_type(note) -> Optional[str]:
    """Return 'oral' or 'spotlight' if the note matches, else None."""
    venue_text = content_value(note, "venue").lower()
    decision_text = content_value(note, "decision").lower()
    combined = f"{venue_text} {decision_text}"
    if "oral" in combined:
        return "oral"
    if "spotlight" in combined:
        return "spotlight"
    return None


def note_decision(note, venue_id: str) -> Optional[str]:
    venueid = content_value(note, "venueid")
    label = presentation_type(note)

    if venueid == venue_id:
        return label or "accepted"

    lowered_vid = venueid.lower()
    if venueid.startswith(f"{venue_id}/") and (
        "reject" in lowered_vid or "desk" in lowered_vid
    ):
        return "rejected"

    combined_text = (
        f"{content_value(note, 'venue')} {content_value(note, 'decision')}"
    ).lower()
    if "reject" in combined_text:
        return "rejected"

    return label


def paper_path(note, category: str, base_dir: Path, max_filename_words: int = 5) -> Path:
    title = content_value(note, "title")
    fname_parts = []
    if getattr(note, "number", None) is not None:
        fname_parts.append(f"{note.number:05d}")
    safe_title = sanitize_title(title, max_filename_words)
    fname_parts.append(safe_title)
    fname = "_".join([p for p in fname_parts if p]) + ".pdf"
    return base_dir / category / fname


def parse_decisions(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    invalid = [p for p in parts if p not in VALID_DECISIONS | {ALL_DECISIONS_TOKEN}]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"Unknown decisions: {', '.join(sorted(set(invalid)))}."
        )
    ordered = []
    for part in parts:
        if part == ALL_DECISIONS_TOKEN:
            expanded = ["accepted", "rejected"]
        else:
            expanded = [part]
        for decision in expanded:
            if decision not in ordered:
                ordered.append(decision)
    return ordered


def parse_nonnegative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return value


def parse_positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or greater")
    return value


def compile_regexes(
    patterns: Iterable[str], case_sensitive: bool
) -> List[Pattern[str]]:
    flags = 0 if case_sensitive else re.IGNORECASE
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, flags))
        except re.error as exc:
            raise argparse.ArgumentTypeError(
                f"Invalid regex {pattern!r}: {exc}"
            ) from exc
    return compiled


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download, list, and search OpenReview papers by decision."
    )
    parser.add_argument(
        "decisions",
        nargs="?",
        help=(
            "Comma-separated list of decisions to select "
            "(oral,spotlight,accepted,rejected,all)."
        ),
    )
    parser.add_argument(
        "--venue-id",
        default=DEFAULT_VENUE_ID,
        help="OpenReview venue id (default: NeurIPS 2025 Conference or env VENUE_ID).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory (default: downloads/<venue>/).",
    )
    parser.add_argument(
        "--no-skip-existing",
        dest="skip_existing",
        action="store_false",
        help="Re-download even if the file already exists.",
    )
    parser.add_argument(
        "--info",
        action="store_true",
        help="Print decision counts for the venue and exit.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List selected papers and exit without downloading.",
    )
    parser.add_argument(
        "--head",
        type=parse_nonnegative_int,
        metavar="N",
        help=(
            "Limit the selected papers to the first N. With --list this previews "
            "the head; during download this downloads only the first N matches."
        ),
    )
    parser.add_argument(
        "--search",
        "--grep",
        dest="search_terms",
        action="append",
        default=[],
        metavar="TEXT",
        help=(
            "Case-insensitive text search over title, authors, abstract, keywords, "
            "decision, venue, id, and paper number. Repeat to require multiple terms."
        ),
    )
    parser.add_argument(
        "--regex",
        dest="regex_patterns",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "Regex search over the same fields as --search. Repeat to require "
            "multiple patterns."
        ),
    )
    parser.add_argument(
        "--case-sensitive",
        action="store_true",
        help="Make --search and --regex matching case-sensitive.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "jsonl"),
        default="text",
        help="Output format for --list (default: text).",
    )
    parser.add_argument(
        "--with-abstract",
        action="store_true",
        help="Include abstract and TLDR in --list text output.",
    )
    parser.add_argument(
        "--max-filename-words",
        type=parse_positive_int,
        default=5,
        metavar="N",
        help=(
            "Maximum number of title words to keep in downloaded PDF filenames; "
            "extra words are dropped (default: 5)."
        ),
    )
    parser.add_argument(
        "--on-rate-limit",
        choices=("wait", "exit"),
        default="wait",
        help=(
            "What to do when OpenReview's hourly PDF download quota is used up: "
            "wait for it to reset and continue (default), or exit so you can "
            "re-run later (existing files are skipped)."
        ),
    )
    cache_group = parser.add_argument_group(
        "S3 cache",
        "Optional private S3 read-through/write-through cache for PDFs and "
        "OpenReview metadata. Every option can also be set with the matching "
        "ORDL_S3_CACHE_* environment variable or, without secrets, in "
        "~/.config/openreview_downloader/cache.json (XDG_CONFIG_HOME, "
        "ORDL_CACHE_FILE); flags beat env, env beats the file. Credentials come from the "
        "standard AWS chain (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, "
        "AWS_PROFILE, instance roles) or ORDL_S3_CACHE_ACCESS_KEY_ID/"
        "ORDL_S3_CACHE_SECRET_ACCESS_KEY; they are never taken as flags.",
    )
    cache_group.add_argument(
        "--s3-cache-bucket",
        metavar="BUCKET",
        help=f"Enable the cache in this bucket (env {s3cache.ENV_BUCKET}).",
    )
    cache_group.add_argument(
        "--s3-cache-prefix",
        metavar="PREFIX",
        help=(
            f"Key prefix inside the bucket (default: {s3cache.DEFAULT_PREFIX}; "
            f"env {s3cache.ENV_PREFIX})."
        ),
    )
    cache_group.add_argument(
        "--s3-cache-endpoint-url",
        metavar="URL",
        help=(
            "Endpoint for S3-compatible storage, e.g. "
            f"https://fsn1.your-objectstorage.com (env {s3cache.ENV_ENDPOINT_URL})."
        ),
    )
    cache_group.add_argument(
        "--s3-cache-region",
        metavar="REGION",
        help=f"Bucket region (env {s3cache.ENV_REGION}, else AWS defaults).",
    )
    cache_group.add_argument(
        "--s3-cache-profile",
        metavar="PROFILE",
        help=f"AWS config/credentials profile to use (env {s3cache.ENV_PROFILE}).",
    )
    cache_group.add_argument(
        "--metadata-ttl",
        metavar="DURATION",
        help=(
            "Reuse cached OpenReview metadata younger than this, e.g. 3600, 30m, "
            "6h, 2d (default: 6h; env "
            f"{s3cache.ENV_METADATA_TTL}). 0 always refreshes metadata from "
            "OpenReview and updates the cache."
        ),
    )
    cache_group.add_argument(
        "--no-s3-cache",
        action="store_true",
        help="Ignore any S3 cache configuration (flags, env, cache file) for this run.",
    )
    parser.set_defaults(skip_existing=True)

    args = parser.parse_args()
    try:
        parsed_decisions = parse_decisions(args.decisions)
        args.regexes = compile_regexes(args.regex_patterns, args.case_sensitive)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    try:
        args.s3_cache_notices = []
        args.s3_cache_config = s3cache.config_from_sources(
            args, os.environ, args.s3_cache_notices
        )
    except s3cache.CacheConfigError as exc:
        parser.error(f"S3 cache: {exc}")

    inspection_requested = bool(
        args.info
        or args.list
        or args.head is not None
        or args.search_terms
        or args.regex_patterns
    )
    if not parsed_decisions:
        if args.info:
            parsed_decisions = []
        elif inspection_requested:
            parsed_decisions = ["accepted"]
            args.list = True
        else:
            parser.error(
                "DECISIONS is required unless --info or a listing/search option "
                "is provided."
            )

    args.decisions = parsed_decisions
    return args


def note_search_fields(note, category: str) -> List[Tuple[str, str]]:
    number = getattr(note, "number", None)
    fields = {
        "number": str(number) if number is not None else "",
        "id": getattr(note, "id", ""),
        "decision": category,
        "title": content_value(note, "title"),
        "authors": content_value(note, "authors"),
        "abstract": content_value(note, "abstract"),
        "keywords": content_value(note, "keywords"),
        "venue": content_value(note, "venue"),
        "venueid": content_value(note, "venueid"),
    }
    return [(field, fields[field]) for field in SEARCHABLE_FIELDS if fields[field]]


def snippet(text: str, start: int, end: int, context: int = 60) -> str:
    left = max(0, start - context)
    right = min(len(text), end + context)
    prefix = "..." if left > 0 else ""
    suffix = "..." if right < len(text) else ""
    return f"{prefix}{text[left:start]}[{text[start:end]}]{text[end:right]}{suffix}"


def text_match_details(
    fields: Sequence[Tuple[str, str]], term: str, case_sensitive: bool
) -> Tuple[int, Optional[Dict[str, object]]]:
    if not term:
        return 0, None

    needle = term if case_sensitive else term.lower()
    total = 0
    first_match: Optional[Dict[str, object]] = None
    for field, text in fields:
        haystack = text if case_sensitive else text.lower()
        start = haystack.find(needle)
        if start == -1:
            continue
        count = haystack.count(needle)
        total += count
        if first_match is None:
            first_match = {
                "field": field,
                "query": term,
                "count": count,
                "snippet": snippet(text, start, start + len(term)),
            }
    return total, first_match


def regex_match_details(
    fields: Sequence[Tuple[str, str]], regex: Pattern[str]
) -> Tuple[int, Optional[Dict[str, object]]]:
    total = 0
    first_match: Optional[Dict[str, object]] = None
    for field, text in fields:
        matches = list(regex.finditer(text))
        if not matches:
            continue
        total += len(matches)
        if first_match is None:
            match = matches[0]
            first_match = {
                "field": field,
                "pattern": regex.pattern,
                "count": len(matches),
                "snippet": snippet(text, match.start(), match.end()),
            }
    return total, first_match


def note_match_info(
    note, category: str, args: argparse.Namespace
) -> Optional[Dict[str, object]]:
    fields = note_search_fields(note, category)
    details = []
    total_hits = 0

    for term in args.search_terms:
        count, detail = text_match_details(fields, term, args.case_sensitive)
        if count == 0:
            return None
        total_hits += count
        if detail:
            details.append(detail)

    for regex in args.regexes:
        count, detail = regex_match_details(fields, regex)
        if count == 0:
            return None
        total_hits += count
        if detail:
            details.append(detail)

    return {"hit_count": total_hits, "details": details}


def has_search_filters(args: argparse.Namespace) -> bool:
    return bool(args.search_terms or args.regexes)


def filter_selected(
    selected: Sequence[Tuple[object, str, Path]], args: argparse.Namespace
) -> List[Tuple[object, str, Path, Optional[Dict[str, object]]]]:
    filtered = []
    for note, category, path in selected:
        match_info = note_match_info(note, category, args)
        if has_search_filters(args) and match_info is None:
            continue
        filtered.append((note, category, path, match_info))
    return filtered


def paper_record(
    note, category: str, path: Path, match_info: Optional[Dict[str, object]],
    with_abstract: bool = False,
) -> Dict[str, object]:
    record = {
        "number": getattr(note, "number", None),
        "id": getattr(note, "id", ""),
        "decision": category,
        "title": content_value(note, "title"),
        "authors": content_value(note, "authors"),
        "keywords": content_value(note, "keywords"),
        "venue": content_value(note, "venue"),
        "venueid": content_value(note, "venueid"),
        "pdf_path": str(path),
        "match_count": match_info["hit_count"] if match_info else 0,
        "matches": match_info["details"] if match_info else [],
    }
    if with_abstract:
        record["abstract"] = content_value(note, "abstract")
        record["tldr"] = content_value(note, "TLDR")
    return record


def format_paper_line(note, category: str) -> str:
    number = getattr(note, "number", None)
    number_part = f"{number:05d}" if isinstance(number, int) else "-----"
    return f"{number_part} [{category}] {content_value(note, 'title')}"


def print_selected(
    selected: Sequence[Tuple[object, str, Path, Optional[Dict[str, object]]]],
    total_before_head: int,
    args: argparse.Namespace,
) -> None:
    if args.format == "jsonl":
        summary = {
            "type": "summary",
            "venue_id": args.venue_id,
            "decisions": args.decisions,
            "matched_papers": total_before_head,
            "shown_papers": len(selected),
            "head": args.head,
        }
        print(json.dumps(summary, sort_keys=True))
        for note, category, path, match_info in selected:
            record = paper_record(note, category, path, match_info, args.with_abstract)
            record["type"] = "paper"
            print(json.dumps(record, sort_keys=True))
        return

    print(f"Matched papers: {total_before_head}")
    if args.head is not None:
        print(f"Showing first: {len(selected)}")
    if has_search_filters(args):
        total_hits = sum(
            match_info["hit_count"]
            for _, _, _, match_info in selected
            if match_info
        )
        print(f"Text hits shown: {total_hits}")
    print("---")
    for note, category, path, match_info in selected:
        print(format_paper_line(note, category))
        authors = content_value(note, "authors")
        if authors:
            print(f"  authors: {authors}")
        keywords = content_value(note, "keywords")
        if keywords:
            print(f"  keywords: {keywords}")
        print(f"  id: {getattr(note, 'id', '')}")
        print(f"  pdf: {path}")
        if args.with_abstract:
            abstract = content_value(note, "abstract")
            if abstract:
                print(f"  abstract: {abstract}")
            tldr = content_value(note, "TLDR")
            if tldr:
                print(f"  tldr: {tldr}")
        if match_info:
            for detail in match_info["details"]:
                label = detail.get("query") or detail.get("pattern")
                print(
                    f"  match: {detail['field']} / {label}: "
                    f"{detail['snippet']}"
                )


def split_existing(
    selected: Sequence[Tuple[object, str, Path, Optional[Dict[str, object]]]],
    skip_existing: bool,
) -> Tuple[List[Tuple[object, str, Path, Optional[Dict[str, object]]]], int]:
    if not skip_existing:
        return list(selected), 0
    to_download = []
    existing = 0
    for item in selected:
        path = item[2]
        if path.exists():
            existing += 1
        else:
            to_download.append(item)
    return to_download, existing


def fetch_query_notes(
    client,
    content_query: Dict[str, str],
    cache: Optional["s3cache.S3Cache"] = None,
    principal: str = s3cache.ANONYMOUS_PRINCIPAL,
    cache_ages: Optional[List[float]] = None,
    stale_ages: Optional[List[float]] = None,
) -> List:
    """Fetch one OpenReview note query, through the S3 metadata cache if any.

    If OpenReview can't be asked because nobody is signed in, the newest
    cached snapshot is used even when it is older than the metadata TTL.
    """
    query = {"api": API_BASEURL, "content": dict(content_query)}
    if cache is not None:
        cached = cache.get_metadata(query, scope_of(principal))
        if cached is not None:
            notes, age = cached
            if cache_ages is not None:
                cache_ages.append(age)
            return notes
    try:
        notes = client.get_all_notes(content=dict(content_query))
    except Exception as exc:  # noqa: BLE001
        stale = (
            cache.get_stale_metadata(query, scope_of(principal))
            if cache is not None and needs_sign_in(exc)
            else None
        )
        if stale is None:
            raise
        notes, age = stale
        if stale_ages is not None:
            stale_ages.append(age)
        return notes
    if cache is not None:
        # Evaluated after the request: it may have signed in just now.
        cache.put_metadata(query, scope_of(principal), notes)
    return notes


def fetch_notes(
    client,
    venue_id: str,
    need_rejected: bool,
    cache: Optional["s3cache.S3Cache"] = None,
    principal: str = s3cache.ANONYMOUS_PRINCIPAL,
    cache_ages: Optional[List[float]] = None,
    stale_ages: Optional[List[float]] = None,
) -> Tuple[List, List]:
    def fetch(content_query):
        return fetch_query_notes(
            client, content_query, cache, principal, cache_ages, stale_ages
        )

    accepted = fetch({"venueid": venue_id})
    rejected: List = []
    if need_rejected:
        for suffix in REJECTED_SUFFIXES:
            rejected.extend(fetch({"venueid": f"{venue_id}/{suffix}"}))
    return accepted, rejected


def decision_counts(
    accepted: Sequence, rejected: Sequence, venue_id: str
) -> Dict[str, int]:
    counts = {key: 0 for key in VALID_DECISIONS}
    for note in accepted:
        label = note_decision(note, venue_id)
        if label == "oral":
            counts["oral"] += 1
            counts["accepted"] += 1
        elif label == "spotlight":
            counts["spotlight"] += 1
            counts["accepted"] += 1
        elif label == "accepted":
            counts["accepted"] += 1
    for note in rejected:
        if note_decision(note, venue_id) == "rejected":
            counts["rejected"] += 1
    return counts


def target_category(label: Optional[str], requested: set) -> Optional[str]:
    if label == "oral":
        if "oral" in requested:
            return "oral"
        if "accepted" in requested:
            return "accepted"
    elif label == "spotlight":
        if "spotlight" in requested:
            return "spotlight"
        if "accepted" in requested:
            return "accepted"
    elif label == "accepted":
        if "accepted" in requested:
            return "accepted"
    elif label == "rejected" and "rejected" in requested:
        return "rejected"
    return None


def collect_selected(
    accepted: Sequence,
    rejected: Sequence,
    venue_id: str,
    decisions: List[str],
    base_dir: Path,
    max_filename_words: int = 5,
) -> List[Tuple[object, str, Path]]:
    requested = set(decisions)
    selected = []
    seen_ids = set()

    for note in accepted:
        label = note_decision(note, venue_id)
        target = target_category(label, requested)
        if not target or note.id in seen_ids:
            continue
        path = paper_path(note, target, base_dir, max_filename_words)
        selected.append((note, target, path))
        seen_ids.add(note.id)

    for note in rejected:
        target = target_category("rejected", requested)
        if not target or note.id in seen_ids:
            continue
        path = paper_path(note, target, base_dir, max_filename_words)
        selected.append((note, target, path))
        seen_ids.add(note.id)

    return selected


def venue_label(venue_id: str) -> str:
    """Readable venue name, e.g. NeurIPS.cc/2026/Conference -> NeurIPS 2026."""
    parts = venue_id.split("/")
    short_name = parts[0].split(".")[0] if parts else venue_id
    year = next((p for p in parts if p.isdigit()), "")
    return " ".join(part for part in (short_name, year) if part) or venue_id


def print_info(venue_id: str, counts: Dict[str, int]) -> None:
    print(venue_label(venue_id))
    print("---")
    print(f"Oral: {counts['oral']}")
    print(f"Spotlight: {counts['spotlight']}")
    print(f"Accepted: {counts['accepted']}")
    print(f"Rejected: {counts['rejected']}")


def status(message: str, args: argparse.Namespace) -> None:
    stream = sys.stderr if args.list and args.format == "jsonl" else sys.stdout
    print(message, file=stream)


def use_color(stream=None) -> bool:
    stream = stream or sys.stdout
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty()) and not os.environ.get("NO_COLOR")


def transient_status(message: str) -> None:
    """Show a status line that the next output overwrites (on a terminal)."""
    if use_color():
        print(f"\033[2m{message}\033[0m", end="\r", flush=True)
    else:
        print(message)


def clear_transient_status() -> None:
    if use_color():
        print("\r\033[K", end="", flush=True)


def decisions_phrase(decisions: Sequence[str]) -> str:
    names = list(decisions)
    if not names:
        return ""
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    if all(name in ("oral", "spotlight") for name in names):
        joined = f"accepted {joined}"
    return joined


def download_heading(
    count: int, decisions: Sequence[str], venue_id: str, already_present: int = 0
) -> str:
    noun = "submission" if count == 1 else "submissions"
    heading = (
        f"Downloading {count} {decisions_phrase(decisions)} {noun} "
        f"from {venue_label(venue_id)}"
    )
    if already_present:
        heading += f" ({already_present} already downloaded)"
    return heading


def paper_line(category: str, path: Path, color: bool = False, width: int = 0) -> str:
    """One output line per saved PDF: `[oral] 12345_Title_Words.pdf`."""
    tag = f"[{category}]"
    name = path.name
    available = width - len(tag) - 1 if width else 0
    if available and len(name) > available:
        suffix = path.suffix
        keep = max(1, available - len(suffix) - 1)
        name = f"{name[:keep]}\u2026{suffix}"
    if color:
        tag = f"\033[36m{tag}\033[0m"
    return f"{tag} {name}"


def parse_auth_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ordl auth",
        description="Save, inspect, or remove OpenReview credentials.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("login", "status", "logout"),
        default="login",
        help="Auth action to run (default: login).",
    )
    parser.add_argument(
        "--username",
        help="OpenReview account email. Prompted when omitted.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the OpenReview password from stdin instead of prompting.",
    )
    return parser.parse_args(argv)


def read_password_for_auth(args: argparse.Namespace) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    return getpass.getpass("OpenReview password: ", stream=sys.stderr)


def auth_login(args: argparse.Namespace) -> None:
    username = args.username
    if not username:
        username = prompt_input("OpenReview email: ")
    password = read_password_for_auth(args)

    if not username or not password:
        raise SystemExit("OpenReview email and password are required.")

    storage = save_credentials(username, password)
    if storage == "keyring":
        print("OpenReview credentials saved in the system keyring.")
    else:
        print(f"OpenReview credentials saved in {auth_config_path()}.")
        print(
            "Warning: no usable system keyring was available, so the password "
            "was saved in a local config file."
        )


def auth_status() -> None:
    env_username = os.environ.get("OPENREVIEW_USERNAME")
    env_password = os.environ.get("OPENREVIEW_PASSWORD")
    if env_username and env_password:
        print("OpenReview credentials: environment")
        print(f"Username: {env_username}")
        return

    username, password, storage = load_saved_credentials()
    if username and password:
        print(f"OpenReview credentials: {storage or 'saved'}")
        print(f"Username: {username}")
        return

    if username:
        print("OpenReview credentials: incomplete saved credentials")
        print(f"Username: {username}")
        print("Run `ordl auth` to refresh them.")
        return

    print("OpenReview credentials: not configured")
    print("Run `ordl auth` to save credentials, or set environment variables.")


def auth_logout() -> None:
    removed = clear_saved_credentials()
    if removed:
        print("Saved OpenReview credentials removed.")
    else:
        print("No saved OpenReview credentials found.")


def auth_main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_auth_args(argv)
    if args.action == "status":
        auth_status()
    elif args.action == "logout":
        auth_logout()
    else:
        auth_login(args)


def is_challenge_required(exc: Exception) -> bool:
    return "ChallengeRequiredError" in str(exc)


def challenge_message() -> str:
    return (
        "OpenReview requires authenticated or challenge-verified API access for "
        "this request. Run `ordl auth` to save OpenReview credentials, or set "
        "OPENREVIEW_USERNAME and OPENREVIEW_PASSWORD in the environment."
    )


class RateLimited(Exception):
    """OpenReview refused a request because the account's quota is used up."""

    def __init__(self, wait_seconds: float, limit: Optional[int] = None):
        super().__init__(f"rate limited for {wait_seconds:.0f}s")
        self.wait_seconds = wait_seconds
        self.limit = limit


class ChallengeRequired(Exception):
    """OpenReview demands authentication or a browser challenge."""


class Quota:
    """Last rate-limit state reported by OpenReview for PDF downloads."""

    def __init__(self) -> None:
        self.limit: Optional[int] = None
        self.remaining: Optional[int] = None
        self.window_seconds: Optional[int] = None

    def update(self, headers) -> None:
        limit = _header_int(headers, "ratelimit-limit", "x-ratelimit-limit")
        remaining = _header_int(headers, "ratelimit-remaining", "x-ratelimit-remaining")
        policy = headers.get("ratelimit-policy") or ""
        match = re.search(r"w=(\d+)", policy)
        if limit is not None:
            self.limit = limit
        if remaining is not None:
            self.remaining = remaining
        if match:
            self.window_seconds = int(match.group(1))


def _header_int(headers, *names: str) -> Optional[int]:
    for name in names:
        value = headers.get(name)
        if value is None:
            continue
        try:
            return int(str(value).split(",")[0].strip())
        except ValueError:
            continue
    return None


def format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def rate_limit_wait_seconds(response, now: Optional[float] = None) -> float:
    """Return how long OpenReview asks us to wait after a 429 response."""
    import time
    from datetime import datetime

    now = time.time() if now is None else now
    retry_after = response.headers.get("retry-after")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass
    try:
        details = response.json().get("details") or {}
    except ValueError:
        details = {}
    reset_time = details.get("resetTime")
    if reset_time:
        try:
            reset = datetime.fromisoformat(str(reset_time).replace("Z", "+00:00"))
            return max(0.0, reset.timestamp() - now)
        except ValueError:
            pass
    reset_header = _header_int(response.headers, "ratelimit-reset")
    if reset_header is not None:
        return float(reset_header)
    return 3600.0


def build_pdf_session():
    """HTTP session for PDF downloads that never sleeps silently on HTTP 429.

    openreview-py's own session honours Retry-After on 429, which makes the CLI
    look frozen for up to an hour once the per-account PDF quota is used up.
    """
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET"],
        respect_retry_after_header=False,
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def fetch_pdf(client, session, note_id: str, quota: Quota) -> bytes:
    """Download one PDF, raising RateLimited / ChallengeRequired as needed."""
    response = session.get(
        f"{client.baseurl}/attachment",
        params={"name": "pdf", "id": note_id},
        headers=client.headers,
        timeout=(30, 300),
    )
    quota.update(response.headers)
    if response.status_code == 429:
        raise RateLimited(rate_limit_wait_seconds(response), quota.limit)
    if response.status_code == 200:
        content = response.content
        expected = _header_int(response.headers, "content-length")
        if expected is not None and "content-encoding" not in {
            str(name).lower() for name in response.headers
        } and len(content) != expected:
            raise RuntimeError(
                f"incomplete download ({len(content)} of {expected} bytes)"
            )
        return content
    message = response.text[:500]
    if response.status_code == 403 and "ChallengeRequiredError" in message:
        raise ChallengeRequired(message)
    raise RuntimeError(f"HTTP {response.status_code}: {message}")


def wait_with_countdown(seconds: float, sleep=None) -> None:
    import time
    from datetime import datetime, timedelta

    sleep = sleep or time.sleep
    resume_at = (datetime.now() + timedelta(seconds=seconds)).strftime("%H:%M")
    total = int(seconds) + 1
    with tqdm(
        total=total,
        desc=f"Rate limited; resuming at {resume_at}",
        unit="s",
        leave=False,
        bar_format="{desc} ({remaining} left)",
    ) as countdown:
        for _ in range(total):
            sleep(1)
            countdown.update(1)


class DownloadProgress(tqdm):
    """Minimal bar: a filled segment over a dim track, then count and ETA."""

    bar_width = 30
    use_color = False

    @property
    def format_dict(self):
        info = super().format_dict
        total = info.get("total") or 0
        filled = int(round(self.bar_width * info["n"] / total)) if total else 0
        done = "\u2501" * filled
        rest = "\u2500" * (self.bar_width - filled)
        if self.use_color:
            info["progress_bar"] = f"\033[32m{done}\033[90m{rest}\033[0m"
        else:
            info["progress_bar"] = done + rest
        return info


def current_note_for_upload(client, note, warn=None):
    """Return the note as OpenReview has it now, if it still has our revision.

    ``/attachment`` always serves the *current* PDF, while ``note`` may come
    from cached (or simply older) metadata. The bytes are uploaded under a
    revision key only after the note's PDF reference is confirmed unchanged
    after the download. Otherwise (or if the check fails) they are kept
    locally and not cached. Only cache misses pay for this check; warm hits
    stay free of OpenReview requests.
    """
    expected = s3cache.note_pdf_ref(note)
    try:
        current = client.get_note(note.id)
    except Exception as exc:  # noqa: BLE001
        if warn:
            warn(
                f"S3 cache: could not confirm the PDF revision of {note.id} "
                f"({exc}); not caching it."
            )
        return None
    if not expected or s3cache.note_pdf_ref(current) != expected:
        if warn:
            warn(
                f"S3 cache: {note.id} has a newer PDF revision than the listing "
                "used for this run; saved locally but not cached."
            )
        return None
    return current


def save_pdf(path: Path, pdf_bytes: bytes) -> bool:
    """Write a PDF atomically; report and return False on failure."""
    try:
        tmp_path = path.with_suffix(path.suffix + ".part")
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(pdf_bytes)
        tmp_path.replace(path)
        return True
    except Exception as exc:  # noqa: BLE001
        tqdm.write(f"Failed to save {path}: {exc}")
        return False


def download_papers(
    client,
    to_download,
    *,
    on_rate_limit: str = "wait",
    session=None,
    sleep=None,
    cache: Optional["s3cache.S3Cache"] = None,
    principal: "str | Identity" = s3cache.ANONYMOUS_PRINCIPAL,
) -> int:
    """Download selected papers; return the number saved this run.

    With an S3 cache, every paper is first looked up in the cache, so cached
    papers are saved before any OpenReview rate-limit wait; only misses are
    fetched from OpenReview and then written through to the cache.
    """
    quota = Quota()
    saved = 0
    warned_about_quota = False

    import shutil

    color = use_color()
    width = shutil.get_terminal_size().columns if color else 0
    progress = DownloadProgress(
        total=len(to_download),
        unit="paper",
        bar_format="{progress_bar} {n_fmt}/{total_fmt} \u00b7 ETA {remaining}",
    )
    progress.use_color = use_color(sys.stderr)

    def report_saved(category: str, path: Path) -> None:
        tqdm.write(paper_line(category, path, color=color, width=width))

    upstream = []
    for item in to_download:
        note, category, path, _match_info = item
        if not s3cache.note_pdf_ref(note):
            tqdm.write(f"Skipping {note.id}: no pdf field")
            progress.update(1)
            continue
        cached = cache.get_pdf(note, scope_of(principal)) if cache is not None else None
        if cached is None:
            upstream.append(item)
            continue
        if save_pdf(path, cached):
            saved += 1
            report_saved(category, path)
        progress.update(1)

    if upstream:
        session = session or build_pdf_session()
    # After waiting out a rate limit, another ordl run sharing the cache may
    # have stored the papers we still need, so look in the cache again first.
    recheck_cache = False
    for index, (note, category, path, _match_info) in enumerate(upstream):
        if recheck_cache and cache is not None:
            cached = cache.get_pdf(note, scope_of(principal))
            if cached is not None:
                if save_pdf(path, cached):
                    saved += 1
                    report_saved(category, path)
                progress.update(1)
                continue

        from_cache = False
        while True:
            try:
                pdf_bytes = fetch_pdf(client, session, note.id, quota)
                break
            except ClientInitError as exc:
                progress.close()
                if is_challenge_required(exc):
                    raise SystemExit(challenge_message()) from None
                raise SystemExit(f"Could not connect to OpenReview: {exc}") from None
            except RateLimited as exc:
                limit_text = (
                    f" ({exc.limit} PDFs per {format_duration(quota.window_seconds)})"
                    if exc.limit and quota.window_seconds
                    else ""
                )
                message = (
                    f"OpenReview PDF download quota reached{limit_text}. "
                    f"Saved {saved} papers this run."
                )
                if on_rate_limit == "exit":
                    progress.close()
                    raise SystemExit(
                        f"{message} Quota resets in {format_duration(exc.wait_seconds)}; "
                        "re-run the same command then to resume (existing files are "
                        "skipped)."
                    )
                tqdm.write(
                    f"{message} Waiting {format_duration(exc.wait_seconds)} for the "
                    "quota to reset. Press Ctrl+C to stop; re-running resumes."
                )
                wait_with_countdown(exc.wait_seconds + 5, sleep=sleep)
                recheck_cache = True
                if cache is not None:
                    cached = cache.get_pdf(note, scope_of(principal))
                    if cached is not None:
                        pdf_bytes = cached
                        from_cache = True
                        break
            except ChallengeRequired:
                progress.close()
                raise SystemExit(challenge_message()) from None
            except Exception as exc:  # noqa: BLE001
                tqdm.write(f"Failed to fetch {note.id}: {exc}")
                pdf_bytes = None
                break

        if pdf_bytes is not None:
            # Same strict check as the cache: an empty, non-PDF or truncated
            # body is never saved, so it can't become a "present" local file
            # that later runs skip.
            problem = s3cache.pdf_problem(pdf_bytes)
            if problem:
                tqdm.write(f"Failed to fetch {note.id}: {problem}")
                pdf_bytes = None

        if pdf_bytes is None or not save_pdf(path, pdf_bytes):
            progress.update(1)
            continue

        saved += 1
        if cache is not None and not from_cache and cache.write_enabled:
            # Only bytes fetched from OpenReview in this run are uploaded, and
            # only after the local save, so a slow cache never costs a PDF.
            current = current_note_for_upload(client, note, cache.warn)
            if current is not None:
                cache.put_pdf(current, scope_of(principal), pdf_bytes)
        report_saved(category, path)
        progress.update(1)
        if (
            not warned_about_quota
            and quota.limit
            and quota.remaining is not None
            and quota.window_seconds
        ):
            warned_about_quota = True
            pending = len(upstream) - index - 1
            if pending > quota.remaining:
                windows = (pending - quota.remaining) / quota.limit
                tqdm.write(
                    f"Note: OpenReview allows {quota.limit} PDF downloads per "
                    f"{format_duration(quota.window_seconds)} for this account. "
                    f"{pending} papers remain, so this run will pause for the quota "
                    f"to reset and take roughly "
                    f"{format_duration(windows * quota.window_seconds)} or more."
                )

    progress.close()
    return saved


def main(argv: Optional[Sequence[str]] = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "auth":
        auth_main(raw_argv[1:])
        return

    original_argv = sys.argv
    if argv is not None:
        sys.argv = [original_argv[0], *raw_argv]
    try:
        args = parse_args()
    finally:
        if argv is not None:
            sys.argv = original_argv

    cache = s3cache.open_cache(
        getattr(args, "s3_cache_config", None), warn=cache_warning
    )
    # Without the cache, ask for credentials up front as before. With it, a
    # fully cached run needs no sign-in, so only ask once OpenReview is needed.
    identity = Identity(resolve_credentials(allow_prompt=cache is None))

    def make_client():
        if not identity.signed_in and cache is not None and sys.stdin.isatty():
            tqdm.write(
                "Not everything is in the S3 cache; sign in to OpenReview to "
                "fetch the rest.",
                file=sys.stderr,
            )
            username, password = prompt_credentials()
            if username and password:
                identity.set((username, password, "prompt"))
        return build_client(identity.credentials)

    client = LazyClient(make_client)
    for notice in getattr(args, "s3_cache_notices", []):
        print(notice, file=sys.stderr)
    if cache is not None:
        print(f"Using S3 cache {cache.config.location}", file=sys.stderr)

    base_dir = args.out_dir or conference_dir(args.venue_id)
    if not args.info and not args.list:
        base_dir.mkdir(parents=True, exist_ok=True)

    downloading = not args.info and not args.list
    need_rejected = args.info or "rejected" in args.decisions
    if downloading:
        transient_status(f"Fetching submissions for {args.venue_id}...")
    else:
        status(f"Fetching accepted submissions for {args.venue_id}...", args)
    metadata_ages: List[float] = []
    stale_ages: List[float] = []
    try:
        accepted, rejected = fetch_notes(
            client,
            args.venue_id,
            need_rejected,
            cache=cache,
            principal=identity,
            cache_ages=metadata_ages,
            stale_ages=stale_ages,
        )
    except Exception as exc:  # noqa: BLE001
        if is_challenge_required(exc):
            raise SystemExit(challenge_message()) from None
        if isinstance(exc, ClientInitError):
            raise SystemExit(f"Could not connect to OpenReview: {exc}") from None
        raise
    finally:
        if downloading:
            clear_transient_status()
    if stale_ages:
        print(
            "Using cached OpenReview metadata from S3 "
            f"(fetched {format_duration(max(stale_ages + metadata_ages))} ago). "
            "Sign in with `ordl auth` to refresh it.",
            file=sys.stderr,
        )
    elif metadata_ages:
        print(
            "Using cached OpenReview metadata from S3 "
            f"(fetched {format_duration(max(metadata_ages))} ago).",
            file=sys.stderr,
        )
    if not downloading:
        status(f"Accepted submissions: {len(accepted)}", args)
        if need_rejected:
            status(f"Rejected submissions: {len(rejected)}", args)

    counts = decision_counts(accepted, rejected, args.venue_id)
    if args.info:
        print_info(args.venue_id, counts)
        return

    selected = collect_selected(
        accepted=accepted,
        rejected=rejected,
        venue_id=args.venue_id,
        decisions=args.decisions,
        base_dir=base_dir,
        max_filename_words=args.max_filename_words,
    )
    matched = filter_selected(selected, args)
    total_matches = len(matched)
    selected_for_action = matched[: args.head] if args.head is not None else matched

    if args.list:
        print_selected(selected_for_action, total_matches, args)
        return

    to_download, already_present = split_existing(
        selected_for_action,
        args.skip_existing,
    )
    if has_search_filters(args):
        total_hits = sum(
            match_info["hit_count"]
            for _, _, _, match_info in selected_for_action
            if match_info
        )
        print(f"Matched papers: {total_matches}. Text hits selected: {total_hits}")
    if not to_download:
        print(
            f"Nothing to download: all {already_present} selected papers are "
            f"already in {base_dir}/"
        )
        return

    color = use_color()
    heading = download_heading(
        len(to_download), args.decisions, args.venue_id, already_present
    )
    print(f"\033[1m{heading}\033[0m" if color else heading)
    saved = download_papers(
        client,
        to_download,
        on_rate_limit=args.on_rate_limit,
        cache=cache,
        principal=identity,
    )
    summary = f"Saved {saved} PDF{'' if saved == 1 else 's'} to {base_dir}/"
    if cache is not None and cache.stats["pdf_hits"]:
        summary += f" ({cache.stats['pdf_hits']} from S3 cache)"
    print(f"\033[32m\u2713\033[0m {summary}" if color else summary)


def cache_warning(message: str) -> None:
    tqdm.write(message, file=sys.stderr)


if __name__ == "__main__":
    main()
