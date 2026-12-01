from contextlib import contextmanager

from flask import abort
from sqlalchemy import case, func, update
from werkzeug.exceptions import HTTPException

from kalanjiyam import queries as q
from kalanjiyam import database as db
from kalanjiyam.utils.storage import get_project_org_slug, get_storage, project_prefix


def _org_for_user(user):
    if getattr(user, "organization_id", None) is None:
        return None
    return q.group(user.organization_id)


def _org_for_project(project):
    if not project.groups:
        return None
    return project.groups[0]


def get_user_storage_used_bytes(user) -> int:
    return int(getattr(user, "storage_used_bytes", 0) or 0)


def ensure_storage_quota_for_user(user, incoming_bytes: int) -> None:
    if not user or not user.is_authenticated:
        return

    # Check if user is an org user or a registered user
    org = _org_for_user(user)

    # Determine per-user storage limit
    per_user_storage_limit = None
    if org is not None:
        per_user_storage_limit = org.default_user_storage_limit

    if per_user_storage_limit is not None:
        user_storage_used = get_user_storage_used_bytes(user)
        if user_storage_used + incoming_bytes > per_user_storage_limit:
            abort(402, description="Your personal storage quota has been exceeded")
    
    # Also enforce overall organization/tenant quota (or fallback)
    if org is not None:
        if org.storage_quota_bytes is not None:
            if (org.storage_used_bytes or 0) + incoming_bytes > org.storage_quota_bytes:
                abort(402, description="Organization/Tenant storage quota has been exceeded")


def adjust_storage_usage(
    org_id: int | None = None,
    user_id: int | None = None,
    delta_bytes: int = 0,
) -> None:
    """Atomically adjust org and/or user ``storage_used_bytes``, clamped at 0."""
    if not delta_bytes or (org_id is None and user_id is None):
        return
    from sqlalchemy import case

    session = q.get_session()
    for model, row_id in ((db.Group, org_id), (db.User, user_id)):
        if row_id is None:
            continue
        new_val = func.coalesce(model.storage_used_bytes, 0) + delta_bytes
        session.execute(
            update(model)
            .where(model.id == row_id)
            .values(storage_used_bytes=case((new_val < 0, 0), else_=new_val))
        )
    session.commit()


def add_storage_usage_for_project(
    project_slug: str, delta_bytes: int | None = None
) -> None:
    """Increment org and creator ``storage_used_bytes`` for a project.

    When *delta_bytes* is provided, updates counters in O(1) without scanning
    storage. Otherwise scans only *project_slug* (not every project in the org).
    """
    project = q.project(project_slug)
    if project is None:
        return
    org = _org_for_project(project)
    user_id = project.creator_id
    if org is None and user_id is None:
        return
    if delta_bytes is None:
        storage = get_storage()
        org_slug = org.slug if org is not None else get_project_org_slug(project)
        delta_bytes = storage.total_size(
            project_prefix(project_slug, org_slug=org_slug)
        )
    adjust_storage_usage(
        org_id=org.id if org is not None else None,
        user_id=user_id,
        delta_bytes=delta_bytes,
    )


def reconcile_user_storage_usage(user_id: int) -> int:
    """Recompute a user's ``storage_used_bytes`` from storage."""
    session = q.get_session()
    user = session.query(db.User).filter_by(id=user_id).first()
    if user is None:
        return 0
    projects = session.query(db.Project).filter_by(creator_id=user_id).all()
    storage = get_storage()
    used = 0
    for p in projects:
        used += storage.total_size(
            project_prefix(p.slug, org_slug=get_project_org_slug(p))
        )
    user.storage_used_bytes = used
    session.add(user)
    session.commit()
    return used


def reconcile_org_storage_usage(org_id: int) -> int:
    """Recompute an organization's ``storage_used_bytes`` from storage."""
    session = q.get_session()
    org = q.group(org_id)
    if org is None:
        return 0
    storage = get_storage()
    used = 0
    for org_project in org.projects:
        used += storage.total_size(
            project_prefix(org_project.slug, org_slug=org.slug)
        )
    org.storage_used_bytes = used
    session.add(org)
    session.commit()
    return used


