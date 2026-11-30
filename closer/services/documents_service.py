from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from closer.db.models import Document, DocumentVersion, User
from closer.documents.docx_fill import TemplateError, fill_docx, sha256, to_pdf
from closer.integrations.storage import get_storage
from closer.services.contract_build import (
    build_contract_values,
    build_contract_values_dual,
    next_contract_number,
    party_from_draft,
)
from closer.services.draft_watermark import apply_draft_watermark
from closer.config import get_settings
from closer.services.profile_fields import ProfileDraft

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "uslugi"

FREE_CONTRACTS = 3


@dataclass
class DraftFile:
    path: Path
    filename: str
    media_type: str  # pdf | docx


def free_contracts_unlimited() -> bool:
    return bool(get_settings().contracts_free_unlimited)


def free_contracts_left(user: User) -> int:
    if free_contracts_unlimited():
        return FREE_CONTRACTS
    return max(0, FREE_CONTRACTS - user.free_contracts_used)


async def find_incomplete_document(session: AsyncSession, user_id: int) -> Document | None:
    return await session.scalar(
        select(Document)
        .where(
            Document.owner_user_id == user_id,
            Document.status.in_(("composing", "draft")),
            Document.deleted_at.is_(None),
        )
        .order_by(Document.updated_at.desc())
        .limit(1)
    )


async def find_active_draft(session: AsyncSession, user_id: int, doc_id: int | None) -> Document | None:
    if doc_id is None:
        return None
    return await session.scalar(
        select(Document).where(
            Document.id == doc_id,
            Document.owner_user_id == user_id,
            Document.status.in_(("composing", "draft")),
            Document.deleted_at.is_(None),
        )
    )


async def find_owner_sendable_draft(
    session: AsyncSession,
    user_id: int,
    doc_id: int | None = None,
) -> Document | None:
    """Draft the owner can send or edit (by explicit id or latest incomplete)."""
    if doc_id is not None:
        by_id = await find_active_draft(session, user_id, doc_id)
        if by_id:
            return by_id
    return await find_incomplete_document(session, user_id)


async def create_composing_document(
    session: AsyncSession,
    user_id: int,
    user_role: str | None = None,
) -> Document:
    doc = Document(owner_user_id=user_id, user_role=user_role, status="composing", deal={})
    session.add(doc)
    await session.flush()
    return doc


async def save_composing_state(session: AsyncSession, doc: Document, *, role: str | None, deal: dict) -> None:
    if role:
        doc.user_role = role
    doc.deal = dict(deal)
    await session.flush()


async def soft_delete_document(session: AsyncSession, doc: Document) -> None:
    from datetime import datetime

    from closer.compat import UTC

    doc.status = "deleted"
    doc.deleted_at = datetime.now(UTC)


async def render_draft_file(
    session: AsyncSession,
    doc: Document,
    draft: ProfileDraft,
    phone: str,
) -> tuple[DocumentVersion, DraftFile]:
    if not doc.contract_number:
        doc.contract_number = await next_contract_number(session)
    user_party = party_from_draft(draft, phone)
    values = build_contract_values(
        contract_number=doc.contract_number,
        user_party=user_party,
        user_role=doc.user_role or "executor",
        deal=dict(doc.deal or {}),
    )
    doc.status = "draft"
    version_no = doc.current_version + 1
    doc.current_version = version_no

    storage = get_storage()
    key: str
    digest: str
    out_path: Path
    media_type: str
    filename: str

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        docx_path = tmp_path / "contract.docx"
        fill_docx(TEMPLATE_DIR / "contract.docx", values, docx_path)
        try:
            raw_pdf = to_pdf(docx_path, tmp_path)
            wm_pdf = tmp_path / "contract_wm.pdf"
            apply_draft_watermark(raw_pdf, wm_pdf)
            key = f"drafts/{doc.owner_user_id}/{doc.id}/v{version_no}.pdf"
            await storage.put_file(key, wm_pdf)
            digest = sha256(wm_pdf)
            out_path = Path(await storage.path_for(key))
            media_type = "pdf"
            filename = "contract_draft.pdf"
        except (RuntimeError, TemplateError, OSError) as exc:
            logger.warning("PDF draft skipped (%s), sending DOCX", exc)
            key = f"drafts/{doc.owner_user_id}/{doc.id}/v{version_no}.docx"
            await storage.put_file(key, docx_path)
            digest = sha256(docx_path)
            out_path = Path(await storage.path_for(key))
            media_type = "docx"
            filename = "contract_draft.docx"

    ver = DocumentVersion(
        document_id=doc.id,
        version_no=version_no,
        values=values,
        pdf_storage_key=key,
        pdf_sha256=digest,
    )
    session.add(ver)
    await session.flush()
    return ver, DraftFile(path=out_path, filename=filename, media_type=media_type)


async def bump_free_contract_usage(session: AsyncSession, user: User) -> None:
    if free_contracts_unlimited():
        return
    if user.free_contracts_used < FREE_CONTRACTS:
        user.free_contracts_used += 1
        await session.flush()


async def render_final_contract(
    session: AsyncSession,
    doc: Document,
    customer_draft: ProfileDraft,
    customer_phone: str,
    executor_draft: ProfileDraft,
    executor_phone: str,
) -> tuple[DocumentVersion, DraftFile]:
    customer = party_from_draft(customer_draft, customer_phone)
    executor = party_from_draft(executor_draft, executor_phone)
    values = build_contract_values_dual(
        contract_number=doc.contract_number or await next_contract_number(session),
        customer=customer,
        executor=executor,
        deal=dict(doc.deal or {}),
    )
    if not doc.contract_number:
        doc.contract_number = values["number"]
    version_no = doc.current_version + 1
    doc.current_version = version_no
    storage = get_storage()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        docx_path = tmp_path / "contract.docx"
        fill_docx(TEMPLATE_DIR / "contract.docx", values, docx_path)
        try:
            raw_pdf = to_pdf(docx_path, tmp_path)
            key = f"contracts/{doc.id}/v{version_no}.pdf"
            await storage.put_file(key, raw_pdf)
            digest = sha256(raw_pdf)
            out_path = Path(await storage.path_for(key))
            media_type = "pdf"
            filename = "contract.pdf"
        except (RuntimeError, TemplateError, OSError) as exc:
            logger.warning("final PDF skipped (%s), DOCX", exc)
            key = f"contracts/{doc.id}/v{version_no}.docx"
            await storage.put_file(key, docx_path)
            digest = sha256(docx_path)
            out_path = Path(await storage.path_for(key))
            media_type = "docx"
            filename = "contract.docx"
    ver = DocumentVersion(
        document_id=doc.id,
        version_no=version_no,
        values=values,
        pdf_storage_key=key,
        pdf_sha256=digest,
    )
    session.add(ver)
    await session.flush()
    return ver, DraftFile(path=out_path, filename=filename, media_type=media_type)


# backwards compat alias
render_draft_pdf = render_draft_file