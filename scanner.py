"""Absolute comics eBay deal scanner.

Searches eBay (Browse API) for Absolute Batman listings (plus the key issues of the
other Absolute titles that have rows in the comp sheet), matches each one to a row
(series + issue + cover + grade), and sends a phone alert through ntfy when the
price plus shipping is at or below DEAL_RATIO of market value (HIGH_RATIO for books
worth HIGH_VALUE or more), or it would clear PROFIT_MIN dollars after Whatnot fees
if resold at market value.

Settings come from environment variables (GitHub secrets / workflow env):
  EBAY_CLIENT_ID, EBAY_CLIENT_SECRET   eBay production keyset (required)
  NTFY_TOPIC                           private ntfy topic name (required unless DRY_RUN)
  COMPS_CSV_URL                        published-CSV link to the Google Sheet (optional;
                                       falls back to comps.csv in this repo)
  DEAL_RATIO      default 0.5          alert when total <= ratio * market value
  MIN_SAVINGS     default 20           and market value - total >= this many dollars
  HIGH_RATIO      default 0.6          ratio used instead for books worth HIGH_VALUE or more
  HIGH_VALUE      default 100          market value where HIGH_RATIO starts
  PROFIT_MIN      default 50           also alert when profit after Whatnot fees >= this, at any ratio
  MAX_PRICE       default none         skip anything with a total above this
  AUCTION_HOURS   default 2            only auctions ending within this many hours
  REMIND_MINUTES  default 25           re-alert an auction this close to its end if still a deal
  AUCTION_EVERY   default 15           minutes between auction searches (Buy It Now runs every time)
  LOT_RATIO       default 0.5          alert on a lot when its total <= ratio * the books' combined value
  LOT_MIN_SAVINGS default 30           and combined value - total >= this many dollars
  DRY_RUN         "1" prints alerts instead of sending them
"""

import base64
import csv
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

LOCAL_TZ = os.environ.get("LOCAL_TZ") or "America/Chicago"

EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
COMICS_CATEGORY = "63"  # Collectibles > Comic Books & Memorabilia
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
LOCAL_COMPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comps.csv")

# Anything with these words is skipped for every comp row.
GLOBAL_EXCLUDE = [
    r"reprints?", r"facsimile", r"lots?", r"sets?", r"run", r"bundle", r"collection",
    r"you pick", r"u pick", r"pick", r"choose", r"noir", r"2nd", r"3rd", r"4th", r"5th",
    r"second print(ing)?", r"third print(ing)?", r"digital", r"poster", r"art print",
    r"tpb", r"tp", r"trade paperback", r"paperback", r"softcover", r"sc", r"graphic novel", r"gn",
    r"collected", r"hardcover", r"hc", r"omnibus", r"deluxe", r"annual",
    r"special", r"preview", r"replica", r"funko", r"figure", r"shirt", r"pgx",
    r"#\s*\d+\s*-\s*#?\s*\d+", r"\d+\s*-\s*\d+\s*(set|run|lot)",
    # other Absolute titles and spin-offs
    # (a title naming two Absolute series is skipped in match_comp)
    r"beyond", r"ark\s*-?\s*m", r"arkham", r"absolute power", r"darkseid",
    r"one[\s-]?shot",
    # homage / parody covers of other books that name-drop Absolute Batman
    r"kickstarter", r"homage", r"parody", r"trade dress", r"inspired", r"tribute", r"origins",
    r"sinner", r"indie", r"cosplay", r"knockoff", r"bootleg", r"unofficial",
    # foreign editions
    r"italian", r"italy", r"japanese", r"japan", r"panini", r"mexico", r"mexican", r"spanish",
    r"espanol", r"french", r"france", r"german", r"brazil", r"portuguese", r"korean", r"uk edition",
    r"foreign", r"international",
    # signed copies and other graders (add your own comp rows if you want these)
    r"signed", r"signature", r"autograph(ed)?", r"coa", r"ss", r"psa", r"pgx", r"egs",
]

# Any mention of a printing other than the first means a later print.
PRINTING_RE = re.compile(r"print|ptg", re.I)
FIRST_PRINT_RE = re.compile(r"(1st|first)\s*(print|ptg)", re.I)

# Words that mean "not the plain Cover A". Rows whose Cover is "Cover A" reject these.
VARIANT_WORDS = [
    r"variant", r"virgin", r"foil", r"ratio", r"incentive", r"1\s*:\s*\d+", r"sketch",
    r"blank", r"gerads", r"lee", r"young", r"jock", r"fernandez", r"akira", r"mann",
    r"nycc", r"sdcc", r"exclusive", r"homage", r"ashcan", r"card\s*stock", r"cardstock",
    r"cover [b-z]", r"cvr [b-z]", r"webstore", r"convention", r"retailer", r"murphy",
    r"jimenez", r"spoiler", r"open order", r"wraparound", r"tan", r"felix",
]

GRADE_COMPANIES = r"(cgc|cbcs)"
RAW_HINTS = [r"ready", r"potential", r"candidate", r"not graded", r"ungraded", r"raw", r"worthy"]


def word_re(pattern):
    return re.compile(r"(?<![a-z0-9])(?:" + pattern + r")(?![a-z0-9])", re.I)


GLOBAL_EXCLUDE_RE = [word_re(p) for p in GLOBAL_EXCLUDE]
VARIANT_RE = [word_re(p) for p in VARIANT_WORDS]
RAW_HINT_RE = [word_re(p) for p in RAW_HINTS]


