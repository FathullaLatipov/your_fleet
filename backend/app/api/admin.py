"""Platform-administrator endpoints. All require the admin role."""
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import (
    AuditLog,
    Booking,
    BookingStatus,
    Business,
    BusinessClaim,
    ClaimStatus,
    DuplicateCandidate,
    DuplicateStatus,
    ImportBatch,
    Offer,
    OfferEvent,
    OfferStatus,
    PartnerStatus,
    PlatformSetting,
    Review,
    ReviewStatus,
    User,
    UserApprovalStatus,
    UserRole,
    utcnow,
)
from app.schemas import (
    BookingOut, ClaimOut, DuplicateCandidateOut, OfferOut, ReviewOut,
    SetActiveIn, SetRoleIn, UserAdminOut,
)
from app.security import require_roles
from app.services.notifications import notify

router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(require_roles(UserRole.ADMIN))],
)


def _admin(user: User = Depends(require_roles(UserRole.ADMIN))) -> User:
    return user


def _superadmin(user: User = Depends(require_roles(UserRole.SUPERADMIN))) -> User:
    return user


# ------------------------------------------------------------------ claims

@router.get("/claims", response_model=list[ClaimOut])
def pending_claims(db: Session = Depends(get_db)):
    return db.execute(
        select(BusinessClaim).where(BusinessClaim.status == ClaimStatus.PENDING)
        .order_by(BusinessClaim.created_at)
    ).scalars().all()


class ClaimDecision(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=2000)
    mark_identity_verified: bool = False


