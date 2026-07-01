from apps.common.observability import new_correlation_id, set_correlation_id

CORRELATION_HEADER = "X-Request-ID"


class CorrelationIdMiddleware:
    """Bind a per-request correlation id (from the client header or freshly minted) and echo it back."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        cid = request.headers.get(CORRELATION_HEADER) or new_correlation_id()
        set_correlation_id(cid)
        response = self.get_response(request)
        response[CORRELATION_HEADER] = cid
        return response