def ensure_ocr_quota_for_project(project) -> None:
    # 1. Enforce per-user OCR credit limit if configured on the creator's organization
    session = q.get_session()
    creator = None
    if project.creator_id:
        creator = session.query(db.User).filter_by(id=project.creator_id).first()

    if creator:
        org = _org_for_user(creator)
        per_user_ocr_limit = None
        if org is not None:
            per_user_ocr_limit = org.default_user_ocr_limit

        if per_user_ocr_limit is not None:
            ocr_used = creator.ocr_credits_used or 0
            if ocr_used >= per_user_ocr_limit:
                abort(402, description="Your personal OCR credit limit has been exhausted")

    # 2. Enforce overall organization/tenant OCR credit limit (or fallback)
    org = _org_for_project(project)
    if org is not None and org.ocr_credit_limit is not None:
        if (org.ocr_credits_used or 0) >= org.ocr_credit_limit:
            abort(402, description="Organization/Tenant OCR credits exhausted")


def _consume_credit(project, org_col, user_col) -> None:
    """Atomically increment credit usage counters for project's org and creator."""
    session = q.get_session()
    org = _org_for_project(project)
    if org is not None:
        session.execute(
            update(db.Group)
            .where(db.Group.id == org.id)
            .values({org_col.key: func.coalesce(org_col, 0) + 1})
        )
    if project.creator_id:
        session.execute(
            update(db.User)
            .where(db.User.id == project.creator_id)
            .values({user_col.key: func.coalesce(user_col, 0) + 1})
        )
    session.commit()


def consume_ocr_credit_for_project(project) -> None:
    _consume_credit(project, db.Group.ocr_credits_used, db.User.ocr_credits_used)


def _reserve_and_refund_args(
    project,
    org_col,
    user_col,
    org_limit_attr: str,
    user_limit_attr: str,
    org_msg: str,
    user_msg: str,
):
    session = q.get_session()
    creator = (
        session.query(db.User).filter_by(id=project.creator_id).first()
        if project.creator_id
        else None
    )
    user_org = _org_for_user(creator) if creator else None
    user_limit = getattr(user_org, user_limit_attr, None) if user_org else None
    project_org = _org_for_project(project)
    org_limit = getattr(project_org, org_limit_attr, None) if project_org else None
    return (
        project_org.id if project_org is not None else None,
        creator.id if creator is not None else None,
        org_col,
        user_col,
        org_limit,
        user_limit,
        org_msg,
        user_msg,
    )


def _refund_credit(
    org_id: int | None,
    user_id: int | None,
    org_col,
    user_col,
    amount: int = 1,
) -> None:
    session = q.get_session()
    if user_id is not None:
        new_u = func.coalesce(user_col, 0) - amount
        session.execute(
            update(db.User)
            .where(db.User.id == user_id)
            .values({user_col.key: case((new_u < 0, 0), else_=new_u)})
        )
    if org_id is not None:
        new_o = func.coalesce(org_col, 0) - amount
        session.execute(
            update(db.Group)
            .where(db.Group.id == org_id)
            .values({org_col.key: case((new_o < 0, 0), else_=new_o)})
        )
    session.commit()


def refund_translation_credit(project) -> None:
    """Refund 1 translation credit for *project* when translation fails without raising."""
    args = _reserve_and_refund_args(
        project,
        db.Group.translation_credits_used,
        db.User.translation_credits_used,
        "translation_credit_limit",
        "default_user_translation_limit",
        "",
        "",
    )
    _refund_credit(args[0], args[1], args[2], args[3], amount=1)


