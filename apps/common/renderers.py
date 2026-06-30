"""Wrap successful API responses in the standard ``{"data": ...}`` envelope (AGENTS.md §15).

Error responses (status >= 400) are already shaped as ``{"error": {...}}`` by the central
exception handler, so they pass through untouched.
"""

from rest_framework.renderers import JSONRenderer


class EnvelopeJSONRenderer(JSONRenderer):
    def render(self, data, accepted_media_type=None, renderer_context=None):
        response = (renderer_context or {}).get("response")
        if response is not None and response.status_code >= 400:
            payload = data  # already an {"error": {...}} envelope
        else:
            payload = {"data": data}
        return super().render(payload, accepted_media_type, renderer_context)
