# app/services/cloud_client.py
# FaceTrack hybrid split: office-api's HTTPS client for cloud-api (link-net).
# TLS: cloud-api's certificate is checked against settings.sync_ca_file and its host name.
# Auth: the shared service token in an Authorization header. The cloud never calls the office.
import ssl

import httpx

from app.core.config import settings

# Tests replace this with an httpx transport that reaches an in-process cloud app.
transport: httpx.BaseTransport | None = None


class CloudUnavailable(Exception):
    """The cloud could not be reached, or answered with a server error."""


class CloudRefused(Exception):
    def __init__(self, status: int, body):
        super().__init__(f"cloud refused the request ({status})")
        self.status, self.body = status, body


def _client() -> httpx.Client:
    kwargs = {"base_url": settings.cloud_api_url, "timeout": settings.sync_timeout_seconds,
              "headers": {"Authorization": f"Bearer {settings.sync_service_token}"}}
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["verify"] = ssl.create_default_context(cafile=str(settings.sync_ca_file))
    return httpx.Client(**kwargs)


def call(method: str, path: str, **kwargs):
    """Send one request to cloud-api. Returns the JSON body.
    Raises CloudUnavailable (network error, timeout, 5xx) or CloudRefused (4xx)."""
    try:
        with _client() as client:
            r = client.request(method, path, **kwargs)
    except httpx.HTTPError as e:
        raise CloudUnavailable(f"{type(e).__name__}: {e}") from e
    if r.status_code >= 500:
        raise CloudUnavailable(f"cloud error {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code >= 400:
        raise CloudRefused(r.status_code, body)
    return body
