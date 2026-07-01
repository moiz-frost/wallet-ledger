from rest_framework.throttling import UserRateThrottle


class TransfersRateThrottle(UserRateThrottle):
    """Per-user rate limit on the money endpoints (rate from DEFAULT_THROTTLE_RATES['transfers'])."""

    scope = "transfers"
