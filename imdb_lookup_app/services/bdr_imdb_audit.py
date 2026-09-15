from __future__ import annotations

import io
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher

import httpx
import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from imdb_lookup_app.config import settings
from imdb_lookup_app.models import (
    BdrAuditRow,
    BdrBand,
    BdrInputRow,
    BdrParseResult,
    BdrSource,
    BdrVerdict,
)
from imdb_lookup_app.services.lookup import (
    ImdbLookupService,
    ImdbLookupServiceError,
    _clean_dataset_value,
    _extract_imdb_identifier,
    _normalize_lookup_text,
    _normalize_title_type,
)


# ─────────────────────────────────────────────────────────────────────────────
# Tunables. These are the numbers the analyst asked to have written down, so
# they live at module level where they can be read (and tested) directly.
# ─────────────────────────────────────────────────────────────────────────────

GREEN_THRESHOLD = 85   # accept outright
YELLOW_THRESHOLD = 70  # write the id but force a human REVIEW
# Below YELLOW_THRESHOLD the identifier is DISCARDED. Never emit a guess.

MAX_HTTP_CALLS_PER_ROW = 6   # hard ceiling on Stage 2 candidate generation
MAX_OMDB_SEARCH_RESULTS = 10
MAX_TMDB_RESULTS_PER_MEDIA = 3

OMDB_ENDPOINT = "https://www.omdbapi.com/"
TMDB_ENDPOINT = "https://api.themoviedb.org/3"

# Most authoritative first. Used to break scoring ties.
# Tie-break authority when two candidates score identically. ``omdb_exact``
# outranks ``local_dataset`` deliberately: OMDb's ?t= endpoint returns the single
# canonical title for a name (for "The Bear" it returns the 2022 series), whereas
# the offline title.basics index returns every exact match with no popularity
# signal at all - 72 of them for "The Bear", including a 1916 short. When the
# scores tie, the source that encodes canonicality is the one to trust.
_SOURCE_RANK: dict[str, int] = {
    "omdb_exact": 0,
    "local_dataset": 1,
    "tmdb_search": 2,
    "omdb_search": 3,
    "none": 4,
}

# Episode/season rows are never what a BDR brand row means.
_EPISODIC_TYPES = {"tvepisode", "tvseason"}
_SERIES_TYPES = {"tvseries", "tvminiseries"}

_DAR_SUFFIX_PATTERN = re.compile(r"\s*[-–—]\s*DAR\s*$", flags=re.IGNORECASE)
_YEAR_HINT_PATTERN = re.compile(r"[\(\[]\s*(\d{4})\s*[\)\]]\s*$")
_IMDB_IDENTIFIER_PATTERN = re.compile(r"(tt|nm)(\d{7,})", flags=re.IGNORECASE)
_LEADING_ARTICLE_PATTERN = re.compile(r"^(?:the|a|an)\s+", flags=re.IGNORECASE)
_TITLE_ISH_TOKENS = ("title", "brand", "name", "show", "program", "programme", "series")


# ─────────────────────────────────────────────────────────────────────────────
# Module-level helpers. Deliberately pure so routes and tests can call them
# without constructing the service or touching the network.
# ─────────────────────────────────────────────────────────────────────────────


def strip_dar_suffix(title: str) -> str:
    """Remove a trailing ``- DAR`` marker from a BDR title.

    Tolerant of hyphen / en dash / em dash and of surrounding whitespace, and
    case-insensitive. Only a TRAILING occurrence is removed and only once, so an
    interior " - DAR " inside a longer brand name is preserved verbatim.
    """

    cleaned = _clean_dataset_value(title)
    if not cleaned:
        return ""
    stripped = _DAR_SUFFIX_PATTERN.sub("", cleaned, count=1).strip()
    # A title that is nothing BUT the suffix would otherwise vanish entirely.
    return stripped or cleaned


def extract_year_hint(title: str) -> tuple[str, str]:
    """Split a trailing bracketed year off a title.

    ``"Title (2023)"`` -> ``("2023", "Title")``. Years outside 1870-2100 are
    treated as part of the title (they are far more likely to be a numeric
    brand name than a release year), so nothing is silently discarded.
    """

    cleaned = _clean_dataset_value(title)
    if not cleaned:
        return "", ""

    match = _YEAR_HINT_PATTERN.search(cleaned)
    if match is None:
        return "", cleaned

    year = match.group(1)
    if not 1870 <= int(year) <= 2100:
        return "", cleaned

    remainder = cleaned[: match.start()].strip().rstrip("-–—").strip()
    # If the bracketed year was the whole cell, keep the original text.
    return year, remainder or cleaned


def normalize_imdb_identifier(value: str) -> str:
    """Return a bare lowercase ``tt…``/``nm…`` code, or ``""`` when there is none.

    Accepts a bare code, a full ``imdb.com/title/…`` or ``imdb.com/name/…`` URL,
    and tolerates trailing slashes, query strings and surrounding whitespace.
    Junk such as ``"N/A"`` or ``"tt123"`` (too short) yields ``""`` and is what
    drives the ``INVALID_CURRENT`` verdict downstream.
    """

    cleaned = _clean_dataset_value(value)
    if not cleaned:
        return ""

    # Fast path: reuse the existing exact-code helper from the lookup service.
    direct = _extract_imdb_identifier(cleaned)
    if direct:
        return direct

    match = _IMDB_IDENTIFIER_PATTERN.search(cleaned)
    if match is None:
        return ""
    return f"{match.group(1).lower()}{match.group(2)}"


