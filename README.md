# Zoom Phone Transcript Exporter

Pulls inbound Zoom Phone call recordings, extracts transcripts, and writes a labeled CSV for voice agent training.

---

## Prerequisites

- Python 3.11+
- A Zoom **Server-to-Server OAuth** app with the scopes listed below
- BitLocker (Windows) or FileVault (Mac) enabled — output contains patient call data

---

## 1. Create the Zoom App

1. Go to [marketplace.zoom.us](https://marketplace.zoom.us) → **Develop** → **Build App**
2. Choose **Server-to-Server OAuth**
3. Under **Scopes**, add:
   - `phone:read:list_recordings:admin`
   - `phone:read:recording_transcript:admin`
   - `phone:read:list_call_logs:admin`
4. Click **Activate** (the app must be activated, not just created)
5. Copy **Account ID**, **Client ID**, and **Client Secret** from the credentials page

---

## 2. Set up the project

```bash
# Clone and enter the repo
cd C:\Projects\zoom-transcripts   # or wherever — NOT Desktop/Downloads/OneDrive

# Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # Mac/Linux

# Install dependencies
pip install -r requirements.txt
python -m spacy download en_core_web_lg
```

---

## 3. Configure credentials

```bash
copy .env.example .env
```

Open `.env` and fill in real values (no quotes):

```
ZOOM_ACCOUNT_ID=your_account_id
ZOOM_CLIENT_ID=your_client_id
ZOOM_CLIENT_SECRET=your_client_secret
SCRUB_SALT=paste_output_of_keygen_here
```

Generate a scrub salt (run once, save it — changing it breaks repeat-caller tracking):

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

---

## 4. Configure the script

Open [export_transcripts.py](export_transcripts.py) and edit the **CONFIG** block at the top:

```python
START = datetime(2025, 10, 1)   # start of date range
END   = datetime(2026, 4, 1)    # end of date range

CLINIC_INBOUND_NUMBERS = {
    "+17145551234",   # replace with your actual published DIDs (E.164 format)
}

STAFF_NAMES = ["Jane", "Maria"]  # staff first names to redact from transcripts

SAMPLE_SIZE = 5000   # how many calls to pull; set to None for all
WORKERS     = 20     # concurrent fetches; lower if you hit rate limits
```

---

## 5. Run

```bash
python export_transcripts.py
```

You'll see live progress in the terminal. A typical run:
- **Phase 1** (listing): 2–5 min for 6 months of metadata
- **Phase 2** (sampling): instant
- **Phase 3** (fetching transcripts): depends on `SAMPLE_SIZE` and `WORKERS`

---

## 6. Output

| File | Description |
|---|---|
| `output/transcripts_<start>_<end>.csv` | Transcript dataset |
| `output/audit.log` | Record of every run (keep this) |

CSV columns:

| Column | Contents |
|---|---|
| `call_date` | ISO date |
| `direction` | always `inbound` |
| `caller_number` | caller's E.164 number |
| `callee_number` | clinic line dialed |
| `call_queue` | queue or site name |
| `duration_sec` | call length in seconds |
| `transcript` | labeled speaker turns (`Caller: ...` / `Agent: ...`) |

---

## 7. After the run

- Do **not** sync `output/` to OneDrive, Dropbox, or any cloud storage
- Delete the CSV when done training and empty the Recycle Bin
- Keep `audit.log` as your retention record

---

## Troubleshooting

| Error | Fix |
|---|---|
| `KeyError: ZOOM_ACCOUNT_ID` | `.env` file missing or not in the project folder |
| `401 Unauthorized` on token | Check credentials in `.env` — no quotes around values |
| `400 Bad Request` on transcripts | Recording has no transcript (no AI transcription on that call) — normal, will be skipped |
| `429 Too Many Requests` | Lower `WORKERS` in the config block |
| Network timeout | Retry logic will handle it automatically; persistent failures = VPN or firewall issue |
| Presidio model error | Run `python -m spacy download en_core_web_lg` again |
