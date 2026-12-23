"""Logging configuration: level from LOG_LEVEL (default INFO) and truncated
client addresses in uvicorn's access log."""

import ipaddress
import logging
import os

ACCESS_LOGGER = "uvicorn.access"


def anonymize_ip(value: str) -> str:
    """Truncate a client address: IPv4 keeps /24, IPv6 keeps /48.

    Accepts the "host:port" form uvicorn logs (IPv6 unbracketed) and never
    raises: anything that is not an IP becomes "-", since a forged
    X-Forwarded-For can put arbitrary text there.
    """
    if not isinstance(value, str) or not value:
        return "-"
    host = value
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host = value.rsplit(":", 1)[0] if ":" in value else value
        host = host.strip("[]")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return "-"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    prefix = 24 if isinstance(ip, ipaddress.IPv4Address) else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False).network_address)


class IpAnonymizingFilter(logging.Filter):
    """Rewrites the client address of uvicorn access records.

    uvicorn logs `'%s - "%s %s HTTP/%s" %d'` with the client address as the
    first argument (see uvicorn/protocols/http/*_impl.py)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and args:
                record.args = (anonymize_ip(args[0]),) + args[1:]
        except Exception:  # noqa: BLE001 - a log filter must never break a request
            args = record.args if isinstance(record.args, tuple) else ()
            record.args = ("-",) + tuple(args[1:])
        return True


def configure_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level)
    logging.getLogger().setLevel(level)
    # Their INFO/DEBUG lines carry URLs and headers: a push token, a credential.
    for noisy in ("httpx", "httpcore", "h2", "hpack"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
    access = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, IpAnonymizingFilter) for f in access.filters):
        access.addFilter(IpAnonymizingFilter())