def score_candidate(
    query_variant: str,
    candidate_title: str,
    candidate_original_title: str = "",
    candidate_year: str = "",
    candidate_type: str = "",
    source: str = "none",
    year_hint: str = "",
    expected_type: str = "",
) -> tuple[int, str]:
    """Score one candidate 0-100 and explain the score.

    Pure function: every input is a plain value, so a maintainer (or a test) can
    reproduce any score in the exported workbook by calling this directly with
    the values from that row. Returns ``(confidence, reason_fragment)``.
    """

    query_norm = _normalize_lookup_text(query_variant)
    primary_norm = _normalize_lookup_text(candidate_title)
    original_norm = _normalize_lookup_text(candidate_original_title)

    query_loose = _loose_match_key(query_variant)
    primary_loose = _loose_match_key(candidate_title)
    original_loose = _loose_match_key(candidate_original_title)

    score = 0
    notes: list[str] = []

    # ── Title agreement. The three equality bonuses are alternatives, not
    # additives: we take the single strongest one so that a candidate cannot
    # farm 145 points for being the same string three different ways.
    # The exact-match bonus is deliberately large enough to clear YELLOW_THRESHOLD
    # (70) on its own. Most BDR rows carry no year and no usable type expectation
    # (the IMDb cell we are trying to fill is exactly the thing that is blank), so
    # a smaller bonus meant an unambiguous exact title match scored 55, fell under
    # the floor, and was discarded - which silently broke the feature's primary
    # job of filling empty IMDb cells. An exact title match is now sufficient to
    # WRITE an id, but on its own it lands in Yellow and is therefore flagged
    # REVIEW rather than accepted outright; corroborating year or type evidence is
    # what promotes it to Green.
    if query_norm and query_norm == primary_norm:
        score += 78
        notes.append("exact normalized title match (+78)")
    elif original_norm and query_norm == original_norm:
        # Matching the ORIGINAL title is nearly as good as the primary one; it
        # is how foreign-language brands legitimately match.
        score += 70
        notes.append("matches the candidate's original title (+70)")
    elif query_loose and (query_loose == primary_loose or query_loose == original_loose):
        # "The Bear" vs "Bear", "Amelie" vs "Amélie".
        score += 70
        notes.append("article/accent-insensitive title match (+70)")
    else:
        # No equality at all: fall back to a bounded fuzzy score. Capped at 40
        # so fuzz ALONE can never reach the Yellow band (70) - a fuzzy-only
        # candidate always needs corroborating year or type evidence.
        best_ratio = 0.0
        for target in (primary_norm, original_norm):
            if not target or not query_norm:
                continue
            best_ratio = max(best_ratio, SequenceMatcher(None, query_norm, target).ratio())
        fuzzy_points = int(best_ratio * 40)
        score += fuzzy_points
        notes.append(f"fuzzy title similarity {best_ratio:.2f} (+{fuzzy_points})")

    # ── Year agreement. The strongest independent signal we have, because two
    # different brands sharing a title almost never share a year.
    candidate_year_value = _year_as_int(candidate_year)
    hint_year_value = _year_as_int(year_hint)
    if candidate_year_value is None or hint_year_value is None:
        notes.append("year unknown on one side (+0)")
    elif candidate_year_value == hint_year_value:
        score += 20
        notes.append(f"year {candidate_year_value} agrees (+20)")
    elif abs(candidate_year_value - hint_year_value) <= 1:
        score += 10
        notes.append(f"year {candidate_year_value} within one of {hint_year_value} (+10)")
    else:
        notes.append(f"year {candidate_year_value} disagrees with {hint_year_value} (+0)")

    # ── Type agreement, where an expectation exists (derived from whatever the
    # BDR's current IMDb id actually points at).
    candidate_family = _title_type_family(candidate_type)
    expected_family = _title_type_family(expected_type)
    if candidate_family and expected_family and candidate_family == expected_family:
        score += 10
        notes.append(f"type agrees ({candidate_family}) (+10)")
    elif not expected_family:
        notes.append("type expectation unknown (+0)")
    else:
        notes.append(f"type {candidate_family or 'unknown'} != expected {expected_family} (+0)")

    # ── Penalties.
    # The "Bad News Bears in Breaking Training" guard: the query is wholly
    # contained in a much longer candidate title, which is the signature of a
    # fuzzy search returning a superset title rather than the brand itself.
    if (
        query_norm
        and primary_norm
        and query_norm != primary_norm
        and query_norm in primary_norm
        and len(primary_norm) / max(len(query_norm), 1) > 1.6
    ):
        score -= 25
        notes.append("query is a fragment of a much longer candidate title (-25)")

    if _normalize_lookup_text(candidate_type).replace(" ", "") in _EPISODIC_TYPES:
        # A BDR row is a brand, never a single episode or season.
        score -= 15
        notes.append("candidate is an episode/season, not a brand (-15)")

    if source == "omdb_search":
        # Fuzzy-search provenance is inherently less trustworthy than an exact
        # endpoint, so everything arriving that way pays a standing toll.
        score -= 10
        notes.append("came from fuzzy OMDb search rather than an exact endpoint (-10)")

    score = max(0, min(100, score))
    return score, "; ".join(notes)


def _loose_match_key(value: str) -> str:
    """Normalized text with accents folded and a leading article removed."""

    folded = _fold_accents(_clean_dataset_value(value))
    normalized = _normalize_lookup_text(folded)
    return _LEADING_ARTICLE_PATTERN.sub("", normalized).strip()


def _fold_accents(value: str) -> str:
    """NFKD-decompose and drop combining marks, so "Amélie" -> "Amelie"."""

    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _year_as_int(value: object) -> int | None:
    """First 4-digit year in a value, as an int, or None. Handles "2008-2013"."""

    cleaned = _clean_dataset_value(value)
    if not cleaned:
        return None
    match = re.search(r"\d{4}", cleaned)
    if match is None:
        return None
    year = int(match.group(0))
    return year if 1870 <= year <= 2100 else None


def _title_type_family(value: object) -> str:
    """Collapse IMDb/OMDb/TMDB type vocabularies to "series" or "movie"."""

    normalized = _normalize_lookup_text(_normalize_title_type(value)).replace(" ", "")
    if not normalized:
        return ""
    if normalized in _SERIES_TYPES or normalized in _EPISODIC_TYPES:
        return "series"
    if "series" in normalized:
        return "series"
    if "movie" in normalized or normalized == "film":
        return "movie"
    return ""


def _build_query_variants(title_without_dar: str, title_without_year: str) -> list[str]:
    """Stage 1 step 4: ordered, de-duplicated query variants."""

    base = _clean_dataset_value(title_without_year) or _clean_dataset_value(title_without_dar)
    variants: list[str] = []

    def _add(value: str) -> None:
        cleaned = _clean_dataset_value(value)
        # Deduplicate on the normalized form: two variants that normalize the
        # same would cost an identical HTTP call for nothing.
        if not cleaned:
            return
        key = _normalize_lookup_text(cleaned)
        if not key:
            return
        if any(_normalize_lookup_text(existing) == key for existing in variants):
            return
        variants.append(cleaned)

    _add(base)
    _add(_LEADING_ARTICLE_PATTERN.sub("", base).strip())
    _add(_fold_accents(base))
    return variants


def _column_letter_to_index(value: str) -> int | None:
    """Proper base-26 spreadsheet column conversion. "AI" -> 34 (zero-based).

    Deliberately computed rather than hardcoded: the column letters are
    user-configurable, so "AI" must not be a magic 34 anywhere in this module.
    """

    cleaned = _clean_dataset_value(value).upper()
    if not cleaned or not cleaned.isascii() or not cleaned.isalpha():
        return None
    index = 0
    for char in cleaned:
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index - 1


def _looks_title_ish(header: str) -> bool:
    normalized = _normalize_lookup_text(header)
    return any(token in normalized for token in _TITLE_ISH_TOKENS)


@dataclass(slots=True)
class _Candidate:
    """One possible answer for a row, before scoring."""

    imdb_id: str
    title: str
    original_title: str = ""
    year: str = ""
    title_type: str = ""
    source: BdrSource = "none"
    matched_variant: str = ""