@router.post("/claims/{claim_id}/decide", response_model=ClaimOut)
def decide_claim(
    claim_id: uuid.UUID,
    body: ClaimDecision,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    claim = db.get(BusinessClaim, claim_id)
    if claim is None or claim.status != ClaimStatus.PENDING:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pending claim not found")
    business = db.get(Business, claim.business_id)
    if body.approve:
        if business.owner_user_id is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Business already has an owner")
        claim.status = ClaimStatus.APPROVED
        business.owner_user_id = claim.user_id
        if body.mark_identity_verified:
            business.identity_verified_at = utcnow()
    else:
        claim.status = ClaimStatus.REJECTED
    claim.reviewed_by = admin.id
    claim.review_note = body.note
    claim.reviewed_at = utcnow()
    db.add(AuditLog(actor_id=admin.id, action="claim.decide", entity_type="business_claim",
                    entity_id=str(claim.id), data={"approve": body.approve}))
    notify(db, claim.user_id, "claim.decided",
           f"Your claim was {'approved' if body.approve else 'rejected'}",
           f"Business: {business.name}", {"business_id": str(business.id)},
           email=True,
           email_cta=("Manage your shop", "/provider") if body.approve
           else ("See details", "/provider"))
    db.commit()
    return claim


# ------------------------------------------------------------------ partner status

class PartnerStatusIn(BaseModel):
    partner_status: PartnerStatus


@router.post("/businesses/{business_id}/partner-status")
def set_partner_status(
    business_id: uuid.UUID,
    body: PartnerStatusIn,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    business = db.get(Business, business_id)
    if business is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Business not found")
    business.partner_status = body.partner_status
    if body.partner_status == PartnerStatus.ACTIVE and business.partner_since is None:
        business.partner_since = utcnow()
    db.add(AuditLog(actor_id=admin.id, action="business.partner_status",
                    entity_type="business", entity_id=str(business.id),
                    data={"status": body.partner_status.value}))
    db.commit()
    return {"id": str(business.id), "partner_status": business.partner_status.value}


# ------------------------------------------------------------------ offers

@router.get("/offers/pending", response_model=list[OfferOut])
def pending_offers(db: Session = Depends(get_db)):
    return db.execute(
        select(Offer).where(Offer.status == OfferStatus.PENDING_APPROVAL)
        .order_by(Offer.created_at)
    ).scalars().all()


class OfferDecision(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=2000)


@router.post("/offers/{offer_id}/decide", response_model=OfferOut)
def decide_offer(
    offer_id: uuid.UUID,
    body: OfferDecision,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    offer = db.get(Offer, offer_id)
    if offer is None or offer.status != OfferStatus.PENDING_APPROVAL:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pending offer not found")
    offer.status = OfferStatus.APPROVED if body.approve else OfferStatus.SUSPENDED
    offer.approved_by = admin.id if body.approve else None
    db.add(OfferEvent(offer_id=offer.id, actor_id=admin.id,
                      event="approved" if body.approve else "rejected",
                      data={"note": body.note}))
    db.add(AuditLog(actor_id=admin.id, action="offer.decide", entity_type="offer",
                    entity_id=str(offer.id), data={"approve": body.approve}))
    db.commit()
    return offer


# ------------------------------------------------------------------ duplicates / imports

@router.get("/duplicates", response_model=list[DuplicateCandidateOut])
def duplicate_candidates(db: Session = Depends(get_db)):
    return db.execute(
        select(DuplicateCandidate)
        .where(DuplicateCandidate.status == DuplicateStatus.PENDING)
        .order_by(DuplicateCandidate.created_at).limit(200)
    ).scalars().all()


class DuplicateDecision(BaseModel):
    action: str = Field(pattern="^(dismiss|merge)$")


@router.post("/duplicates/{candidate_id}/decide", response_model=DuplicateCandidateOut)
def decide_duplicate(
    candidate_id: uuid.UUID,
    body: DuplicateDecision,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    cand = db.get(DuplicateCandidate, candidate_id)
    if cand is None or cand.status != DuplicateStatus.PENDING:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pending candidate not found")
    if body.action == "dismiss":
        cand.status = DuplicateStatus.DISMISSED
    else:
        # Conservative merge: keep A published, unpublish B. Source records stay
        # attached to B for provenance; nothing is deleted.
        cand.status = DuplicateStatus.MERGED
        b = db.get(Business, cand.business_b_id)
        b.is_published = False
    db.add(AuditLog(actor_id=admin.id, action=f"duplicate.{body.action}",
                    entity_type="duplicate_candidate", entity_id=str(cand.id)))
    db.commit()
    return cand


@router.get("/imports")
def import_batches(db: Session = Depends(get_db)):
    batches = db.execute(
        select(ImportBatch).order_by(ImportBatch.started_at.desc()).limit(50)
    ).scalars().all()
    return [
        {"id": str(b.id), "source_file": b.source_file, "dry_run": b.dry_run,
         "started_at": b.started_at, "finished_at": b.finished_at, "report": b.report}
        for b in batches
    ]


# ------------------------------------------------------------------ moderation / disputes

@router.get("/reviews/reported", response_model=list[ReviewOut])
def reported_reviews(db: Session = Depends(get_db)):
    return db.execute(
        select(Review).where(Review.status == ReviewStatus.REPORTED)
        .order_by(Review.created_at)
    ).scalars().all()


class ReviewModeration(BaseModel):
    action: str = Field(pattern="^(restore|remove)$")


@router.post("/reviews/{review_id}/moderate", response_model=ReviewOut)
def moderate_review(
    review_id: uuid.UUID,
    body: ReviewModeration,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    from app.api.reviews import recompute_rating

    review = db.get(Review, review_id)
    if review is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    review.status = ReviewStatus.PUBLISHED if body.action == "restore" else ReviewStatus.REMOVED
    recompute_rating(db, db.get(Business, review.business_id))
    db.add(AuditLog(actor_id=admin.id, action=f"review.{body.action}",
                    entity_type="review", entity_id=str(review.id)))
    db.commit()
    return review


@router.get("/bookings/disputed", response_model=list[BookingOut])
def disputed_bookings(db: Session = Depends(get_db)):
    return db.execute(
        select(Booking).where(Booking.status == BookingStatus.DISPUTED)
        .order_by(Booking.updated_at)
    ).scalars().all()


# ------------------------------------------------------------------ settings / stats

class CommissionSettingIn(BaseModel):
    model: str = Field(pattern="^(commission|lead_fee|none)$")
    percent: float = Field(ge=0, le=50)


@router.get("/settings/commission")
def get_commission(db: Session = Depends(get_db)):
    from app.services.bookings import get_commission_terms
    return get_commission_terms(db)


@router.put("/settings/commission")
def set_commission(
    body: CommissionSettingIn,
    admin: User = Depends(_admin),
    db: Session = Depends(get_db),
):
    setting = db.get(PlatformSetting, "commission")
    value = {"model": body.model, "percent": body.percent}
    if setting is None:
        db.add(PlatformSetting(key="commission", value=value))
    else:
        setting.value = value
    db.add(AuditLog(actor_id=admin.id, action="settings.commission",
                    entity_type="platform_setting", entity_id="commission", data=value))
    db.commit()
    return value


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    def count(q):
        return db.execute(q).scalar_one()

    return {
        "businesses": count(select(func.count(Business.id))),
        "published": count(select(func.count(Business.id)).where(Business.is_published)),
        "claimed": count(select(func.count(Business.id)).where(Business.owner_user_id.isnot(None))),
        "partners": count(select(func.count(Business.id))
                          .where(Business.partner_status == PartnerStatus.ACTIVE)),
        "pending_claims": count(select(func.count(BusinessClaim.id))
                                .where(BusinessClaim.status == ClaimStatus.PENDING)),
        "pending_offers": count(select(func.count(Offer.id))
                                .where(Offer.status == OfferStatus.PENDING_APPROVAL)),
        "pending_duplicates": count(select(func.count(DuplicateCandidate.id))
                                    .where(DuplicateCandidate.status == DuplicateStatus.PENDING)),
        "bookings_total": count(select(func.count(Booking.id))),
        "bookings_disputed": count(select(func.count(Booking.id))
                                   .where(Booking.status == BookingStatus.DISPUTED)),
        "users": count(select(func.count(User.id))),
    }


# ----------------------------------------------- superadmin: user access
#
# These manage who can log in. They're gated to SUPERADMIN specifically (the
# router-level gate only requires ADMIN, which superadmin passes as a superset,
# but a plain admin must not reach these), via the _superadmin dependency.

@router.get("/users", response_model=list[UserAdminOut])
def list_users(
    _: User = Depends(_superadmin),
    db: Session = Depends(get_db),
    status: UserApprovalStatus | None = Query(default=None),
    role: UserRole | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
    suspended: bool | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
):
    stmt = select(User)
    if status is not None:
        stmt = stmt.where(User.approval_status == status)
    if role is not None:
        stmt = stmt.where(User.role == role)
    if suspended is not None:
        stmt = stmt.where(User.is_active.is_(not suspended))
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(
            func.lower(User.email).like(like),
            func.lower(User.full_name).like(like),
            func.lower(func.coalesce(User.carrier_name, "")).like(like),
        ))
    stmt = stmt.order_by(User.created_at.desc()).limit(limit)
    return [UserAdminOut.from_user(u) for u in db.execute(stmt).scalars().all()]


@router.get("/users/pending-count")
def pending_users_count(_: User = Depends(_superadmin), db: Session = Depends(get_db)):
    n = db.execute(
        select(func.count(User.id))
        .where(User.approval_status == UserApprovalStatus.PENDING)
    ).scalar_one()
    return {"pending": n}


def _get_user(db: Session, user_id: uuid.UUID) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user


@router.post("/users/{user_id}/approve", response_model=UserAdminOut)
def approve_user(
    user_id: uuid.UUID,
    admin: User = Depends(_superadmin),
    db: Session = Depends(get_db),
):
    user = _get_user(db, user_id)
    user.approval_status = UserApprovalStatus.APPROVED
    user.approved_at = utcnow()
    user.approved_by = admin.id
    db.add(AuditLog(actor_id=admin.id, action="user.approve", entity_type="user",
                    entity_id=str(user.id)))
    db.commit()
    db.refresh(user)
    return UserAdminOut.from_user(user)


@router.post("/users/{user_id}/reject", response_model=UserAdminOut)
def reject_user(
    user_id: uuid.UUID,
    admin: User = Depends(_superadmin),
    db: Session = Depends(get_db),
):
    user = _get_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't reject your own account")
    user.approval_status = UserApprovalStatus.REJECTED
    user.approved_at = utcnow()
    user.approved_by = admin.id
    db.add(AuditLog(actor_id=admin.id, action="user.reject", entity_type="user",
                    entity_id=str(user.id)))
    db.commit()
    db.refresh(user)
    return UserAdminOut.from_user(user)


@router.post("/users/{user_id}/active", response_model=UserAdminOut)
def set_user_active(
    user_id: uuid.UUID,
    body: SetActiveIn,
    admin: User = Depends(_superadmin),
    db: Session = Depends(get_db),
):
    user = _get_user(db, user_id)
    if user.id == admin.id and not body.active:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't suspend your own account")
    user.is_active = body.active
    db.add(AuditLog(actor_id=admin.id,
                    action="user.restore" if body.active else "user.suspend",
                    entity_type="user", entity_id=str(user.id)))
    db.commit()
    db.refresh(user)
    return UserAdminOut.from_user(user)


@router.post("/users/{user_id}/role", response_model=UserAdminOut)
def set_user_role(
    user_id: uuid.UUID,
    body: SetRoleIn,
    admin: User = Depends(_superadmin),
    db: Session = Depends(get_db),
):
    user = _get_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't change your own role")
    # Don't strip away the last superadmin.
    if user.role is UserRole.SUPERADMIN and body.role is not UserRole.SUPERADMIN:
        others = db.execute(
            select(func.count(User.id))
            .where(User.role == UserRole.SUPERADMIN, User.id != user.id)
        ).scalar_one()
        if others == 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "This is the last superadmin - promote someone else first")
    user.role = body.role
    db.add(AuditLog(actor_id=admin.id, action="user.role", entity_type="user",
                    entity_id=str(user.id), data={"role": body.role.value}))
    db.commit()
    db.refresh(user)
    return UserAdminOut.from_user(user)
