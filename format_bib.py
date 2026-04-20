#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable


DBLP_SEARCH_API = "https://dblp.org/search/publ/api"
DBLP_REC_BIB = "https://dblp.org/rec/{key}.bib?param=0"
USER_AGENT = "format-bib/1.0 (+https://dblp.org/)"
REQUEST_MIN_INTERVAL = 1.0
REQUEST_LAST_AT = 0.0


@dataclass
class BibSegment:
    kind: str
    text: str


@dataclass
class ParsedEntry:
    entry_type: str
    key: str
    fields: dict[str, str]
    raw_text: str


@dataclass
class Candidate:
    key: str
    title: str
    year: str
    doi: str
    venue: str
    volume: str
    publication_type: str
    authors: list[str]
    is_corr: bool
    score: float
    title_ratio: float
    author_overlap: float
    year_match: bool


@dataclass
class Resolution:
    title: str
    normalized_title: str
    found: bool
    bib_text: str = ""
    matched_key: str = ""
    source: str = ""


@dataclass
class JsonTitleResult:
    title: str
    status: str
    matched_key: str = ""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read a BibTeX file, search DBLP for each entry, and replace matched "
            "records with condensed BibTeX."
        )
    )
    parser.add_argument(
        "input",
        nargs="?",
        default="ref.bib",
        help="Input BibTeX file. Default: ref.bib",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output path. Default: <input-stem>.dblp.bib",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Overwrite the input file instead of writing a sibling output file.",
    )
    parser.add_argument(
        "--hits",
        type=int,
        default=5,
        help="Maximum number of DBLP search hits to inspect per entry. Default: 5",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        help="Delay in seconds between DBLP requests. Default: 0",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="HTTP timeout in seconds. Default: 10",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=1.0,
        help="Minimum delay in seconds between any two DBLP HTTP requests. Default: 1",
    )
    parser.add_argument(
        "--titles-json",
        help='Optional JSON file like {"titles": [...]} whose titles should also be added.',
    )
    return parser.parse_args()


def make_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})


def wait_for_request_slot() -> None:
    global REQUEST_LAST_AT
    now = time.monotonic()
    elapsed = now - REQUEST_LAST_AT
    if elapsed < REQUEST_MIN_INTERVAL:
        time.sleep(REQUEST_MIN_INTERVAL - elapsed)
    REQUEST_LAST_AT = time.monotonic()


def retry_delay(exc: BaseException, attempt: int) -> float:
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
        retry_after = exc.headers.get("Retry-After")
        if retry_after:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                pass
        return min(5.0 * (attempt + 1), 30.0)
    return min(1.5 * (attempt + 1), 10.0)


def http_get_text(url: str, timeout: float) -> str:
    request = make_request(url)
    for attempt in range(4):
        try:
            wait_for_request_slot()
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code in {429, 500, 502, 503, 504} and attempt < 3:
                time.sleep(retry_delay(exc, attempt))
                continue
            raise
        except (
            urllib.error.URLError,
            socket.timeout,
            http.client.RemoteDisconnected,
        ) as exc:
            if attempt < 3:
                time.sleep(retry_delay(exc, attempt))
                continue
            raise
    raise RuntimeError(f"Failed to fetch {url}")


def strip_outer_wrapper(value: str) -> str:
    value = value.strip()
    while value:
        if value[0] == "{" and value[-1] == "}" and is_balanced_wrapped(value, "{", "}"):
            value = value[1:-1].strip()
            continue
        if value[0] == '"' and value[-1] == '"' and is_balanced_quoted(value):
            value = value[1:-1].strip()
            continue
        break
    return value


def is_balanced_wrapped(text: str, open_char: str, close_char: str) -> bool:
    depth = 0
    in_quote = False
    escape = False
    for index, char in enumerate(text):
        if escape:
            escape = False
            continue

        if in_quote:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = False
            continue

        if char == "\\":
            escape = True
            continue

        if char == '"':
            in_quote = True
            continue

        if char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0 and index != len(text) - 1:
                return False
            if depth < 0:
                return False
    return depth == 0


def is_balanced_quoted(text: str) -> bool:
    escape = False
    for index, char in enumerate(text):
        if index == 0 or index == len(text) - 1:
            continue
        if escape:
            escape = False
        elif char == "\\":
            escape = True
        elif char == '"':
            return False
    return True