@dataclass(slots=True)
class _CallBudget:
    """Hard ceiling on outbound HTTP calls for a single row's Stage 2."""

    remaining: int = MAX_HTTP_CALLS_PER_ROW

    def spend(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


@dataclass(slots=True)
class _ResolutionOutcome:
    """The memoizable result of resolving one normalized query."""

    candidate: _Candidate | None = None
    confidence: int = 0
    reason_fragment: str = ""
    candidates_considered: int = 0
    warnings: list[str] = field(default_factory=list)


class BdrImdbAuditService:
    """Parse a BDR workbook and audit its IMDb column against a fresh resolution.

    Stateless between calls: nothing is cached on the instance, because on
    Vercel each request may land on a different instance and in-process caches
    do not survive. All caching is per-``resolve_rows``-call.
    """

    # ─────────────────────────────────────────────────────────────────────
    # 1. Parsing
    # ─────────────────────────────────────────────────────────────────────

    def parse_workbook(
        self,
        file_bytes: bytes,
        *,
        sheet_name: str = "",
        title_column: str = "B",
        imdb_column: str = "AI",
        header_rows: int = 1,
    ) -> BdrParseResult:
        if not file_bytes:
            raise ImdbLookupServiceError("The uploaded workbook was empty.")

        try:
            # data_only=True is essential: BDR title and IMDb cells are very
            # often formulas, and we need the cached calculated values, not
            # "=VLOOKUP(...)" as a string.
            workbook = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        except ImdbLookupServiceError:
            raise
        except Exception as exc:
            raise ImdbLookupServiceError(
                f"The uploaded file could not be read as an .xlsx workbook: {exc}"
            ) from exc

        try:
            worksheet = self._resolve_worksheet(workbook, sheet_name)
            header_row_count = max(int(header_rows or 0), 0)

            # read_only worksheets yield one-shot generators, so materialize
            # once. A BDR is a few hundred rows; this is cheap and lets us
            # inspect the header and the data in a single pass.
            raw_rows: list[tuple[object, ...]] = [
                tuple(row) for row in worksheet.iter_rows(values_only=True)
            ]

            warnings: list[str] = []
            header_cells: tuple[object, ...] = ()
            if header_row_count and len(raw_rows) >= header_row_count:
                # The LAST header row is the one carrying the field labels.
                header_cells = raw_rows[header_row_count - 1]

            title_index, title_spec = self._resolve_column_index(title_column, header_cells, "title")
            imdb_index, imdb_spec = self._resolve_column_index(imdb_column, header_cells, "IMDb")

            title_header = _clean_dataset_value(
                header_cells[title_index] if title_index < len(header_cells) else ""
            )
            imdb_header = _clean_dataset_value(
                header_cells[imdb_index] if imdb_index < len(header_cells) else ""
            )

            sheet_width = max((len(row) for row in raw_rows), default=0)
            if title_index >= sheet_width:
                warnings.append(
                    f"Title column {title_spec} is column {title_index + 1}, "
                    f"but the sheet is only {sheet_width} columns wide - every title read as blank."
                )
            if imdb_index >= sheet_width:
                warnings.append(
                    f"IMDb column {imdb_spec} is column {imdb_index + 1}, "
                    f"but the sheet is only {sheet_width} columns wide - every IMDb value read as blank."
                )

            data_rows = raw_rows[header_row_count:]
            rows: list[BdrInputRow] = []
            skipped_blank_titles = 0
            imdb_values_seen = 0

            for offset, raw_row in enumerate(data_rows):
                # True 1-based worksheet row, so every finding maps back to the
                # analyst's file without arithmetic on their side.
                row_number = header_row_count + offset + 1

                title_value = _clean_dataset_value(
                    raw_row[title_index] if title_index < len(raw_row) else ""
                )
                imdb_value = _clean_dataset_value(
                    raw_row[imdb_index] if imdb_index < len(raw_row) else ""
                )

                if not title_value:
                    # A completely empty row is trailing padding, not a defect,
                    # so it is not reported as a skipped title.
                    if any(_clean_dataset_value(cell) for cell in raw_row):
                        skipped_blank_titles += 1
                    continue

                if imdb_value:
                    imdb_values_seen += 1

                rows.append(
                    BdrInputRow(
                        row_number=row_number,
                        title_in_bdr=title_value,
                        current_imdb=imdb_value,
                    )
                )

            if not rows and not skipped_blank_titles:
                warnings.append(
                    f"Sheet '{worksheet.title}' has no data rows below {header_row_count} header row(s)."
                )
            if rows and not imdb_values_seen:
                warnings.append(
                    f"IMDb column {imdb_spec}"
                    + (f" ('{imdb_header}')" if imdb_header else "")
                    + " is entirely empty - every row will be treated as a fill, not a comparison."
                )
            if title_header and not _looks_title_ish(title_header):
                warnings.append(
                    f"Title column {title_spec} header reads '{title_header}', "
                    "which does not look like a title column - confirm the column letter."
                )
            if header_row_count and not title_header:
                warnings.append(
                    f"Title column {title_spec} has no header text in row {header_row_count}."
                )

            return BdrParseResult(
                rows=rows,
                sheet_name=worksheet.title,
                title_column=title_spec,
                imdb_column=imdb_spec,
                title_header=title_header,
                imdb_header=imdb_header,
                total_rows=len(rows) + skipped_blank_titles,
                skipped_blank_titles=skipped_blank_titles,
                warnings=warnings,
            )
        finally:
            # read_only workbooks hold an open zip handle; always release it.
            try:
                workbook.close()
            except Exception:
                pass

    def _resolve_worksheet(self, workbook: openpyxl.Workbook, sheet_name: str):
        requested = _clean_dataset_value(sheet_name)
        if requested:
            for name in workbook.sheetnames:
                if name.strip().casefold() == requested.casefold():
                    return workbook[name]
            available = ", ".join(workbook.sheetnames) or "(none)"
            raise ImdbLookupServiceError(
                f"Sheet '{requested}' was not found in the workbook. Available sheets: {available}."
            )

        worksheet = workbook.active
        if worksheet is None:
            raise ImdbLookupServiceError("The workbook has no readable worksheet.")
        return worksheet

    def _resolve_column_index(
        self,
        column_spec: str,
        header_cells: tuple[object, ...],
        role: str,
    ) -> tuple[int, str]:
        """Resolve a column spec to a zero-based index.

        Accepts a column letter ("B", "ai"), a 1-based column number ("2"), or a
        header NAME as a fallback, so an analyst whose BDR has shifted columns
        can point at "imdb_id" instead of counting letters.
        """

        cleaned = _clean_dataset_value(column_spec)
        if not cleaned:
            raise ImdbLookupServiceError(f"No {role} column was specified.")

        letter_index = _column_letter_to_index(cleaned)
        if letter_index is not None:
            return letter_index, cleaned.upper()

        if cleaned.isdigit():
            number = int(cleaned)
            if number < 1:
                raise ImdbLookupServiceError(
                    f"The {role} column number must be 1 or greater, got '{cleaned}'."
                )
            return number - 1, get_column_letter(number)

        # Header-name fallback: exact normalized match first, then containment.
        target = _normalize_lookup_text(cleaned)
        if target:
            normalized_headers = [_normalize_lookup_text(cell) for cell in header_cells]
            for index, header in enumerate(normalized_headers):
                if header and header == target:
                    return index, get_column_letter(index + 1)
            for index, header in enumerate(normalized_headers):
                if header and target in header:
                    return index, get_column_letter(index + 1)

        raise ImdbLookupServiceError(
            f"The {role} column '{cleaned}' is not a valid column letter, column number, "
            "or header name found in the header row."
        )

    # ─────────────────────────────────────────────────────────────────────
    # 2. Resolution (Stages 1-5)
    # ─────────────────────────────────────────────────────────────────────

    def resolve_rows(self, rows: list[BdrInputRow], *, verify_current: bool = True) -> list[BdrAuditRow]:
        if not rows:
            return []

        # Per-run memos. Keyed so that a BDR repeating the same title costs one
        # lookup, which is what keeps a chunk inside the Vercel time budget.
        resolution_memo: dict[tuple[str, str, str], _ResolutionOutcome] = {}
        identifier_memo: dict[str, tuple[str, str, str] | None] = {}

        # Stage 2 step 1: the local SQLite index is the cheapest and most
        # authoritative source, but on Vercel the 4.4 GB file is not deployable
        # and _ensure_imdb_dataset_index() raises. Skip silently in that case
        # and let the OMDb/TMDB HTTP path carry the whole run.
        connection: sqlite3.Connection | None = None
        try:
            db_path = ImdbLookupService()._ensure_imdb_dataset_index()
            connection = sqlite3.connect(str(db_path))
            connection.row_factory = sqlite3.Row
        except ImdbLookupServiceError:
            connection = None
        except Exception:
            connection = None

        audit_rows: list[BdrAuditRow] = []
        try:
            # ONE client for the whole chunk: connection reuse is the single
            # biggest win when a chunk makes dozens of small OMDb calls.
            with httpx.Client(timeout=httpx.Timeout(12.0, connect=5.0)) as client:
                for input_row in rows:
                    audit_rows.append(
                        self._resolve_single_row(
                            client=client,
                            connection=connection,
                            input_row=input_row,
                            verify_current=verify_current,
                            resolution_memo=resolution_memo,
                            identifier_memo=identifier_memo,
                        )
                    )
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

        return audit_rows

    def _resolve_single_row(
        self,
        *,
        client: httpx.Client,
        connection: sqlite3.Connection | None,
        input_row: BdrInputRow,
        verify_current: bool,
        resolution_memo: dict[tuple[str, str, str], _ResolutionOutcome],
        identifier_memo: dict[str, tuple[str, str, str] | None],
    ) -> BdrAuditRow:
        # ── Stage 1: title preparation.
        title_in_bdr = _clean_dataset_value(input_row.title_in_bdr)
        title_without_dar = strip_dar_suffix(title_in_bdr)
        year_hint, title_without_year = extract_year_hint(title_without_dar)
        current_imdb = _clean_dataset_value(input_row.current_imdb)
        current_imdb_id = normalize_imdb_identifier(current_imdb)

        audit_row = BdrAuditRow(
            row_number=input_row.row_number,
            title_in_bdr=title_in_bdr,
            title_without_dar=title_without_dar,
            current_imdb=current_imdb,
            current_imdb_id=current_imdb_id,
            year_hint=year_hint,
        )

        if not title_in_bdr:
            audit_row.verdict = "SKIPPED"
            audit_row.confidence_band = "Red"
            audit_row.reason = "The BDR title cell is blank, so there is nothing to resolve."
            return audit_row

        # ── Stage 5 (first half): verify what the EXISTING id actually points at.
        # Done before scoring because the verified year and type feed Stage 3 -
        # they are often the only corroborating evidence a bare title has.
        effective_year_hint = year_hint
        expected_type = ""
        if verify_current and current_imdb_id:
            verified = self._verify_identifier(client, current_imdb_id, identifier_memo)
            if verified is not None:
                audit_row.current_imdb_title, audit_row.current_imdb_year, verified_type = verified
                expected_type = verified_type
                if not effective_year_hint:
                    effective_year_hint = audit_row.current_imdb_year

        # ── Stages 2-4: candidate generation, scoring and banding.
        memo_key = (
            _normalize_lookup_text(title_without_year or title_without_dar),
            effective_year_hint,
            _title_type_family(expected_type),
        )
        outcome = resolution_memo.get(memo_key)
        if outcome is None:
            outcome = self._resolve_query(
                client=client,
                connection=connection,
                title_without_dar=title_without_dar,
                title_without_year=title_without_year,
                year_hint=effective_year_hint,
                expected_type=expected_type,
            )
            resolution_memo[memo_key] = outcome

        audit_row.candidates_considered = outcome.candidates_considered
        audit_row.confidence = outcome.confidence
        audit_row.confidence_band = _band_for_confidence(outcome.confidence)

        candidate = outcome.candidate
        accepted = candidate is not None and outcome.confidence >= YELLOW_THRESHOLD

        if candidate is not None:
            audit_row.matched_title = candidate.title
            audit_row.matched_year = candidate.year
            audit_row.matched_type = _normalize_title_type(candidate.title_type)
            audit_row.source = candidate.source

        if accepted and candidate is not None:
            audit_row.found_imdb_id = candidate.imdb_id
            audit_row.found_imdb_url = f"https://www.imdb.com/title/{candidate.imdb_id}/"
        else:
            # Anti-hallucination rule: below the Yellow floor nothing is
            # written. The cell stays blank and the reason records why.
            audit_row.found_imdb_id = ""
            audit_row.found_imdb_url = ""
            audit_row.source = candidate.source if candidate is not None else "none"

        audit_row.verdict = _decide_verdict(
            current_imdb=current_imdb,
            current_imdb_id=current_imdb_id,
            found_imdb_id=audit_row.found_imdb_id,
            band=audit_row.confidence_band,
        )
        audit_row.reason = _build_reason(
            audit_row=audit_row,
            candidate=candidate,
            reason_fragment=outcome.reason_fragment,
            accepted=accepted,
            warnings=outcome.warnings,
            verify_current=verify_current,
        )
        return audit_row

    def _resolve_query(
        self,
        *,
        client: httpx.Client,
        connection: sqlite3.Connection | None,
        title_without_dar: str,
        title_without_year: str,
        year_hint: str,
        expected_type: str,
    ) -> _ResolutionOutcome:
        """Stage 2 + Stage 3: generate candidates cheapest-first, score, keep best."""

        variants = _build_query_variants(title_without_dar, title_without_year)
        if not variants:
            return _ResolutionOutcome(
                reason_fragment="the title normalizes to an empty string",
                warnings=["The title contains no alphanumeric characters to search on."],
            )

        budget = _CallBudget()
        outcome = _ResolutionOutcome()
        best_key: tuple[int, int, int, int] | None = None
        warnings: list[str] = []

        def _consider(candidates: list[_Candidate]) -> bool:
            """Score a batch, keep the best so far, report whether we hit Green."""

            nonlocal best_key
            for candidate in candidates:
                if not candidate.imdb_id:
                    continue
                outcome.candidates_considered += 1
                confidence, fragment = score_candidate(
                    candidate.matched_variant or variants[0],
                    candidate.title,
                    candidate.original_title,
                    candidate.year,
                    candidate.title_type,
                    candidate.source,
                    year_hint,
                    expected_type,
                )
                # Ties break, in order, toward:
                #  1. the more authoritative source (see _SOURCE_RANK),
                #  2. the earliest query variant that produced the hit, and
                #  3. the earlier start year (the original, not a remake).
                #
                # Step 2 matters more than it looks. _build_query_variants emits
                # the full title first and progressively degraded forms after it
                # (leading article removed, accents folded). Both "The Bear" and
                # the stripped "Bear" normalize to an exact match against their
                # own OMDb result and therefore score an identical 78, so without
                # a variant term the tie fell through to the year and picked
                # 'Bear' (2011) over 'The Bear' (2022) - the wrong brand. An
                # exact hit on the title as the BDR actually spells it is always
                # stronger evidence than a hit on a form we degraded ourselves.
                try:
                    variant_rank = variants.index(candidate.matched_variant)
                except ValueError:
                    variant_rank = len(variants)
                sort_key = (
                    -confidence,
                    _SOURCE_RANK.get(candidate.source, 9),
                    variant_rank,
                    _year_as_int(candidate.year) or 9999,
                )
                if best_key is None or sort_key < best_key:
                    best_key = sort_key
                    outcome.candidate = candidate
                    outcome.confidence = confidence
                    outcome.reason_fragment = fragment
            return outcome.confidence >= GREEN_THRESHOLD

        # Stage 2.1 - local dataset (exact normalized match, no network).
        if connection is not None:
            for variant in variants:
                if _consider(_local_dataset_candidates(connection, variant, warnings)):
                    outcome.warnings = warnings
                    return outcome

        # Stage 2.2 - OMDb ?t= exact title. The primary online source: verified
        # live to return one clean authoritative match where ?s= returns noise.
        for variant in variants:
            candidate = _omdb_exact_candidate(client, variant, budget, warnings)
            if candidate is not None and _consider([candidate]):
                outcome.warnings = warnings
                return outcome

        # Stage 2.3 - OMDb ?s= fuzzy search. Everything here is scored and pays
        # the -10 provenance penalty; this is the stage that produced the
        # "Bad News Bears in Breaking Training" failure.
        for variant in variants:
            if _consider(_omdb_search_candidates(client, variant, budget, warnings)):
                outcome.warnings = warnings
                return outcome

        # Stage 2.4 - TMDB, which needs a second call per hit to get the tt code.
        for variant in variants:
            if _consider(_tmdb_search_candidates(client, variant, budget, warnings)):
                outcome.warnings = warnings
                return outcome

        if budget.remaining <= 0:
            warnings.append(
                f"The per-row ceiling of {MAX_HTTP_CALLS_PER_ROW} outbound lookups was reached."
            )
        outcome.warnings = warnings
        return outcome

    def _verify_identifier(
        self,
        client: httpx.Client,
        imdb_id: str,
        identifier_memo: dict[str, tuple[str, str, str] | None],
    ) -> tuple[str, str, str] | None:
        """Resolve an existing id to ``(title, year, type)``, memoized per run.

        This is what makes a MISMATCH diagnosable: the analyst sees that the
        cell points at "The Bear (1988)" rather than just "these differ".
        """

        if imdb_id in identifier_memo:
            return identifier_memo[imdb_id]

        result: tuple[str, str, str] | None = None

        if imdb_id.startswith("tt") and settings.omdb_api_key:
            try:
                response = client.get(
                    OMDB_ENDPOINT,
                    params={"apikey": settings.omdb_api_key, "i": imdb_id},
                )
                if response.status_code == 200:
                    payload = response.json()
                    if payload.get("Response") != "False":
                        result = (
                            _clean_dataset_value(payload.get("Title")),
                            _clean_dataset_value(_first_year_token(payload.get("Year"))),
                            _normalize_title_type(payload.get("Type")),
                        )
            except Exception:
                # A provider failure must never raise out of the endpoint; the
                # row simply loses its "points to" evidence.
                result = None

        if result is None:
            try:
                params, headers = _tmdb_auth()
                if params is not None:
                    response = client.get(
                        f"{TMDB_ENDPOINT}/find/{imdb_id}",
                        params={**params, "external_source": "imdb_id"},
                        headers=headers,
                    )
                    if response.status_code == 200:
                        payload = response.json()
                        for key, title_key, date_key, type_name in (
                            ("movie_results", "title", "release_date", "movie"),
                            ("tv_results", "name", "first_air_date", "tvSeries"),
                            ("person_results", "name", "", "person"),
                        ):
                            items = payload.get(key) or []
                            if items:
                                item = items[0]
                                result = (
                                    _clean_dataset_value(item.get(title_key)),
                                    _clean_dataset_value((item.get(date_key) or "")[:4]) if date_key else "",
                                    type_name,
                                )
                                break
            except Exception:
                result = None

        identifier_memo[imdb_id] = result
        return result


# ─────────────────────────────────────────────────────────────────────────────
# Stage 2 providers. Module-level so each one is independently testable and so
# the per-row call budget is passed explicitly rather than hidden on self.
# ─────────────────────────────────────────────────────────────────────────────


def _tmdb_auth() -> tuple[dict[str, str] | None, dict[str, str]]:
    """TMDB credentials in the shape httpx wants, or ``(None, {})`` if absent."""

    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    if settings.tmdb_read_access_token:
        headers["Authorization"] = f"Bearer {settings.tmdb_read_access_token}"
    elif settings.tmdb_api_key:
        params["api_key"] = settings.tmdb_api_key
    else:
        return None, {}
    return params, headers


def _first_year_token(value: object) -> str:
    """OMDb returns "2008-2013" for series; keep the start year."""

    cleaned = _clean_dataset_value(value)
    match = re.search(r"\d{4}", cleaned)
    return match.group(0) if match else ""


def _local_dataset_candidates(
    connection: sqlite3.Connection,
    variant: str,
    warnings: list[str],
) -> list[_Candidate]:
    normalized = _normalize_lookup_text(variant)
    if not normalized:
        return []
    try:
        matches = connection.execute(
            """
            SELECT tconst, primary_title, original_title, title_type, start_year
            FROM title_basics
            WHERE primary_title_norm = ? OR original_title_norm = ?
            LIMIT 25
            """,
            (normalized, normalized),
        ).fetchall()
    except Exception as exc:
        warnings.append(f"The local IMDb index could not be queried ({exc}).")
        return []

    return [
        _Candidate(
            imdb_id=_clean_dataset_value(row["tconst"]),
            title=_clean_dataset_value(row["primary_title"]),
            original_title=_clean_dataset_value(row["original_title"]),
            year=_clean_dataset_value(row["start_year"]),
            title_type=_normalize_title_type(row["title_type"]),
            source="local_dataset",
            matched_variant=variant,
        )
        for row in matches
    ]


def _omdb_exact_candidate(
    client: httpx.Client,
    variant: str,
    budget: _CallBudget,
    warnings: list[str],
) -> _Candidate | None:
    """OMDb ``?t=`` - exact title. One authoritative result or nothing."""

    if not settings.omdb_api_key:
        return None
    if not budget.spend():
        return None
    try:
        response = client.get(
            OMDB_ENDPOINT,
            params={"apikey": settings.omdb_api_key, "t": variant},
        )
        if response.status_code != 200:
            warnings.append(f"OMDb exact-title lookup returned HTTP {response.status_code}.")
            return None
        payload = response.json()
        if payload.get("Response") == "False":
            return None
        imdb_id = normalize_imdb_identifier(payload.get("imdbID") or "")
        if not imdb_id:
            return None
        return _Candidate(
            imdb_id=imdb_id,
            title=_clean_dataset_value(payload.get("Title")),
            original_title=_clean_dataset_value(payload.get("Title")),
            year=_first_year_token(payload.get("Year")),
            title_type=_normalize_title_type(payload.get("Type")),
            source="omdb_exact",
            matched_variant=variant,
        )
    except Exception as exc:
        warnings.append(f"OMDb exact-title lookup failed ({type(exc).__name__}).")
        return None


def _omdb_search_candidates(
    client: httpx.Client,
    variant: str,
    budget: _CallBudget,
    warnings: list[str],
) -> list[_Candidate]:
    """OMDb ``?s=`` - fuzzy search. Every hit is a SCORED candidate, never trusted."""

    if not settings.omdb_api_key:
        return []
    if not budget.spend():
        return []
    try:
        response = client.get(
            OMDB_ENDPOINT,
            params={"apikey": settings.omdb_api_key, "s": variant},
        )
        if response.status_code != 200:
            warnings.append(f"OMDb search returned HTTP {response.status_code}.")
            return []
        payload = response.json()
        if payload.get("Response") == "False":
            return []
        candidates: list[_Candidate] = []
        for item in (payload.get("Search") or [])[:MAX_OMDB_SEARCH_RESULTS]:
            imdb_id = normalize_imdb_identifier(item.get("imdbID") or "")
            if not imdb_id:
                continue
            candidates.append(
                _Candidate(
                    imdb_id=imdb_id,
                    title=_clean_dataset_value(item.get("Title")),
                    original_title=_clean_dataset_value(item.get("Title")),
                    year=_first_year_token(item.get("Year")),
                    title_type=_normalize_title_type(item.get("Type")),
                    source="omdb_search",
                    matched_variant=variant,
                )
            )
        return candidates
    except Exception as exc:
        warnings.append(f"OMDb search failed ({type(exc).__name__}).")
        return []


def _tmdb_search_candidates(
    client: httpx.Client,
    variant: str,
    budget: _CallBudget,
    warnings: list[str],
) -> list[_Candidate]:
    """TMDB movie + tv search, then ``/external_ids`` to obtain the ``tt`` code."""

    params, headers = _tmdb_auth()
    if params is None:
        return []

    found: list[tuple[dict[str, object], str]] = []
    for media_type in ("movie", "tv"):
        if not budget.spend():
            break
        try:
            response = client.get(
                f"{TMDB_ENDPOINT}/search/{media_type}",
                params={**params, "query": variant},
                headers=headers,
            )
            if response.status_code != 200:
                warnings.append(f"TMDB {media_type} search returned HTTP {response.status_code}.")
                continue
            for item in (response.json().get("results") or [])[:MAX_TMDB_RESULTS_PER_MEDIA]:
                found.append((item, media_type))
        except Exception as exc:
            warnings.append(f"TMDB {media_type} search failed ({type(exc).__name__}).")

    candidates: list[_Candidate] = []
    for item, media_type in found:
        if not budget.spend():
            break
        tmdb_id = item.get("id")
        if tmdb_id is None:
            continue
        try:
            response = client.get(
                f"{TMDB_ENDPOINT}/{media_type}/{tmdb_id}/external_ids",
                params=params,
                headers=headers,
            )
            imdb_id = ""
            if response.status_code == 200:
                imdb_id = normalize_imdb_identifier(response.json().get("imdb_id") or "")
        except Exception as exc:
            warnings.append(f"TMDB external_ids lookup failed ({type(exc).__name__}).")
            continue

        # A TMDB record with no tt code is useless to a BDR, so drop it rather
        # than inventing an identifier.
        if not imdb_id:
            continue

        title_key = "title" if media_type == "movie" else "name"
        original_key = "original_title" if media_type == "movie" else "original_name"
        date_key = "release_date" if media_type == "movie" else "first_air_date"
        candidates.append(
            _Candidate(
                imdb_id=imdb_id,
                title=_clean_dataset_value(item.get(title_key)),
                original_title=_clean_dataset_value(item.get(original_key)),
                year=_clean_dataset_value(str(item.get(date_key) or "")[:4]),
                title_type="movie" if media_type == "movie" else "tvSeries",
                source="tmdb_search",
                matched_variant=variant,
            )
        )
    return candidates


# ─────────────────────────────────────────────────────────────────────────────
# Stage 4 + Stage 5 decision helpers
# ─────────────────────────────────────────────────────────────────────────────


def _band_for_confidence(confidence: int) -> BdrBand:
    if confidence >= GREEN_THRESHOLD:
        return "Green"
    if confidence >= YELLOW_THRESHOLD:
        return "Yellow"
    return "Red"


def _decide_verdict(
    *,
    current_imdb: str,
    current_imdb_id: str,
    found_imdb_id: str,
    band: BdrBand,
) -> BdrVerdict:
    """Stage 5 verdict, in strict precedence order.

    1. A non-blank cell that is not a usable identifier is broken regardless of
       what we found, so INVALID_CURRENT outranks everything - it must be fixed.
    2. A disagreement with the id already in the BDR is the single most valuable
       output of this report, so MISMATCH outranks REVIEW. Folding a Yellow-band
       disagreement into REVIEW would bury the finding the analyst opened the
       report to see; the Yellow confidence is still reported in its own column
       and in the reason text, so nothing is lost by naming the disagreement.
       Conversely a Yellow find that AGREES with the existing id is mutual
       corroboration from two independent sources, so it settles as MATCH.
    3. A Yellow find with nothing to compare against is written but unverified,
       so it becomes REVIEW rather than a silent FILLED.
    4. Then the ordinary comparisons.
    """

    if current_imdb and not current_imdb_id:
        return "INVALID_CURRENT"
    if found_imdb_id and current_imdb_id:
        # Compare bare normalized codes: case, trailing slash and URL wrapper
        # are all already stripped by normalize_imdb_identifier.
        return "MATCH" if found_imdb_id.casefold() == current_imdb_id.casefold() else "MISMATCH"
    if found_imdb_id and band == "Yellow":
        return "REVIEW"
    if found_imdb_id and not current_imdb_id:
        return "FILLED"
    if current_imdb_id and not found_imdb_id:
        return "CURRENT_UNVERIFIED"
    return "NOT_FOUND"


def _build_reason(
    *,
    audit_row: BdrAuditRow,
    candidate: _Candidate | None,
    reason_fragment: str,
    accepted: bool,
    warnings: list[str],
    verify_current: bool,
) -> str:
    """Compose the mandatory, genuinely diagnostic ``reason`` for one row."""

    parts: list[str] = []

    if audit_row.verdict == "INVALID_CURRENT":
        parts.append(
            f"The existing IMDb cell '{audit_row.current_imdb}' contains no usable tt/nm identifier"
        )

    if candidate is None:
        parts.append(
            f"No candidate was returned for '{audit_row.title_without_dar}' by any source"
        )
    else:
        descriptor = f"'{candidate.title}'"
        if candidate.year:
            descriptor += f" ({candidate.year})"
        if accepted:
            parts.append(
                f"{_SOURCE_LABELS.get(candidate.source, candidate.source)} matched {descriptor} "
                f"[{candidate.imdb_id}], score {audit_row.confidence} ({audit_row.confidence_band})"
            )
        else:
            parts.append(
                f"Best candidate {descriptor} from {_SOURCE_LABELS.get(candidate.source, candidate.source)} "
                f"scored {audit_row.confidence}, below the {YELLOW_THRESHOLD} floor - left blank"
            )
        if reason_fragment:
            parts.append(f"scoring: {reason_fragment}")

    if audit_row.verdict == "MISMATCH":
        current_descriptor = audit_row.current_imdb_id
        if audit_row.current_imdb_title:
            current_descriptor += f" = '{audit_row.current_imdb_title}'"
            if audit_row.current_imdb_year:
                current_descriptor += f" ({audit_row.current_imdb_year})"
        parts.append(f"the BDR currently points at {current_descriptor}")
    elif audit_row.verdict == "MATCH":
        parts.append("this agrees with the identifier already in the BDR")
    elif audit_row.verdict == "FILLED":
        parts.append("the BDR IMDb cell was blank, so this is a new fill")
    elif audit_row.verdict == "CURRENT_UNVERIFIED":
        parts.append(
            f"the existing {audit_row.current_imdb_id} could not be corroborated by a fresh resolution"
        )

    if audit_row.current_imdb_id and not verify_current:
        parts.append("verification of the existing identifier was disabled for this run")

    if audit_row.candidates_considered:
        parts.append(f"{audit_row.candidates_considered} candidate(s) considered")

    parts.extend(warnings)
    reason = ". ".join(part.strip().rstrip(".") for part in parts if part.strip())
    return f"{reason}." if reason else "No diagnostic information was produced for this row."


_SOURCE_LABELS: dict[str, str] = {
    "local_dataset": "Local IMDb dataset exact match",
    "omdb_exact": "OMDb exact title (?t=)",
    "omdb_search": "OMDb fuzzy search (?s=)",
    "tmdb_search": "TMDB search + external_ids",
    "none": "no source",
}


# ─────────────────────────────────────────────────────────────────────────────
# 3. Export
# ─────────────────────────────────────────────────────────────────────────────

# Ordered (field_name, display_label). The first four are contractual: the
# analyst reads the report left to right and must see the BDR title, the
# de-DAR'd title, the current value and the found value before anything else.
BDR_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("title_in_bdr", "Title (BDR)"),
    ("title_without_dar", "Title Without DAR"),
    ("current_imdb", "Current IMDb"),
    ("found_imdb_id", "IMDb Found"),
    ("verdict", "Verdict"),
    ("confidence", "Confidence"),
    ("confidence_band", "Band"),
    ("matched_title", "Matched Title"),
    ("matched_year", "Matched Year"),
    ("matched_type", "Matched Type"),
    ("source", "Source"),
    ("current_imdb_title", "Current IMDb Points To"),
    ("current_imdb_year", "Current IMDb Year"),
    ("year_hint", "Year Hint"),
    ("candidates_considered", "Candidates"),
    ("reason", "Reason"),
    ("row_number", "BDR Row"),
]

