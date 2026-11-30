from .models import EmailOutbox

VALID_TRANSITIONS = {
    EmailOutbox.STATUS_PENDING: {
        EmailOutbox.STATUS_PUBLISHED,
        EmailOutbox.STATUS_IN_FLIGHT,
        EmailOutbox.STATUS_RETRYING,
        EmailOutbox.STATUS_ACCEPTED,
        EmailOutbox.STATUS_FAILED,
        EmailOutbox.STATUS_DEAD_LETTERED,
    },
    EmailOutbox.STATUS_PUBLISHED: {
        EmailOutbox.STATUS_IN_FLIGHT,
        EmailOutbox.STATUS_RETRYING,
        EmailOutbox.STATUS_ACCEPTED,
        EmailOutbox.STATUS_FAILED,
        EmailOutbox.STATUS_DEAD_LETTERED,
    },
    EmailOutbox.STATUS_IN_FLIGHT: {
        EmailOutbox.STATUS_RETRYING,
        EmailOutbox.STATUS_ACCEPTED,
        EmailOutbox.STATUS_FAILED,
        EmailOutbox.STATUS_DEAD_LETTERED,
    },
    EmailOutbox.STATUS_RETRYING: {
        EmailOutbox.STATUS_IN_FLIGHT,
        EmailOutbox.STATUS_RETRYING,
        EmailOutbox.STATUS_ACCEPTED,
        EmailOutbox.STATUS_FAILED,
        EmailOutbox.STATUS_DEAD_LETTERED,
    },
    EmailOutbox.STATUS_ACCEPTED: {
        EmailOutbox.STATUS_DELIVERED,
        EmailOutbox.STATUS_BOUNCED,
    },
    EmailOutbox.STATUS_DELIVERED: {EmailOutbox.STATUS_BOUNCED},
    EmailOutbox.STATUS_FAILED: set(),
    EmailOutbox.STATUS_DEAD_LETTERED: set(),
    EmailOutbox.STATUS_BOUNCED: set(),
}


def can_transition(current_status: str, new_status: str) -> bool:
    return new_status in VALID_TRANSITIONS.get(current_status, set())