def money(text):
    text = str(text or "").replace("$", "").replace(",", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def split_terms(cell):
    return [t.strip().lower() for t in str(cell or "").split(",") if t.strip()]


# ---------------------------------------------------------------- comps

def load_comps():
    url = os.environ.get("COMPS_CSV_URL", "").strip()
    text = None
    if url:
        try:
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            text = resp.content.decode("utf-8-sig")
            if "Market value" not in text.splitlines()[0]:
                raise ValueError("sheet is not a comp CSV")
            source = "Google Sheet"
        except (requests.RequestException, ValueError, IndexError) as e:
            print("Could not read Google Sheet, using comps.csv instead:", e, file=sys.stderr)
            text = None
    if text is None:
        with open(LOCAL_COMPS, encoding="utf-8-sig") as f:
            text = f.read()
        source = "comps.csv"
    comps = []
    for row in csv.DictReader(io.StringIO(text)):
        issue = str(row.get("Issue", "")).strip()
        value = money(row.get("Market value ($)"))
        if not issue.isdigit() or not value:
            continue
        grade = str(row.get("Grade", "")).strip().lower()
        grade = "raw" if grade.startswith("raw") else grade
        comps.append({
            "series": str(row.get("Series", "")).strip().lower() or "batman",
            "issue": int(issue),
            "cover": str(row.get("Cover", "")).strip() or "Cover A",
            "grade": grade,
            "value": value,
            "include": split_terms(row.get("Title must include")),
            "exclude": split_terms(row.get("Title must exclude")),
            "source": str(row.get("Source URL") or row.get("Source (PriceCharting, Dec 2026)") or "").strip(),
        })
    print(f"Loaded {len(comps)} comp rows from {source}")
    return comps


# ---------------------------------------------------------------- title parsing

# The Absolute titles. Keys match the sheet's Series column (blank = batman).
SERIES = {
    "batman": r"bat\s*-?\s*man",
    "wonder woman": r"wonder\s*-?\s*woman",
    "superman": r"super\s*-?\s*man",
    "flash": r"flash",
    "green lantern": r"green\s*-?\s*lantern",
    "martian manhunter": r"martian\s*man\s*-?\s*hunter",
    "catwoman": r"cat\s*-?\s*woman",
    "green arrow": r"green\s*-?\s*arrow",
}
SERIES_NAME_RE = {k: word_re(v) for k, v in SERIES.items()}
SERIES_SHORT = {"batman": "Ab", "wonder woman": "Abs Wonder Woman", "superman": "Abs Superman",
                "flash": "Abs Flash", "green lantern": "Abs Green Lantern",
                "martian manhunter": "Abs Martian Manhunter", "catwoman": "Abs Catwoman",
                "green arrow": "Abs Green Arrow"}
ISSUE_TAIL = (r"\s*(?:[-–:]\s*)?(?:\(?\s*20\d\d\s*\)?\s*)?(?:vol\.?\s*\d+\s*)?(?:issue\s*)?#?\s*(\d{1,3})"
              r"([a-z]*)(?!\s*[:/\-]\s*\d)(?![\d.])")
# Big sellers code covers as a letter after the number: "1A" is Cover A, "1L"/"1Y" are variants.
# Raw grades below Near Mint are worth less than the raw market value, so they're skipped.
LOW_GRADE_RE = [word_re(p) for p in [r"vf", r"fn", r"vg", r"gd", r"fr", r"very fine", r"fine", r"very good",
                                     r"good", r"fair", r"poor", r"reader copy"]]
ISSUE_RES = {k: re.compile(r"absolute\s+" + v + ISSUE_TAIL, re.I) for k, v in SERIES.items()}
ISSUE_RE = ISSUE_RES["batman"]
SERIES_START_RE = re.compile(r"absolute\s+(" + "|".join(SERIES.values()) + r")(?![a-z])", re.I)


def parse_series(title):
    """(series, reason). The series is the one right after 'Absolute'; a title that
    names a second Absolute series is skipped (crossovers, mixed listings)."""
    m = SERIES_START_RE.search(title)
    if not m:
        return None, "not an Absolute title"
    series = next(k for k, r in SERIES_NAME_RE.items() if r.fullmatch(m.group(1)))
    others = [k for k, r in SERIES_NAME_RE.items() if k != series and r.search(title)]
    if others:
        return None, "names another title"
    return series, "ok"


# Common misspellings and shorthand, rewritten to "absolute batman" before matching.
MISSPELL_RE = re.compile(
    r"\b(?:absolute|absolut|absoulte|absolte|absolue|abslute|abs\.?)\s*bat\s*-?\s*m[ae]n\b", re.I
)


def normalize_title(title):
    return MISSPELL_RE.sub("absolute batman", title)


HASH_RE = re.compile(r"#\s*(\d{1,3})(?![\d:])")


def parse_issue(title, series="batman"):
    m = ISSUE_RES[series].search(title)
    if not m:
        return None
    if m.group(2) and m.group(2).lower() != "a":
        return -1  # letter-coded variant (1L, 1Y) or "1st ..." with no issue number
    return int(m.group(1))


def parse_grade(title):
    """Return 'raw', a grade string like '9.8', or None when unclear."""
    t = title.lower()
    has_company = re.search(r"(?<![a-z])" + GRADE_COMPANIES + r"(?![a-z])", t)
    if not has_company:
        return "raw"
    if any(r.search(t) for r in RAW_HINT_RE):
        return "raw"  # "CGC 9.8 ready", "potential 9.8"
    m = re.search(GRADE_COMPANIES + r"[^0-9]{0,25}?(10(?:\.0)?|[1-9]\.\d)(?!\d)", t)
    if m:
        g = m.group(2)
    else:
        m = re.search(r"(?<![\d.:])(10\.0|9\.\d|[1-8]\.[05])(?!\d)[^a-z0-9]{0,6}" + GRADE_COMPANIES, t)
        if not m:
            return None
        g = m.group(1)
    return "10" if g.startswith("10") else g


def term_present(term, title):
    return word_re(re.escape(term)).search(title) is not None


def match_comp(title, comps):
    """Find the comp row for a listing title, or (None, reason)."""
    title = normalize_title(title)
    for r in GLOBAL_EXCLUDE_RE:
        if r.search(title):
            return None, f"excluded word '{r.search(title).group(0)}'"
    if PRINTING_RE.search(title) and not FIRST_PRINT_RE.search(title):
        return None, "later printing"
    series, why = parse_series(title)
    if not series:
        return None, why
    issue = parse_issue(title, series)
    if issue is None:
        return None, "no issue number"
    if issue == -1:
        return None, "letter-coded variant"
    grade = parse_grade(title)
    if grade is None:
        return None, "graded but grade unclear"
    if grade == "raw" and any(r.search(title) for r in LOW_GRADE_RE):
        return None, "raw below NM"
    candidates = [c for c in comps if c["series"] == series and c["issue"] == issue
                  and c["grade"] == grade and c["cover"].lower() != "later print"]
    if not candidates:
        return None, "no comp" if series != "batman" else f"no comp for #{issue} {grade}"
    # Specific variant rows first, then Cover A.
    for c in sorted(candidates, key=lambda c: -len(c["include"])):
        if any(term_present(t, title) for t in c["exclude"]):
            continue
        if c["include"]:
            if all(term_present(t, title) for t in c["include"]):
                return c, "ok"
            continue
        if c["cover"].lower() == "cover a" and any(r.search(title) for r in VARIANT_RE):
            continue
        return c, "ok"
    return None, f"#{issue} {grade} variant not in comps"


# ---------------------------------------------------------------- lots

# Things that make a lot's contents unclear or not worth valuing as raw Cover A singles.
LOT_SKIP = [
    r"cgc", r"cbcs", r"pgx", r"slab(bed|s)?", r"graded",
    r"variants?", r"virgin", r"foil", r"ratio", r"1\s*:\s*\d+", r"sketch", r"blank",
    r"incentive", r"exclusive", r"nycc", r"sdcc",
    r"facsimile", r"reprints?", r"digital", r"tpb", r"tp", r"trade paperback", r"paperback",
    r"hardcover", r"hc", r"omnibus", r"deluxe", r"graphic novel",
    r"2nd", r"3rd", r"4th", r"5th", r"6th", r"7th", r"8th", r"9th", r"10th", r"later print(ing)?s?",
    r"you pick", r"u pick", r"pick", r"choose", r"singles",
    r"beyond", r"ark\s*-?\s*m", r"arkham", r"catwoman", r"green arrow", r"superman", r"wonder woman",
    r"flash", r"martian manhunter", r"green lantern", r"darkseid", r"absolute power",
    r"kickstarter", r"homage", r"parody", r"foreign", r"italian", r"spanish", r"japanese", r"panini",
    r"signed", r"signature", r"autograph(ed)?", r"damaged", r"poor", r"reader", r"coverless",
    # single-issue cover sets and preorders ("#27 Cover A-E 5 Book Set PRESALE")
    r"exclusives", r"covers", r"cover\s*[a-z]\s*-\s*[a-z]", r"open order", r"pre-?orders?", r"pre-?sale",
    r"foc", r"mastrazzo", r"ratios", r"incentives", r"two worlds", r"fcbd", r"free comic", r"all[\s-]in",
    r"marvel", r"universe",
]
LOT_SKIP_RE = [word_re(p) for p in LOT_SKIP]
LOT_FALLBACK_VALUE = 5.0  # issue with no matching price row in the sheet
LOT_SHIP_GUESS = 10.0     # when a lot listing doesn't show shipping
MAX_ISSUE = 40


# Words that can sit between issue numbers in a lot title. Any other word after the
# numbers start usually means another comic ("#1 #3 Uncanny Valley #6"), so reading stops.
LOT_FILLER = set("""
lot lots run runs set sets bundle complete comic comics book books issue issues of and plus nm vf vg fn
near mint dc st nd rd th first print prints printing printings cover cvr covers a all the to thru through
missing minus except without no new unread bagged boarded bag board snyder dragotta key keys hot
sealed with w total extras nice great condition raw copies copy each high grade only plus
""".split())


def cut_other_titles(tail):
    seen_number = False
    for m in re.finditer(r"[A-Za-z]+|\d+", tail):
        tok = m.group(0)
        if tok.isdigit():
            seen_number = True
        elif seen_number and len(tok) > 1 and tok.lower() not in LOT_FILLER:
            return tail[:m.start()]
    return tail


def parse_lot_issues(title):
    """Return the sorted Absolute Batman issue numbers a lot title lists, or []."""
    t = normalize_title(title)
    m = re.search(r"absolute\s+batman", t, re.I)
    if not m:
        return []
    tail = t[m.end():]
    other = re.search(r"\bbatman\b", tail, re.I)                          # a second title
    if other:
        tail = tail[:other.start()]
    tail = cut_other_titles(tail)
    tail = re.sub(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", " ", tail)            # dates like 1/27
    tail = re.sub(r"\b\d+\s*(?:st|nd|rd|th)\b", " ", tail, flags=re.I)     # 1st print, 2nd
    tail = re.sub(r"\(?\b20\d\d\b\)?", " ", tail)                       # years
    tail = re.sub(r"\bvol(ume)?\.?\s*\d+", " ", tail, flags=re.I)           # volume
    tail = re.sub(r"\$\s*\d+(\.\d+)?", " ", tail)                           # prices
    tail = re.sub(r"\b(?:lot|set|run|bundle)\s+of\s+\d+", " ", tail, flags=re.I)  # "lot of 10"
    tail = re.sub(r"\b\d+[\s-]*(?:comics?|books?|issues?|pcs|pieces|count|ct)\b", " ", tail, flags=re.I)
    tail = re.sub(r"\(\s*\d+\s*\)", " ", tail)                              # "(10)"
    tail = re.sub(r"\b\d+\s*x\b|\bx\s*\d+\b", " ", tail, flags=re.I)        # "x10"
    removed = set()

    def drop(mm):
        removed.update(int(n) for n in re.findall(r"\d{1,2}", mm.group(2)))
        return " "
    tail = re.sub(r"\b(missing|minus|except|without|no)\b((?:[\s,&/+#]|and|\d{1,2})*)", drop, tail, flags=re.I)

    issues = set()

    def add_range(mm):
        a, b = int(mm.group(1)), int(mm.group(2))
        if 1 <= a < b <= MAX_ISSUE:
            issues.update(range(a, b + 1))
        return " "
    tail = re.sub(r"#?\s*(\d{1,2})\s*(?:-|–|—|thru|through|to)\s*#?\s*(\d{1,2})(?![\d.])", add_range, tail, flags=re.I)
    for n in re.findall(r"(?<![\d.])#?\s*(\d{1,2})(?![\d.%])", tail):
        if 1 <= int(n) <= MAX_ISSUE:
            issues.add(int(n))
    issues = sorted(issues - removed)
    # Drop a stray number far from every other issue ("#20-25 ... #1"), since one
    # mis-read #1 would make the whole lot look like a steal.
    if len(issues) >= 3:
        issues = [n for n in issues if min(abs(n - o) for o in issues if o != n) <= 3]
    return issues


def lot_value(issues, comps, first_print):
    """Combined raw value of the issues and the per-issue breakdown.

    Lot titles rarely say which printing the books are, and later prints (above all
    of #1) sell for a fraction of a first print. So full first-print (Cover A) values
    are used only when the title says "1st print"; otherwise each book is valued from
    the sheet's "Later print" rows, or LOT_FALLBACK_VALUE when there's no such row."""
    cover = "cover a" if first_print else "later print"
    raw = {c["issue"]: c["value"] for c in comps if c["grade"] == "raw" and c["cover"].lower() == cover
           and not c["include"] and c.get("series", "batman") == "batman"}
    parts, guessed = [], 0
    for n in issues:
        v = raw.get(n)
        if v is None:
            v, guessed = LOT_FALLBACK_VALUE, guessed + 1
        parts.append((n, v))
    return sum(v for _, v in parts), parts, guessed


def match_lot(title):
    """(issues, reason) for a lot title; issues empty when it isn't a usable lot."""
    t = normalize_title(title)
    if not re.search(r"absolute\s+batman", t, re.I):
        return [], "not Absolute Batman"
    for r in LOT_SKIP_RE:
        hit = r.search(t)
        if hit:
            return [], f"lot skipped '{hit.group(0)}'"
    if PRINTING_RE.search(t) and not FIRST_PRINT_RE.search(t):
        return [], "lot has later printings"
    issues = parse_lot_issues(t)
    if len(issues) < 3:
        return [], "lot issues unclear"
    return issues, "ok"


def compact_ranges(nums):
    out, start, prev = [], None, None
    for n in nums + [None]:
        if start is None:
            start = prev = n
        elif n is not None and n == prev + 1:
            prev = n
        else:
            out.append(f"#{start}" if start == prev else f"#{start}-{prev}")
            start = prev = n
    return ", ".join(out)


LATER_PRINT_RE = re.compile(r"\b(2nd|3rd|4th|5th|second|third|fourth|later)\s*(print|ptg)|\breprint", re.I)
FIRST_EDITION_RE = re.compile(r"\b(1st|first)\s*(print|ptg|edition)", re.I)
MAX_DETAIL_LOOKUPS = 10   # full-listing checks per run (each is one extra eBay call)


def printing_from_details(data):
    """True if the listing's item specifics or description say first print and nothing
    says later print; False otherwise (mixed or unstated counts as not first)."""
    aspects = " ".join(f"{a.get('name', '')}: {a.get('value', '')}" for a in data.get("localizedAspects") or [])
    desc = re.sub(r"<[^>]+>", " ", data.get("description") or "")
    text = " ".join([aspects, data.get("shortDescription") or "", desc])
    return bool(FIRST_EDITION_RE.search(text)) and not LATER_PRINT_RE.search(text)


def evaluate_lots(items, comps, cfg, seen, details=None, now=None):
    """details(item_id) -> item JSON, used to check printing for lots whose title doesn't say.
    Returns (deals, skipped). Each deal has kind "deal" or "check1" (safe even as reprints,
    big upside if the #1 is a first print)."""
    deals, skipped = [], {}
    lookups = 0
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    for item in items:
        item_id = item.get("itemId")
        title = item.get("title", "")
        issues, reason = match_lot(title)
        if not issues:
            key = reason.split(" '")[0]
            skipped[key] = skipped.get(key, 0) + 1
            continue
        if item_id in seen:
            continue
        price, ship, ship_known, auction = listing_total(item)
        if price is None or (auction and too_far_off(item, cfg)):
            continue
        if not ship_known:
            ship = LOT_SHIP_GUESS
        total = price + ship
        fp_value, fp_parts, fp_guessed = lot_value(issues, comps, True)
        lp_value, lp_parts, lp_guessed = lot_value(issues, comps, False)
        pm = cfg.get("profit_min", 50)
        n_books = len(issues)
        fp_deal = ((total <= cfg["lot_ratio"] * fp_value and fp_value - total >= cfg["lot_min_savings"])
                   or lot_net(fp_value, n_books, total) >= pm)

        first_print, source = bool(FIRST_PRINT_RE.search(title)), "title"
        if not first_print and fp_deal and details:
            cache = seen.get(f"chk|{item_id}")
            if cache is not None:
                first_print = cache.get("fp", False)
            elif lookups < MAX_DETAIL_LOOKUPS:
                lookups += 1
                try:
                    first_print = printing_from_details(details(item_id))
                    seen[f"chk|{item_id}"] = {"at": stamp, "fp": first_print}
                except requests.RequestException as e:
                    print("Listing check failed:", e, file=sys.stderr)
            source = "listing"

        base = {"item": item, "issues": issues, "price": price, "ship": ship, "ship_known": ship_known,
                "total": total, "auction": auction, "first_print": first_print, "source": source,
                "fp_value": fp_value, "lp_value": lp_value}
        if first_print and fp_deal:
            deals.append(dict(base, kind="deal", value=fp_value, parts=fp_parts, guessed=fp_guessed))
        elif not first_print and ((total <= cfg["lot_ratio"] * lp_value
                                   and lp_value - total >= cfg["lot_min_savings"])
                                  or lot_net(lp_value, n_books, total) >= pm):
            deals.append(dict(base, kind="deal", value=lp_value, parts=lp_parts, guessed=lp_guessed))
        elif (not first_print and 1 in issues and total <= lp_value
              and fp_value - total >= cfg["lot_min_savings"]):
            deals.append(dict(base, kind="check1", value=lp_value, parts=fp_parts, guessed=lp_guessed))
    if lookups:
        print(f"Lot listing checks: {lookups}")
    return deals, skipped


def send_lot_alert(deal, cfg, dry_run):
    item = deal["item"]
    n = len(deal["issues"])
    kind = "Auction" if deal["auction"] else "Buy It Now"
    ranges = compact_ranges(deal["issues"]).replace("#", "").replace(", ", ",")
    ship = ship_text(deal["ship"], deal["ship_known"])
    if deal["kind"] == "check1":
        title = f"${deal['price']:.0f} · Ab lot #{ranges} ({n} books) \U0001F50D"
        lines = [f"Worth ${deal['lp_value']:.0f} as later prints",
                 f"${deal['fp_value']:.0f} if the #1 is a 1st print",
                 f"{kind} · {ship}",
                 "Check the #1 for 1st print"]
        max_bid = int(deal["lp_value"] - deal["ship"])
        priority = 3
    else:
        title = f"${deal['price']:.0f} · Ab lot #{ranges} ({n} books) \U0001F4E6"
        net = lot_net(deal["value"], n, deal["total"])
        if deal["first_print"]:
            where = "title" if deal["source"] == "title" else "listing"
            lines = [f"Worth ${deal['fp_value']:.0f} as 1st prints",
                     f"Profit: ${net:.0f} after fees",
                     f"{kind} · {ship} · 1st prints per {where}"]
        else:
            lines = [f"Worth ${deal['lp_value']:.0f} as later prints",
                     f"${deal['fp_value']:.0f} if 1st prints",
                     f"{kind} · {ship} · printing not stated"]
        if deal["guessed"]:
            lines.append(f"{deal['guessed']} issue(s) guessed at ${LOT_FALLBACK_VALUE:.0f}")
        fees = deal["value"] - lot_net(deal["value"], n, 0)
        max_bid = int(max(cfg["lot_ratio"] * deal["value"], deal["value"] - fees - cfg.get("profit_min", 50))
                      - deal["ship"])
        priority = 4
    if deal["auction"]:
        lines.insert(0, f"Max ${max_bid} · bid ${deal['price']:.0f} · {item.get('bidCount', 0)} bids · ends {end_text(item)}")
    url = item.get("itemWebUrl", "")
    actions = [{"action": "view", "label": "Open lot", "url": url, "clear": True}, skip_action(item)]
    post_ntfy(title, lines, priority, url, item_image(item), actions, dry_run)


# ---------------------------------------------------------------- eBay

def ebay_token():
    cid = os.environ["EBAY_CLIENT_ID"]
    secret = os.environ["EBAY_CLIENT_SECRET"]
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    resp = requests.post(
        EBAY_TOKEN_URL,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


AUCTION_MARK = "_last_auction_scan"  # stored in seen.json
MISSPELL_QUERY = "(absolut,abs,absoulte,absolte,abslute) batman"
LOT_QUERY = "absolute batman (lot,run,set,bundle,complete,issues)"
# Key issues of the other Absolute titles (only books with sheet rows can alert).
KEYS_QUERY = "absolute (wonder,superman,flash,lantern,manhunter)"


def ebay_search(token, filters, sort, pages=2, q="absolute batman"):
    headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    items = []
    for page in range(pages):
        params = {
            "q": q,
            "category_ids": COMICS_CATEGORY,
            "filter": ",".join(filters),
            "sort": sort,
            "limit": 200,
            "offset": page * 200,
        }
        resp = requests.get(EBAY_SEARCH_URL, headers=headers, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("itemSummaries", [])
        items.extend(batch)
        if len(batch) < 200:
            break
    return items


EBAY_ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"


def ebay_item(token, item_id):
    from urllib.parse import quote
    resp = requests.get(EBAY_ITEM_URL + quote(item_id, safe=""), timeout=30,
                        headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
    resp.raise_for_status()
    return resp.json()


def listing_total(item):
    """(item price, shipping, shipping_known) using current bid for auctions."""
    is_auction = "AUCTION" in item.get("buyingOptions", []) and "FIXED_PRICE" not in item.get("buyingOptions", [])
    price_obj = item.get("currentBidPrice") if is_auction and item.get("currentBidPrice") else item.get("price")
    price = money((price_obj or {}).get("value"))
    ship, known = 0.0, False
    for opt in item.get("shippingOptions", []) or []:
        cost = money((opt.get("shippingCost") or {}).get("value"))
        if cost is not None:
            ship, known = cost, True
            break
    return price, ship, known, is_auction


# ---------------------------------------------------------------- alerts

def load_seen():
    try:
        with open(SEEN_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    seen = {k: v for k, v in seen.items() if v.get("at", "") >= cutoff}
    with open(SEEN_FILE, "w") as f:
        json.dump(seen, f, indent=1, sort_keys=True)


def ascii_only(text):
    return text.encode("ascii", "ignore").decode()


def minutes_left(item, now):
    try:
        end = datetime.fromisoformat(item.get("itemEndDate", "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (end - now).total_seconds() / 60


# Resale fees: you resell on Whatnot (rough US figures, change to match your selling).
WN_COMMISSION = 0.08        # Whatnot commission on the sale price
WN_PROCESSING = 0.029       # payment processing on the whole order (price + shipping + tax)
WN_ORDER_FEE = 0.30         # per-order processing fee
WN_BUYER_SHIP = 5.0         # shipping your buyer pays (processing is charged on it)
WN_TAX = 0.08               # rough sales tax the buyer pays (processing is charged on it)
# Shipping to assume when a listing doesn't show its cost (calculated shipping).
ASSUMED_SHIP = {"raw": 8.0, "graded": 15.0}
# Your buyer pays shipping when you resell, so nothing is taken out for it here.


def apply_ship_estimate(comp, ship, ship_known):
    """Return (ship, estimated) using the assumed cost when the listing has none."""
    if ship_known:
        return ship, False
    return ASSUMED_SHIP["raw" if comp["grade"] == "raw" else "graded"], True


def deal_rules():
    return {
        "ratio": float(os.environ.get("DEAL_RATIO") or 0.5),
        "high_ratio": float(os.environ.get("HIGH_RATIO") or 0.6),
        "high_value": float(os.environ.get("HIGH_VALUE") or 100),
        "min_savings": float(os.environ.get("MIN_SAVINGS") or 20),
        "profit_min": float(os.environ.get("PROFIT_MIN") or 50),
    }


def ratio_for(value, cfg=None):
    cfg = cfg or deal_rules()
    if value >= cfg.get("high_value", 100):
        return cfg.get("high_ratio", 0.6)
    return cfg["ratio"]


def whatnot_fees(price):
    """Whatnot fees on one sale at this price."""
    order = price * (1 + WN_TAX) + WN_BUYER_SHIP
    return WN_COMMISSION * price + WN_PROCESSING * order + WN_ORDER_FEE


def net_profit(value, cost):
    """Profit if you resell at market value on Whatnot (buyer pays your shipping)."""
    return value - whatnot_fees(value) - cost


def lot_net(value, n, cost):
    """Profit selling a lot's books one at a time on Whatnot."""
    n = max(n, 1)
    return value - whatnot_fees(value / n) * n - cost


def is_deal(value, total, cfg=None):
    """A deal is at or under the ratio for its value (with at least MIN_SAVINGS off),
    or it clears PROFIT_MIN after Whatnot fees at any ratio."""
    cfg = cfg or deal_rules()
    spread = value - total
    return ((total <= ratio_for(value, cfg) * value and spread >= cfg["min_savings"])
            or net_profit(value, total) >= cfg.get("profit_min", 50))


def max_cost(value, cfg=None):
    """Most you can pay all-in and still call it a deal."""
    cfg = cfg or deal_rules()
    return max(ratio_for(value, cfg) * value, value - whatnot_fees(value) - cfg.get("profit_min", 50))


def book_label(comp, short=False):
    grade = "raw" if comp["grade"] == "raw" else (comp["grade"] if short else f"CGC {comp['grade']}")
    label = f"{SERIES_SHORT.get(comp.get('series', 'batman'), 'Abs')} #{comp['issue']} {grade}"
    if comp["cover"].lower() != "cover a":
        label += f" {comp['cover']}"
    return label


def max_bid_for(deal):
    return int(max_cost(deal["comp"]["value"]) - deal["ship"])


def bid_advice(deal):
    """One-line max bid and profit (kept for the text format and tests)."""
    max_bid = max_bid_for(deal)
    if max_bid <= deal["price"]:
        return f"Already past the max bid (${max_bid}). Skip unless you want it."
    profit = net_profit(deal["comp"]["value"], max_bid + deal["ship"])
    return f"MAX BID ${max_bid}. Win at ${max_bid} -> Profit: ${profit:.0f} after Whatnot fees."


def ship_text(ship, known, estimated=False):
    if known and ship == 0:
        return "free ship"
    return f"+${ship:.0f} ship" + (" (est.)" if estimated or not known else "")


def end_text(item, with_left=False, now=None):
    try:
        end = datetime.fromisoformat(item.get("itemEndDate", "").replace("Z", "+00:00"))
    except ValueError:
        return "soon"
    txt = end.astimezone(ZoneInfo(LOCAL_TZ)).strftime("%-I:%M %p")
    if with_left:
        mins = max(0, int((end - (now or datetime.now(timezone.utc))).total_seconds() // 60))
        txt += f" ({mins // 60}h {mins % 60}m)" if mins >= 60 else f" ({mins}m)"
    return txt


def item_image(item):
    return ((item.get("image") or {}).get("imageUrl")
            or ((item.get("thumbnailImages") or [{}])[0]).get("imageUrl") or "")


def item_state(item):
    loc = item.get("itemLocation") or {}
    return loc.get("stateOrProvince") or (loc.get("country") if loc.get("country") not in (None, "US") else "")


def seller_warning(item):
    s = item.get("seller") or {}
    score, pct = s.get("feedbackScore"), money(s.get("feedbackPercentage"))
    if score is not None and int(score) < 50:
        return f"Watch: seller has {score} feedback"
    if pct is not None and pct < 98:
        return f"Watch: seller {pct:g}% positive"
    return ""


def comps_url(comp):
    src = comp.get("source") or ""
    if src.startswith("http"):
        return src
    series = comp.get("series", "batman")
    return f"https://covrprice.com/search/?search=absolute%20{series.replace(' ', '%20')}%20{comp['issue']}"


def skip_action(item):
    topic = os.environ.get("NTFY_TOPIC", "")
    return {"action": "http", "label": "Skip", "url": f"https://ntfy.sh/{topic}-skip",
            "method": "POST", "body": item.get("itemId", ""), "clear": True}


def post_ntfy(title, lines, priority, click, image, actions, dry_run):
    body = "\n".join(l for l in lines if l)
    if dry_run:
        print(f"\n[ALERT p{priority}] {title}\n{body}\nimage: {image}\nbuttons: "
              + ", ".join(a["label"] for a in actions) + f"\n{click}")
        return
    payload = {"topic": os.environ["NTFY_TOPIC"], "title": title, "message": body,
               "priority": priority, "click": click, "actions": actions}
    if image:
        payload["attach"] = image
        payload["filename"] = "listing.jpg"
    requests.post("https://ntfy.sh/", json=payload, timeout=30).raise_for_status()


def send_alert(deal, dry_run, reminder=False):
    """Buy It Now = urgent. Auctions = normal heads-up, then a high-priority
    reminder shortly before the end if the price is still under the max bid."""
    item, comp = deal["item"], deal["comp"]
    value, total, price = comp["value"], deal["total"], deal["price"]
    pct = round(100 * total / value)
    ship = ship_text(deal["ship"], deal["ship_known"], deal.get("ship_estimated"))
    url = item.get("itemWebUrl", "")
    warn = seller_warning(item)
    if not deal["auction"]:
        state = item_state(item)
        title = f"${price:.0f} · {book_label(comp)} \U0001F525"
        lines = [f"Market ${value:.0f} · {pct}%",
                 f"Profit: ${net_profit(value, total):.0f} after fees",
                 "Buy It Now · " + ship + (f" · {state}" if state else ""), warn]
        actions = [{"action": "view", "label": "Buy now", "url": url, "clear": True},
                   {"action": "view", "label": "Comps", "url": comps_url(comp)}, skip_action(item)]
        priority = 5
    else:
        max_bid = max_bid_for(deal)
        profit = net_profit(value, max_bid + deal["ship"])
        bids = item.get("bidCount", 0)
        if reminder:
            mins = max(1, round(deal.get("minutes_left") or 0))
            title = f"{mins} min · {book_label(comp, short=True)} · bid ${price:.0f} ⏰"
            lines = [f"Market ${value:.0f} · still under your max ${max_bid}",
                     f"Win at ${max_bid} → Profit: ${profit:.0f}",
                     f"{bids} bids · ends {end_text(item)}", warn]
            actions = [{"action": "view", "label": "Bid now", "url": url, "clear": True}, skip_action(item)]
            priority = 4
        else:
            title = f"Max ${max_bid} · {book_label(comp)} \U0001F528"
            lines = [f"Market ${value:.0f} · bid ${price:.0f} now · {bids} bids",
                     f"Win at ${max_bid} → Profit: ${profit:.0f}",
                     f"Ends {end_text(item, with_left=True)} · {ship}", warn]
            actions = [{"action": "view", "label": "Open auction", "url": url, "clear": True},
                       {"action": "view", "label": "Comps", "url": comps_url(comp)}, skip_action(item)]
            priority = 3
    post_ntfy(title, lines, priority, url, item_image(item), actions, dry_run)


def apply_skips(seen, now):
    """Listings you tapped Skip on (the Skip button posts the item id to <topic>-skip)."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return 0
    try:
        resp = requests.get(f"https://ntfy.sh/{topic}-skip/json", params={"poll": "1", "since": "48h"}, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        print("Could not read skips:", e, file=sys.stderr)
        return 0
    count = 0
    for line in resp.text.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        item_id = (msg.get("message") or "").strip()
        if msg.get("event") != "message" or not item_id:
            continue
        entry = seen.setdefault(item_id, {"at": now.isoformat()})
        if not entry.get("skipped"):
            entry.update(skipped=True, reminded=True)
            count += 1
    return count


# ---------------------------------------------------------------- main

def too_far_off(item, cfg):
    """True for an auction ending later than AUCTION_HOURS from now. Some auctions
    come back from the Buy It Now searches (or past eBay's end-date filter), so the
    window is checked here too."""
    left = minutes_left(item, datetime.now(timezone.utc))
    return left is not None and left > cfg.get("auction_hours", 2) * 60


def evaluate(items, comps, cfg, seen):
    deals, skipped = [], {}
    for item in items:
        item_id = item.get("itemId")
        title = item.get("title", "")
        comp, reason = match_comp(title, comps)
        if not comp:
            skipped[reason.split(" '")[0]] = skipped.get(reason.split(" '")[0], 0) + 1
            continue
        price, ship, ship_known, auction = listing_total(item)
        if price is None:
            continue
        ship, ship_est = apply_ship_estimate(comp, ship, ship_known)
        total = price + ship
        if cfg["max_price"] and total > cfg["max_price"]:
            continue
        if not is_deal(comp["value"], total, cfg):
            continue
        if item_id in seen:
            continue
        if auction and too_far_off(item, cfg):
            skipped["auction ends too late"] = skipped.get("auction ends too late", 0) + 1
            continue
        deals.append({"item": item, "comp": comp, "price": price, "ship": ship, "ship_known": ship_known,
                      "ship_estimated": ship_est, "total": total, "auction": auction})
    return deals, skipped


def auction_reminders(items, comps, cfg, seen, now):
    """Auctions we already alerted on that are about to end and are still a deal."""
    due = []
    for item in items:
        entry = seen.get(item.get("itemId"))
        if not entry or entry.get("reminded"):
            continue
        price, ship, ship_known, auction = listing_total(item)
        if not auction or price is None:
            continue
        left = minutes_left(item, now)
        if left is None or left <= 0 or left > cfg["remind_minutes"]:
            continue
        entry["reminded"] = True  # only ever one reminder per auction
        comp, _ = match_comp(item.get("title", ""), comps)
        if not comp:
            continue
        ship, ship_est = apply_ship_estimate(comp, ship, ship_known)
        total = price + ship
        if not is_deal(comp["value"], total, cfg):
            print(f"No reminder for {item.get('itemId')}: price rose to ${total:.2f}")
            continue
        due.append({"item": item, "comp": comp, "price": price, "ship": ship, "ship_known": ship_known,
                    "ship_estimated": ship_est, "total": total, "auction": True, "minutes_left": left})
    return due


def main():
    cfg = {
        "ratio": float(os.environ.get("DEAL_RATIO") or 0.5),
        "min_savings": float(os.environ.get("MIN_SAVINGS") or 20),
        "profit_min": float(os.environ.get("PROFIT_MIN") or 50),
        "high_ratio": float(os.environ.get("HIGH_RATIO") or 0.6),
        "high_value": float(os.environ.get("HIGH_VALUE") or 100),
        "max_price": money(os.environ.get("MAX_PRICE")),
        "auction_hours": float(os.environ.get("AUCTION_HOURS") or 2),
        "remind_minutes": float(os.environ.get("REMIND_MINUTES") or 25),
        "auction_every": float(os.environ.get("AUCTION_EVERY") or 15),
        "lot_ratio": float(os.environ.get("LOT_RATIO") or 0.5),
        "lot_min_savings": float(os.environ.get("LOT_MIN_SAVINGS") or 30),
    }
    dry_run = os.environ.get("DRY_RUN") == "1"
    comps = load_comps()
    seen = load_seen()
    token = ebay_token()

    now = datetime.now(timezone.utc)
    skipped_now = apply_skips(seen, now)
    if skipped_now:
        print(f"Skipped by you: {skipped_now}")
    end = now + timedelta(hours=cfg["auction_hours"])
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    common = ["deliveryCountry:US", "priceCurrency:USD"]
    bin_items = ebay_search(token, common + ["buyingOptions:{FIXED_PRICE|BEST_OFFER}"], "newlyListed")
    bin_items += ebay_search(token, common + ["buyingOptions:{FIXED_PRICE|BEST_OFFER}"], "newlyListed",
                             pages=1, q=MISSPELL_QUERY)
    bin_items += ebay_search(token, common + ["buyingOptions:{FIXED_PRICE|BEST_OFFER}"], "newlyListed",
                             pages=1, q=KEYS_QUERY)
    lot_items = ebay_search(token, common + ["buyingOptions:{FIXED_PRICE|BEST_OFFER}"], "newlyListed",
                            pages=1, q=LOT_QUERY)

    # Auctions only every AUCTION_EVERY minutes (Buy It Now goes every run).
    last = (seen.get(AUCTION_MARK) or {}).get("at")
    try:
        since = (now - datetime.fromisoformat(last)).total_seconds() / 60 if last else None
    except ValueError:
        since = None
    auction_items = []
    if since is None or since >= cfg["auction_every"] - 1:
        auction_items = ebay_search(
            token, common + ["buyingOptions:{AUCTION}", f"itemEndDate:[{iso(now)}..{iso(end)}]"], "endingSoonest"
        )
        auction_items += ebay_search(
            token, common + ["buyingOptions:{AUCTION}", f"itemEndDate:[{iso(now)}..{iso(end)}]"], "endingSoonest",
            pages=1, q=MISSPELL_QUERY,
        )
        auction_items += ebay_search(
            token, common + ["buyingOptions:{AUCTION}", f"itemEndDate:[{iso(now)}..{iso(end)}]"], "endingSoonest",
            pages=1, q=KEYS_QUERY,
        )
        lot_items += ebay_search(
            token, common + ["buyingOptions:{AUCTION}", f"itemEndDate:[{iso(now)}..{iso(end)}]"], "endingSoonest",
            pages=1, q=LOT_QUERY,
        )
        seen[AUCTION_MARK] = {"at": now.isoformat()}
        print(f"Fetched {len(bin_items)} Buy It Now and {len(auction_items)} auctions ending within {cfg['auction_hours']:g}h")
    else:
        print(f"Fetched {len(bin_items)} Buy It Now; auctions skipped (last checked {since:.0f} min ago)")

    by_id = {i["itemId"]: i for i in bin_items + auction_items if i.get("itemId")}
    deals, skipped = evaluate(by_id.values(), comps, cfg, seen)
    print("Skipped:", json.dumps(skipped, sort_keys=True))
    print(f"Deals found: {len(deals)}")

    reminders = auction_reminders(auction_items, comps, cfg, seen, now)
    print(f"Auction reminders: {len(reminders)}")

    lot_by_id = {i["itemId"]: i for i in bin_items + auction_items + lot_items if i.get("itemId")}
    lot_deals, lot_skipped = evaluate_lots(lot_by_id.values(), comps, cfg, seen,
                                           details=lambda i: ebay_item(token, i), now=now)
    print(f"Lots checked: {len(lot_items)}; lot deals: {len(lot_deals)}")
    for deal in sorted(lot_deals, key=lambda d: d["total"] / max(d["value"], 1)):
        try:
            send_lot_alert(deal, cfg, dry_run)
            seen[deal["item"]["itemId"]] = {"at": now.isoformat(), "total": round(deal["total"], 2),
                                            "auction": deal["auction"], "reminded": True, "lot": True}
        except requests.RequestException as e:
            print("Lot alert failed:", e, file=sys.stderr)

    for deal in sorted(deals, key=lambda d: d["total"] / d["comp"]["value"]):
        try:
            # An auction first spotted inside the reminder window gets one
            # "ending soon" alert instead of two alerts.
            left = minutes_left(deal["item"], now) if deal["auction"] else None
            late = left is not None and 0 < left <= cfg["remind_minutes"]
            if late:
                deal["minutes_left"] = left
            send_alert(deal, dry_run, reminder=late)
            seen[deal["item"]["itemId"]] = {"at": now.isoformat(), "total": round(deal["total"], 2),
                                            "auction": deal["auction"], "reminded": late or not deal["auction"]}
        except requests.RequestException as e:
            print("Alert failed:", e, file=sys.stderr)
    for deal in reminders:
        try:
            send_alert(deal, dry_run, reminder=True)
        except requests.RequestException as e:
            print("Reminder failed:", e, file=sys.stderr)
    if not dry_run:
        save_seen(seen)


if __name__ == "__main__":
    main()
