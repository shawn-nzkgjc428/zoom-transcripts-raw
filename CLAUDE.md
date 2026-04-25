# Zoom Phone Transcript Export — CLAUDE.md

## What this project does

Pulls Zoom Phone **inbound** call recordings for a med spa, scrubs PHI from transcripts, hashes caller numbers, and writes a CSV for voice agent training. Output is treated as PHI-derived; see Invariants below before touching anything.

## File map

```
export_transcripts.py   # single-file script — all logic lives here
requirements.txt        # pip dependencies
.env.example            # template — copy to .env, never commit .env
.gitignore              # excludes .env and output/
output/                 # created at runtime — NEVER commit or sync
  transcripts_*.csv     # PHI-scrubbed output
  audit.log             # immutable run record
```

## Configuration (top of export_transcripts.py)

| Variable | What to change |
|---|---|
| `START` / `END` | Date range for the pull |
| `CLINIC_INBOUND_NUMBERS` | E.164 DIDs that are safe to write in clear |
| `STAFF_NAMES` | Staff first names to redact from transcript bodies |

Credentials go in `.env` only — see `.env.example`.

## Invariants — never violate these

1. **No raw PHI on disk.** `scrub()` must run on every transcript before `writer.writerow()`. Never add a code path that skips scrubbing.
2. **No raw caller numbers on disk.** All caller numbers go through `hash_phone()`. Callee numbers go through `callee_display()`, which only writes clear text for allowlisted clinic DIDs.
3. **No PHI in logs.** `audit.log` records counts and ranges, never names or numbers.
4. **No PHI in this conversation.** If you see real patient names, phone numbers, or identifiers in a transcript snippet, stop and ask the user to redact before continuing.
5. **`output/` stays local.** Never suggest syncing, uploading, or committing anything in `output/`.
6. **`.env` never committed.** It's in `.gitignore`. If the user asks you to add credentials to any tracked file, refuse.

## Architecture notes

- **Single script, no classes.** Keep it that way unless there's a strong reason. Functions are grouped by concern with `# ----` headers.
- **Token refresh**: Zoom access tokens expire in 60 min. The main loop checks `time.time() - t_acquired > 3000` (50 min) and re-fetches. If you extend the loop, preserve this check.
- **30-day chunks**: `month_chunks()` splits the date range into ≤30-day windows because the Zoom API rejects ranges wider than 30 days.
- **VTT parsing**: `vtt_to_text()` strips timestamps and cue numbers. It's intentionally simple — if Zoom's format changes, fix it here.
- **Scrubber pipeline**: Presidio `AnalyzerEngine` detects entities, `AnonymizerEngine` replaces them. Custom `PatternRecognizer` instances for staff names and clinic phone numbers are registered at startup (module level, not inside `scrub()` — they're expensive to init).
- **Safe-path check**: The script exits if run from Desktop, Downloads, or a sync folder. This is intentional — don't remove it.

## Common tasks

### Change the date range
Edit `START` and `END` at the top of [export_transcripts.py](export_transcripts.py). Both are `datetime` objects.

### Add a clinic phone number to the allowlist
Add the E.164 number to `CLINIC_INBOUND_NUMBERS`. It will then appear in clear text in `callee_number` and also be scrubbed from transcript bodies (via `CLINIC_PHONES`).

### Add a staff name to scrub
Append to `STAFF_NAMES`. Matches are case-insensitive by Presidio's deny-list logic.

### Add a new PHI entity type
1. Add the Presidio entity name and replacement token to `ENTITY_REPLACEMENTS`.
2. If it needs a custom recognizer (deny list or regex), add it before the `ENTITY_REPLACEMENTS` block and register it with `analyzer.registry.add_recognizer()`.

### Extend the CSV with a new column
1. Add the header string to the `writer.writerow([...])` call in `main()`.
2. Add the value in the matching position in the data `writer.writerow([...])` call.
3. Check whether the new field can contain PHI — if yes, scrub or hash it before writing.

### Debug a scrubbing miss (PHI found in output)
1. Reproduce with `scrub("the leaked text")` in a Python REPL.
2. Run `analyzer.analyze(text=..., entities=list(ENTITY_REPLACEMENTS.keys()), language="en")` to see what Presidio detected.
3. If the entity type is missing from `ENTITY_REPLACEMENTS`, add it. If Presidio didn't detect it at all, add a `PatternRecognizer` with a regex or deny list.

### Handle a new Zoom API error code
Add a specific `except requests.HTTPError as e` branch in `get_transcript()`. Log the recording ID and error code, return `""` so the row is skipped rather than crashing.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m spacy download en_core_web_lg
cp .env.example .env               # then fill in real values
python export_transcripts.py
```

## Required Zoom scopes (Server-to-Server OAuth app)

- `phone:read:list_recordings:admin`
- `phone:read:recording_transcript:admin`
- `phone:read:list_call_logs:admin`

## Output schema

| Column | Contents |
|---|---|
| `call_date` | ISO date (no time) |
| `direction` | always `inbound` |
| `caller_hash` | SHA256(salt + digits), first 16 hex chars |
| `caller_last4` | last 4 digits only |
| `callee_number` | E.164 if allowlisted, else 16-char hash |
| `callee_last4` | last 4 digits |
| `call_queue` | queue or site name (not PHI) |
| `duration_sec` | call duration in seconds |
| `transcript` | scrubbed transcript text |

## Reading the output

- `callee_number` starting with `+` → one of your published clinic lines.
- `callee_number` that's a 16-char hex string → forwarded to a number not in the allowlist. If it's a line you publish, add it and re-run; if it's a staff cell, leave it hashed.
- Same `caller_hash` across rows → same caller called multiple times. Useful for repeat-caller analysis without revealing identity.

## After a run

- Full-disk encryption must be on (BitLocker on Windows).
- Do not sync `output/` to any cloud storage.
- Delete the CSV and empty Trash when done with training.
- `audit.log` is your retention record — keep it.
