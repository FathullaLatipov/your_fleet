"""Database models.

Design notes:
- Listing trust levels are modeled as separate, non-interchangeable facts:
  1. imported listing      -> business has source_records (provenance)
  2. claimed business      -> approved BusinessClaim sets Business.owner_user_id
  3. identity-verified     -> Business.identity_verified_at set by an admin
  4. active partner        -> Business.partner_status == ACTIVE
  5. partner with offer    -> partner + an APPROVED, unexpired Offer (derived at query time)
- Commercial amounts are integer cents; never floats.
- Commission terms are snapshotted onto the booking when it is confirmed, so later
  changes to platform settings never rewrite history.
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON().with_variant(JSONB(), "postgresql")}


def pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def str_enum(e: type[enum.Enum]) -> Enum:
    # Stored as VARCHAR with a check constraint: simpler migrations than native PG enums.
    return Enum(e, native_enum=False, length=32, values_callable=lambda x: [m.value for m in x])


# ---------------------------------------------------------------- users

class UserRole(str, enum.Enum):
    DRIVER = "driver"
    PROVIDER = "provider"
    FLEET_MANAGER = "fleet_manager"
    ADMIN = "admin"
    SUPERADMIN = "superadmin"  # grants access to other users; superset of admin


class UserApprovalStatus(str, enum.Enum):
    PENDING = "pending"    # registered, waiting for a superadmin to grant access
    APPROVED = "approved"  # may log in (if active + email-verified)
    REJECTED = "rejected"  # denied; kept on file, cannot log in


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = pk()
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(32))
    # Carrier identity (fleet managers): shown in the console and used as the
    # default MC/carrier line on new trucks.
    carrier_name: Mapped[str | None] = mapped_column(String(255))
    mc_number: Mapped[str | None] = mapped_column(String(32))
    dot_number: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[UserRole] = mapped_column(str_enum(UserRole), default=UserRole.DRIVER)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Access gate: new sign-ups are PENDING and can't log in until a superadmin
    # approves. Defaults to APPROVED so every other code path (seeds, CLI,
    # internally-created users) keeps access; only /auth/register sets PENDING.
    approval_status: Mapped[UserApprovalStatus] = mapped_column(
        str_enum(UserApprovalStatus), default=UserApprovalStatus.APPROVED,
        server_default=UserApprovalStatus.APPROVED.value, index=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Email verification: set immediately when email sending isn't configured,
    # otherwise set once the 6-digit code is confirmed. Login requires it
    # whenever email sending is on.
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verify_code_hash: Mapped[str | None] = mapped_column(String(64))
    verify_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verify_attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Integration(Base):
    """A carrier's own API credential for a third-party provider (Samsara, …).

    Each company connects its own token, so sync runs per-tenant. The token is
    stored encrypted (app.services.crypto); only a last-4 preview is kept in
    clear for display. A carrier may connect SEVERAL accounts of one provider
    (e.g. two Samsara orgs) — one row each; their data merges into the fleet."""
    __tablename__ = "integrations"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(32))  # samsara | ringcentral | fuel
    label: Mapped[str | None] = mapped_column(String(64))  # e.g. "Samsara #2"
    token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_last4: Mapped[str | None] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16), default="disconnected")  # connected|error|disconnected
    last_error: Mapped[str | None] = mapped_column(Text)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_integration_owner_provider", "owner_user_id", "provider"),
    )


# ---------------------------------------------------------------- businesses

class BusinessCategory(str, enum.Enum):
    TRUCK_TRAILER = "truck_trailer"
    PICKUP_AUTO = "pickup_auto"
    TIRE = "tire"
    TOWING = "towing"
    MOBILE_MECHANIC = "mobile_mechanic"
    OTHER = "other"


class PartnerStatus(str, enum.Enum):
    NONE = "none"
    ACTIVE = "active"
    SUSPENDED = "suspended"


class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[uuid.UUID] = pk()
    name: Mapped[str] = mapped_column(String(255))
    normalized_name: Mapped[str] = mapped_column(String(255), index=True)
    category: Mapped[BusinessCategory] = mapped_column(
        str_enum(BusinessCategory), default=BusinessCategory.OTHER, index=True
    )
    address_raw: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(128), index=True)
    state: Mapped[str | None] = mapped_column(String(2), index=True)
    zip_code: Mapped[str | None] = mapped_column(String(10), index=True)
    phone: Mapped[str | None] = mapped_column(String(32))
    phone_normalized: Mapped[str | None] = mapped_column(String(16), index=True)
    website: Mapped[str | None] = mapped_column(String(512))
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    description: Mapped[str | None] = mapped_column(Text)
    # hours: {"mon": [["07:00","19:00"]], ...}; None = unknown (never shown as "open now")
    hours: Mapped[dict | None] = mapped_column()
    is_mobile_service: Mapped[bool | None] = mapped_column(Boolean)  # None = unknown
    accepts_emergency: Mapped[bool | None] = mapped_column(Boolean)  # None = unknown

    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    identity_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    partner_status: Mapped[PartnerStatus] = mapped_column(
        str_enum(PartnerStatus), default=PartnerStatus.NONE, index=True
    )
    partner_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    rating_avg: Mapped[float | None] = mapped_column(Float)
    rating_count: Mapped[int] = mapped_column(Integer, default=0)

    # Third-party (Google) rating data. Populated only from licensed sources
    # (Places API with attribution, or a dataset that includes them) — never
    # scraped or invented. Null means "not available", and the UI says so.
    google_rating: Mapped[float | None] = mapped_column(Float)
    google_rating_count: Mapped[int | None] = mapped_column(Integer)
    google_place_url: Mapped[str | None] = mapped_column(String(512))
    # Place IDs may be stored indefinitely per Google's policy; rating data is
    # refreshed via `cli enrich-google --stale-days N` runs.
    google_place_id: Mapped[str | None] = mapped_column(String(128))
    # Google's own business type, e.g. "Tire shop", "Towing service" (licensed
    # Places data, refreshed together with the rating).
    google_primary_type: Mapped[str | None] = mapped_column(String(64))
    # Places photo resource name (an identifier, not the image). The photo
    # itself is fetched from Google at request time — bytes are never stored,
    # per the Places photo policy.
    google_photo_name: Mapped[str | None] = mapped_column(String(512))
    google_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Listing page views — fuel for the "drivers are already looking at you" pitch.
    views_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Truck stops imported from partner location feeds (TA/Petro, STM Tires). They
    # show in the general finder and under the dedicated "Truck stops" facet.
    is_truck_stop: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, index=True
    )
    # Amenity keys offered at this location, e.g. ["truck_parking", "shower",
    # "scales", "atm", "restaurant", "roadside", "tire_change", "oil_change"].
    # Only amenities marked in the source feed are listed; None for ordinary shops.
    amenities: Mapped[list | None] = mapped_column(JSON)
    # OEM truck dealerships imported from the dealer groups' own location pages
    # (see app/data/oem_dealers.json). They show under the "OEM parts" facet.
    is_oem_dealer: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, index=True
    )
    # Makes carried at this location, e.g. ["Kenworth"] or ["Mack", "Volvo"].
    oem_brands: Mapped[list | None] = mapped_column(JSON)
    dealer_group: Mapped[str | None] = mapped_column(String(128))

    is_published: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    services: Mapped[list[BusinessService]] = relationship(back_populates="business")

    __table_args__ = (
        CheckConstraint("lat >= -90 AND lat <= 90", name="ck_business_lat"),
        CheckConstraint("lng >= -180 AND lng <= 180", name="ck_business_lng"),
        Index("ix_businesses_lat_lng", "lat", "lng"),
    )


class Service(Base):
    """Catalog of service types (diesel engine, tires, towing, reefer, ...)."""

    __tablename__ = "services"

    id: Mapped[uuid.UUID] = pk()
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))


class BusinessService(Base):
    __tablename__ = "business_services"

    id: Mapped[uuid.UUID] = pk()
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    service_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("services.id"), index=True)
    # Documented standard price, if the provider has published one. None = quote-based.
    standard_price_cents: Mapped[int | None] = mapped_column(Integer)
    price_note: Mapped[str | None] = mapped_column(String(255))

    business: Mapped[Business] = relationship(back_populates="services")
    service: Mapped[Service] = relationship()

    __table_args__ = (UniqueConstraint("business_id", "service_id", name="uq_business_service"),)


class BusinessPhoto(Base):
    """Photos uploaded by the verified owner (or admins). Stored on disk under
    MEDIA_DIR with generated names; originals' filenames are never trusted."""

    __tablename__ = "business_photos"

    id: Mapped[uuid.UUID] = pk()
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    filename: Mapped[str] = mapped_column(String(128), unique=True)
    caption: Mapped[str | None] = mapped_column(String(255))
    sort: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClaimStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class BusinessClaim(Base):
    __tablename__ = "business_claims"

    id: Mapped[uuid.UUID] = pk()
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[ClaimStatus] = mapped_column(str_enum(ClaimStatus), default=ClaimStatus.PENDING)
    evidence: Mapped[str | None] = mapped_column(Text)  # how the claimant proves ownership
    contact_phone: Mapped[str | None] = mapped_column(String(32))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    review_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- fleet / TMS

