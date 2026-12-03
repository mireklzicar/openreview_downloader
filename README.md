[![PyPI - Version](https://img.shields.io/pypi/v/openreview-downloader)](https://pypi.org/project/openreview-downloader/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

# OpenReview Paper Downloader

Simple download, listing, and search of oral, spotlight, accepted, or rejected papers from OpenReview into tidy folders by decision.

Despite the name, this works for **any** OpenReview-hosted conference (NeurIPS, ICLR, ICML, etc.).

## Installation

```bash
pip install openreview_downloader
```

## Usage

The CLI saves PDFs into `downloads/<venue>/<decision>/` with sanitized filenames.

**Available decisions:**
- `oral` – Oral presentations
- `spotlight` – Spotlight presentations
- `accepted` – All accepted papers
- `rejected` – Rejected papers
- `all` – Accepted and rejected papers

### Authentication

Some OpenReview venues require authenticated API access. If `OPENREVIEW_USERNAME` and `OPENREVIEW_PASSWORD` are present in the environment, the CLI uses them automatically and does not prompt.

To save credentials for future runs:

```bash
ordl auth
```

You can also check or clear saved credentials:

```bash
ordl auth status
ordl auth logout
```

When no environment or saved credentials are available, `ordl` asks for your OpenReview email and password interactively before contacting OpenReview. With the [S3 cache](#private-s3-cache-optional) configured, it asks only when something is not cached, so fully cached runs need no sign-in at all.

### Download rate limits

OpenReview caps how many PDFs one account can download per hour (for example 140 per hour; some accounts get fewer). When the quota runs out, `ordl` says so and waits with a countdown until the quota resets, then continues. Large venues (thousands of papers) therefore take many hours.

Use `--on-rate-limit exit` to stop instead of waiting. Re-running the same command later resumes, because PDFs that are already present are skipped.

### Private S3 cache (optional)

`ordl` can read through and write through a private S3 bucket (AWS S3 or any S3-compatible store such as Hetzner Object Storage, MinIO or Cloudflare R2). With the cache configured, a repeated download takes PDFs from the bucket instead of OpenReview. They don't count against your PDF quota, and other machines or teammates that share the bucket benefit too. OpenReview metadata (the submission lists) is cached as well, so a repeated download with fresh metadata and cached PDFs makes **no OpenReview requests at all, not even a login**. You don't even need OpenReview credentials for it: without them, `ordl` reads the world-readable snapshot of the listing that any signed-in run publishes, and asks you to sign in only when a paper or listing is missing from the cache.

Install the optional dependency:

```bash
pip install 'openreview_downloader[s3]'
```

Configure it with environment variables (or the matching flags):

```bash
export ORDL_S3_CACHE_BUCKET=my-ordl-cache
export ORDL_S3_CACHE_PREFIX=ordl-cache                           # optional, this is the default
export ORDL_S3_CACHE_ENDPOINT_URL=https://fsn1.your-objectstorage.com  # only for non-AWS S3
export ORDL_S3_CACHE_REGION=fsn1                                 # optional
export ORDL_S3_CACHE_METADATA_TTL=6h                             # optional, this is the default

ordl spotlight --venue-id NeurIPS.cc/2026/Conference
```

| Setting | Flag | Environment | Default |
| --- | --- | --- | --- |
| Bucket (enables the cache) | `--s3-cache-bucket` | `ORDL_S3_CACHE_BUCKET` | cache off |
| Key prefix | `--s3-cache-prefix` | `ORDL_S3_CACHE_PREFIX` | `ordl-cache` |
| Endpoint URL | `--s3-cache-endpoint-url` | `ORDL_S3_CACHE_ENDPOINT_URL` | AWS default (also honours `AWS_ENDPOINT_URL_S3`) |
| Region | `--s3-cache-region` | `ORDL_S3_CACHE_REGION` | AWS default (`AWS_REGION`, profile) |
| AWS profile | `--s3-cache-profile` | `ORDL_S3_CACHE_PROFILE` | AWS default (`AWS_PROFILE`) |
| Metadata TTL | `--metadata-ttl` | `ORDL_S3_CACHE_METADATA_TTL` | `6h` (`0` = always refresh) |
| Disable for one run | `--no-s3-cache` | – | – |

**Saved settings (no exports needed).** To make plain `ordl …` use the cache, put the non-secret settings in `~/.config/openreview_downloader/cache.json`. The path follows `$XDG_CONFIG_HOME`, and `ORDL_CACHE_FILE` points `ordl` at a different file:

```json
{
  "bucket": "my-ordl-cache",
  "prefix": "ordl-cache",
  "endpoint_url": "https://fsn1.your-objectstorage.com",
  "region": "fsn1",
  "profile": "hetzner-ordl",
  "metadata_ttl": "6h"
}
```

Every key is optional, and only these six keys are accepted. Unknown keys, credential-like keys (`*secret*`, `*key*`, `*token*`, `*password*`), wrong types and invalid JSON stop `ordl` with an error that names the file. Keep credentials in the AWS profile named by `profile` (e.g. `~/.aws/credentials`) or in environment variables. For each setting, the flag wins over the environment variable, which wins over the file. Without the file, everything behaves as before. `--no-s3-cache` skips the file entirely, without even reading it. If a flag or `ORDL_S3_CACHE_BUCKET` selects a *different* bucket than the file, the file's `prefix`, `endpoint_url`, `region` and `profile` are ignored, with a notice on stderr, because they describe the stored bucket's provider and account. Pass them explicitly for the new bucket if needed. `metadata_ttl` still applies.

**Credentials** are never hardcoded or accepted as flags. `ordl` uses the standard AWS credential chain (`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`/`AWS_SESSION_TOKEN`, `AWS_PROFILE`, shared config files, instance or container roles). To keep cache keys separate from other AWS credentials in your environment, set `ORDL_S3_CACHE_ACCESS_KEY_ID` and `ORDL_S3_CACHE_SECRET_ACCESS_KEY` (plus optional `ORDL_S3_CACHE_SESSION_TOKEN`) instead. Use a private bucket. The cache key needs `s3:GetObject` and `s3:PutObject` on the prefix, and `s3:ListBucket` is recommended so that missing objects return 404 instead of 403. With read-only keys, `ordl` reads the cache and skips writing.

**Trust boundary.** The S3 credential is the only access control. Anyone holding credentials that can read the bucket and prefix can read every cached entry, including metadata and private PDFs that other OpenReview accounts cached. Per-account scoping (below) is organizational only. It stops `ordl` from *serving* one account's OpenReview view to another account, but it is not authentication: on a cache hit, `ordl` does not check your OpenReview password, and the username hash is not secret. Share cache credentials only with people who may see everything that any account using the cache can see, and keep the bucket private.

**How it behaves**

- **Revisions.** PDFs are keyed by note id and a hash of the note's `pdf` field, which changes whenever authors upload a new PDF. A new revision is therefore a cache miss and is downloaded from OpenReview, never served stale. Because OpenReview's download endpoint always returns the *current* PDF, `ordl` uploads a freshly downloaded PDF only after re-reading the note and confirming that its revision still matches the listing used for the run. On a mismatch, or if the check fails, the PDF is saved locally but not cached. This adds one metadata request per cache miss, which doesn't count against the PDF quota. Cache hits need no OpenReview requests, so a full replay stays at zero. Within the metadata TTL, `ordl` works from the cached submission list. Lower `--metadata-ttl` (or use `0`) when you need to pick up decisions or revisions made in the last hours.
- **Scoping by principal.** Metadata, and PDFs of papers that are not world-readable, are stored under `principals/<id>/`. `<id>` is `anonymous` or a SHA-256-derived id of the OpenReview username, so no email appears in keys. A PDF is shared under `public/` only when the note's readers include `everyone`, the note has no `nonreaders`, and the `pdf` field has no `nonreaders` and no `readers` list without `everyone`. Anything restricted, missing or malformed counts as private. Cached metadata keeps only the fields `ordl` uses: id, number, note readers/nonreaders, and the value plus readers/nonreaders of title, authors, abstract, keywords, TLDR, venue, venueid, decision and pdf. Other content fields (reviews, supplementary material, and so on) are never written to the cache.
- **Without signing in.** Every signed-in metadata fetch also stores a world-readable snapshot under `public/metadata/`: only notes readable by `everyone` without `nonreaders`, and only their fields that are readable by everyone. This is what an anonymous OpenReview request would show (for example, NeurIPS 2026 lists 298 rejected papers when signed in and 294 in the snapshot). Runs without credentials read that snapshot and public PDFs, and never prompt while everything is cached. On the first miss, `ordl` asks for credentials in a terminal, or stops with an `ordl auth` hint when it can't ask. After a sign-in partway through a run, the rest of the run reads and writes under the signed-in account. If the snapshot is older than the metadata TTL and OpenReview can't be asked without signing in, `ordl` uses the snapshot anyway and says how old it is (`--metadata-ttl 0` turns this off). Signed-in runs never read the public snapshot.
- **Validation and fallback.** Cached PDFs are verified (PDF header, `%%EOF` marker and stored SHA-256) before use. Corrupt entries are ignored and replaced from OpenReview. Cached metadata is validated note by note, and an entry with any malformed record is ignored and refreshed from OpenReview. Downloaded PDFs must pass the same checks and match `Content-Length`. Empty, non-PDF (e.g. an HTML error page) or truncated responses are neither saved locally nor cached, so they can't turn into "already downloaded" files. S3 errors never fail a download: `ordl` warns and falls back to OpenReview, and turns the cache off for the rest of the run after repeated errors or bad credentials.
- **Rate limits.** Cache hits never touch OpenReview. All cached papers are saved first, before any rate-limit wait. After a wait, `ordl` checks the cache again before each remaining paper, so parallel runs that share the bucket don't download the same paper twice.
- **Local files.** Existing local PDFs are still skipped, as before. `ordl` never uploads a local file, because its provenance and revision are unknown. Only bytes downloaded from OpenReview in the current run (and revision-checked as above) go to the cache. `--no-skip-existing` replaces local files, preferring the cache.

Cache layout:

```
<prefix>/v1/public/pdf/<note-id>/<revision>.pdf
<prefix>/v1/public/metadata/<venueid>-<query-hash>.json.gz
<prefix>/v1/principals/<principal>/pdf/<note-id>/<revision>.pdf
<prefix>/v1/principals/<principal>/metadata/<venueid>-<query-hash>.json.gz
```

Objects are never deleted by `ordl`. Use a bucket lifecycle rule if you want old revisions or metadata snapshots to expire.

### Latest NeurIPS example (2026)

OpenReview requires authenticated API access for NeurIPS 2026. Run `ordl auth` once, or set `OPENREVIEW_USERNAME` and `OPENREVIEW_PASSWORD` in your environment.

Download all NeurIPS 2026 spotlight papers:

```bash
ordl spotlight --venue-id NeurIPS.cc/2026/Conference
```

Download Output:

```
downloads
└── neurips2026
    └── spotlight
        ├── 35674_Non-asymptotic_implicit_bias_of_logistic.pdf
        ├── 35764_Foundations_of_Categorical_Equivariant_Deep.pdf
        ...
        └── 36392_KoalaGS_Complexity-Aware_Continuous_Level_of.pdf
```

See decision counts without downloading:

```bash
ordl --info --venue-id NeurIPS.cc/2026/Conference
```

Example output:

```
Fetching accepted submissions for NeurIPS.cc/2026/Conference...
Accepted submissions: 7896
Rejected submissions: 298
NeurIPS 2026
---
Oral: 113
Spotlight: 291
Accepted: 7896
Rejected: 298
```

Preview NeurIPS 2026 orals:

```bash
ordl oral --list --head 3 --venue-id NeurIPS.cc/2026/Conference
```

### Basic examples (NeurIPS)

Download all NeurIPS oral papers:

```bash
ordl oral --venue-id NeurIPS.cc/2025/Conference
```

Download Output:

```
downloads
└── neurips2025
    └── oral
        ├── 27970_Deep_Compositional_Phase_Diffusion.pdf
        ...
        └── 28928_Generalized_Linear_Mode_Connectivity.pdf
```


Download all NeurIPS oral and spotlight papers:

```bash
ordl oral,spotlight --venue-id NeurIPS.cc/2025/Conference
```

Download all accepted NeurIPS papers (any presentation type):

```bash
ordl accepted --venue-id NeurIPS.cc/2025/Conference
```

See decision counts without downloading:

```bash
ordl --info --venue-id NeurIPS.cc/2025/Conference
```

Example output:

```
Fetching accepted submissions for NeurIPS.cc/2025/Conference...
Accepted submissions: 5286
Rejected submissions: 254
NeurIPS 2025
---
Oral: 77
Spotlight: 687
Accepted: 5286
Rejected: 254
```

### List and preview papers

List all accepted papers without downloading:

```bash
ordl accepted --list --venue-id NeurIPS.cc/2025/Conference
```

List accepted and rejected papers:

```bash
ordl all --list --venue-id NeurIPS.cc/2025/Conference
```

Show only the first 3 accepted papers:

```bash
ordl accepted --list --head 3 --venue-id NeurIPS.cc/2025/Conference
```

Example output:

```
Fetching accepted submissions for NeurIPS.cc/2025/Conference...
Accepted submissions: 5286
Matched papers: 5286
Showing first: 3
---
29297 [accepted] Time-o1: Time-Series Forecasting Needs Transformed Label Alignment
  authors: Hao Wang, Licheng Pan, Zhichao Chen, Xu Chen, Qingyang Dai, Lei Wang, Haoxuan Li, Zhouchen Lin
  id: RxWILaXuhb
  pdf: downloads/neurips2025/accepted/29297_Time-o1_Time-Series_Forecasting_Needs_Transformed_Label_Alignment.pdf
29260 [accepted] REVE: A Foundation Model for EEG - Adapting to Any Setup with Large-Scale Pretraining on 25,000 Subjects
  authors: Yassine El Ouahidi, Jonathan Lys, Philipp Thölke, Nicolas Farrugia, Bastien Pasdeloup, Vincent Gripon, Karim Jerbi, Giulia Lioi
  id: ZeFMtRBy4Z
  pdf: downloads/neurips2025/accepted/29260_REVE_A_Foundation_Model_for_EEG_-_Adapting_to_Any_Setup_with_Large-Scale_Pretraining_on_25000_Subjects.pdf
```

If you omit `DECISIONS` while listing or searching, the CLI defaults to accepted papers and exits without downloading:

```bash
ordl --head 20 --venue-id NeurIPS.cc/2025/Conference
```

### Search, grep, and regex workflows

Search over title, authors, abstract, keywords, decision, venue, id, and paper number. `--search` and `--grep` are aliases; matching is case-insensitive by default.

Preview accepted papers matching a text query:

```bash
ordl accepted --list --search diffusion --head 2 --venue-id NeurIPS.cc/2025/Conference
```

Example output:

```
Fetching accepted submissions for NeurIPS.cc/2025/Conference...
Accepted submissions: 5286
Matched papers: 710
Showing first: 2
Text hits shown: 4
---
29119 [accepted] CADGrasp: Learning Contact and Collision Aware General Dexterous Grasping in Cluttered Scenes
  authors: Jiyao Zhang, Zhiyuan Ma, Tianhao Wu, Zeyuan Chen, Hao Dong
  id: CB8jwNE2vV
  pdf: downloads/neurips2025/accepted/29119_CADGrasp_Learning_Contact_and_Collision_Aware_General_Dexterous_Grasping_in_Cluttered_Scenes.pdf
  match: abstract / diffusion: ... high-dimensional representation, we introduce an occupancy-[diffusion] model with voxel-level conditional guidance and force closu...
29103 [accepted] KLASS: KL-Guided Fast Inference in Masked Diffusion Models
  authors: Seo Hyun Kim, Sunwoo Hong, Hojung Jung, Youngrok Park, Se-Young Yun
  id: gOG9Zoyn4R
  pdf: downloads/neurips2025/accepted/29103_KLASS_KL-Guided_Fast_Inference_in_Masked_Diffusion_Models.pdf
  match: title / diffusion: KLASS: KL-Guided Fast Inference in Masked [Diffusion] Models
```

Preview regex matches and show snippets plus counts:

```bash
ordl accepted --list --regex 'diffusion|transformer' --head 2 --venue-id NeurIPS.cc/2025/Conference
```

Download the same selection by rerunning the same query without `--list`:

```bash
ordl accepted --search diffusion --venue-id NeurIPS.cc/2025/Conference
```

Download only the first 10 matches:

```bash
ordl accepted --search diffusion --head 10 --venue-id NeurIPS.cc/2025/Conference
```

Require multiple terms or patterns by repeating the flags:

```bash
ordl accepted --list --grep diffusion --grep protein --venue-id NeurIPS.cc/2025/Conference
```

For scripts, agents, and crawlbots, use JSON Lines output while listing:

```bash
ordl accepted --list --search diffusion --head 2 --format jsonl --venue-id NeurIPS.cc/2025/Conference
```

The first JSON line is a summary with the number of matched and shown papers; each following line is one paper record with stable fields such as `id`, `number`, `decision`, `title`, `authors`, `pdf_path`, `match_count`, and `matches`.

JSONL keeps progress logs on stderr so stdout can be piped directly into tools:

```json
{"decisions": ["accepted"], "head": 2, "matched_papers": 710, "shown_papers": 2, "type": "summary", "venue_id": "NeurIPS.cc/2025/Conference"}
{"authors": "Jiyao Zhang, Zhiyuan Ma, Tianhao Wu, Zeyuan Chen, Hao Dong", "decision": "accepted", "id": "CB8jwNE2vV", "match_count": 1, "matches": [{"count": 1, "field": "abstract", "query": "diffusion", "snippet": "... high-dimensional representation, we introduce an occupancy-[diffusion] model with voxel-level conditional guidance and force closu..."}], "number": 29119, "pdf_path": "downloads/neurips2025/accepted/29119_CADGrasp_Learning_Contact_and_Collision_Aware_General_Dexterous_Grasping_in_Cluttered_Scenes.pdf", "title": "CADGrasp: Learning Contact and Collision Aware General Dexterous Grasping in Cluttered Scenes", "type": "paper", "venue": "NeurIPS 2025 poster", "venueid": "NeurIPS.cc/2025/Conference"}
```

### Other Conferences (ICLR, ICML, etc.)

Just change the `--venue-id` to the appropriate OpenReview handle.

**ICLR 2025 orals only:**

```bash
ordl oral --venue-id ICLR.cc/2025/Conference
```

**ICLR 2025 accepted papers (all formats):**

```bash
ordl accepted --venue-id ICLR.cc/2025/Conference
```

**ICML 2026 spotlights:**

```bash
ordl spotlight --venue-id ICML.cc/2026/Conference
```

**ICML 2025 oral + spotlight:**

```bash
ordl oral,spotlight --venue-id ICML.cc/2025/Conference
```

You can use any other OpenReview venue ID in the same way.


### CLI Options

- **`DECISIONS`** (positional) – Comma-separated list of decisions to select (`oral`, `spotlight`, `accepted`, `rejected`, `all`)
- **`--venue-id`** – OpenReview venue ID (default: `NeurIPS.cc/2025/Conference` or env `VENUE_ID`)
- **`--out-dir`** – Custom output directory (default: `downloads/<venue>/`)
- **`--no-skip-existing`** – Re-download even if the PDF is already present
- **`--info`** – Print decision counts for the venue and exit
- **`--list`** – List selected papers and exit without downloading
- **`--head N`** – Limit the selection to the first `N` papers; useful for previews or small downloads
- **`--search TEXT` / `--grep TEXT`** – Text search across paper metadata; repeat to require multiple terms
- **`--regex PATTERN`** – Regex search across paper metadata; repeat to require multiple patterns
- **`--case-sensitive`** – Make search and regex matching case-sensitive
- **`--format text|jsonl`** – Output format for `--list`; `jsonl` is convenient for automation
- **`--with-abstract`** – Include abstract and TLDR in `--list` output
- **`--max-filename-words N`** – Maximum number of title words to keep in downloaded PDF filenames; extra words are dropped (default: `5`)
- **`--on-rate-limit wait|exit`** – When the hourly PDF download quota is used up, wait for it to reset and continue (default) or exit so you can re-run later
- **`--s3-cache-bucket`, `--s3-cache-prefix`, `--s3-cache-endpoint-url`, `--s3-cache-region`, `--s3-cache-profile`** – Configure the optional [private S3 cache](#private-s3-cache-optional) (also via `ORDL_S3_CACHE_*` environment variables)
- **`--metadata-ttl DURATION`** – Reuse cached OpenReview metadata younger than this (default `6h`; `0` always refreshes)
- **`--no-s3-cache`** – Ignore the S3 cache configuration for this run
- **`ordl auth`** – Save OpenReview credentials for future runs
- **`ordl auth status`** – Show whether credentials come from the environment, saved auth, or neither
- **`ordl auth logout`** – Remove saved OpenReview credentials

## Development

Install in editable mode with development dependencies:

```bash
pip install -e '.[dev]'
```

Run the tests (the dev extra includes `boto3` and `moto`, so the S3 cache is also tested against a real boto3 client; those tests are skipped without them):

```bash
python -m unittest discover -s tests
```

## License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.