def clean_bibtex_text(value: str) -> str:
    value = strip_outer_wrapper(value)
    value = value.replace("{-}", "-")
    value = re.sub(r"\\url\s*\{[^{}]*\}", " ", value)
    value = value.replace("\\&", "&")
    value = value.replace("\\_", "_")
    value = re.sub(r"\\[a-zA-Z]+\s*", " ", value)
    value = value.replace("\\", "")
    value = value.replace("{", "")
    value = value.replace("}", "")
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def normalize_text(value: str) -> str:
    cleaned = clean_bibtex_text(value).lower()
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_title(value: str) -> str:
    normalized = normalize_text(value)
    normalized = re.sub(r"\b(a|an|the)\b", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def extract_surnames(author_field: str) -> list[str]:
    if not author_field:
        return []
    authors = []
    for author in re.split(r"\s+and\s+", clean_bibtex_text(author_field)):
        author = author.strip()
        if not author:
            continue
        author = re.sub(r"\s+\d{4}$", "", author)
        if "," in author:
            surname = author.split(",", 1)[0].strip()
        else:
            parts = author.split()
            surname = parts[-1] if parts else author
        authors.append(normalize_text(surname))
    return [surname for surname in authors if surname]


def extract_year(value: str) -> str:
    match = re.search(r"\b(19|20)\d{2}\b", clean_bibtex_text(value))
    return match.group(0) if match else ""


def split_segments(text: str) -> list[BibSegment]:
    pattern = re.compile(r"@[A-Za-z]+\s*[\{\(]")
    segments: list[BibSegment] = []
    position = 0
    while True:
        match = pattern.search(text, position)
        if not match:
            if position < len(text):
                segments.append(BibSegment("text", text[position:]))
            break

        if match.start() > position:
            segments.append(BibSegment("text", text[position:match.start()]))

        entry_end = find_entry_end(text, match.start())
        segments.append(BibSegment("entry", text[match.start():entry_end]))
        position = entry_end
    return segments


def find_entry_end(text: str, start: int) -> int:
    opener_index = text.find("{", start)
    closer = "}"
    if opener_index == -1 or (text.find("(", start) != -1 and text.find("(", start) < opener_index):
        opener_index = text.find("(", start)
        closer = ")"
    if opener_index == -1:
        raise ValueError(f"Malformed BibTeX entry near offset {start}")

    opener = text[opener_index]
    depth = 1
    in_quote = False
    escape = False
    index = opener_index + 1
    while index < len(text):
        char = text[index]
        if escape:
            escape = False
            index += 1
            continue

        if in_quote:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = False
        else:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = True
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    return index + 1
        index += 1
    raise ValueError(f"Unterminated BibTeX entry near offset {start}")


def parse_entry(entry_text: str) -> ParsedEntry:
    header_match = re.match(r"@\s*([A-Za-z]+)\s*([\{\(])", entry_text)
    if not header_match:
        raise ValueError("Unsupported BibTeX entry")
    entry_type = header_match.group(1).lower()
    opener = header_match.group(2)
    closer = "}" if opener == "{" else ")"
    inner = entry_text[header_match.end():]
    if not inner.endswith(closer):
        raise ValueError("Malformed BibTeX entry")
    inner = inner[:-1]
    comma_index = find_top_level_comma(inner)
    if comma_index == -1:
        key = inner.strip()
        body = ""
    else:
        key = inner[:comma_index].strip()
        body = inner[comma_index + 1:]
    fields = parse_fields(body)
    return ParsedEntry(entry_type=entry_type, key=key, fields=fields, raw_text=entry_text)


def find_top_level_comma(text: str) -> int:
    depth = 0
    in_quote = False
    escape = False
    for index, char in enumerate(text):
        if escape:
            escape = False
            continue

        if in_quote:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = False
            continue

        if char == "\\":
            escape = True
        elif char == '"':
            in_quote = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            return index
    return -1


def parse_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    index = 0
    length = len(body)
    while index < length:
        while index < length and body[index] in " \t\r\n,":
            index += 1
        if index >= length:
            break

        field_start = index
        while index < length and re.match(r"[A-Za-z0-9_:\-]", body[index]):
            index += 1
        field_name = body[field_start:index].strip().lower()
        while index < length and body[index].isspace():
            index += 1
        if index >= length or body[index] != "=":
            break
        index += 1
        while index < length and body[index].isspace():
            index += 1
        value, index = parse_value(body, index)
        if field_name:
            fields[field_name] = value.strip()
    return fields


def parse_value(text: str, index: int) -> tuple[str, int]:
    if index >= len(text):
        return "", index
    char = text[index]
    if char == "{":
        return parse_wrapped_value(text, index, "{", "}")
    if char == '"':
        return parse_wrapped_value(text, index, '"', '"')

    start = index
    while index < len(text) and text[index] not in ",\n\r":
        index += 1
    return text[start:index].strip(), index


def parse_wrapped_value(text: str, index: int, opener: str, closer: str) -> tuple[str, int]:
    start = index
    if opener == '"':
        index += 1
        escape = False
        while index < len(text):
            char = text[index]
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == closer:
                return text[start:index + 1], index + 1
            index += 1
        raise ValueError("Unterminated quoted value")

    depth = 1
    index += 1
    in_quote = False
    escape = False
    while index < len(text):
        char = text[index]
        if escape:
            escape = False
            index += 1
            continue

        if in_quote:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = False
        else:
            if char == "\\":
                escape = True
            elif char == '"':
                in_quote = True
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    return text[start:index + 1], index + 1
        index += 1
    raise ValueError("Unterminated braced value")


def ensure_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def entry_title(entry: ParsedEntry) -> str:
    return clean_bibtex_text(entry.fields.get("title", ""))


def title_only_entry(title: str) -> ParsedEntry:
    return ParsedEntry(
        entry_type="misc",
        key="",
        fields={"title": title},
        raw_text="",
    )


def build_query(entry: ParsedEntry) -> str:
    title = clean_bibtex_text(entry.fields.get("title", ""))
    if not title:
        return ""

    parts = [title]
    surnames = extract_surnames(entry.fields.get("author", ""))
    if surnames:
        parts.extend(surnames[:3])
    year = extract_year(entry.fields.get("year", ""))
    if year:
        parts.append(year)
    if entry.entry_type == "book":
        volume = clean_bibtex_text(entry.fields.get("volume", ""))
        if volume:
            parts.append(volume)
    return " ".join(parts)


def search_dblp(entry: ParsedEntry, hits: int, timeout: float) -> list[Candidate]:
    query = build_query(entry)
    if not query:
        return []

    params = urllib.parse.urlencode({"q": query, "format": "json", "h": hits})
    url = f"{DBLP_SEARCH_API}?{params}"
    payload = json.loads(http_get_text(url, timeout))
    raw_hits = payload.get("result", {}).get("hits", {}).get("hit", [])

    candidates: list[Candidate] = []
    for hit in ensure_list(raw_hits):
        if not isinstance(hit, dict):
            continue
        info = hit.get("info", {})
        if not isinstance(info, dict):
            continue
        key = str(info.get("key", "")).strip()
        title = str(info.get("title", "")).strip()
        if not key or not title:
            continue
        authors = extract_hit_authors(info.get("authors", {}))
        year = str(info.get("year", "")).strip()
        doi = str(info.get("doi", "")).strip()
        venue = str(info.get("venue", "")).strip()
        volume = str(info.get("volume", "")).strip()
        publication_type = str(info.get("type", "")).strip()
        is_corr = key.startswith("journals/corr/") or venue.lower() == "corr"
        score, title_ratio, author_overlap, year_match = score_candidate(
            entry=entry,
            title=title,
            year=year,
            doi=doi,
            venue=venue,
            volume=volume,
            publication_type=publication_type,
            authors=authors,
            is_corr=is_corr,
        )
        candidates.append(
            Candidate(
                key=key,
                title=title,
                year=year,
                doi=doi,
                venue=venue,
                volume=volume,
                publication_type=publication_type,
                authors=authors,
                is_corr=is_corr,
                score=score,
                title_ratio=title_ratio,
                author_overlap=author_overlap,
                year_match=year_match,
            )
        )
    candidates.sort(
        key=lambda item: (
            item.score,
            item.title_ratio,
            item.author_overlap,
            item.year_match,
            not item.is_corr,
        ),
        reverse=True,
    )
    return candidates


def extract_hit_authors(raw_authors: object) -> list[str]:
    if not isinstance(raw_authors, dict):
        return []
    raw_author = raw_authors.get("author")
    authors: list[str] = []
    for item in ensure_list(raw_author):
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
        else:
            text = str(item).strip()
        if text:
            authors.extend(extract_surnames(text))
    return authors


def score_candidate(
    entry: ParsedEntry,
    title: str,
    year: str,
    doi: str,
    venue: str,
    volume: str,
    publication_type: str,
    authors: list[str],
    is_corr: bool,
) -> tuple[float, float, float, bool]:
    input_title = entry.fields.get("title", "")
    input_doi = clean_bibtex_text(entry.fields.get("doi", "")).lower()
    input_year = extract_year(entry.fields.get("year", ""))
    input_volume = clean_bibtex_text(entry.fields.get("volume", ""))
    input_authors = extract_surnames(entry.fields.get("author", ""))

    normalized_input_title = normalize_title(input_title)
    normalized_hit_title = normalize_title(title)
    title_ratio = SequenceMatcher(None, normalized_input_title, normalized_hit_title).ratio()
    title_equal = normalized_input_title == normalized_hit_title
    title_contains = (
        normalized_input_title
        and normalized_hit_title
        and (
            normalized_input_title in normalized_hit_title
            or normalized_hit_title in normalized_input_title
        )
    )
    title_token_overlap = token_overlap(normalized_input_title, normalized_hit_title)

    author_overlap = 0.0
    if input_authors and authors:
        shared = len(set(input_authors) & set(authors))
        author_overlap = shared / min(len(set(input_authors)), len(set(authors)))

    year_match = bool(input_year and year and input_year == year)
    doi_match = bool(input_doi and doi and input_doi == doi.lower())
    volume_match = bool(input_volume and volume and normalize_text(input_volume) == normalize_text(volume))

    score = 0.0
    if doi_match:
        score += 100.0
    if title_equal:
        score += 60.0
    elif title_ratio >= 0.96:
        score += 54.0
    elif title_ratio >= 0.90:
        score += 44.0
    elif title_ratio >= 0.84:
        score += 34.0
    elif title_contains and title_token_overlap >= 0.70:
        score += 28.0
    else:
        score -= 50.0

    score += author_overlap * 18.0
    if year_match:
        score += 8.0
    elif input_year and year:
        score -= min(abs(int(input_year) - int(year)), 5)
    if volume_match:
        score += 8.0

    expected_type = expected_publication_type(entry.entry_type)
    if expected_type and expected_type in publication_type.lower():
        score += 6.0

    if is_corr:
        score -= 8.0
    else:
        score += 2.0

    journal = clean_bibtex_text(entry.fields.get("journal", "")).lower()
    booktitle = clean_bibtex_text(entry.fields.get("booktitle", "")).lower()
    if "arxiv" in journal or "corr" in journal:
        score += 3.0 if is_corr else -1.0
    if booktitle and not is_corr:
        score += 1.0
    if venue and booktitle and normalize_text(venue) in normalize_text(booktitle):
        score += 2.0

    return score, title_ratio, author_overlap, year_match


def token_overlap(left: str, right: str) -> float:
    left_tokens = set(left.split())
    right_tokens = set(right.split())
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / min(len(left_tokens), len(right_tokens))


def expected_publication_type(entry_type: str) -> str:
    mapping = {
        "article": "journal",
        "inproceedings": "conference",
        "proceedings": "conference",
        "book": "book",
        "incollection": "book",
        "phdthesis": "thesis",
        "mastersthesis": "thesis",
    }
    return mapping.get(entry_type.lower(), "")


def choose_candidate(entry: ParsedEntry, candidates: Iterable[Candidate]) -> Candidate | None:
    candidates = list(candidates)
    if not candidates:
        return None

    best = candidates[0]
    input_doi = clean_bibtex_text(entry.fields.get("doi", "")).lower()
    input_authors = extract_surnames(entry.fields.get("author", ""))
    input_year = extract_year(entry.fields.get("year", ""))
    if input_doi and best.doi.lower() == input_doi:
        return best

    if best.score < 20:
        return None

    if not input_authors and not input_year and best.title_ratio >= 0.96:
        return best

    if best.title_ratio >= 0.96 and (best.author_overlap >= 0.34 or best.year_match):
        return best

    input_volume = clean_bibtex_text(entry.fields.get("volume", ""))
    if (
        best.title_ratio >= 0.84
        and best.author_overlap >= 0.50
        and (best.year_match or (input_volume and normalize_text(input_volume) == normalize_text(best.volume)))
    ):
        return best

    if best.title_ratio >= 0.88 and best.author_overlap >= 0.67:
        return best

    return None


def fetch_condensed_bib(key: str, timeout: float) -> str:
    return http_get_text(DBLP_REC_BIB.format(key=urllib.parse.quote(key)), timeout).strip()


def current_dblp_key(entry: ParsedEntry) -> str:
    if entry.key.startswith("DBLP:"):
        return entry.key.split("DBLP:", 1)[1]
    return ""


def is_corr_key(key: str) -> bool:
    return key.startswith("journals/corr/")


def load_titles_json(path: Path) -> list[str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Titles JSON must be a JSON object.")
    raw_titles = payload.get("titles")
    if not isinstance(raw_titles, list):
        raise ValueError('Titles JSON must contain a list field named "titles".')

    titles: list[str] = []
    seen: set[str] = set()
    for item in raw_titles:
        if not isinstance(item, str):
            raise ValueError('Every item in "titles" must be a string.')
        title = clean_bibtex_text(item)
        normalized = normalize_title(title)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        titles.append(title)
    return titles


def cache_resolution(
    resolution: Resolution,
    positive_cache: dict[str, Resolution],
    negative_cache: dict[str, Resolution],
) -> Resolution:
    if not resolution.normalized_title:
        return resolution
    if resolution.found:
        positive_cache[resolution.normalized_title] = resolution
        negative_cache.pop(resolution.normalized_title, None)
    else:
        negative_cache[resolution.normalized_title] = resolution
    return resolution


def cached_fetch_condensed_bib(
    key: str,
    timeout: float,
    key_cache: dict[str, str],
) -> str:
    if key in key_cache:
        return key_cache[key]
    bib_text = fetch_condensed_bib(key, timeout)
    key_cache[key] = bib_text
    return bib_text


def resolve_entry(
    entry: ParsedEntry,
    args: argparse.Namespace,
    positive_cache: dict[str, Resolution],
    negative_cache: dict[str, Resolution],
    key_cache: dict[str, str],
) -> Resolution:
    title = entry_title(entry)
    normalized_title = normalize_title(title)
    if not normalized_title:
        return Resolution(title=title, normalized_title=normalized_title, found=False)

    cached = positive_cache.get(normalized_title)
    if cached is not None:
        return cached
    cached = negative_cache.get(normalized_title)
    if cached is not None:
        return cached

    direct_key = current_dblp_key(entry)
    if direct_key and not is_corr_key(direct_key):
        try:
            bib_text = cached_fetch_condensed_bib(direct_key, args.timeout, key_cache)
            return cache_resolution(
                Resolution(
                    title=title,
                    normalized_title=normalized_title,
                    found=True,
                    bib_text=bib_text,
                    matched_key=direct_key,
                    source="direct",
                ),
                positive_cache,
                negative_cache,
            )
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            socket.timeout,
            http.client.RemoteDisconnected,
        ):
            pass

    candidates = search_dblp(entry, args.hits, args.timeout)
    best = choose_candidate(entry, candidates)
    if best is not None:
        bib_text = cached_fetch_condensed_bib(best.key, args.timeout, key_cache)
        return cache_resolution(
            Resolution(
                title=title,
                normalized_title=normalized_title,
                found=True,
                bib_text=bib_text,
                matched_key=best.key,
                source="search",
            ),
            positive_cache,
            negative_cache,
        )

    if direct_key:
        bib_text = cached_fetch_condensed_bib(direct_key, args.timeout, key_cache)
        return cache_resolution(
            Resolution(
                title=title,
                normalized_title=normalized_title,
                found=True,
                bib_text=bib_text,
                matched_key=direct_key,
                source="direct-fallback",
            ),
            positive_cache,
            negative_cache,
        )

    return cache_resolution(
        Resolution(
            title=title,
            normalized_title=normalized_title,
            found=False,
            source="missing",
        ),
        positive_cache,
        negative_cache,
    )


def output_path_for(input_path: Path, args: argparse.Namespace) -> Path:
    if args.in_place:
        return input_path
    if args.output:
        return Path(args.output)
    return input_path.with_name(f"{input_path.stem}.dblp{input_path.suffix}")


def log_progress(
    stage: str,
    index: int,
    total: int,
    status: str,
    title: str,
    detail: str = "",
) -> None:
    message = f"[{stage} {index}/{total}] {status}: {title}"
    if detail:
        message += f" -> {detail}"
    print(message, flush=True)


def replace_entries(
    text: str,
    args: argparse.Namespace,
    positive_cache: dict[str, Resolution],
    negative_cache: dict[str, Resolution],
    key_cache: dict[str, str],
) -> tuple[str, list[str], int, dict[str, str]]:
    segments = split_segments(text)
    total_entries = sum(1 for segment in segments if segment.kind == "entry")
    entry_index = 0
    missing_titles: list[str] = []
    replaced = 0
    output_chunks: list[str] = []
    existing_titles: dict[str, str] = {}

    for segment in segments:
        if segment.kind != "entry":
            output_chunks.append(segment.text)
            continue
        entry_index += 1

        try:
            entry = parse_entry(segment.text)
        except ValueError as exc:
            print(f"[WARN] Failed to parse entry, keeping original: {exc}", file=sys.stderr)
            log_progress("bib", entry_index, total_entries, "skip", "<parse failed>", str(exc))
            output_chunks.append(segment.text)
            continue

        title = entry_title(entry)
        if not title:
            log_progress("bib", entry_index, total_entries, "skip", "<empty title>")
            output_chunks.append(segment.text)
            continue
        normalized_title = normalize_title(title)
        if normalized_title and normalized_title not in existing_titles:
            existing_titles[normalized_title] = title

        try:
            resolution = resolve_entry(entry, args, positive_cache, negative_cache, key_cache)
            if not resolution.found:
                missing_titles.append(title)
                output_chunks.append(segment.text)
                log_progress("bib", entry_index, total_entries, "miss", title)
                continue

            output_chunks.append(resolution.bib_text)
            replaced += 1
            log_progress(
                "bib",
                entry_index,
                total_entries,
                "ok",
                title,
                resolution.matched_key,
            )
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            socket.timeout,
            http.client.RemoteDisconnected,
            TimeoutError,
            json.JSONDecodeError,
            RuntimeError,
        ) as exc:
            print(f"[WARN] DBLP request failed for '{title}': {exc}", file=sys.stderr)
            missing_titles.append(title)
            output_chunks.append(segment.text)
            log_progress("bib", entry_index, total_entries, "error", title, str(exc))
        finally:
            time.sleep(args.sleep)

    return "".join(output_chunks), missing_titles, replaced, existing_titles


