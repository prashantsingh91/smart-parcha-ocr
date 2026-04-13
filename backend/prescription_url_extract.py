"""
HTTP prescription image URL → OCR (phase 1) → hospital name + tests.
Used by POST /ocr/prescription/extract-from-url.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import socket
from contextlib import suppress
from typing import Any, Callable, TypedDict
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, HttpUrl

from ingest import normalize_frame_to_base64_pdf
from ocr import extract_prescription_phase1

logger = logging.getLogger(__name__)

MAX_IMAGE_URL_BYTES = 15 * 1024 * 1024


class ImageUrlExtractRequest(BaseModel):
    image_url: HttpUrl


class PrescriptionUrlExtractResponse(TypedDict, total=False):
    success: bool
    message: str
    hospital_name: str
    tests: list[str]


def assert_jpg_png_or_pdf(raw: bytes) -> None:
    """JPG/JPEG, PNG, or PDF only (multi-page PDF uses first page downstream)."""
    if len(raw) < 12:
        raise ValueError("file_empty_or_too_short")
    if raw[:4] == b"%PDF":
        return
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return
    if raw[:3] == b"\xff\xd8\xff":
        return
    raise ValueError("unsupported_file_type: expected JPG, PNG, or PDF")


def assert_fetchable_public_url(url: str) -> None:
    """http(s) only; block loopback/private/resolved IPs (basic SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("url_must_be_http_or_https")
    host = parsed.hostname
    if not host:
        raise ValueError("url_missing_host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError(f"cannot_resolve_host: {e}") from e
    for item in infos:
        ip_str = item[4][0]
        with suppress(ValueError):
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ValueError("url_host_not_allowed")


def hospital_from_extraction(extraction: dict[str, Any]) -> str:
    """Map phase-1 output to a single hospital/facility string for the API."""
    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else {}
    presc = visitpad.get("prescription") if isinstance(visitpad.get("prescription"), dict) else {}

    for k in ("hospitalName", "hospital_name"):
        h = (presc.get(k) or "").strip()
        if h:
            return h

    care = presc.get("carePlan") if isinstance(presc.get("carePlan"), dict) else {}
    refer_to = (care.get("referTo") or "").strip()
    if refer_to:
        return refer_to

    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else {}
    # Canonical consultation field from CONSULTATION_FIELDS / AI_JSON_SHAPE
    for k in ("refer_to_hospital", "hospital_name"):
        h = (ai.get(k) or "").strip()
        if h:
            return h

    return ""


def tests_from_extraction(extraction: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else {}
    presc = visitpad.get("prescription") if isinstance(visitpad.get("prescription"), dict) else {}
    rows = presc.get("testsRequired")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            t = (row.get("test") or row.get("name") or "").strip()
            if t and t not in seen:
                seen.add(t)
                ordered.append(t)
    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else {}
    raw = (ai.get("tests_required") or "").strip()
    if raw:
        for part in raw.split(","):
            p = part.strip()
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
    return ordered


async def fetch_url_bytes(url: str) -> bytes:
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_IMAGE_URL_BYTES:
                    raise ValueError("image_too_large")
                chunks.append(chunk)
            return b"".join(chunks)


def failure_response(message: str) -> PrescriptionUrlExtractResponse:
    return {
        "success": False,
        "message": message,
        "hospital_name": "",
        "tests": [],
    }


def success_response(extraction: dict[str, Any]) -> PrescriptionUrlExtractResponse:
    return {
        "success": True,
        "hospital_name": hospital_from_extraction(extraction),
        "tests": tests_from_extraction(extraction),
    }


async def run_phase1_with_lock(
    base64_pdf: str,
    get_ocr_lock: Callable[[], asyncio.Lock],
) -> dict[str, Any]:
    async with get_ocr_lock():
        return await asyncio.to_thread(extract_prescription_phase1, base64_pdf)


async def extract_prescription_from_image_url(
    url: str,
    *,
    get_ocr_lock: Callable[[], asyncio.Lock],
) -> PrescriptionUrlExtractResponse:
    """
    Download a prescription file from a public URL (JPG, PNG, or PDF), run OCR once,
    and return hospital name and lab tests. Multi-page PDFs use page 1 only.
    """
    try:
        await asyncio.to_thread(assert_fetchable_public_url, url)
    except ValueError as e:
        return failure_response(str(e))
    try:
        raw = await fetch_url_bytes(url)
    except httpx.HTTPStatusError as e:
        return failure_response(f"fetch_failed_http_{e.response.status_code}")
    except (httpx.RequestError, ValueError) as e:
        return failure_response(str(e))
    try:
        await asyncio.to_thread(assert_jpg_png_or_pdf, raw)
    except ValueError as e:
        return failure_response(str(e))
    b64 = base64.b64encode(raw).decode("ascii")
    try:
        base64_pdf = await asyncio.to_thread(normalize_frame_to_base64_pdf, b64)
    except Exception as e:
        return failure_response(f"invalid_image: {e}")
    try:
        extraction = await run_phase1_with_lock(base64_pdf, get_ocr_lock)
    except Exception as e:
        logger.exception("extract_prescription_from_url OCR failed")
        return failure_response(str(e))
    return success_response(extraction)
