"""BrandIngest AI Builder — entity extraction + research orchestration.

Extracts entity names from free-text or file uploads, researches each via
available APIs (Wikidata, TMDB, etc.), maps results to the canonical 41-column
BrandIngest schema, and produces a styled XLSX workbook ready for human QA.

Nothing is ingested into ListenFirst without human approval.
"""

from __future__ import annotations

import io
import re
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side


# ── Canonical 41-column BrandIngest schema ──────────────────────────────────

INGEST_COLUMNS: list[str] = [
    "title", "active", "entity_type", "gender", "country",
    "title_category", "title_sub_category",
    "facebook_page", "facebook_page_verified",
    "twitter_handle_url", "twitter_handle_url_verified",
    "instagram_user", "instagram_user_verified",
    "youtube_channel", "youtube_channel_verified",
    "youtube_channel_id", "youtube_channel_id_verified",
    "tiktok_user", "tiktok_user_verified",
    "pinterest_user", "pinterest_user_verified",
    "linkedin_page", "linkedin_page_verified",
    "threads_user", "threads_user_verified",
    "wikipedia_page", "wikipedia_page_verified",
    "title_created_date", "last_reviewed",
    "twitter_search_terms",
    "official_website",
    "imdb_id", "imdb_id_verified",
    "title_display_name", "title_short_name",
    "brand_set", "brand_group",
    "notes", "url_managers", "last_modified_by",
]


class JobStatus(str, Enum):
    PENDING = "pending"
    EXTRACTING = "extracting"
    RESEARCHING = "researching"
    CLASSIFYING = "classifying"
    PREVIEWING = "previewing"
    GENERATING = "generating"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Entity:
    name: str
    entity_type: str = "Brand"
    row: dict[str, str] = field(default_factory=dict)
    research_done: bool = False
    needs_review: bool = False
    review_notes: list[str] = field(default_factory=list)
    confidence: str = "low"


@dataclass
class BuilderJob:
    job_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ticket_id: str = ""
    subject: str = ""
    requester: str = ""
    status: JobStatus = JobStatus.PENDING
    entities: list[Entity] = field(default_factory=list)
    progress_pct: float = 0.0
    current_step: str = ""
    error: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    completed_at: str = ""
    xlsx_bytes: bytes | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "ticket_id": self.ticket_id,
            "subject": self.subject,
            "requester": self.requester,
            "status": self.status.value,
            "entity_count": len(self.entities),
            "entities": [
                {
                    "name": e.name,
                    "entity_type": e.entity_type,
                    "research_done": e.research_done,
                    "needs_review": e.needs_review,
                    "confidence": e.confidence,
                }
                for e in self.entities
            ],
            "progress_pct": self.progress_pct,
            "current_step": self.current_step,
            "error": self.error,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
        }


# ── Entity extraction ───────────────────────────────────────────────────────

_ENTITY_LINE = re.compile(
    r"^[-•*]\s+(.+?)(?:\s*\|\s*(Brand|Talent|Company|Film|TV|Game|Music|Podcast))?$",
    re.I | re.M,
)

_TICKET_ID = re.compile(r"(?:ticket\s*#?|#)\s*(\d{3,})", re.I)
_REQUESTER = re.compile(r"(?:requester|from|client)\s*[:\-]\s*([^\n<|]+)", re.I)
_SUBJECT = re.compile(r"(?:subject|re)\s*[:\-]\s*([^\n<|]+)", re.I)

_TYPE_KEYWORDS: dict[str, str] = {
    "talent": "Talent", "creator": "Talent", "influencer": "Talent",
    "actor": "Talent", "actress": "Talent", "musician": "Talent",
    "film": "Film", "movie": "Film",
    "tv": "TV", "series": "TV", "show": "TV",
    "game": "Game", "video game": "Game",
    "podcast": "Podcast", "music": "Music",
    "brand": "Brand", "company": "Brand",
}


