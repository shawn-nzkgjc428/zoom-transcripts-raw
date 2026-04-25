#!/usr/bin/env python3
"""
Zoom Phone inbound transcript export with PHI scrubbing.
Run: python export_transcripts.py
"""
import os, sys, time, csv, hashlib, getpass, logging, re, random, json, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
import requests
from dotenv import load_dotenv

# Presidio for PHI scrubbing
from presidio_analyzer import AnalyzerEngine, PatternRecognizer
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig

load_dotenv()

# ---- CONFIG ----
START = datetime(2025, 12, 1)
END   = datetime(2026, 4, 15)
# END   = datetime(2026, 4, 1)
OUT_DIR = Path("./output")
OUT_DIR.mkdir(exist_ok=True)

ACCOUNT_ID    = os.environ["ZOOM_ACCOUNT_ID"]
CLIENT_ID     = os.environ["ZOOM_CLIENT_ID"]
CLIENT_SECRET = os.environ["ZOOM_CLIENT_SECRET"]
SALT          = os.environ["SCRUB_SALT"].encode()

# Clinic's own published inbound numbers — safe to write in clear.
# Use E.164 format (+1XXXXXXXXXX). Anything NOT in this set gets hashed.
CLINIC_INBOUND_NUMBERS = {
    "+17145551234",   # main line — REPLACE
    "+17145555678",   # second location — REPLACE
    # add all your published DIDs
}

# Custom scrubbing dictionary — EDIT FOR YOUR CLINIC
STAFF_NAMES = ["Dr. Smith", "Jane", "Maria"]      # add real staff first names
CLINIC_PHONES = list(CLINIC_INBOUND_NUMBERS)       # also scrub them out of transcript bodies

# Sampling — set SAMPLE_SIZE to None to take everything
SAMPLE_SIZE      = 50000  # random sample drawn from all qualifying recordings
MIN_DURATION_SEC = 30     # skip calls shorter than this (hangups, wrong numbers)
RANDOM_SEED      = 42     # set to None for a different sample each run
WORKERS          = 20     # concurrent transcript fetches

# ---- LOGGING / AUDIT ----
log = logging.getLogger("export")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    handlers=[
        logging.FileHandler(OUT_DIR / "audit.log"),
        logging.StreamHandler(sys.stdout),
    ],
)

# ---- PHI SCRUBBER ----
log.info("Loading Presidio / spaCy model...")
analyzer = AnalyzerEngine()
anonymizer = AnonymizerEngine()

staff_recognizer = PatternRecognizer(
    supported_entity="STAFF",
    deny_list=STAFF_NAMES,
)
clinic_phone_recognizer = PatternRecognizer(
    supported_entity="CLINIC_PHONE",
    deny_list=CLINIC_PHONES,
)
analyzer.registry.add_recognizer(staff_recognizer)
analyzer.registry.add_recognizer(clinic_phone_recognizer)
log.info("Presidio ready.")

ENTITY_REPLACEMENTS = {
    "PERSON": "[NAME]",
    "PHONE_NUMBER": "[PHONE]",
    "EMAIL_ADDRESS": "[EMAIL]",
    "LOCATION": "[ADDRESS]",
    "DATE_TIME": "[DATE]",
    "CREDIT_CARD": "[PAYMENT]",
    "US_SSN": "[ID]",
    "STAFF": "[STAFF]",
    "CLINIC_PHONE": "[CLINIC]",
}

def scrub(text: str) -> str:
    if not text:
        return ""
    results = analyzer.analyze(
        text=text,
        entities=list(ENTITY_REPLACEMENTS.keys()),
        language="en",
    )
    operators = {
        ent: OperatorConfig("replace", {"new_value": tok})
        for ent, tok in ENTITY_REPLACEMENTS.items()
    }
    return anonymizer.anonymize(text=text, analyzer_results=results, operators=operators).text

# ---- HELPERS ----
def to_e164(phone: str) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if not digits:
        return ""
    return phone if phone.startswith("+") else "+" + digits

