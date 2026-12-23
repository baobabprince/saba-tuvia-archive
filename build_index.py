#!/usr/bin/env python3
"""Build TIMELINE.md and INDEX.md (people/places) from transcription JSONs.

Run after each batch; transcribe.py --make-csv calls this automatically.
Dates are parsed best-effort from the extracted `dates` strings; documents
whose dates cannot be parsed (e.g. Hebrew dates without a year) are listed
separately rather than guessed.
"""
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7,
         "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12}


def parse_date(s: str):
    """Return (year, month, day) or None. Handles 7.10.47, 21.2.40,
    8/XII 1939, 1939-12-08, and bare years."""
    s = s.strip()
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return tuple(map(int, m.groups()))
    m = re.search(r"(\d{1,2})[/.](XII|XI|X|IX|VIII|VII|VI|IV|V|III|II|I)[/. ]+(\d{4})", s)
    if m:
        return int(m.group(3)), ROMAN[m.group(2)], int(m.group(1))
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", s)
    if m:
        d, mo, y = map(int, m.groups())
        if y < 100:
            y += 1900
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return y, mo, d
    m = re.search(r"\b(1[89]\d\d|20\d\d)\b", s)
    if m:
        return int(m.group(1)), 0, 0
    return None


def load(out_dirs):
    if isinstance(out_dirs, (str, Path)):
        out_dirs = [Path(out_dirs)]
    docs = []
    for out_dir in out_dirs:
     for path in sorted(Path(out_dir).glob("[0-9]*.json")):
         rec = json.loads(path.read_text(encoding="utf-8"))
         r = rec["result"]
         parsed = [parse_date(d) for d in r.get("dates", [])]
         parsed = [p for p in parsed if p]
         docs.append({
             "stem": path.stem, "file": rec["file"], "url": rec["source_url"],
             "dates": r.get("dates", []), "sort_date": min(parsed) if parsed else None,
             "people": r.get("people", []), "places": r.get("places", []),
             "notes": r.get("notes", ""), "language": r.get("language", ""),
             "model": rec.get("model", Path(out_dir).name), "dir": Path(out_dir).name,
         })
    return docs


def doc_link(d, target_dir=None):
    # Link relative to where TIMELINE/INDEX live; mark the model per doc.
    prefix = "" if target_dir is None or d.get("dir") == Path(target_dir).name else f"../{d['dir']}/"
    model = d.get("model", "")
    tag = " · Helium" if "helium" in model else " · Hydrogen" if "hydrogen" in model else ""
    return f"[{d['stem']}]({prefix}{d['stem']}.json){tag}"


def build(out_dir, extra_dirs=()):
    out_dir = Path(out_dir)
    docs = load([out_dir, *[Path(d) for d in extra_dirs]])
    dated = sorted([d for d in docs if d["sort_date"]], key=lambda d: d["sort_date"])
    undated = [d for d in docs if not d["sort_date"]]

    lines = ["# ציר זמן — ארכיון סבא טוביה", "",
             f"נבנה אוטומטית מ־{len(docs)} מסמכים שתומללו. "
             "תאריכים שלא ניתן היה לפענח מופיעים בסוף.", ""]
    year = None
    for d in dated:
        y, mo, day = d["sort_date"]
        if y != year:
            year = y
            lines += [f"## {y}", ""]
        when = f"{day}.{mo}.{y}" if day else str(y)
        who = ", ".join(d["people"][:4])
        where = ", ".join(d["places"][:3])
        extra = " · ".join(x for x in [who, where] if x)
        lines.append(f"- **{when}** — {doc_link(d, out_dir)}"
                     + (f" ({'; '.join(d['dates'])})" if d["dates"] else "")
                     + (f" — {extra}" if extra else ""))
    if undated:
        lines += ["", "## ללא תאריך מפוענח", ""]
        for d in undated:
            who = ", ".join(d["people"][:4])
            lines.append(f"- {doc_link(d, out_dir)}"
                         + (f" ({'; '.join(d['dates'])})" if d["dates"] else "")
                         + (f" — {who}" if who else ""))
    (out_dir / "TIMELINE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def index_section(title, key):
        idx = defaultdict(list)
        for d in docs:
            for name in d[key]:
                idx[str(name).strip()].append(d)
        out = [f"## {title}", ""]
        for name in sorted(idx, key=lambda n: (-len(idx[n]), n)):
            links = ", ".join(doc_link(d, out_dir) for d in idx[name])
            out.append(f"- **{name}** ({len(idx[name])}): {links}")
        return out + [""]

    lines = ["# אינדקס אנשים ומקומות — ארכיון סבא טוביה", "",
             f"נבנה אוטומטית מ־{len(docs)} מסמכים שתומללו. "
             "שמות כפי שחולצו מהמסמכים, בלי איחוד וריאציות כתיב.", ""]
    lines += index_section("אנשים", "people")
    lines += index_section("מקומות", "places")
    (out_dir / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(docs)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("outputs/gemini-4-hydrogen")
    print(f"index built from {build(target)} documents in {target}")