class VehicleStatus(str, enum.Enum):
    ACTIVE = "active"
    IN_REPAIR = "in_repair"
    INACTIVE = "inactive"
    SOLD = "sold"


class Vehicle(Base):
    """A carrier's truck. Odometer/location come from manual entry or Samsara."""

    __tablename__ = "vehicles"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    unit_number: Mapped[str] = mapped_column(String(32))
    name: Mapped[str | None] = mapped_column(String(128))
    vin: Mapped[str | None] = mapped_column(String(17), index=True)
    make: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(64))
    year: Mapped[int | None] = mapped_column(Integer)
    license_plate: Mapped[str | None] = mapped_column(String(32))
    state: Mapped[str | None] = mapped_column(String(32))          # registration state
    mc_number: Mapped[str | None] = mapped_column(String(64))      # carrier MC / authority
    operator_name: Mapped[str | None] = mapped_column(String(128)) # assigned driver
    ownership: Mapped[str | None] = mapped_column(String(32))      # Owner / Owner-operator / Leased
    owner_name: Mapped[str | None] = mapped_column(String(128))    # owner-operator / leasing company
    trailer_unit: Mapped[str | None] = mapped_column(String(32))   # attached trailer unit #
    dispatch_status: Mapped[str | None] = mapped_column(String(32))  # available / in_transit / parked
    tags: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    insurance_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inspection_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Purchase & depreciation inputs. Monthly/accumulated depreciation and net
    # book value are DERIVED (app.services.depreciation), never stored.
    purchase_price_cents: Mapped[int | None] = mapped_column(Integer)
    purchase_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    odometer_at_purchase: Mapped[float | None] = mapped_column(Float)
    salvage_value_cents: Mapped[int | None] = mapped_column(Integer)      # residual value
    useful_life_months: Mapped[int | None] = mapped_column(Integer)       # straight-line life
    depreciation_method: Mapped[str | None] = mapped_column(String(24))   # straight_line
    status: Mapped[VehicleStatus] = mapped_column(
        str_enum(VehicleStatus), default=VehicleStatus.ACTIVE
    )
    odometer_miles: Mapped[float | None] = mapped_column(Float)
    odometer_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    odometer_source: Mapped[str | None] = mapped_column(String(16))  # manual | samsara
    # Telematics readings from Samsara (null = not reported by the gateway).
    fuel_percent: Mapped[float | None] = mapped_column(Float)
    fuel_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    engine_hours: Mapped[float | None] = mapped_column(Float)
    engine_hours_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    samsara_vehicle_id: Mapped[str | None] = mapped_column(String(64), index=True)
    last_lat: Mapped[float | None] = mapped_column(Float)
    last_lng: Mapped[float | None] = mapped_column(Float)
    last_heading: Mapped[float | None] = mapped_column(Float)   # degrees, 0 = north
    last_speed_mph: Mapped[float | None] = mapped_column(Float)
    last_location_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("owner_user_id", "unit_number", name="uq_vehicle_unit"),
    )


