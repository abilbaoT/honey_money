"""Text of SEC filings: HTML to text, 10-K / 10-Q sections, paragraphs and what changed from last year.

Pure functions (no network, no database), so they can be tested with small texts.
"""
import difflib
import html
import re
from typing import Optional, Dict, List, Tuple

TENK_ITEMS = ("1A", "1B", "1C", "1", "2", "3", "4", "5", "6", "7A", "7", "8", "9A", "9B", "9C", "9", "10")
_INLINE_REJECT = (
    r"(?!\s*(?:[,;\"“”'’(\[]"
    r"|(?:and|or|of|in|to|for|from|by|at|on|with|under|above|below|herein|hereof|thereof|therein|thereto"
    r"|through|thru|is|are|was|were|has|have|had|may|might|will|would|shall|should|can|could|must"
    r"|includes?|including|contains?|requires?|provides?|discusses?|describes?|sets?|refers?|as|which|that|the|this|our|see)\b))"
)
_HEADING_TAIL = r"\s*(?:[.:\-—–]\s*(?=[A-Z0-9\n]|$)|(?=\s+[A-Z]|\s*$))"
_ITEM_RE = re.compile(
    r"(?im)^\s*(?:part\s+[iv1234]+\s*[,.\-—–:]\s*)?item\s+("
    + "|".join(TENK_ITEMS)
    + r")\b"
    + _INLINE_REJECT
    + _HEADING_TAIL
)
_MIN_FALLBACK_CHARS = 1000
# Standalone major SEC section titles used by integrated-report 10-K / 10-Q filings (e.g. INTC, GE)
_TITLE_PATTERNS = (
    ("1", r"(?:fundamentals\s+of\s+our\s+business|our\s+business|business(?:\s+overview)?)"),
    ("1A", r"risk\s+factors"),
    ("1B", r"unresolved\s+staff\s+comments"),
    ("1C", r"cybersecurity"),
    ("2", r"properties"),
    ("3", r"legal\s+proceedings"),
    ("4", r"mine\s+safety\s+disclosures"),
    ("5", r"market\s+for\s+registrant['’]?s\s+common\s+equity.*"),
    ("6", r"selected\s+financial\s+data"),
    ("7", r"management['’]?s\s+discussion\s+and\s+analysis(?:\s+of\s+financial\s+condition(?:\s+and\s+results\s+of\s+operations)?)?"),
    ("7A", r"quantitative\s+and\s+qualitative\s+disclosures\s+about\s+market\s+risk"),
    ("8", r"financial\s+statements\s+and\s+supplementa(?:ry|l)\s+(?:data|details)"),
    ("9A", r"controls\s+and\s+procedures"),
)
_TITLE_RE = re.compile(
    r"(?im)^\s*(?:" + "|".join(f"(?P<k_{k}>{pat})" for k, pat in _TITLE_PATTERNS) + r")\s*$"
)


def html_to_text(doc: str) -> str:
    """Readable text with one block (paragraph, table row, list item) per line."""
    s = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", doc)
    s = re.sub(r"(?is)<ix:header>.*?</ix:header>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table)>", "\n", s)
    s = re.sub(r"(?i)</t[dh]>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ").replace("​", " ")
    lines = (re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in s.splitlines())
    return "\n".join(line for line in lines if line)


def _spans(text: str, pattern: re.Pattern, keys) -> Dict[str, str]:
    """For each key, the longest span from one of its headings to the next heading of any key
    (the table of contents gives short spans; the body, the long one)."""
    hits = [(m.start(), m.group(1).upper()) for m in pattern.finditer(text)]
    best: Dict[str, str] = {}
    for i, (pos, key) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(text)
        if key in keys and end - pos > len(best.get(key, "")):
            best[key] = text[pos:end].strip()
    return best


def _title_fallback_spans(text: str, keys, min_chars: int = _MIN_FALLBACK_CHARS) -> Dict[str, str]:
    """Longest span per SEC section key using standalone title headings for integrated 10-K/10-Q filings
    whose body omits 'Item X.' prefixes. Consecutive hits of the same key (running page headers) merge."""
    hits: List[Tuple[int, str]] = []
    for m in _TITLE_RE.finditer(text):
        key = next(k for k, _ in _TITLE_PATTERNS if m.group(f"k_{k}") is not None)
        if hits and hits[-1][1] == key:
            continue
        hits.append((m.start(), key))
    best: Dict[str, str] = {}
    for i, (pos, key) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(text)
        if key in keys and end - pos >= min_chars and end - pos > len(best.get(key, "")):
            best[key] = text[pos:end].strip()
    return best


