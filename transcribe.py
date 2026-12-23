#!/usr/bin/env python3
"""Transcribe + translate the Saba Tuvia Yad Vashem documents, one document per call.

Replaces script.py / recreate.py / create_csv.py:
- one image per API call (no cross-document mixing or silent skips), run concurrently
- structured JSON output per document, validated before it counts as done
- resumable: a document is done iff outputs/<model>/<NNNNN>.json exists and validates
- outputs are namespaced by model, so a rerun never overwrites earlier results
- usage metadata is stored per document, so the real cost is known afterwards

Usage:
  GEMINI_API_KEY=... python transcribe.py --model <model-id> --limit 3     # smoke test
  GEMINI_API_KEY=... python transcribe.py --model <model-id>               # full run (resumable)
  python transcribe.py --model <model-id> --dry-run                        # list what would run
  python transcribe.py --model <model-id> --make-csv                       # build CSV from JSONs
"""
import argparse
import csv
import json
import os
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Free tier for gemini-4-hydrogen is 5 requests/minute AND 20/day
# (learned 2026-12-21: 19/20 failed, mostly per-minute 429s). Pace request
# starts at least 13s apart so a 20-doc batch stays under 5/minute.
_MIN_INTERVAL = 13.0
_rate_lock = threading.Lock()
_last_start = [0.0]
# Every HTTP attempt counts against the 20/day quota, including retries
# (learned 2026-12-22: 11 ok / 9 failed — retries burned the daily quota).
# Cap total attempts per run; stop gracefully when the budget is spent.
_request_budget = [20]
_requests_used = [0]


class BudgetExhausted(Exception):
    pass


def _spend_request() -> None:
    with _rate_lock:
        if _requests_used[0] >= _request_budget[0]:
            raise BudgetExhausted(
                f"request budget spent ({_requests_used[0]}/{_request_budget[0]})")
        _requests_used[0] += 1


def _pace() -> None:
    with _rate_lock:
        wait = _last_start[0] + _MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_start[0] = time.monotonic()

# t_f_low_image is what the old pipeline used. The transform is a flag so a
# higher-resolution variant can be smoke-tested (--image-transform) without
# editing code; verify the variant actually resolves before a full run.
BASE_TEMPLATE = (
    "https://assets.yadvashem.org/image/upload/{transform}/f_auto/v1/"
    "remote_media/documentation4/16/12612299_03263622/{name}"
)
DEFAULT_TRANSFORM = "t_f_low_image"
TOTAL = 667  # verified 2026-12-17: 00667.JPG exists, 00668.JPG is 404

PROMPT = """You are transcribing one archival document image.

Return ONLY a JSON object with these fields:
- "language": main language of the document (e.g. "German", "Yiddish", "Polish", "Hebrew")
- "transcription": verbatim transcription in the original language and script.
  Preserve line breaks. Do not skip, summarize, or correct anything.
  Mark illegible text as [לא קריא] and uncertain readings as [מילה?].
- "translation_he": fluent Hebrew translation of the full transcription.
  Keep [לא קריא] markers where the source is illegible.
- "people": names of people mentioned, as written in the document
- "places": place names mentioned, as written
- "dates": dates mentioned, as written
- "notes": anything notable (stamps, handwriting vs print, damage), or "" if none
"""

REQUIRED = ("language", "transcription", "translation_he", "people", "places", "dates", "notes")


def validate(data) -> list[str]:
    """Return a list of problems; empty means the record is usable."""
    if not isinstance(data, dict):
        return ["not a JSON object"]
    problems = [f"missing {k}" for k in REQUIRED if k not in data]
    if not str(data.get("transcription", "")).strip():
        problems.append("empty transcription")
    if not str(data.get("translation_he", "")).strip():
        problems.append("empty translation_he")
    for k in ("people", "places", "dates"):
        if k in data and not isinstance(data[k], list):
            problems.append(f"{k} is not a list")
    return problems


def download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "saba-tuvia-archive/2.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return resp.read()