class DriverAssignment(Base):
    """A driver's tenure on a truck, kept as a dated historical record so a
    truck's whole driver history is preserved. The open assignment (end_date
    is NULL) is the current driver; a new assignment closes the previous one."""

    __tablename__ = "driver_assignments"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vehicles.id", ondelete="CASCADE"), index=True)
    driver_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("fleet_drivers.id", ondelete="SET NULL"))
    driver_name: Mapped[str] = mapped_column(String(128))
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("ix_driver_assignment_vehicle_open", "vehicle_id", "end_date"),)


class OdometerReading(Base):
    """A dated odometer reading. The truck's current odometer is the latest
    reading; keeping each one preserves a mileage history over time."""

    __tablename__ = "odometer_readings"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vehicles.id", ondelete="CASCADE"), index=True)
    miles: Mapped[float] = mapped_column(Float)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # manual | samsara | import
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VehicleEngineFault(Base):
    """A J1939 engine fault code from Samsara (SPN/FMI). Active ones are
    upserted each sync; a fault missing from the latest reading is cleared.
    Keyed per vehicle by (spn, fmi, source address) so a flapping fault keeps
    one row with a running occurrence count."""

    __tablename__ = "vehicle_engine_faults"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    protocol: Mapped[str] = mapped_column(String(16), default="j1939")  # j1939 | obdii
    spn: Mapped[int | None] = mapped_column(Integer)
    fmi: Mapped[int | None] = mapped_column(Integer)
    tx_id: Mapped[int | None] = mapped_column(Integer)          # J1939 source address id
    source_name: Mapped[str | None] = mapped_column(String(128))  # e.g. "Body Controller"
    spn_description: Mapped[str | None] = mapped_column(String(255))
    fmi_description: Mapped[str | None] = mapped_column(String(255))
    occurrence_count: Mapped[int | None] = mapped_column(Integer)
    mil_status: Mapped[int | None] = mapped_column(Integer)     # malfunction indicator lamp
    check_engine_light: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("vehicle_id", "protocol", "spn", "fmi", "tx_id",
                         name="uq_engine_fault"),
    )


class MaintenanceSchedule(Base):
    """Recurring service plan (e.g. oil change every 15,000 mi or 6 months)."""

    __tablename__ = "maintenance_schedules"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    service_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("services.id"))
    interval_miles: Mapped[int | None] = mapped_column(Integer)
    interval_months: Mapped[int | None] = mapped_column(Integer)
    last_done_miles: Mapped[float | None] = mapped_column(Float)
    last_done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a due/overdue notification was sent; cleared when serviced.
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        CheckConstraint(
            "interval_miles IS NOT NULL OR interval_months IS NOT NULL",
            name="ck_schedule_has_interval",
        ),
    )


