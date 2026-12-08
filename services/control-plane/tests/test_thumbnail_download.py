import socket
import sys
from pathlib import Path
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.infrastructure import thumbnail_download as download


@pytest.fixture(autouse=True)
def trusted_host(monkeypatch):
    monkeypatch.setenv('VISIONFLOW_THUMBNAIL_ALLOWED_HOSTS', 'images.example.test')
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))])


@pytest.mark.parametrize('url', [
    'http://images.example.test/image.jpg', 'https://evil.example/image.jpg',
    'https://images.example.test.evil.example/image.jpg', 'https://user@images.example.test/image.jpg',
    'https://images.example.test:9000/image.jpg', 'file:///etc/passwd',
    'https://127.0.0.1/image.jpg', 'https://169.254.169.254/latest/meta-data',
])
def test_rejects_untrusted_or_non_https_source(url, tmp_path):
    http = Mock()
    with pytest.raises(ValueError):
        download.download_thumbnail(http, url, tmp_path / 'image.jpg')
    http.get.assert_not_called()


def test_private_dns_is_rejected(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.2', 443))])
    with pytest.raises(ValueError): download.validate_thumbnail_url('https://images.example.test/image.jpg')


def test_empty_allowlist_rejects_download(monkeypatch):
    monkeypatch.delenv('VISIONFLOW_THUMBNAIL_ALLOWED_HOSTS', raising=False)
    with pytest.raises(ValueError): download.validate_thumbnail_url('https://images.example.test/image.jpg')


class Response:
    def __init__(self, body, *, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, **kwargs): yield self.body


def test_valid_image_download_is_bounded_and_redirects_disabled(tmp_path):
    image = BytesIO()
    Image.new('RGB', (32, 32), 'blue').save(image, format='JPEG')
    http = Mock()
    http.get.return_value = Response(image.getvalue())
    destination = tmp_path / 'image.jpg'
    download.download_thumbnail(http, 'https://images.example.test/image.jpg', destination)
    assert destination.read_bytes() == image.getvalue()
    assert http.get.call_args.kwargs['allow_redirects'] is False
    assert http.get.call_args.kwargs['stream'] is True


@pytest.mark.parametrize('response', [
    Response(b'', status=302, headers={'Location': 'http://127.0.0.1/'}),
    Response(b'invalid image'),
    Response(b'x', headers={'Content-Length': str(download.MAX_THUMBNAIL_BYTES + 1)}),
    Response(b'x' * (download.MAX_THUMBNAIL_BYTES + 1)),
])
def test_invalid_redirect_or_oversize_response_is_never_persisted(tmp_path, response):
    http = Mock()
    http.get.return_value = response
    destination = tmp_path / 'image.jpg'
    with pytest.raises((ValueError, OSError)):
        download.download_thumbnail(http, 'https://images.example.test/image.jpg', destination)
    assert not destination.exists()