def call_model(client, types, model: str, image: bytes, max_retries: int):
    # Transient 429 (per-minute) / 503 need real retries with waits; the
    # workflow passes --max-retries 1, which is too few. Floor at 8 attempts
    # (paced, so worst case adds minutes, not quota: failed calls that hit
    # the per-minute limit are retried after the window resets).
    attempts = max(max_retries, 8)  # bounded in practice by request budget
    delay = 10
    for attempt in range(1, attempts + 1):
        try:
            _spend_request()
            _pace()
            return client.models.generate_content(
                model=model,
                contents=[PROMPT, types.Part.from_bytes(data=image, mime_type="image/jpeg")],
                config=types.GenerateContentConfig(
                response_mime_type="application/json",
                # Transcription is extraction, not deep reasoning: low thinking
                # cuts latency and thought tokens (smoke test: ~1,050/doc).
                thinking_config=types.ThinkingConfig(thinking_level="low"),
            ),
            )
        except Exception as e:  # noqa: BLE001 - re-raised unless transient
            # Daily free-tier quota (20 req/day): retrying only burns time,
            # the quota resets tomorrow. Fail fast.
            if "PERDAY" in str(e).upper().replace("_", "") or "per day" in str(e).lower():
                raise
            transient = any(s in str(e).upper() for s in
                            ("429", "503", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "QUOTA"))
            if transient and attempt < attempts:
                # Honor the API's retryDelay (per-minute 429 says ~57s).
                m = re.search(r"retry in ([\d.]+)s|retryDelay\D+(\d+)s", str(e))
                wait = float(m.group(1) or m.group(2)) + 3 if m else delay
                print(f"  transient error, retry {attempt}/{attempts} in {wait:.0f}s: "
                      f"{str(e)[:120]}", flush=True)
                time.sleep(wait)
                delay = min(delay * 2, 120)
            else:
                raise


def process_one(index: int, args, client, types) -> str:
    name = f"{index:05d}.JPG"
    out_path = args.out_dir / f"{index:05d}.json"
    if out_path.exists() and not args.force:
        try:
            if not validate(json.loads(out_path.read_text(encoding="utf-8"))["result"]):
                return f"skip {name} (already done)"
        except Exception:  # noqa: BLE001 - corrupt file: redo it
            pass
    url = BASE_TEMPLATE.format(transform=args.image_transform, name=name)
    image = download(url)
    response = call_model(client, types, args.model, image, args.max_retries)
    result = json.loads(response.text)
    problems = validate(result)
    if problems:
        raise RuntimeError(f"{name}: invalid model output: {', '.join(problems)}")
    usage = getattr(response, "usage_metadata", None)
    record = {
        "file": name,
        "source_url": url,
        "model": args.model,
        "model_version": getattr(response, "model_version", None),
        "usage": {
            "prompt_tokens": getattr(usage, "prompt_token_count", None),
            "output_tokens": getattr(usage, "candidates_token_count", None),
            "thought_tokens": getattr(usage, "thoughts_token_count", None),
            "total_tokens": getattr(usage, "total_token_count", None),
        },
        "result": result,
    }
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)  # atomic: a crash never leaves a half-written "done" file
    return f"done {name}"