class ExpenseCategory(str, enum.Enum):
    REPAIR = "repair"
    PARTS = "parts"
    OIL_SERVICE = "oil_service"
    TIRES = "tires"
    FUEL = "fuel"
    TOLLS = "tolls"
    OTHER = "other"


class VehicleExpense(Base):
    """Monday.com-style per-truck cost ledger. Completed marketplace repairs
    are appended automatically; manual receipts can be added too."""

    __tablename__ = "vehicle_expenses"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    booking_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bookings.id"))
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    category: Mapped[ExpenseCategory] = mapped_column(
        str_enum(ExpenseCategory), default=ExpenseCategory.OTHER
    )
    # The work-order service type this cost came from (repair/pm/roadside/…),
    # when it was created by closing a work order. None for manual receipts,
    # which carry their type in `category` instead.
    service_type: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(255))
    amount_cents: Mapped[int] = mapped_column(Integer)
    odometer_miles: Mapped[float | None] = mapped_column(Float)
    incurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (CheckConstraint("amount_cents >= 0", name="ck_expense_amount"),)


class DefectStatus(str, enum.Enum):
    OPEN = "open"
    IN_REPAIR = "in_repair"
    RESOLVED = "resolved"


class InspectionDefect(Base):
    """PTI/DVIR defect: entered manually or pulled from Samsara DVIRs."""

    __tablename__ = "inspection_defects"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # manual | samsara_dvir | telegram_pti
    pti_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pre_trip_inspections.id", ondelete="SET NULL"), index=True)  # source inspection, if any
    samsara_defect_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    defect_type: Mapped[str] = mapped_column(String(64))  # tires, brakes, lights, engine, ...
    comment: Mapped[str | None] = mapped_column(Text)
    severity: Mapped[str | None] = mapped_column(String(16))  # minor | major
    status: Mapped[DefectStatus] = mapped_column(
        str_enum(DefectStatus), default=DefectStatus.OPEN, index=True
    )
    booking_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bookings.id"))
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TrailerStatus(str, enum.Enum):
    ACTIVE = "active"
    IN_REPAIR = "in_repair"
    INACTIVE = "inactive"


class Trailer(Base):
    """A carrier's trailer, optionally hooked to one of their trucks."""

    __tablename__ = "trailers"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    unit_number: Mapped[str] = mapped_column(String(32))
    trailer_type: Mapped[str | None] = mapped_column(String(32))  # dry_van/reefer/flatbed/...
    make: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(64))
    mc_number: Mapped[str | None] = mapped_column(String(64))
    dispatch_status: Mapped[str | None] = mapped_column(String(32))  # loaded / empty / in_transit ...
    fleet_status: Mapped[str | None] = mapped_column(String(64))     # free text from the TMS
    year: Mapped[int | None] = mapped_column(Integer)
    vin: Mapped[str | None] = mapped_column(String(17))
    license_plate: Mapped[str | None] = mapped_column(String(32))
    state: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[TrailerStatus] = mapped_column(
        str_enum(TrailerStatus), default=TrailerStatus.ACTIVE
    )
    assigned_vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"))
    inspection_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ownership: Mapped[str | None] = mapped_column(String(16))      # owned | leased
    lease_cents_monthly: Mapped[int | None] = mapped_column(Integer)
    tires_condition: Mapped[str | None] = mapped_column(String(32))  # good | fair | replace_soon
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("owner_user_id", "unit_number", name="uq_trailer_unit"),
    )


class VehicleDocument(Base):
    """Compliance paper tracked per truck: IRP registration, insurance
    certificate, DOT annual inspection, IFTA, Form 2290, title. The file
    itself is optional; expiry dates feed the deadlines board."""

    __tablename__ = "vehicle_documents"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    # registration | insurance | annual_inspection | ifta | hvut_2290 | title | other
    title: Mapped[str | None] = mapped_column(String(128))  # custom label for "other"
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    filename: Mapped[str | None] = mapped_column(String(64))
    original_name: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(64))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class VehicleLoan(Base):
    """Financing on a truck. The amortization schedule is derived, never
    stored: payment i is due i months after start_date, and a payment is
    'paid' when its due date has passed (until bank matching exists)."""

    __tablename__ = "vehicle_loans"

    id: Mapped[uuid.UUID] = pk()
    vehicle_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vehicles.id"), unique=True, index=True
    )
    lender: Mapped[str] = mapped_column(String(128))
    purchase_price_cents: Mapped[int | None] = mapped_column(Integer)
    down_payment_cents: Mapped[int | None] = mapped_column(Integer)
    principal_cents: Mapped[int] = mapped_column(Integer)  # financed amount
    apr: Mapped[float] = mapped_column(Float)              # e.g. 8.9 (%)
    term_months: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        CheckConstraint("principal_cents > 0", name="ck_loan_principal"),
        CheckConstraint("apr >= 0 AND apr <= 100", name="ck_loan_apr"),
        CheckConstraint("term_months >= 1 AND term_months <= 600", name="ck_loan_term"),
    )