@contextmanager
def _reserved_credit(
    org_id: int | None,
    user_id: int | None,
    org_col,
    user_col,
    org_limit: int | None,
    user_limit: int | None,
    org_msg: str,
    user_msg: str,
    amount: int = 1,
):
    """Atomically reserve *amount* credits before work and refund on exception."""
    session = q.get_session()
    if user_id is not None:
        stmt = update(db.User).where(db.User.id == user_id)
        if user_limit is not None:
            stmt = stmt.where(func.coalesce(user_col, 0) + amount <= user_limit)
        res = session.execute(
            stmt.values({user_col.key: func.coalesce(user_col, 0) + amount}),
            execution_options={"synchronize_session": False},
        )
        if res.rowcount == 0:
            session.rollback()
            raise PaymentRequired(description=user_msg)

    if org_id is not None:
        stmt = update(db.Group).where(db.Group.id == org_id)
        if org_limit is not None:
            stmt = stmt.where(func.coalesce(org_col, 0) + amount <= org_limit)
        res = session.execute(
            stmt.values({org_col.key: func.coalesce(org_col, 0) + amount}),
            execution_options={"synchronize_session": False},
        )
        if res.rowcount == 0:
            session.rollback()
            raise PaymentRequired(description=org_msg)

    session.commit()
    try:
        yield
    except Exception:
        try:
            _refund_credit(org_id, user_id, org_col, user_col, amount=amount)
        except Exception:
            session.rollback()
        raise


def reserved_ocr_credit(project):
    """Context manager that atomically reserves 1 OCR credit for *project*."""
    return _reserved_credit(
        *_reserve_and_refund_args(
            project,
            db.Group.ocr_credits_used,
            db.User.ocr_credits_used,
            "ocr_credit_limit",
            "default_user_ocr_limit",
            "Organization/Tenant OCR credits exhausted",
            "Your personal OCR credit limit has been exhausted",
        )
    )


def reserved_translation_credit(project):
    """Context manager that atomically reserves 1 translation credit for *project*."""
    return _reserved_credit(
        *_reserve_and_refund_args(
            project,
            db.Group.translation_credits_used,
            db.User.translation_credits_used,
            "translation_credit_limit",
            "default_user_translation_limit",
            "Organization/Tenant Translation credits exhausted",
            "Your personal Translation credit limit has been exhausted",
        )
    )


@contextmanager
def reserved_user_translation_credits(user, required_credits: int = 1):
    """Context manager that atomically reserves *required_credits* for *user* and their org."""
    if not user or not user.is_authenticated:
        yield
        return
    session = q.get_session()
    db_user = session.query(db.User).filter_by(id=user.id).first()
    if not db_user:
        yield
        return
    org = _org_for_user(db_user)
    user_limit = org.default_user_translation_limit if org is not None else None
    org_limit = org.translation_credit_limit if org is not None else None
    with _reserved_credit(
        org.id if org is not None else None,
        db_user.id,
        db.Group.translation_credits_used,
        db.User.translation_credits_used,
        org_limit,
        user_limit,
        f"Organization/Tenant Translation credits exhausted (requires {required_credits} credits)",
        f"Your personal Translation credit limit has been exhausted (requires {required_credits} credits)",
        amount=required_credits,
    ):
        yield


class PaymentRequired(HTTPException):
    code = 402
    description = "Payment Required"


def ensure_translation_quota_for_project(project) -> None:
    # 1. Enforce per-user Translation credit limit if configured on the creator's organization
    session = q.get_session()
    creator = None
    if project.creator_id:
        creator = session.query(db.User).filter_by(id=project.creator_id).first()

    if creator:
        org = _org_for_user(creator)
        per_user_translation_limit = None
        if org is not None:
            per_user_translation_limit = org.default_user_translation_limit

        if per_user_translation_limit is not None:
            translation_used = creator.translation_credits_used or 0
            if translation_used >= per_user_translation_limit:
                raise PaymentRequired(description="Your personal Translation credit limit has been exhausted")

    # 2. Enforce overall organization/tenant Translation credit limit (or fallback)
    org = _org_for_project(project)
    if org is not None and org.translation_credit_limit is not None:
        if (org.translation_credits_used or 0) >= org.translation_credit_limit:
            raise PaymentRequired(description="Organization/Tenant Translation credits exhausted")