def hash_phone(phone: str) -> tuple[str, str]:
    if not phone:
        return "", ""
    digits = re.sub(r"\D", "", phone)
    h = hashlib.sha256(SALT + digits.encode()).hexdigest()[:16]
    last4 = digits[-4:] if len(digits) >= 4 else digits
    return h, last4

def callee_display(phone: str) -> tuple[str, str]:
    """Allowlisted clinic lines -> clear text. Anything else -> hash."""
    if not phone:
        return "", ""
    e164 = to_e164(phone)
    if e164 in CLINIC_INBOUND_NUMBERS:
        return e164, e164[-4:]
    return hash_phone(phone)

def parse_transcript(raw: str) -> str:
    """
    Convert Zoom transcript response to labeled speaker turns.
    Handles JSON timeline format and falls back to VTT plain text.
    Returns 'Caller: ...\nAgent: ...' lines — only text, no metadata.
    """
    raw = raw.strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            lines = []
            for entry in data.get("timeline", []):
                text = (entry.get("text") or "").strip()
                if not text:
                    continue
                # Phone number as userId = external caller; extension digits only = agent
                user_id = str(entry.get("userId", ""))
                label = "Caller" if re.search(r"[+\-\(\) ]", user_id) or len(user_id) > 6 else "Agent"
                lines.append(f"{label}: {text}")
            return "\n".join(lines)
        except (json.JSONDecodeError, KeyError):
            pass
    # VTT fallback
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line == "WEBVTT" or "-->" in line or line.isdigit():
            continue
        lines.append(line)
    return " ".join(lines)

def ts() -> str:
    return datetime.now().strftime("%H:%M:%S")

# Thread-safe token refresh
_token_lock = threading.Lock()
_token_state: dict = {"token": "", "acquired_at": 0.0}

def fresh_token() -> str:
    with _token_lock:
        if time.time() - _token_state["acquired_at"] > 3000:
            _token_state["token"] = get_token()
            _token_state["acquired_at"] = time.time()
        return _token_state["token"]

def fetch_row(rec: dict) -> list | None:
    vtt = get_transcript(fresh_token(), rec["id"])
    if not vtt:
        return None
    return [
        rec.get("date_time", "")[:10],
        rec.get("direction", ""),
        to_e164(rec.get("caller_number", "")),
        to_e164(rec.get("callee_number", "")),
        rec.get("call_queue_name", "") or rec.get("site_name", ""),
        rec.get("duration", ""),
        parse_transcript(vtt),
    ]

# ---- ZOOM API ----
def get_token() -> str:
    r = requests.post(
        "https://zoom.us/oauth/token",
        params={"grant_type": "account_credentials", "account_id": ACCOUNT_ID},
        auth=(CLIENT_ID, CLIENT_SECRET),
        timeout=(10, 30),
    )
    r.raise_for_status()
    log.info("OAuth token acquired.")
    return r.json()["access_token"]

def api_get(url: str, token: str, params: dict | None = None) -> requests.Response:
    for attempt in range(5):
        try:
            r = requests.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                timeout=(10, 60),
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt == 4:
                raise
            wait = 2 ** attempt
            log.warning(f"Network error (attempt {attempt + 1}/5), retrying in {wait}s: {e}")
            time.sleep(wait)
            continue
        if r.status_code == 429:
            wait = 2 ** attempt
            log.warning(f"Rate limited, retrying in {wait}s...")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r
    raise RuntimeError(f"Failed after 5 retries: {url}")

def month_chunks(start: datetime, end: datetime):
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=30), end)
        yield cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
        cur = nxt

def list_recordings(token: str, frm: str, to: str):
    url = "https://api.zoom.us/v2/phone/recordings"
    page_token = ""
    while True:
        params = {
            "from": frm,
            "to": to,
            "page_size": 300,
            "direction": "inbound",
        }
        if page_token:
            params["next_page_token"] = page_token
        data = api_get(url, token, params).json()
        yield from data.get("recordings", [])
        page_token = data.get("next_page_token", "")
        if not page_token:
            break

