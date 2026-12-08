"""Bounded downloads from operator-approved image hosts, never arbitrary URLs."""
from io import BytesIO
import os
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024


def validate_thumbnail_url(url: str) -> None:
    from production.source_ingest import validate_remote_url_safety
    try:
        parsed = urlsplit(url)
        allowed = {host.strip().lower() for host in os.getenv('VISIONFLOW_THUMBNAIL_ALLOWED_HOSTS', '').split(',') if host.strip()}
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.hostname.lower() not in allowed
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise ValueError('Thumbnail URL must use HTTPS on an operator-approved image host')
        validate_remote_url_safety(url)
    except ValueError as exc:
        raise ValueError('Thumbnail URL is not an approved public image source') from exc


def download_thumbnail(http_session, url: str, destination: Path) -> None:
    # Revalidate immediately before download; hosts are trusted configuration,
    # not tenant supplied. Deployment egress rules remain defense in depth.
    validate_thumbnail_url(url)
    with http_session.get(url, stream=True, allow_redirects=False, timeout=(5, 30)) as response:
        if response.status_code != 200:
            raise ValueError('Thumbnail download must return HTTP 200 without redirects')
        length = response.headers.get('Content-Length')
        if length and int(length) > MAX_THUMBNAIL_BYTES:
            raise ValueError('Thumbnail exceeds download size limit')
        data = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            data.extend(chunk)
            if len(data) > MAX_THUMBNAIL_BYTES:
                raise ValueError('Thumbnail exceeds download size limit')
    with Image.open(BytesIO(data)) as image:
        if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > 16_777_216:
            raise ValueError('Thumbnail must be a bounded JPEG, PNG or WebP image')
        image.verify()
    destination.write_bytes(data)