def extract_entities(raw_text: str) -> tuple[list[Entity], dict[str, str]]:
    """Parse free-text input into a list of entities + ticket metadata."""
    metadata: dict[str, str] = {}

    m = _TICKET_ID.search(raw_text)
    if m:
        metadata["ticket_id"] = m.group(1)
    m = _REQUESTER.search(raw_text)
    if m:
        metadata["requester"] = m.group(1).strip()[:80]
    m = _SUBJECT.search(raw_text)
    if m:
        metadata["subject"] = m.group(1).strip()[:140]

    entities: list[Entity] = []
    seen: set[str] = set()

    for match in _ENTITY_LINE.finditer(raw_text):
        name = match.group(1).strip().rstrip(",;.")
        etype = (match.group(2) or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        entities.append(Entity(name=name, entity_type=etype or "Brand"))

    if not entities:
        for line in raw_text.strip().splitlines():
            line = line.strip().lstrip("-•* ").rstrip(",;.")
            if not line or len(line) > 120 or line.lower().startswith(("ticket", "subject", "requester", "from", "client", "re:", "add", "please")):
                continue
            if ":" in line and not any(c.isupper() for c in line.split(":")[0]):
                continue
            key = line.lower()
            if key in seen:
                continue
            seen.add(key)

            etype = "Brand"
            for kw, et in _TYPE_KEYWORDS.items():
                if kw in key:
                    etype = et
                    break
            entities.append(Entity(name=line[:100], entity_type=etype))

    return entities, metadata


# ── Research stub (integration-ready) ───────────────────────────────────────

def research_entity(entity: Entity) -> Entity:
    """Populate an entity's row dict with available data.

    Currently fills scaffolding fields. When Wikidata/TMDB/SERP APIs are
    connected, this function will call them. Research-required fields are
    flagged, never fabricated.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = entity.row

    row["title"] = entity.name
    row["active"] = "true"
    row["entity_type"] = entity.entity_type
    row["title_created_date"] = today
    row["last_reviewed"] = today
    row["last_modified_by"] = "OrchestrAI BrandIngest Builder"
    row["title_display_name"] = entity.name
    row["title_short_name"] = entity.name[:30] if len(entity.name) > 30 else ""

    social_fields = [
        "facebook_page", "twitter_handle_url", "instagram_user",
        "youtube_channel", "youtube_channel_id", "tiktok_user",
        "pinterest_user", "linkedin_page", "threads_user",
    ]
    for sf in social_fields:
        if sf not in row:
            row[sf] = ""
            entity.review_notes.append(f"{sf}: needs research")

    if "wikipedia_page" not in row:
        row["wikipedia_page"] = ""
        entity.review_notes.append("wikipedia_page: needs research")
    if "imdb_id" not in row:
        row["imdb_id"] = ""
        entity.review_notes.append("imdb_id: needs research")
    if "official_website" not in row:
        row["official_website"] = ""

    for col in INGEST_COLUMNS:
        if col not in row:
            row[col] = ""

    verified_fields = [k for k in INGEST_COLUMNS if k.endswith("_verified")]
    for vf in verified_fields:
        if row.get(vf) == "":
            row[vf] = "FALSE"

    entity.research_done = True
    entity.needs_review = bool(entity.review_notes)
    entity.confidence = "medium" if not entity.review_notes else "low"

    return entity


# ── XLSX generation ─────────────────────────────────────────────────────────

_HEADER_FONT = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
_DATA_FONT = Font(name="Segoe UI", size=10)
_ALT_FILL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
_REVIEW_FILL = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
_BORDER = Border(
    left=Side(style="thin", color="E2E8F0"),
    right=Side(style="thin", color="E2E8F0"),
    top=Side(style="thin", color="E2E8F0"),
    bottom=Side(style="thin", color="E2E8F0"),
)

COL_WIDTHS: dict[str, int] = {
    "title": 30, "entity_type": 14, "gender": 10, "country": 10,
    "title_category": 18, "title_sub_category": 22,
    "facebook_page": 35, "twitter_handle_url": 35,
    "instagram_user": 22, "youtube_channel": 35,
    "youtube_channel_id": 28, "tiktok_user": 22,
    "wikipedia_page": 40, "imdb_id": 14,
    "twitter_search_terms": 30, "official_website": 35,
    "title_display_name": 28, "notes": 40, "url_managers": 30,
}


def generate_xlsx(job: BuilderJob) -> bytes:
    """Build a styled BrandIngest XLSX from researched entities."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BrandIngest"

    for col_idx, col_name in enumerate(INGEST_COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.value = col_name
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER

    ws.freeze_panes = "B2"

    for col_idx, col_name in enumerate(INGEST_COLUMNS, 1):
        width = COL_WIDTHS.get(col_name, 16)
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width

    for row_idx, entity in enumerate(job.entities, 2):
        is_alt = (row_idx % 2 == 0)
        for col_idx, col_name in enumerate(INGEST_COLUMNS, 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.value = entity.row.get(col_name, "")
            cell.font = _DATA_FONT
            cell.border = _BORDER
            if is_alt:
                cell.fill = _ALT_FILL

            needs_review_field = any(
                col_name in note for note in entity.review_notes
            )
            if needs_review_field and not cell.value:
                cell.fill = _REVIEW_FILL
                cell.comment = openpyxl.comments.Comment(
                    "Needs research — not yet verified.", "OrchestrAI"
                )

    legend = wb.create_sheet("Legend")
    legend_data = [
        ["BrandIngest Builder Report"],
        [""],
        ["Job ID", job.job_id],
        ["Ticket", job.ticket_id or "(not specified)"],
        ["Subject", job.subject or "(not specified)"],
        ["Requester", job.requester or "(not specified)"],
        ["Entities", str(len(job.entities))],
        ["Needs Review", str(sum(1 for e in job.entities if e.needs_review))],
        ["Generated", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")],
        [""],
        ["Yellow cells need research before ingestion."],
        ["Nothing has been ingested — human approval is required."],
    ]
    bold_font = Font(name="Segoe UI", size=12, bold=True)
    for r_idx, row_data in enumerate(legend_data, 1):
        for c_idx, val in enumerate(row_data, 1):
            cell = legend.cell(row=r_idx, column=c_idx)
            cell.value = val
            if r_idx == 1:
                cell.font = bold_font
            else:
                cell.font = _DATA_FONT
    legend.column_dimensions["A"].width = 20
    legend.column_dimensions["B"].width = 50

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── Pipeline orchestration ──────────────────────────────────────────────────

_JOBS: dict[str, BuilderJob] = {}


def get_job(job_id: str) -> BuilderJob | None:
    return _JOBS.get(job_id)


def list_jobs(limit: int = 20) -> list[dict[str, Any]]:
    jobs = sorted(_JOBS.values(), key=lambda j: j.created_at, reverse=True)
    return [j.to_dict() for j in jobs[:limit]]


def create_job(raw_text: str) -> BuilderJob:
    """Create a new BrandIngest builder job from raw input text."""
    entities, metadata = extract_entities(raw_text)

    job = BuilderJob(
        ticket_id=metadata.get("ticket_id", ""),
        subject=metadata.get("subject", ""),
        requester=metadata.get("requester", ""),
        status=JobStatus.EXTRACTING,
        entities=entities,
        current_step="Entity extraction",
        progress_pct=15.0,
    )
    _JOBS[job.job_id] = job
    return job


def run_pipeline(job_id: str) -> BuilderJob:
    """Execute the full BrandIngest pipeline for a job.

    Steps: extract → research → classify → generate XLSX.
    Each step updates the job in place for progress polling.
    """
    job = _JOBS.get(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found")

    try:
        job.status = JobStatus.RESEARCHING
        job.current_step = "AI Research"
        job.progress_pct = 30.0

        for i, entity in enumerate(job.entities):
            research_entity(entity)
            job.progress_pct = 30.0 + (40.0 * (i + 1) / max(len(job.entities), 1))

        job.status = JobStatus.CLASSIFYING
        job.current_step = "Classification"
        job.progress_pct = 75.0

        job.status = JobStatus.GENERATING
        job.current_step = "Generating XLSX"
        job.progress_pct = 85.0

        job.xlsx_bytes = generate_xlsx(job)

        job.status = JobStatus.COMPLETED
        job.current_step = "Complete"
        job.progress_pct = 100.0
        job.completed_at = datetime.now(timezone.utc).isoformat()

    except Exception as exc:
        job.status = JobStatus.FAILED
        job.error = str(exc)
        job.current_step = "Failed"

    return job