# The team's existing colour language: green = added, red = wrong/removed,
# yellow = changed/needs attention, grey = nothing to say.
_VERDICT_FILLS: dict[str, str] = {
    "FILLED": "C6EFCE",
    "MISMATCH": "FFC7CE",
    "INVALID_CURRENT": "FFC7CE",
    "REVIEW": "FFEB9C",
    "NOT_FOUND": "D9D9D9",
    "CURRENT_UNVERIFIED": "D9D9D9",
    # MATCH deliberately has no fill: an unchanged row should not shout.
}

_COLUMN_WIDTHS: dict[str, int] = {
    "title_in_bdr": 42,
    "title_without_dar": 38,
    "current_imdb": 34,
    "found_imdb_id": 16,
    "verdict": 20,
    "confidence": 12,
    "confidence_band": 10,
    "matched_title": 38,
    "matched_year": 13,
    "matched_type": 14,
    "source": 18,
    "current_imdb_title": 32,
    "current_imdb_year": 17,
    "year_hint": 11,
    "candidates_considered": 12,
    "reason": 90,
    "row_number": 10,
}

_VERDICT_LEGEND: list[tuple[str, str]] = [
    ("MATCH", "The identifier already in the BDR is the one we resolved. No action."),
    ("MISMATCH", "Both values exist and they disagree. This is the finding that matters - investigate."),
    ("FILLED", "The BDR cell was blank and a confident identifier was found. Safe to ingest."),
    ("REVIEW", "A candidate was found in the Yellow band. The id is written but a human must confirm it."),
    ("NOT_FOUND", "Nothing cleared the confidence floor. The cell is intentionally left blank."),
    ("CURRENT_UNVERIFIED", "The BDR has an identifier but no fresh resolution could corroborate it."),
    ("INVALID_CURRENT", "The BDR cell is not a usable tt/nm identifier (junk, partial code, or wrong URL)."),
    ("SKIPPED", "The title cell was blank, so there was nothing to resolve."),
]

