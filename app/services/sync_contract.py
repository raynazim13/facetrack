# app/services/sync_contract.py
# FaceTrack hybrid split: the allow-list of fields that may cross between the office zone
# and the cloud zone (docs/HYBRID_DESIGN.md section 6). Both sides check every payload
# against these sets, so nothing else (for example a photo or an embedding) can cross.

# Office -> cloud events. Every event carries exactly these keys (values may be None).
EVENT_FIELDS = frozenset({"event_id", "employee_id", "timestamp", "direction", "entrance", "status",
                          "actor_admin_id"})
EVENT_DIRECTIONS = (None, "in", "out")
EVENT_STATUSES = ("checked_in", "checked_out", "spoof_detected", "kiosk_lockout",
                  "face_registered", "face_replaced", "face_deleted")

# Cloud -> office non-biometric admin commands, by type.
COMMAND_FIELDS = {
    "employee_upsert": frozenset({"command_id", "type", "employee_id", "full_name", "department", "role",
                                  "consent_status", "identity_checked", "deleted"}),
    "employee_deactivate": frozenset({"command_id", "type", "employee_id"}),
    "face_delete": frozenset({"command_id", "type", "employee_id", "consent_withdrawn"}),
    "manual_entry": frozenset({"command_id", "type", "employee_id", "date", "entrance", "clock_in",
                               "clock_out", "status"}),
}

# Office -> cloud admin requests.
CONSENT_FIELDS = frozenset({"employee_id", "consent_confirmed", "identity_checked", "actor_admin_id"})
AUTH_CHECK_FIELDS = frozenset({"token"})

# Words that must never appear as a key in anything crossing zones (defence in depth).
BIOMETRIC_WORDS = ("embedding", "photo", "image", "frame", "template", "face_data", "score")


class ContractError(ValueError):
    pass


def check_keys(payload: dict, allowed: frozenset, what: str) -> dict:
    """Raise ContractError unless the payload has exactly the allowed keys."""
    if not isinstance(payload, dict):
        raise ContractError(f"{what}: payload must be an object")
    keys = set(payload)
    if keys != allowed:
        extra, missing = sorted(keys - allowed), sorted(allowed - keys)
        raise ContractError(f"{what}: not on the allow-list (extra {extra}, missing {missing})")
    return payload


def check_event(event: dict) -> dict:
    check_keys(event, EVENT_FIELDS, "event")
    if event["status"] not in EVENT_STATUSES:
        raise ContractError(f"event: unknown status {event['status']!r}")
    if event["direction"] not in EVENT_DIRECTIONS:
        raise ContractError(f"event: unknown direction {event['direction']!r}")
    if not event["event_id"] or not event["timestamp"]:
        raise ContractError("event: event_id and timestamp are required")
    return event


def check_command(command: dict) -> dict:
    allowed = COMMAND_FIELDS.get(command.get("type") if isinstance(command, dict) else None)
    if allowed is None:
        raise ContractError(f"command: unknown type {command.get('type') if isinstance(command, dict) else None!r}")
    return check_keys(command, allowed, f"command {command['type']}")