class FleetDriver(Base):
    """Driver roster entry (people, not accounts)."""

    __tablename__ = "fleet_drivers"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(255))
    cdl_number: Mapped[str | None] = mapped_column(String(32))
    cdl_class: Mapped[str | None] = mapped_column(String(8))
    cdl_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    medical_card_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | inactive
    assigned_vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"))
    hired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DriverLinkCode(Base):
    """A short code a carrier generates so a driver can connect to the shared
    Telegram bot. The driver sends /start <code>; the bot then links their chat
    to this carrier. Reusable until it expires."""

    __tablename__ = "driver_link_codes"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id", ondelete="SET NULL"))
    driver_name: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Single-use: bound to the first chat that links with it. The same chat may
    # re-use it (re-tap of the deep link); any other chat is rejected.
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_by_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramLink(Base):
    """A driver's Telegram chat linked to a carrier, so the shared bot knows
    whose fleet a message belongs to. One row per Telegram chat."""

    __tablename__ = "telegram_links"

    id: Mapped[uuid.UUID] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id", ondelete="SET NULL"))
    driver_name: Mapped[str] = mapped_column(String(128))
    telegram_username: Mapped[str | None] = mapped_column(String(64))
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PtiToken(Base):
    """One-time, short-lived token that authorizes a PTI inspection opened from a
    tokenized link (`/tg/pti?t=...`). Needed because Telegram WebApp buttons don't
    open in group chats — there the bot replies with a plain link, and the page
    has no `initData`. Bound to carrier + chat so it can only write to its own
    fleet and the result can be posted back to the right chat."""

    __tablename__ = "pti_tokens"

    id: Mapped[uuid.UUID] = pk()
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    tg_user_id: Mapped[int | None] = mapped_column(BigInteger)  # who ran /pti (sender binding)
    driver_name: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PreTripInspection(Base):
    """A driver's pre-trip (PTI/DVIR) inspection submitted via the Telegram bot.
    Failed items are also written as InspectionDefect rows (source telegram_pti)
    so they surface on the truck and can open a work order."""

    __tablename__ = "pre_trip_inspections"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("vehicles.id", ondelete="SET NULL"), index=True)
    unit_number: Mapped[str | None] = mapped_column(String(32))
    driver_name: Mapped[str | None] = mapped_column(String(128))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    tg_user_id: Mapped[int | None] = mapped_column(BigInteger)  # submitter, for video sender binding
    inspection_type: Mapped[str] = mapped_column(String(8), default="pre")  # pre | post
    mode: Mapped[str] = mapped_column(String(8), default="photo")  # photo | video
    trailer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("trailers.id", ondelete="SET NULL"))
    trailer_unit: Mapped[str | None] = mapped_column(String(32))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    location_label: Mapped[str | None] = mapped_column(String(128))
    video_path: Mapped[str | None] = mapped_column(String(255))  # walk-around video (video mode)
    result: Mapped[str] = mapped_column(String(8))          # pass | fail
    defect_count: Mapped[int] = mapped_column(Integer, default=0)
    items: Mapped[dict] = mapped_column(JSON, default=dict)  # [{key,label,status,note,photos}]
    performed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TaskStatus(str, enum.Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class FleetTask(Base):
    """Lightweight operations task (schedule inspection, order a part, ...)."""

    __tablename__ = "fleet_tasks"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    details: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(8), default="medium")  # low|medium|high
    status: Mapped[TaskStatus] = mapped_column(
        str_enum(TaskStatus), default=TaskStatus.OPEN, index=True
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"))
    trailer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trailers.id"))
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CommLogEntry(Base):
    """Communication log: calls / emails / texts / notes about fleet matters."""

    __tablename__ = "comm_log_entries"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(8), default="note")  # call|email|text|note
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str | None] = mapped_column(Text)
    contact_name: Mapped[str | None] = mapped_column(String(128))
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"))
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id"))
    booking_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bookings.id"))
    happened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- work orders

class WorkOrderStatus(str, enum.Enum):
    OPEN = "open"
    LOOKING_FOR_SHOP = "looking_for_shop"
    QUOTE_RECEIVED = "quote_received"
    APPROVED = "approved"
    IN_PROGRESS = "in_progress"
    READY = "ready"
    CLOSED = "closed"


class WorkOrderServiceType(str, enum.Enum):
    REPAIR = "repair"
    PM = "pm"
    INSPECTION = "inspection"
    ROADSIDE = "roadside"
    TOWING = "towing"
    PARKING = "parking"
    TRUCK_WASH = "truck_wash"
    ORDER_PARTS = "order_parts"


class WorkOrderPriority(str, enum.Enum):
    NORMAL = "normal"
    URGENT = "urgent"


class WorkOrderPayMethod(str, enum.Enum):
    DRIVER_PAID = "driver_paid"
    EFS = "efs"
    COMCHEK = "comchek"
    ZELLE = "zelle"
    ACH = "ach"


