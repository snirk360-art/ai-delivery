from enum import StrEnum


class Status(StrEnum):
    DRAFT = "DRAFT_PENDING_CONFIRM"
    PUBLISHED = "PUBLISHED_TO_GROUP"
    CLAIMED = "CLAIMED_PENDING_BUSINESS_ACK"
    EN_ROUTE = "EN_ROUTE_PICKUP"
    ARRIVED = "ARRIVED_PICKUP"
    IN_TRANSIT = "IN_TRANSIT_TO_DROP"
    DELIVERED = "DELIVERED"
    EXCEPTION = "EXCEPTION"
    UNCLAIMED = "UNCLAIMED"


BEFORE_PICKUP = (Status.CLAIMED, Status.EN_ROUTE, Status.ARRIVED)
OPEN = (Status.PUBLISHED, *BEFORE_PICKUP, Status.IN_TRANSIT)
VEHICLES = ("bike", "scooter", "car")

# Higher capacity vehicles
# may also take lower-tier jobs.
def eligible(registered, required):
    return VEHICLES.index(registered) >= VEHICLES.index(required)


class Rejected(Exception):
    """Stable reason code for server-side adapters."""