def make_csv(out_dir: Path) -> Path:
    rows = []
    for path in sorted(out_dir.glob("[0-9]*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        r = rec["result"]
        rows.append({
            "file": rec["file"], "image_url": rec["source_url"], "model": rec["model"],
            "language": r["language"], "transcription": r["transcription"],
            "translation_he": r["translation_he"],
            "people": "; ".join(map(str, r["people"])),
            "places": "; ".join(map(str, r["places"])),
            "dates": "; ".join(map(str, r["dates"])), "notes": r["notes"],
        })
    csv_path = out_dir / "consolidated.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else
                                ["file", "image_url", "model", "language", "transcription",
                                 "translation_he", "people", "places", "dates", "notes"])
        writer.writeheader()
        writer.writerows(rows)
    # Keep TIMELINE.md / INDEX.md current with every batch.
    try:
        import build_index
        # Combined timeline/index across both models, canonical copy in
        # the hydrogen dir (where it has always lived).
        models = ["gemini-4-hydrogen", "gemini-helium"]
        dirs = [out_dir.parent / m for m in models if (out_dir.parent / m).is_dir()]
        if out_dir not in dirs:
            dirs.append(out_dir)
        canonical = out_dir.parent / "gemini-4-hydrogen"
        if not canonical.is_dir():
            canonical = dirs[0]
        build_index.build(canonical, [d for d in dirs if d != canonical])
    except Exception as e:  # index is a bonus; never fail the batch for it
        print(f"index build skipped: {e}", flush=True)
    return csv_path


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", default=os.getenv("GEMINI_MODEL"), required=not os.getenv("GEMINI_MODEL"))
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--end", type=int, default=TOTAL)
    p.add_argument("--limit", type=int, default=0, help="process at most N pending documents")
    p.add_argument("--workers", type=int, default=2, help="parallel calls; keep low on free tier")
    p.add_argument("--max-retries", type=int, default=3)
    p.add_argument("--request-budget", type=int, default=20,
                   help="max API attempts this run, retries included (free tier: 20/day)")
    p.add_argument("--image-transform", default=DEFAULT_TRANSFORM)
    p.add_argument("--force", action="store_true", help="redo documents that already validate")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--make-csv", action="store_true")
    args = p.parse_args()

    args.out_dir = Path("outputs") / args.model.replace("/", "_")
    args.out_dir.mkdir(parents=True, exist_ok=True)

    if args.make_csv:
        print(f"Wrote {make_csv(args.out_dir)}")
        return 0

    pending = []
    for i in range(args.start, args.end + 1):
        path = args.out_dir / f"{i:05d}.json"
        if args.force or not path.exists():
            pending.append(i)
        else:
            try:
                if validate(json.loads(path.read_text(encoding="utf-8"))["result"]):
                    pending.append(i)
            except Exception:  # noqa: BLE001
                pending.append(i)
    total_pending = len(pending)
    if args.limit:
        pending = pending[: args.limit]

    print(f"Model {args.model}: {len(pending)} documents to process this run "
          f"({total_pending} pending, {args.end - args.start + 1 - total_pending} "
          f"already done in {args.out_dir})")
    if args.dry_run or not pending:
        print("Pending:", ", ".join(f"{i:05d}" for i in pending[:20]),
              "..." if len(pending) > 20 else "")
        return 0

    if not os.getenv("GEMINI_API_KEY"):
        print("GEMINI_API_KEY is not set", file=sys.stderr)
        return 2
    from google import genai  # lazy: --dry-run/--make-csv work without the SDK
    from google.genai import types
    # 3-minute HTTP timeout: without it a single 503/high-demand call hung
    # ~40 minutes in the smoke test (SDK/server-side retries).
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(timeout=180_000),
    )

    _request_budget[0] = args.request_budget
    failures = []
    budget_stops = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process_one, i, args, client, types): i for i in pending}
        for fut in as_completed(futures):
            try:
                print(time.strftime("%H:%M:%S"), fut.result(), flush=True)
            except BudgetExhausted as e:
                budget_stops += 1
                print(f"STOP {futures[fut]:05d}: {e} — resumes tomorrow", flush=True)
            except Exception as e:  # noqa: BLE001 - collect, keep going, report at end
                if "PERDAY" in str(e).upper().replace("_", "") or "per day" in str(e).lower():
                    budget_stops += 1
                    print(f"STOP {futures[fut]:05d}: daily quota exhausted — resumes tomorrow",
                          flush=True)
                else:
                    failures.append((futures[fut], str(e)))
                    print(f"FAIL {futures[fut]:05d}: {e}", flush=True)
    ok = len(pending) - len(failures) - budget_stops
    print(f"Finished: {ok} ok, {len(failures)} failed, {budget_stops} deferred "
          f"(quota/budget), {_requests_used[0]} requests used. "
          f"Rerunning resumes from the failures only.")
    # Partial progress is success: quota stops are expected on free tier,
    # and a red run every day trains everyone to ignore real failures.
    return 0 if ok > 0 or budget_stops else 1


if __name__ == "__main__":
    raise SystemExit(main())