def consume_translation_credit_for_project(project) -> None:
    _consume_credit(
        project,
        db.Group.translation_credits_used,
        db.User.translation_credits_used,
    )


def estimate_docx_pages(doc) -> int:
    """Estimate the page count of a python-docx Document object using the page segmentation heuristic."""
    from docx.text.paragraph import Paragraph
    from docx.table import Table
    from kalanjiyam.tasks.projects import _get_paragraph_plain_text
    
    pages = 0
    current_page_text = []
    
    def flush_page():
        nonlocal pages
        pages += 1
        current_page_text.clear()
        
    for child in doc.element.body.iterchildren():
        if child.tag.endswith('sectPr'):
            continue
        if child.tag.endswith('p'):
            p = Paragraph(child, doc)
            p_text = _get_paragraph_plain_text(p)
            current_page_text.append(p_text)
            
            p_xml = child.xml
            is_break = ('w:br' in p_xml and 'w:type="page"' in p_xml) or ('w:lastRenderedPageBreak' in p_xml)
            if is_break or len("".join(current_page_text)) > 1500:
                flush_page()
        elif child.tag.endswith('tbl'):
            table = Table(child, doc)
            table_text = " ".join(
                _get_paragraph_plain_text(pt) 
                for row in table.rows 
                for cell in row.cells 
                for pt in cell.paragraphs
            )
            current_page_text.append(table_text)
            if len("".join(current_page_text)) > 1500:
                flush_page()
                
    if current_page_text or pages == 0:
        flush_page()
        
    return pages


def ensure_translation_quota_for_user(user, required_credits: int = 1) -> None:
    """Enforce translation quota limits for a specific user before performing translation."""
    if not user or not user.is_authenticated:
        return

    session = q.get_session()
    # Reload user inside session to avoid stale state
    user = session.query(db.User).filter_by(id=user.id).first()
    if not user:
        return

    org = _org_for_user(user)

    # 1. Enforce per-user Translation credit limit if configured on the creator's organization
    per_user_translation_limit = None
    if org is not None:
        per_user_translation_limit = org.default_user_translation_limit

    if per_user_translation_limit is not None:
        translation_used = user.translation_credits_used or 0
        if translation_used + required_credits > per_user_translation_limit:
            raise PaymentRequired(
                description=f"Your personal Translation credit limit has been exhausted (requires {required_credits} credits, but you have {per_user_translation_limit - translation_used} left)"
            )

    # 2. Enforce overall organization/tenant Translation credit limit
    if org is not None and org.translation_credit_limit is not None:
        org_used = org.translation_credits_used or 0
        if org_used + required_credits > org.translation_credit_limit:
            raise PaymentRequired(
                description=f"Organization/Tenant Translation credits exhausted (requires {required_credits} credits, but organization has {org.translation_credit_limit - org_used} left)"
            )


def consume_translation_credits_for_user(user, credits: int) -> None:
    """Consume the specified number of translation credits for a user and their organization."""
    if not user or not user.is_authenticated:
        return

    session = q.get_session()
    db_user = session.query(db.User).filter_by(id=user.id).first()
    if not db_user:
        return

    org = _org_for_user(db_user)
    if org is not None:
        session.execute(
            update(db.Group)
            .where(db.Group.id == org.id)
            .values(
                translation_credits_used=func.coalesce(
                    db.Group.translation_credits_used, 0
                )
                + credits
            )
        )
    session.execute(
        update(db.User)
        .where(db.User.id == db_user.id)
        .values(
            translation_credits_used=func.coalesce(
                db.User.translation_credits_used, 0
            )
            + credits
        )
    )
    session.commit()


