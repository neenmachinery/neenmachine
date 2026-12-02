"""The isolated pages origin and its response policy."""

import re

PAGES_DISPATCH = "X-NM-Pages"
_HOST_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_PAGES_ORIGIN = re.compile(rf"https://({_HOST_LABEL}(?:\.{_HOST_LABEL})*):10000")
_CDNS = "https://cdn.jsdelivr.net https://unpkg.com https://cdnjs.cloudflare.com https://esm.sh"


def pages_origins(value: str) -> tuple[str, str]:
    match = _PAGES_ORIGIN.fullmatch(value)
    if match is None or len(match[1]) > 253:
        raise ValueError("NM_PAGES_ORIGIN must be an exact https://host:10000 origin")
    app = f"https://{match[1].lower()}"
    return f"{app}:10000", app


def isolation_headers(pages: str, app: str) -> dict[str, str]:
    # Opaque sandbox documents need the exact origin, not CSP 'self'.
    return {
        "Content-Security-Policy": "; ".join(
            (
                "sandbox allow-scripts",
                "default-src 'none'",
                f"script-src 'unsafe-inline' 'wasm-unsafe-eval' {pages} {_CDNS}",
                f"style-src 'unsafe-inline' {pages} {_CDNS}",
                f"img-src {pages} data: blob:",
                f"font-src {pages} data:",
                f"media-src {pages} blob:",
                f"connect-src {pages}",
                f"worker-src {pages} blob:",
                "object-src 'none'",
                "base-uri 'none'",
                "form-action 'none'",
                "frame-src 'none'",
                f"frame-ancestors {app}",
            )
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Permissions-Policy": ", ".join(
            f"{name}=()"
            for name in [
                "camera",
                "microphone",
                "geolocation",
                "display-capture",
                "usb",
                "serial",
                "bluetooth",
                "payment",
                "accelerometer",
                "gyroscope",
                "magnetometer",
            ]
        ),
    }
