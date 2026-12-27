import enum
from dataclasses import dataclass

from app.errors import AppError


class UserRole(str, enum.Enum):
    CUSTOMER = "customer"
    RESTAURANT = "restaurant"
    RIDER = "rider"
    ADMIN = "admin"


class OrderStatus(str, enum.Enum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class PaymentStatus(str, enum.Enum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class OfferStatus(str, enum.Enum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"


@dataclass(frozen=True)
class TransitionRule:
    allowed_roles: frozenset[str]
    requires_payment: bool = False
    requires_assigned_rider: bool = False


# Explicit order state machine transitions and role rules:
# - PLACED -> ACCEPTED: restaurant/admin only, payment MUST be SUCCEEDED
# - ACCEPTED -> READY: restaurant/admin only (enqueues dispatch job)
# - READY -> PICKED_UP: assigned rider/admin only
# - PICKED_UP -> DELIVERED: assigned rider/admin only (releases rider capacity)
# - PLACED -> CANCELLED: customer (own order), restaurant (own order), or admin
# - ACCEPTED -> CANCELLED: restaurant (own order) or admin
# - READY -> CANCELLED: restaurant (own order) or admin (expires pending offers & frees rider)
# - PICKED_UP / DELIVERED / CANCELLED: terminal for cancellation
TRANSITIONS: dict[tuple[str, str], TransitionRule] = {
    (OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT.value, UserRole.ADMIN.value}),
        requires_payment=True,
    ),
    (OrderStatus.ACCEPTED.value, OrderStatus.READY.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT.value, UserRole.ADMIN.value}),
    ),
    (OrderStatus.READY.value, OrderStatus.PICKED_UP.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RIDER.value, UserRole.ADMIN.value}),
        requires_assigned_rider=True,
    ),
    (OrderStatus.PICKED_UP.value, OrderStatus.DELIVERED.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RIDER.value, UserRole.ADMIN.value}),
        requires_assigned_rider=True,
    ),
    (OrderStatus.PLACED.value, OrderStatus.CANCELLED.value): TransitionRule(
        allowed_roles=frozenset({UserRole.CUSTOMER.value, UserRole.RESTAURANT.value, UserRole.ADMIN.value}),
    ),
    (OrderStatus.ACCEPTED.value, OrderStatus.CANCELLED.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT.value, UserRole.ADMIN.value}),
    ),
    (OrderStatus.READY.value, OrderStatus.CANCELLED.value): TransitionRule(
        allowed_roles=frozenset({UserRole.RESTAURANT.value, UserRole.ADMIN.value}),
    ),
}


def validate_transition(
    current_status: str,
    target_status: str,
    actor_role: str,
    payment_status: str,
    actor_id: str,
    assigned_rider_id: str | None,
) -> None:
    if current_status == target_status:
        raise AppError(
            status_code=409,
            code="INVALID_TRANSITION",
            message=f"Order is already in status {current_status}",
            details={"from": current_status, "to": target_status},
        )

    rule = TRANSITIONS.get((current_status, target_status))
    if rule is None:
        raise AppError(
            status_code=409,
            code="INVALID_TRANSITION",
            message=f"Illegal transition from {current_status} to {target_status}",
            details={"from": current_status, "to": target_status},
        )

    if actor_role not in rule.allowed_roles:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message=f"Role '{actor_role}' is not allowed to transition order from {current_status} to {target_status}",
            details={"from": current_status, "to": target_status, "role": actor_role},
        )

    if rule.requires_payment and payment_status != PaymentStatus.SUCCEEDED.value:
        raise AppError(
            status_code=409,
            code="PAYMENT_REQUIRED",
            message="Order cannot be accepted before payment succeeds",
            details={"payment_status": payment_status},
        )

    if rule.requires_assigned_rider and actor_role == UserRole.RIDER.value:
        if assigned_rider_id is None or assigned_rider_id != actor_id:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Only the assigned rider can perform this transition",
            )