def tenk_sections(text: str, wanted=("1", "1A", "7")) -> Dict[str, str]:
    want = set(wanted)
    out = _spans(text, _ITEM_RE, want)
    short = {k for k in want if len(out.get(k, "")) < _MIN_FALLBACK_CHARS}
    if short:
        fb = _title_fallback_spans(text, short)
        for k, body in fb.items():
            if len(body) > len(out.get(k, "")):
                out[k] = body
    item = out.get("7", "")
    if len(item) < _MIN_FALLBACK_CHARS and re.search(
        r"(?i)contained under the caption\s+[\"“]?financial review\b", item
    ):
        # A cross-reference is not MD&A. Keep the historical Item 7 document and its citations
        # intact by storing the actual discussion under the separate material MDA section.
        del out["7"]
        starts = list(re.finditer(r"(?im)^financial review[ \t]*$", text))
        if starts:
            review = text[starts[-1].start():]
            end = re.search(r"(?im)^consolidated statements of (?:income|operations|earnings)\b", review)
            if end and re.search(r"(?i)management['’]s discussion and analysis", review[:end.start()]):
                out["MDA"] = review[:end.start()].strip()
    return out


_NOTE_RE = re.compile(r"(?im)^\s*(?:note\s+)?(\d{1,2})\.?\s*[-—–:.]?\s*(commitments and contingencies|contingencies|legal proceedings|litigation)\b.*$")
_ANY_NOTE_RE = re.compile(r"(?m)^[ \t]*(?:NOTE|Note)[ \t]+\d{1,2}\.?[ \t]*[-—–:.]?[ \t]*[A-Z][A-Za-z ,&'’-]{3,80}$")


def contingencies_note(text: str, max_chars: int = 20000) -> str:
    """The note on commitments and contingencies (or legal proceedings) of the financial statements:
    the longest span from its heading to the next note heading."""
    best = ""
    for m in _NOTE_RE.finditer(text):
        nxt = next((n.start() for n in _ANY_NOTE_RE.finditer(text, m.end()) if n.group(0).strip() != m.group(0).strip()), len(text))
        if nxt - m.start() > len(best):
            best = text[m.start():nxt].strip()
    return best[:max_chars]


_GUIDE = re.compile(r"(?i)\b(outlook|guidance|targets?|expects?|forecast|anticipates?)\b")


def guidance_excerpt(text: str, before: int = 2, after: int = 25) -> str:
    """Only the lines around the outlook of an earnings release (an older one is read for its guidance)."""
    lines = text.split("\n")
    keep = set()
    for i, line in enumerate(lines):
        if _GUIDE.search(line):
            keep.update(range(max(0, i - before), min(len(lines), i + after + 1)))
    return "\n".join(lines[i] for i in sorted(keep))


_TENQ_RE = re.compile(
    r"(?im)^\s*(part\s+(?:ii|2)\s*[,.\-—–:]\s*)?(?:part\s+(?:i|1)\s*[,.\-—–:]\s*)?item\s+(1A|1|2|3|4|5|6)\b"
    + _INLINE_REJECT
    + _HEADING_TAIL
)


def tenq_mdna(text: str) -> str:
    """Part I, Item 2 (Management's Discussion and Analysis): the longest Part I 'Item 2' span,
    falling back to standalone MD&A title headings for integrated 10-Q filings."""
    hits = [
        (m.start(), ("II-" if m.group(1) else "") + m.group(2).upper())
        for m in _TENQ_RE.finditer(text)
    ]
    best = ""
    for i, (pos, key) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(text)
        if key == "2" and end - pos > len(best):
            best = text[pos:end].strip()
    if len(best) < _MIN_FALLBACK_CHARS:
        fb = _title_fallback_spans(text, {"7"}).get("7", "")
        if len(fb) > len(best):
            best = fb
    return best


_END = (".", "!", "?", ":", ";", '"', "”", ")")
_PAGE = re.compile(r"(?i)table of contents|page \d{1,3}|\d{1,3}")


def paragraphs(text: str, min_chars: int) -> List[str]:
    """Paragraphs of at least min_chars. Some filings put every printed line in its own block; a line
    that does not end a sentence is joined to the next one when that one starts in lower case or the
    line itself is long (a wrapped line, not a heading). Page headers and numbers are skipped, so a
    paragraph cut by a page break is whole again."""
    out: List[str] = []
    cur, last = "", ""
    for line in (x.strip() for x in text.split("\n")):
        if not line or _PAGE.fullmatch(line):
            continue
        if cur and not last.endswith(_END) and (line[0].islower() or len(last) >= 60):
            cur += " " + line
        else:
            if cur:
                out.append(cur)
            cur = line
        last = line
    if cur:
        out.append(cur)
    return [p for p in out if len(p) >= min_chars]


def _norm(p: str) -> str:
    return re.sub(r"\d[\d,.]*", "#", p.lower())


def _shingles(p: str) -> set:
    w = p.split()
    return {" ".join(w[i:i + 3]) for i in range(max(1, len(w) - 2))}