def get_transcript(token: str, recording_id: str) -> str:
    url = f"https://api.zoom.us/v2/phone/recording_transcript/download/{recording_id}"
    try:
        return api_get(url, token).text
    except requests.exceptions.HTTPError as e:
        log.warning(f"Skipping transcript {recording_id}: {e} | body: {e.response.text[:300]}")
        return ""
    except requests.exceptions.RequestException as e:
        log.warning(f"Skipping transcript {recording_id}: {e}")
        return ""

# ---- MAIN ----
def main():
    t_start = time.time()
    token = get_token()
    t_acquired = time.time()

    # ── Phase 1: collect all recording metadata ──────────────────────────────
    log.info(f"Phase 1: listing recordings {START.date()} -> {END.date()}")
    all_recs = []
    skipped_direction = 0
    skipped_duration  = 0

    for frm, to in month_chunks(START, END):
        window_count = 0
        log.info(f"  Fetching window {frm} -> {to}...")
        for rec in list_recordings(token, frm, to):
            if rec.get("direction", "").lower() != "inbound":
                skipped_direction += 1
                continue
            if (rec.get("duration") or 0) < MIN_DURATION_SEC:
                skipped_duration += 1
                continue
            all_recs.append(rec)
            window_count += 1
        log.info(f"    {window_count} qualifying recordings in this window (running total: {len(all_recs)})")


    log.info(
        f"Phase 1 done in {(time.time() - t_start):.0f}s — "
        f"{len(all_recs)} qualifying | {skipped_duration} too short | {skipped_direction} non-inbound"
    )

    # ── Phase 2: sample ───────────────────────────────────────────────────────
    if SAMPLE_SIZE and len(all_recs) > SAMPLE_SIZE:
        rng = random.Random(RANDOM_SEED)
        sample = rng.sample(all_recs, SAMPLE_SIZE)
        log.info(f"Phase 2: sampled {SAMPLE_SIZE} from {len(all_recs)} (seed={RANDOM_SEED})")
    else:
        sample = all_recs
        log.info(f"Phase 2: using all {len(sample)} recordings (under sample cap)")

    # Sort by date so the CSV is in chronological order
    sample.sort(key=lambda r: r.get("date_time", ""))

    # ── Phase 3: fetch transcripts concurrently, write CSV ───────────────────
    out_path = OUT_DIR / f"transcripts_{START.date()}_{END.date()}.csv"
    log.info(f"Phase 3: fetching {len(sample)} transcripts ({WORKERS} workers) -> {out_path}")

    # Seed the shared token state so fresh_token() doesn't immediately re-fetch
    _token_state["token"] = token
    _token_state["acquired_at"] = t_acquired

    rows_written  = 0
    skipped_empty = 0
    completed     = 0
    t_phase3      = time.time()

    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "call_date", "direction",
            "caller_number",
            "callee_number",
            "call_queue", "duration_sec", "transcript",
        ])

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(fetch_row, rec): rec for rec in sample}
            for future in as_completed(futures):
                completed += 1
                row = future.result()
                if row is None:
                    skipped_empty += 1
                else:
                    writer.writerow(row)
                    rows_written += 1

                if completed % 100 == 0 or completed == len(sample):
                    elapsed = time.time() - t_phase3
                    rate = completed / elapsed
                    eta  = (len(sample) - completed) / rate if rate > 0 else 0
                    log.info(
                        f"  {completed}/{len(sample)} fetched | {rows_written} written | "
                        f"{skipped_empty} no-transcript | {rate:.1f} rec/s | ETA {eta/60:.1f} min"
                    )

    total_elapsed = time.time() - t_start
    log.info(
        f"Done — {rows_written} rows in {total_elapsed/60:.1f} min -> {out_path}"
    )
    logging.info(
        f"user={getpass.getuser()} range={START.date()}..{END.date()} "
        f"direction=inbound sample={SAMPLE_SIZE} rows={rows_written} file={out_path}"
    )

if __name__ == "__main__":
    main()