_BAND_LEGEND: list[tuple[str, str]] = [
    ("Green", f"Confidence {GREEN_THRESHOLD}-100. Accepted outright; the identifier is written."),
    ("Yellow", f"Confidence {YELLOW_THRESHOLD}-{GREEN_THRESHOLD - 1}. Written, but the verdict becomes REVIEW."),
    ("Red", f"Confidence 0-{YELLOW_THRESHOLD - 1}. The identifier is DISCARDED and the cell left blank."),
]

_COLOUR_LEGEND: list[tuple[str, str]] = [
    ("Green fill (C6EFCE)", "Added - a blank BDR cell was filled with a confident identifier."),
    ("Red fill (FFC7CE)", "Wrong - the existing value disagrees with the resolution, or is not a valid id."),
    ("Yellow fill (FFEB9C)", "Needs attention - Yellow-band confidence, confirm before ingesting."),
    ("Grey fill (D9D9D9)", "Nothing written - no confident candidate, or nothing to compare against."),
    ("No fill", "MATCH - the BDR already holds the right identifier."),
]

_STAGE_LEGEND: list[tuple[str, str]] = [
    (
        "Stage 1 - Title preparation",
        "The BDR title is trimmed, a trailing ' - DAR' suffix is removed, a trailing bracketed year "
        "is split off as a hint, and up to three query variants are built (as-is, leading article "
        "removed, accents folded).",
    ),
    (
        "Stage 2 - Candidate generation",
        "Sources are tried cheapest and most authoritative first: the local IMDb index (when "
        "deployable), then OMDb exact title (?t=), then OMDb fuzzy search (?s=), then TMDB search "
        f"plus external_ids. At most {MAX_HTTP_CALLS_PER_ROW} outbound calls per row, and the search "
        "stops early as soon as a Green result appears.",
    ),
    (
        "Stage 3 - Scoring",
        "Every candidate is scored 0-100: up to +55 for title equality (or up to +40 for fuzzy "
        "similarity alone), +20/+10 for year agreement, +10 for type agreement, then -25 when the "
        "query is only a fragment of a much longer title, -15 for episodes/seasons, and -10 for "
        "fuzzy-search provenance.",
    ),
    (
        "Stage 4 - Banding",
        f"{GREEN_THRESHOLD}+ is accepted, {YELLOW_THRESHOLD}-{GREEN_THRESHOLD - 1} is written but "
        "flagged REVIEW, and anything lower is discarded. An unconfirmed identifier is never "
        "written - the cell is left blank with a recorded reason.",
    ),
    (
        "Stage 5 - Comparison",
        "The existing cell is parsed into a bare tt/nm code, resolved to its real title and year so "
        "a mismatch is diagnosable, and then compared case-insensitively against what was found to "
        "produce the verdict.",
    ),
]


