from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


LookupMode = Literal["auto", "id_to_name", "title_to_id", "person_to_id"]
LookupStatus = Literal["matched", "multiple_matches", "not_found", "invalid"]


class LookupRow(BaseModel):
    input_value: str
    normalized_input: str = ""
    requested_mode: LookupMode = "auto"
    resolved_lookup: str = ""
    status: LookupStatus = "matched"
    match_rank: int = 1
    total_matches: int = 1
    imdb_id: str = ""
    entity_kind: str = ""
    display_name: str = ""
    original_title: str = ""
    title_type: str = ""
    start_year: str = ""
    end_year: str = ""
    birth_year: str = ""
    death_year: str = ""
    primary_profession: str = ""
    known_for_titles: str = ""
    source_url: str = ""
    matched_on: str = ""
    notes: str = ""


class LookupBatchResult(BaseModel):
    rows: list[LookupRow] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list)
    export_id: str | None = None


class DownloadArtifact(BaseModel):
    export_id: str
    filename_base: str
    csv_bytes: bytes
    xlsx_bytes: bytes
    rows: list[LookupRow] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list)


class LookupRequest(BaseModel):
    values: list[str] = Field(default_factory=list)
    mode: LookupMode = "auto"


# ─────────────────────────────────────────────────────────────────────────────
# BDR IMDb Audit — compare the IMDb column of a BDR against a fresh resolution
# of the title column, and report what differs.
#
# This contract is shared by the service, the routes and the browser client.
# Do not rename fields without updating all three.
# ─────────────────────────────────────────────────────────────────────────────

# Verdict for one BDR row, after comparing the existing IMDb value against the
# value the resolver found for the same title.
BdrVerdict = Literal[
    "MATCH",               # existing id and resolved id are the same
    "MISMATCH",            # both present and they disagree  -> the finding that matters
    "FILLED",              # BDR cell was blank, resolver found a confident id
    "REVIEW",              # a candidate was found but confidence is in the Yellow band
    "NOT_FOUND",           # no candidate cleared the Red threshold; nothing written
    "CURRENT_UNVERIFIED",  # BDR has an id, resolver found nothing to compare it with
    "INVALID_CURRENT",     # BDR cell is not a usable tt/nm identifier
    "SKIPPED",             # title cell was blank
]

# Canonical confidence bands, shared with the rest of the platform.
BdrBand = Literal["Green", "Yellow", "Red"]

# Where a candidate identifier came from. Ordered most to least authoritative.
BdrSource = Literal[
    "local_dataset",  # offline IMDb title.basics index (exact normalized match)
    "omdb_exact",     # OMDb ?t= single authoritative title match
    "omdb_search",    # OMDb ?s= fuzzy search, candidate then scored
    "tmdb_search",    # TMDB search + /external_ids
    "none",
]


class BdrInputRow(BaseModel):
    """One row extracted from the uploaded workbook, before resolution."""

    row_number: int = 0          # 1-based worksheet row, so findings map back to the file
    title_in_bdr: str = ""       # verbatim value of the title column
    current_imdb: str = ""       # verbatim value of the IMDb column


class BdrAuditRow(BaseModel):
    """One fully resolved and compared row. This is what the export renders."""

    row_number: int = 0

    # The four columns the report leads with.
    title_in_bdr: str = ""
    title_without_dar: str = ""
    current_imdb: str = ""
    found_imdb_id: str = ""      # BLANK unless confidence cleared the threshold

    # Comparison outcome.
    verdict: BdrVerdict = "SKIPPED"
    confidence: int = 0          # 0-100
    confidence_band: BdrBand = "Red"

    # Evidence for the identifier that was found.
    found_imdb_url: str = ""
    matched_title: str = ""
    matched_year: str = ""
    matched_type: str = ""
    source: BdrSource = "none"

    # Evidence for the identifier already in the BDR.
    current_imdb_id: str = ""        # normalized bare code parsed out of current_imdb
    current_imdb_title: str = ""     # what that code actually points to, when verified
    current_imdb_year: str = ""

    # Diagnostics.
    year_hint: str = ""              # year parsed from the BDR title, when present
    candidates_considered: int = 0
    reason: str = ""                 # human-readable justification, always populated


class BdrParseResult(BaseModel):
    """Result of reading the workbook. No network calls happen at this stage."""

    rows: list[BdrInputRow] = Field(default_factory=list)
    sheet_name: str = ""
    title_column: str = ""
    imdb_column: str = ""
    title_header: str = ""
    imdb_header: str = ""
    total_rows: int = 0
    skipped_blank_titles: int = 0
    warnings: list[str] = Field(default_factory=list)


class BdrResolveRequest(BaseModel):
    """A chunk of rows to resolve. Stateless so it survives serverless scaling."""

    rows: list[BdrInputRow] = Field(default_factory=list)
    verify_current: bool = True


class BdrResolveResponse(BaseModel):
    rows: list[BdrAuditRow] = Field(default_factory=list)


class BdrExportRequest(BaseModel):
    """All accumulated rows, posted back to be turned into a workbook."""

    rows: list[BdrAuditRow] = Field(default_factory=list)
    source_filename: str = ""