class QuoteStatus(str, enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"


class WorkOrderCallStatus(str, enum.Enum):
    """Lifecycle of one AI call to one shop (driver AI shop-calling)."""
    QUEUED = "queued"
    DIALING = "dialing"
    ANSWERED = "answered"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    FAILED = "failed"
    COMPLETED = "completed"


class WorkOrder(Base):
    """Carrier-side repair work order.

    Flow: open -> looking_for_shop -> quote_received -> approved ->
    in_progress -> ready -> closed. Transitions are enforced in the API and
    recorded as WorkOrderEvent rows. Closing requires an uploaded invoice and
    flips the unit back to available.
    """

    __tablename__ = "work_orders"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    wo_number: Mapped[int] = mapped_column(Integer)  # per-owner sequence (1, 2, ...)
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"), index=True)
    trailer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trailers.id"))
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id"))
    service_type: Mapped[WorkOrderServiceType] = mapped_column(
        str_enum(WorkOrderServiceType), default=WorkOrderServiceType.REPAIR
    )
    priority: Mapped[WorkOrderPriority] = mapped_column(
        str_enum(WorkOrderPriority), default=WorkOrderPriority.NORMAL
    )
    call_type: Mapped[str | None] = mapped_column(String(16))  # scheduled | roadside
    status: Mapped[WorkOrderStatus] = mapped_column(
        str_enum(WorkOrderStatus), default=WorkOrderStatus.OPEN, index=True
    )
    description: Mapped[str] = mapped_column(Text)
    # Where the truck is (free text as entered) plus a geocoded point when we
    # could resolve it, so the shop search can center on the truck.
    location_text: Mapped[str | None] = mapped_column(String(255))
    location_lat: Mapped[float | None] = mapped_column(Float)
    location_lng: Mapped[float | None] = mapped_column(Float)
    # Gemini's structured read of the description (system, likely cause, urgency,
    # recommended service, questions for the shop). Advisory; feeds the future
    # AI call agent. None until the user runs "Analyze".
    ai_analysis: Mapped[dict | None] = mapped_column()
    # When the request came from a Telegram chat (the group/DM the driver used),
    # so booking confirmation + shop address can be posted back there.
    tg_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    # Phase 2 progressive shortlist: the Telegram message holding the AI-quote
    # shortlist, edited in place as quotes arrive one call at a time. None until
    # the first quote is posted.
    tg_quotes_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    # Assigned shop: a directory listing and/or a free-text name.
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    shop_name: Mapped[str | None] = mapped_column(String(255))
    shop_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Closing details.
    final_amount_cents: Mapped[int | None] = mapped_column(Integer)
    discount_cents: Mapped[int | None] = mapped_column(Integer)
    payment_method: Mapped[WorkOrderPayMethod | None] = mapped_column(str_enum(WorkOrderPayMethod))
    closing_notes: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("owner_user_id", "wo_number", name="uq_wo_number"),
        CheckConstraint(
            "vehicle_id IS NOT NULL OR trailer_id IS NOT NULL", name="ck_wo_has_unit"
        ),
    )


class WorkOrderQuote(Base):
    """A quote recorded for a work order (from a directory shop or free-text)."""

    __tablename__ = "work_order_quotes"

    id: Mapped[uuid.UUID] = pk()
    work_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_orders.id"), index=True)
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    shop_name: Mapped[str] = mapped_column(String(255))
    price_cents: Mapped[int | None] = mapped_column(Integer)
    eta: Mapped[str | None] = mapped_column(String(128))  # "2 days" / completion date
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[QuoteStatus] = mapped_column(
        str_enum(QuoteStatus), default=QuoteStatus.PENDING
    )
    # AI shop-calling extras: numeric ETA for ranking (keep the human `eta` too),
    # distance from the truck, the call that produced this quote, and the rank
    # the balanced scorer assigned (1 = best). All None for manual quotes.
    eta_minutes: Mapped[int | None] = mapped_column(Integer)
    distance_mi: Mapped[float | None] = mapped_column(Float)
    work_order_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("work_order_calls.id")
    )
    rank: Mapped[int | None] = mapped_column(Integer)
    # Phase 2: the fully itemized quote the AI collected on the call — part $,
    # delivery $/ETA, labor, diagnostic, tax, total, in-stock, earliest date,
    # warranty. `total_cents` is mirrored into `price_cents` so ranking is
    # unchanged; the full breakdown is kept for display. None for manual quotes.
    breakdown: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        CheckConstraint("price_cents IS NULL OR price_cents >= 0", name="ck_quote_price"),
        # One quote per AI call: prevents a duplicate/concurrent result callback
        # from inserting a second quote for the same WorkOrderCall. Manual quotes
        # (work_order_call_id IS NULL) are exempt via the partial predicate.
        Index("uq_quote_call", "work_order_call_id", unique=True,
              postgresql_where=text("work_order_call_id IS NOT NULL")),
    )