def process_titles_json(
    titles: list[str],
    args: argparse.Namespace,
    existing_titles: dict[str, str],
    positive_cache: dict[str, Resolution],
    negative_cache: dict[str, Resolution],
    key_cache: dict[str, str],
) -> tuple[list[str], list[JsonTitleResult], list[str]]:
    appended_entries: list[str] = []
    resolved_titles: list[JsonTitleResult] = []
    missing_titles: list[str] = []
    total_titles = len(titles)

    for index, title in enumerate(titles, 1):
        normalized_title = normalize_title(title)
        if not normalized_title:
            log_progress("json", index, total_titles, "skip", "<empty title>")
            continue

        if normalized_title in existing_titles:
            cached = positive_cache.get(normalized_title)
            if cached is not None and cached.found:
                resolved_titles.append(
                    JsonTitleResult(
                        title=title,
                        status="reused",
                        matched_key=cached.matched_key,
                    )
                )
                log_progress("json", index, total_titles, "reuse", title, cached.matched_key)
            else:
                missing_titles.append(title)
                log_progress("json", index, total_titles, "miss", title)
            continue

        try:
            resolution = resolve_entry(
                title_only_entry(title),
                args,
                positive_cache,
                negative_cache,
                key_cache,
            )
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            socket.timeout,
            http.client.RemoteDisconnected,
            TimeoutError,
            json.JSONDecodeError,
            RuntimeError,
        ) as exc:
            print(f"[WARN] DBLP request failed for JSON title '{title}': {exc}", file=sys.stderr)
            missing_titles.append(title)
            log_progress("json", index, total_titles, "error", title, str(exc))
            continue

        if not resolution.found:
            missing_titles.append(title)
            log_progress("json", index, total_titles, "miss", title)
            continue

        existing_titles[normalized_title] = title
        appended_entries.append(resolution.bib_text)
        resolved_titles.append(
            JsonTitleResult(
                title=title,
                status="added",
                matched_key=resolution.matched_key,
            )
        )
        log_progress("json", index, total_titles, "add", title, resolution.matched_key)
        time.sleep(args.sleep)

    return appended_entries, resolved_titles, missing_titles