def compare(current: str, prior: str, min_chars: int, minor_ratio: float, candidates: int = 3) -> List[Tuple[str, str]]:
    """Each paragraph of `current` with its status against `prior`: same (identical but for numbers),
    minor (only small edits), changed or new. A paragraph is compared character by character only with
    the `candidates` old paragraphs that share most word triples with it (a paragraph sharing none
    cannot be 50 % similar), which keeps a whole 10-K under a few seconds."""
    cur, old = paragraphs(current, min_chars), paragraphs(prior, min_chars)
    old_norm = [_norm(q) for q in old]
    old_set = set(old_norm)
    index: dict = {}
    for i, q in enumerate(old_norm):
        for s in _shingles(q):
            index.setdefault(s, []).append(i)
    out = []
    for p in cur:
        n = _norm(p)
        if n in old_set:
            out.append((p, "same"))
            continue
        hits: dict = {}
        for s in _shingles(n):
            for i in index.get(s, ()):
                hits[i] = hits.get(i, 0) + 1
        best = 0.0
        for i in sorted(hits, key=hits.get, reverse=True)[:candidates]:
            sm = difflib.SequenceMatcher(None, n, old_norm[i], autojunk=False)
            if sm.real_quick_ratio() <= best or sm.quick_ratio() <= best:
                continue
            best = max(best, sm.ratio())
            if best >= minor_ratio:
                break
        out.append((p, "minor" if best >= minor_ratio else "changed" if best >= 0.5 else "new"))
    return out


def changed_share(statuses: List[Tuple[str, str]]) -> float:
    """Share of the text (by characters) that is new or changed."""
    total = sum(len(p) for p, _ in statuses)
    moved = sum(len(p) for p, s in statuses if s in ("changed", "new"))
    return moved / total if total else 0.0


def chunks(paras: List[str], max_chars: int) -> List[str]:
    """Consecutive paragraphs grouped up to max_chars (a longer paragraph goes alone)."""
    out, cur, size = [], [], 0
    for p in paras:
        if cur and size + len(p) > max_chars:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(p)
        size += len(p) + 1
    if cur:
        out.append("\n".join(cur))
    return out


def normalize_quote(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("—", "-").replace("–", "-").replace("•", " ")
    s = re.sub(r"[^\w%$.,;:'\"()\-/ ]", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def quote_in(quote: str, text: str) -> bool:
    """The quote appears literally in the text (ignoring case, spacing, typographic quotes and dashes);
    an ellipsis splits it into parts that must all appear, in order."""
    t = normalize_quote(text)
    parts = [normalize_quote(x) for x in re.split(r"\.\.\.|…", quote) if x.strip()]
    if not parts or sum(len(p) for p in parts) < 15:
        return False
    pos = 0
    for part in parts:
        i = t.find(part, pos)
        if i < 0:
            return False
        pos = i + len(part)
    return True


_SCALE_HEADER = re.compile(r"\(?\s*(?:in|en)\s+(thousands|millions|billions|miles|millones)\b[^)\n]{0,60}\)?", re.I)


def table_context(text: str, limit: int = 3) -> List[str]:
    """Lines of a chunk that state the scale of its tables («in millions, except per share data»)."""
    seen: List[str] = []
    for line in text.splitlines():
        m = _SCALE_HEADER.search(line)
        if m and len(line) <= 200 and line.strip() not in seen:
            seen.append(line.strip())
        if len(seen) >= limit:
            break
    return seen


def _looks_like_heading(line: str) -> bool:
    """A short title line: no figures beyond an item or note number, no amounts, no closing punctuation."""
    s = line.strip()
    return (3 <= len(s) <= 120 and not s.endswith((".", ";", ",", ":")) and "$" not in s and "%" not in s
            and sum(ch.isdigit() for ch in s) <= 4 and not s.startswith("("))


def quote_context(quote: str, text: str, width: int = 400) -> Dict[str, Optional[str]]:
    """Where a verified quote sits in its chunk: the nearest heading above it, the scale header of its
    table and an excerpt of the surrounding lines. Kept in SQLite so the citation survives cache pruning."""
    parts = [normalize_quote(x) for x in re.split(r"\.\.\.|…", quote) if x.strip()]
    lines = text.splitlines()
    hit = None
    if parts:
        for i, line in enumerate(lines):
            if parts[0][:40] and parts[0][:40] in normalize_quote(line):
                hit = i
                break
    if hit is None:
        return {"heading": None, "excerpt": None}
    heading = next((lines[j].strip() for j in range(hit - 1, max(-1, hit - 40), -1) if _looks_like_heading(lines[j])), None)
    scale = next((lines[j].strip() for j in range(hit, max(-1, hit - 60), -1) if _SCALE_HEADER.search(lines[j])), None)
    if scale and scale != heading:
        heading = f"{heading} · {scale}" if heading else scale
    lo, hi = max(0, hit - 1), min(len(lines), hit + 2)
    excerpt = "\n".join(x.strip() for x in lines[lo:hi] if x.strip())
    return {"heading": heading[:300] if heading else None, "excerpt": excerpt[:width] or None}