class WorkOrderCall(Base):
    """One AI call to one shop for a work order (driver AI shop-calling).

    Records the dial, the structured outcome Claude returned, and the cost.
    Personal data (phone, transcript) is stored but never written to logs."""

    __tablename__ = "work_order_calls"

    id: Mapped[uuid.UUID] = pk()
    work_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_orders.id"), index=True)
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    phone: Mapped[str | None] = mapped_column(String(32))
    engine: Mapped[str] = mapped_column(String(16))  # mock | ringcentral
    status: Mapped[WorkOrderCallStatus] = mapped_column(
        str_enum(WorkOrderCallStatus), default=WorkOrderCallStatus.QUEUED
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_s: Mapped[int | None] = mapped_column(Integer)
    transcript: Mapped[list | None] = mapped_column(JSON)  # list of {speaker, text}
    outcome: Mapped[dict | None] = mapped_column()  # {price_cents, eta_minutes, notes}
    llm_usd: Mapped[float | None] = mapped_column(Float)
    tts_chars: Mapped[int | None] = mapped_column(Integer)
    # Phase 2 (real calls): where the recorded audio is stored (None when the
    # shop objected and the partial recording was deleted, or for the mock
    # engine), the ElevenLabs voice id used, the call language, and the STT cost.
    recording_path: Mapped[str | None] = mapped_column(String(255))
    voice: Mapped[str | None] = mapped_column(String(64))
    language: Mapped[str | None] = mapped_column(String(8))
    stt_usd: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkOrderEvent(Base):
    """Status history and notes for a work order."""

    __tablename__ = "work_order_events"

    id: Mapped[uuid.UUID] = pk()
    work_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_orders.id"), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkOrderAttachment(Base):
    """File attached to a work order: request photos, the shop invoice,
    payment proof. Files live in the media dir under random names and are
    served only through the authorized endpoint."""

    __tablename__ = "work_order_attachments"

    id: Mapped[uuid.UUID] = pk()
    work_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # photo | invoice | payment_proof
    filename: Mapped[str] = mapped_column(String(64))
    original_name: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(64))
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- inventory

class InventoryItem(Base):
    """Fleet equipment on hand: tablets, ELDs, snow chains, toll transponders.

    One row is a quantity of one thing at one place — the warehouse, a truck
    or a driver. Moving part of a row splits it; moving onto an identical row
    at the destination merges into it.
    """

    __tablename__ = "inventory_items"

    id: Mapped[uuid.UUID] = pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    item_type: Mapped[str] = mapped_column(String(32), default="other")
    reference: Mapped[str | None] = mapped_column(String(128))
    mc_number: Mapped[str | None] = mapped_column(String(128))   # carrier / MC the item belongs to
    amount_cents: Mapped[int] = mapped_column(Integer)           # price per unit
    quantity: Mapped[int] = mapped_column(Integer)
    location_kind: Mapped[str] = mapped_column(String(16), default="warehouse")  # warehouse|vehicle|driver
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"), index=True)
    driver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("fleet_drivers.id"), index=True)
    note: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        CheckConstraint("amount_cents >= 0", name="ck_inventory_amount"),
        CheckConstraint("quantity >= 0", name="ck_inventory_quantity"),
        CheckConstraint(
            "(location_kind = 'warehouse' AND vehicle_id IS NULL AND driver_id IS NULL)"
            " OR (location_kind = 'vehicle' AND vehicle_id IS NOT NULL AND driver_id IS NULL)"
            " OR (location_kind = 'driver' AND driver_id IS NOT NULL AND vehicle_id IS NULL)",
            name="ck_inventory_location",
        ),
    )


class InventoryDocument(Base):
    """Receipt, contract or photo attached to an inventory item (auth-only download)."""

    __tablename__ = "inventory_documents"

    id: Mapped[uuid.UUID] = pk()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), index=True)
    filename: Mapped[str] = mapped_column(String(64))
    original_name: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(64))
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- import provenance

class ImportBatch(Base):
    __tablename__ = "import_batches"

    id: Mapped[uuid.UUID] = pk()
    source_file: Mapped[str] = mapped_column(String(512))
    file_sha256: Mapped[str] = mapped_column(String(64))
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    report: Mapped[dict | None] = mapped_column()


class SourceAction(str, enum.Enum):
    CREATED = "created"
    UPDATED = "updated"
    SKIPPED = "skipped"
    DUPLICATE = "duplicate"
    INVALID = "invalid"


class SourceRecord(Base):
    """One placemark from a source file, with its mapping to a canonical business."""

    __tablename__ = "source_records"

    id: Mapped[uuid.UUID] = pk()
    import_batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batches.id"), index=True)
    # Stable identity of the source content; makes re-imports idempotent.
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    raw: Mapped[dict] = mapped_column()
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"), index=True)
    action: Mapped[SourceAction] = mapped_column(str_enum(SourceAction))
    note: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DuplicateStatus(str, enum.Enum):
    PENDING = "pending"
    MERGED = "merged"
    DISMISSED = "dismissed"


class DuplicateCandidate(Base):
    """Probable duplicates flagged for human review — never auto-merged."""

    __tablename__ = "duplicate_candidates"

    id: Mapped[uuid.UUID] = pk()
    business_a_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    business_b_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    reason: Mapped[str] = mapped_column(String(255))
    status: Mapped[DuplicateStatus] = mapped_column(
        str_enum(DuplicateStatus), default=DuplicateStatus.PENDING
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("business_a_id", "business_b_id", name="uq_duplicate_pair"),
    )