def append_json_entries(text: str, entries: list[str]) -> str:
    if not entries:
        return text

    chunks: list[str] = []
    stripped = text.rstrip()
    if stripped:
        chunks.append(stripped)
        chunks.append("")
    chunks.append("% Added from titles JSON")
    chunks.append("")

    for index, entry in enumerate(entries):
        chunks.append(entry.strip())
        if index != len(entries) - 1:
            chunks.append("")

    return "\n".join(chunks) + "\n"


def main() -> int:
    global REQUEST_MIN_INTERVAL
    args = parse_args()
    REQUEST_MIN_INTERVAL = max(0.0, args.min_interval)
    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Input file not found: {input_path}", file=sys.stderr)
        return 1
    if args.in_place and args.output:
        print("--in-place and --output cannot be used together.", file=sys.stderr)
        return 1

    json_titles: list[str] = []
    json_path: Path | None = None
    if args.titles_json:
        json_path = Path(args.titles_json)
        if not json_path.exists():
            print(f"Titles JSON file not found: {json_path}", file=sys.stderr)
            return 1
        try:
            json_titles = load_titles_json(json_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"Failed to read titles JSON: {exc}", file=sys.stderr)
            return 1

    original = input_path.read_text(encoding="utf-8")
    positive_cache: dict[str, Resolution] = {}
    negative_cache: dict[str, Resolution] = {}
    key_cache: dict[str, str] = {}

    updated, missing_titles, replaced, existing_titles = replace_entries(
        original,
        args,
        positive_cache,
        negative_cache,
        key_cache,
    )

    json_entries: list[str] = []
    json_resolved: list[JsonTitleResult] = []
    json_missing: list[str] = []
    if json_titles:
        json_entries, json_resolved, json_missing = process_titles_json(
            json_titles,
            args,
            existing_titles,
            positive_cache,
            negative_cache,
            key_cache,
        )
        updated = append_json_entries(updated, json_entries)

    target_path = output_path_for(input_path, args)
    target_path.write_text(updated, encoding="utf-8")

    print(f"Processed {input_path}")
    print(f"Replaced {replaced} entries with DBLP condensed BibTeX")
    if json_path is not None:
        added_count = sum(result.status == "added" for result in json_resolved)
        reused_count = sum(result.status == "reused" for result in json_resolved)
        print(f"Processed {len(json_titles)} unique titles from {json_path}")
        print(f"Added {added_count} new entries from JSON titles")
        print(f"Reused {reused_count} JSON titles already covered by the BibTeX file")
    print(f"Wrote output to {target_path}")

    if missing_titles:
        print("\nTitles from BibTeX not found on DBLP:")
        for title in missing_titles:
            print(f"- {title}")
    elif not json_titles:
        print("\nAll BibTeX entries were matched on DBLP.")

    if json_resolved:
        print("\nTitles from JSON resolved:")
        for result in json_resolved:
            label = "reuse" if result.status == "reused" else "add"
            print(f"- [{label}] {result.title}")

    if json_missing:
        print("\nTitles from JSON not found on DBLP:")
        for title in json_missing:
            print(f"- {title}")
    elif json_titles:
        print("\nAll JSON titles were matched on DBLP.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
