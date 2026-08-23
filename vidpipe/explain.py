"""`vidpipe why <url>` - explain a refusal instead of just asserting one.

The DRM/paywall gate is deliberately not configurable, which makes a false
positive indistinguishable from a real protected stream unless the evidence is
visible. This module runs *only the detectors* - it never downloads media - and
reports every check with the literal evidence that produced the verdict, so a
user can tell "this really is Widevine" from "this got blocked by a footer".

This is the supported answer to "I think the gate is wrong": produce evidence,
then fix the detector. It is not a bypass - nothing here downloads or decrypts.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import drm
from .config import Config
from .http import HttpClient
from .levels.level2_generic import collect_candidates, extract_title
from .manifest import DASH, HLS, looks_like_manifest
from .ratelimit import RateLimiter


def _check(name: str, verdict: "drm.Verdict", note: str = "") -> Dict[str, Any]:
    return {
        "check": name,
        "verdict": verdict.kind,
        "blocks": bool(verdict.blocked),
        "system": verdict.system or "",
        "source": verdict.source or "",
        "evidence": [str(item)[:200] for item in (verdict.evidence or [])][:6],
        "note": note,
    }


def _explain_manifest(
    client: HttpClient, url: str, kind: str, cfg: Config, checks: List[Dict[str, Any]]
) -> None:
    """Manifest checks are the authoritative ones: real DRM always shows up here."""
    try:
        text = client.request(url, max_bytes=cfg.pipeline.max_html_bytes).text()
    except Exception as exc:  # noqa: BLE001
        checks.append({
            "check": f"{kind.upper()} manifest (authoritative)",
            "verdict": "unreadable", "blocks": False, "system": "", "source": url,
            "evidence": [], "note": f"could not fetch: {type(exc).__name__}: {exc}",
        })
        return
    if kind == HLS:
        checks.append(_check(
            "HLS manifest (authoritative)",
            drm.classify_hls(text, source=url),
            "Reads EXT-X-KEY / EXT-X-SESSION-KEY. AES-128 is transport encryption, "
            "not DRM; a DRM KEYFORMAT or system UUID is.",
        ))
    elif kind == DASH:
        checks.append(_check(
            "DASH manifest (authoritative)",
            drm.classify_dash(text, source=url),
            "Reads ContentProtection elements and DRM system IDs.",
        ))


def explain(url: str, cfg: Optional[Config] = None, max_candidates: int = 12) -> Dict[str, Any]:
    """Run every block-capable detector against `url` and report the evidence."""
    cfg = cfg or Config.load()
    client = HttpClient(cfg.network, limiter=RateLimiter(cfg.network))
    report: Dict[str, Any] = {
        "url": url, "checks": [], "candidates": [], "notes": [], "blocked": False,
    }
    checks: List[Dict[str, Any]] = report["checks"]

    direct = looks_like_manifest(url)
    if direct:
        report["notes"].append(f"URL is itself a {direct} target, so page checks are skipped.")
        if drm.is_license_url(url):
            report["notes"].append("This URL matches the licence-endpoint heuristic.")
        if direct in (HLS, DASH):
            _explain_manifest(client, url, direct, cfg, checks)
        report["blocked"] = any(check["blocks"] for check in checks)
        return report

    try:
        response = client.request(url, max_bytes=cfg.pipeline.max_html_bytes)
    except Exception as exc:  # noqa: BLE001
        report["notes"].append(f"could not fetch the page: {type(exc).__name__}: {exc}")
        return report

    page_html = response.text()
    report["http_status"] = response.status
    report["title"] = extract_title(page_html)

    checks.append(_check(
        "page HTML / EME",
        drm.classify_page(page_html, source=f"page {url}"),
        "Looks for requestMediaKeySystemAccess and key-system markers. Note that a "
        "bundled player library may probe EME for feature detection even on clear "
        "video - if this is the only BLOCK line, treat it as a suspected false positive.",
    ))
    checks.append(_check(
        "HTTP response / entitlement",
        drm.classify_response(response.status, page_html, source=f"page {url}"),
        "Only HTTP 401/402, or 403 plus a subscription marker, blocks. Paywall prose "
        "on a readable page is listed as evidence but deliberately ignored.",
    ))

    for candidate in collect_candidates(url, page_html)[:max_candidates]:
        is_licence = drm.is_license_url(candidate.url)
        report["candidates"].append({
            "url": candidate.url,
            "signal": candidate.signal,
            "kind": candidate.kind,
            "license_url": is_licence,
        })
        if is_licence:
            checks.append(_check(
                "candidate treated as a licence endpoint",
                drm.Verdict(kind=drm.DRM, source=candidate.url, evidence=[candidate.url]),
                "Level 3 and the extension bridge refuse a capture containing this URL.",
            ))

    first = next((item for item in report["candidates"] if item["kind"] in (HLS, DASH)), None)
    if first:
        _explain_manifest(client, first["url"], first["kind"], cfg, checks)
    elif not report["candidates"]:
        report["notes"].append(
            "No media signal in the page markup. That is NO_MEDIA_FOUND, not a refusal - "
            "the player probably builds URLs in JavaScript. Try the Chrome extension (Level 3)."
        )

    report["blocked"] = any(check["blocks"] for check in checks)
    return report


def render_text(report: Dict[str, Any]) -> str:
    lines: List[str] = [f"URL:    {report['url']}"]
    if report.get("title"):
        lines.append(f"Title:  {report['title']}")
    if report.get("http_status"):
        lines.append(f"HTTP:   {report['http_status']}")
    lines.append("")
    lines.append(f"Verdict: {'REFUSED' if report['blocked'] else 'ALLOWED'}")
    lines.append("")

    if report["checks"]:
        lines.append("Checks")
        for check in report["checks"]:
            mark = "BLOCK" if check["blocks"] else "ok"
            system = f" [{check['system']}]" if check["system"] else ""
            lines.append(f"  {mark:<5} {check['check']}: {check['verdict']}{system}")
            if check.get("note"):
                lines.append(f"        note: {check['note']}")
            for item in check["evidence"]:
                lines.append(f"        evidence: {item}")
        lines.append("")

    if report["candidates"]:
        lines.append("Media candidates")
        for candidate in report["candidates"]:
            flag = "   <-- treated as licence endpoint" if candidate["license_url"] else ""
            lines.append(f"  [{candidate['signal']}/{candidate['kind']}] {candidate['url']}{flag}")
        lines.append("")

    for note in report.get("notes", []):
        lines.append(f"! {note}")

    if report["blocked"]:
        lines.append("")
        lines.append("If no BLOCK line above names a real protection system (Widevine, PlayReady,")
        lines.append("FairPlay, cenc) or a real 401/402/403, this is a detector false positive.")
        lines.append("Report it with this output attached. The gate itself is not configurable:")
        lines.append("the fix is to narrow the detector, not to disable it.")
    return "\n".join(lines)
