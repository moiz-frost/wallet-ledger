"""Wrap successful responses in {"data": ...}; errors are already {"error": ...} and pass through."""

from rest_framework.renderers import JSONRenderer


class EnvelopeJSONRenderer(JSONRenderer):
    def render(self, data, accepted_media_type=None, renderer_context=None):
        response = (renderer_context or {}).get("response")
        if response is not None and response.status_code >= 400:
            payload = data  # already an {"error": {...}} envelope
        else:
            payload = {"data": data}
        return super().render(payload, accepted_media_type, renderer_context)