def build_audit_workbook(rows: list[BdrAuditRow], source_filename: str = "") -> bytes:
    """Render the audit rows as a three-sheet .xlsx and return the bytes.

    Bytes rather than a cached artifact on purpose: the in-memory TTL cache used
    by the existing download endpoint does not survive serverless invocations,
    so the export is a single stateless round-trip.
    """

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    workbook = openpyxl.Workbook()
    try:
        _write_audit_sheet(workbook.active, rows)
        _write_summary_sheet(workbook.create_sheet("Summary"), rows, source_filename, generated_at)
        _write_legend_sheet(workbook.create_sheet("Legend"), generated_at)

        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()
    finally:
        try:
            workbook.close()
        except Exception:
            pass


def _write_audit_sheet(worksheet, rows: list[BdrAuditRow]) -> None:
    worksheet.title = "IMDb Audit"

    header_font = Font(bold=True)
    for column_index, (_, label) in enumerate(BDR_EXPORT_COLUMNS, start=1):
        cell = worksheet.cell(row=1, column=column_index, value=label)
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    found_column_index = next(
        index for index, (field_name, _) in enumerate(BDR_EXPORT_COLUMNS, start=1)
        if field_name == "found_imdb_id"
    )

    for offset, audit_row in enumerate(rows):
        excel_row = offset + 2
        for column_index, (field_name, _) in enumerate(BDR_EXPORT_COLUMNS, start=1):
            value = getattr(audit_row, field_name, "")
            cell = worksheet.cell(row=excel_row, column=column_index, value=value)
            if field_name == "reason":
                cell.alignment = Alignment(vertical="top", wrap_text=True)

        found_cell = worksheet.cell(row=excel_row, column=found_column_index)
        if audit_row.found_imdb_id:
            # Make the identifier clickable so a reviewer can verify in one hop.
            found_cell.hyperlink = (
                audit_row.found_imdb_url
                or f"https://www.imdb.com/title/{audit_row.found_imdb_id}/"
            )
            found_cell.font = Font(color="0563C1", underline="single")

        fill_colour = _VERDICT_FILLS.get(audit_row.verdict)
        if fill_colour:
            found_cell.fill = PatternFill(
                start_color=fill_colour, end_color=fill_colour, fill_type="solid"
            )

        if audit_row.reason:
            # The justification travels with the cell, not just the row, so a
            # copy-pasted identifier keeps its provenance.
            comment = Comment(audit_row.reason, "BDR IMDb Audit")
            comment.width = 420
            comment.height = 170
            found_cell.comment = comment

    worksheet.freeze_panes = "A2"
    last_column = get_column_letter(len(BDR_EXPORT_COLUMNS))
    worksheet.auto_filter.ref = f"A1:{last_column}{max(len(rows) + 1, 1)}"
    for column_index, (field_name, label) in enumerate(BDR_EXPORT_COLUMNS, start=1):
        worksheet.column_dimensions[get_column_letter(column_index)].width = _COLUMN_WIDTHS.get(
            field_name, max(len(label) + 2, 12)
        )


