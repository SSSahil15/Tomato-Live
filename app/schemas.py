from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LatLng(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)


# --- Auth ---

class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    # Public registration NEVER accepts 'admin'. Use scripts/bootstrap_admin.py instead.
    role: Literal["customer", "restaurant", "rider"] = "customer"
    # Optional fields for restaurant/rider onboarding
    restaurant_name: str | None = Field(default=None, max_length=255)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    rider_capacity: int = Field(default=2, ge=1, le=20)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v:
            raise ValueError("Invalid email address")
        return v


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: str
    rider_id: str | None = None
    restaurant_id: str | None = None


class MeResponse(BaseModel):
    id: str
    email: str
    name: str
    role: str
    rider_id: str | None = None
    restaurant_id: str | None = None


# --- Orders ---

class OrderItemInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    quantity: int = Field(..., ge=1, le=100)
    unit_price: Decimal = Field(..., ge=Decimal("0"))

    @field_validator("unit_price")
    @classmethod
    def ensure_finite_price(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("unit_price must be a finite decimal number")
        return v


class CreateOrderRequest(BaseModel):
    restaurant_id: str = Field(..., min_length=1, max_length=64)
    items: list[OrderItemInput] = Field(..., min_length=1)
    delivery_lat: float = Field(..., ge=-90.0, le=90.0)
    delivery_lng: float = Field(..., ge=-180.0, le=180.0)
    delivery_address: str | None = Field(default=None, max_length=500)
    currency: str = Field(default="INR", min_length=3, max_length=8)
    notes: str | None = Field(default=None, max_length=1000)
    simulation_run_id: str | None = Field(default=None, max_length=64)


class OrderStatusUpdateRequest(BaseModel):
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
    reason: str | None = Field(default=None, max_length=500)


class RiderLocationSnapshot(BaseModel):
    rider_id: str
    lat: float
    lng: float
    last_seen_at: str | None = None
    is_stale: bool = False
    location_source: Literal["live", "last_known"] = "live"


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    restaurant_id: str
    assigned_rider_id: str | None = None
    status: str
    payment_status: str
    total: float
    currency: str
    items: list[dict[str, Any]]
    delivery_address: str | None = None
    delivery_lat: float
    delivery_lng: float
    restaurant_lat: float
    restaurant_lng: float
    eta_seconds: int | None = None
    rider_location: RiderLocationSnapshot | None = None
    dispatch_attempts: int = 0
    batch_id: str | None = None
    batch_sequence: int | None = None
    batch_route_stops: list[dict[str, Any]] | None = None
    simulation_run_id: str | None = None
    created_at: datetime
    updated_at: datetime
    paid_at: datetime | None = None
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    assigned_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None


# --- Riders & Offers ---

class RiderLocationUpdateRequest(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    speed_mps: float | None = Field(default=None, ge=0.0, le=100.0)
    recorded_at: datetime | None = Field(default=None)
    version: int | None = Field(default=None, ge=1)


class RiderLocationUpdateResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    is_online: bool
    last_seen_at: str
    active_orders_notified: int
    ignored_out_of_order: bool = False


class OfferItem(BaseModel):
    offer_id: str
    order_id: str
    status: str
    batch_id: str | None = None
    batch_route_stops: list[dict[str, Any]] | None = None
    distance_km: float | None = None
    expires_at: datetime


class RiderOffersResponse(BaseModel):
    offers: list[OfferItem]


class AcceptOfferResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    batch_id: str | None = None
    batched_order_ids: list[str] | None = None
    rider_active_load: int
    rider_capacity: int


# --- Payments ---

class PaymentWebhookData(BaseModel):
    order_id: str
    amount: Decimal | None = Field(default=None)

    @field_validator("amount")
    @classmethod
    def ensure_finite_amount(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not v.is_finite():
            raise ValueError("Payment amount must be a finite decimal number")
        return v


class PaymentWebhookPayload(BaseModel):
    id: str = Field(..., min_length=1, max_length=255)
    type: str = Field(..., min_length=1, max_length=64)
    data: PaymentWebhookData


class PaymentWebhookResponse(BaseModel):
    status: str
    event_id: str
    order_id: str
    payment_status: str
    duplicate: bool = False


# --- Support AI ---

class SupportHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=1000)


class SupportAskRequest(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=64)
    question: str = Field(..., min_length=1, max_length=1000)
    history: list[SupportHistoryMessage] = Field(default_factory=list, max_length=12)


class SupportToolCall(BaseModel):
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]


class DelayClassification(BaseModel):
    is_delayed: bool
    primary_reason: str
    reasons: list[str]
    severity: Literal["none", "low", "medium", "high"]
    elapsed_seconds: int
    details: dict[str, Any] = Field(default_factory=dict)


class SupportAskResponse(BaseModel):
    order_id: str
    question: str
    answer: str
    grounded: bool = True
    provider: str = "deterministic"
    model: str | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None
    delay_classification: DelayClassification
    tool_calls: list[SupportToolCall]


# --- Eval Hooks ---

class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=100)
    customers: int = Field(default=0, ge=0, le=500)
    near: LatLng
    rider_capacity: int = Field(default=2, ge=1, le=20)


class EvalRiderOut(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActorOut(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderOut]
    restaurants: list[EvalActorOut]
    customers: list[EvalActorOut]