# ---------------------------------------------------------------- offers

class OfferType(str, enum.Enum):
    FIXED_AMOUNT = "fixed_amount"       # marketplace price for a service
    PERCENTAGE = "percentage"           # % off the documented standard price
    NEGOTIATED_RATE = "negotiated_rate" # e.g. negotiated hourly labor rate
    QUOTE_BASED = "quote_based"         # discount applied to an individual quote


class OfferStatus(str, enum.Enum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    SUSPENDED = "suspended"
    EXPIRED = "expired"


class Offer(Base):
    __tablename__ = "offers"

    id: Mapped[uuid.UUID] = pk()
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    service_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("services.id"))
    title: Mapped[str] = mapped_column(String(255))
    offer_type: Mapped[OfferType] = mapped_column(str_enum(OfferType))
    # Standard price must be documented by the provider to show a "savings" figure.
    standard_price_cents: Mapped[int | None] = mapped_column(Integer)
    marketplace_price_cents: Mapped[int | None] = mapped_column(Integer)
    discount_percent: Mapped[float | None] = mapped_column(Float)
    conditions: Mapped[str | None] = mapped_column(Text)
    min_charge_cents: Mapped[int | None] = mapped_column(Integer)
    exclusions: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[OfferStatus] = mapped_column(
        str_enum(OfferStatus), default=OfferStatus.DRAFT, index=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        CheckConstraint(
            "discount_percent IS NULL OR (discount_percent > 0 AND discount_percent < 100)",
            name="ck_offer_discount_percent",
        ),
    )


class OfferEvent(Base):
    __tablename__ = "offer_events"

    id: Mapped[uuid.UUID] = pk()
    offer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("offers.id"), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    event: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- bookings

class BookingStatus(str, enum.Enum):
    REQUESTED = "requested"
    QUOTED = "quoted"
    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    DISPUTED = "disputed"


class BookingUrgency(str, enum.Enum):
    SCHEDULED = "scheduled"
    EMERGENCY = "emergency"


class CommissionModel(str, enum.Enum):
    COMMISSION = "commission"
    LEAD_FEE = "lead_fee"
    NONE = "none"


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[uuid.UUID] = pk()
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    driver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    offer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("offers.id"))
    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicles.id"), index=True)
    status: Mapped[BookingStatus] = mapped_column(
        str_enum(BookingStatus), default=BookingStatus.REQUESTED, index=True
    )
    urgency: Mapped[BookingUrgency] = mapped_column(
        str_enum(BookingUrgency), default=BookingUrgency.SCHEDULED
    )
    issue_description: Mapped[str] = mapped_column(Text)
    truck_info: Mapped[dict | None] = mapped_column()  # {make, model, year, vin, unit}
    location_text: Mapped[str | None] = mapped_column(String(512))
    location_lat: Mapped[float | None] = mapped_column(Float)
    location_lng: Mapped[float | None] = mapped_column(Float)
    # Driver consents to sharing their contact/location with THIS provider.
    share_contact_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    preferred_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    quoted_price_cents: Mapped[int | None] = mapped_column(Integer)
    quote_note: Mapped[str | None] = mapped_column(Text)
    final_price_cents: Mapped[int | None] = mapped_column(Integer)

    # Commercial terms snapshotted at confirmation; never recomputed from live settings.
    commission_model: Mapped[CommissionModel | None] = mapped_column(str_enum(CommissionModel))
    commission_percent: Mapped[float | None] = mapped_column(Float)
    commission_amount_cents: Mapped[int | None] = mapped_column(Integer)
    provider_payout_cents: Mapped[int | None] = mapped_column(Integer)

    # Optimistic-concurrency token: every state change must carry the current version.
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __mapper_args__ = {"version_id_col": version}


class BookingEvent(Base):
    __tablename__ = "booking_events"

    id: Mapped[uuid.UUID] = pk()
    booking_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bookings.id"), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- reviews

class ReviewStatus(str, enum.Enum):
    PUBLISHED = "published"
    REPORTED = "reported"
    REMOVED = "removed"


class Review(Base):
    __tablename__ = "reviews"

    id: Mapped[uuid.UUID] = pk()
    booking_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bookings.id"), unique=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    driver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    rating: Mapped[int] = mapped_column(Integer)
    text: Mapped[str | None] = mapped_column(Text)
    status: Mapped[ReviewStatus] = mapped_column(
        str_enum(ReviewStatus), default=ReviewStatus.PUBLISHED, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (CheckConstraint("rating >= 1 AND rating <= 5", name="ck_review_rating"),)


# ---------------------------------------------------------------- notifications / favorites / audit

class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column()
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FavoriteShop(Base):
    __tablename__ = "favorite_shops"

    id: Mapped[uuid.UUID] = pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("user_id", "business_id", name="uq_favorite"),)


class AuditLog(Base):
    """Audit trail for administrative and commercial actions."""

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = pk()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    data: Mapped[dict | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformSetting(Base):
    """Configurable platform settings (e.g. default commission terms)."""

    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