def _write_summary_sheet(
    worksheet,
    rows: list[BdrAuditRow],
    source_filename: str,
    generated_at: str,
) -> None:
    header_font = Font(bold=True)
    section_font = Font(bold=True)

    # Every captured value carries its own timestamp: the team has been burned
    # by snapshots with no visible age.
    for column_index, label in enumerate(("Metric", "Value", "Captured At (UTC)"), start=1):
        cell = worksheet.cell(row=1, column=column_index, value=label)
        cell.font = header_font

    verdict_counts: dict[str, int] = {}
    band_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    for audit_row in rows:
        verdict_counts[audit_row.verdict] = verdict_counts.get(audit_row.verdict, 0) + 1
        band_counts[audit_row.confidence_band] = band_counts.get(audit_row.confidence_band, 0) + 1
        source_counts[audit_row.source] = source_counts.get(audit_row.source, 0) + 1

    current_row = 2

    def _write(metric: str, value: object, *, section: bool = False) -> None:
        nonlocal current_row
        metric_cell = worksheet.cell(row=current_row, column=1, value=metric)
        if section:
            metric_cell.font = section_font
        else:
            worksheet.cell(row=current_row, column=2, value=value)
            worksheet.cell(row=current_row, column=3, value=generated_at)
        current_row += 1

    _write("Source workbook", source_filename or "(not supplied)")
    _write("Generated at (UTC)", generated_at)
    _write("Total rows audited", len(rows))
    _write("Identifiers written", sum(1 for row in rows if row.found_imdb_id))
    _write("Identifiers left blank", sum(1 for row in rows if not row.found_imdb_id))
    _write(
        "Average confidence",
        round(sum(row.confidence for row in rows) / len(rows), 1) if rows else 0,
    )

    current_row += 1
    _write("Counts by verdict", "", section=True)
    for verdict, _ in _VERDICT_LEGEND:
        _write(verdict, verdict_counts.get(verdict, 0))

    current_row += 1
    _write("Counts by confidence band", "", section=True)
    for band, _ in _BAND_LEGEND:
        _write(band, band_counts.get(band, 0))

    current_row += 1
    _write("Counts by source", "", section=True)
    for source in ("local_dataset", "omdb_exact", "omdb_search", "tmdb_search", "none"):
        _write(_SOURCE_LABELS.get(source, source), source_counts.get(source, 0))

    worksheet.freeze_panes = "A2"
    worksheet.column_dimensions["A"].width = 34
    worksheet.column_dimensions["B"].width = 44
    worksheet.column_dimensions["C"].width = 24


def _write_legend_sheet(worksheet, generated_at: str) -> None:
    header_font = Font(bold=True)
    section_font = Font(bold=True)
    wrap = Alignment(vertical="top", wrap_text=True)

    for column_index, label in enumerate(("Item", "Meaning"), start=1):
        cell = worksheet.cell(row=1, column=column_index, value=label)
        cell.font = header_font

    current_row = 2

    def _section(title: str) -> None:
        nonlocal current_row
        cell = worksheet.cell(row=current_row, column=1, value=title)
        cell.font = section_font
        current_row += 1

    def _entry(item: str, meaning: str) -> None:
        nonlocal current_row
        worksheet.cell(row=current_row, column=1, value=item).alignment = wrap
        worksheet.cell(row=current_row, column=2, value=meaning).alignment = wrap
        current_row += 1

    _section("Verdicts")
    for item, meaning in _VERDICT_LEGEND:
        _entry(item, meaning)

    current_row += 1
    _section("Confidence bands")
    for item, meaning in _BAND_LEGEND:
        _entry(item, meaning)

    current_row += 1
    _section("Cell colours (IMDb Found column)")
    for item, meaning in _COLOUR_LEGEND:
        _entry(item, meaning)

    current_row += 1
    _section("How resolution works")
    for item, meaning in _STAGE_LEGEND:
        _entry(item, meaning)

    current_row += 1
    _entry("Legend generated at (UTC)", generated_at)

    worksheet.freeze_panes = "A2"
    worksheet.column_dimensions["A"].width = 32
    worksheet.column_dimensions["B"].width = 108
