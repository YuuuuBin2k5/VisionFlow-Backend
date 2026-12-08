import tempfile
import unittest
from pathlib import Path
from requests.exceptions import Timeout

from visionflow_publisher.youtube_resumable import UploadOutcomeUnknown, YouTubeResumableUploader, YouTubeUploadMetadata


class Response:
    def __init__(self, code, headers=None, payload=None): self.status_code, self.headers, self._payload = code, headers or {}, payload or {}
    def json(self): return self._payload


class Http:
    def __init__(self): self.calls = []
    def post(self, *args, **kwargs): self.calls.append(("post", args, kwargs)); return Response(200, {"Location": "https://www.googleapis.com/session"})
    def put(self, *args, **kwargs): self.calls.append(("put", args, kwargs)); return Response(200, payload={"id": "youtube-video-1"})


class YouTubeResumableTests(unittest.TestCase):
    def test_uploads_final_export_via_resumable_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "final.mp4"; path.write_bytes(b"video")
            http = Http()
            result = YouTubeResumableUploader(http).upload(access_token="short-lived", video_path=path, metadata=YouTubeUploadMetadata("A title", "description", ("shorts",)))
        self.assertEqual("youtube-video-1", result.video_id)
        self.assertEqual(["post", "put"], [call[0] for call in http.calls])

    def test_lost_upload_response_checks_same_session_without_resending_media(self):
        for status in (200, 404):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "final.mp4"
                path.write_bytes(b"video")
                http = Http()

                def lose_first_response(url, **kwargs):
                    http.calls.append(("put", url, kwargs))
                    if len(http.calls) == 2:
                        self.assertEqual(kwargs["data"].read(), b"video")
                        raise Timeout()
                    self.assertEqual(kwargs["headers"]["Content-Range"], "bytes */5")
                    self.assertEqual(kwargs["data"], b"")
                    return Response(status, payload={"id": "resolved-video"} if status == 200 else {})

                http.put = lose_first_response
                uploader = YouTubeResumableUploader(http)
                metadata = YouTubeUploadMetadata("Title", "Description", ())
                if status == 200:
                    result = uploader.upload(access_token="fixture", video_path=path, metadata=metadata)
                    self.assertEqual("resolved-video", result.video_id)
                else:
                    with self.assertRaises(UploadOutcomeUnknown):
                        uploader.upload(access_token="fixture", video_path=path, metadata=metadata)
                self.assertEqual(["post", "put", "put"], [call[0] for call in http.calls])
                self.assertEqual(http.calls[1][1], http.calls[2][1])

    def test_session_must_be_recorded_before_first_media_byte(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "final.mp4"
            path.write_bytes(b"video")
            http = Http()

            def save_receipt(url):
                self.assertEqual(["post"], [call[0] for call in http.calls])
                raise RuntimeError("Control Plane unavailable")

            with self.assertRaisesRegex(RuntimeError, "Control Plane unavailable"):
                YouTubeResumableUploader(http).upload(
                    access_token="fixture", video_path=path,
                    metadata=YouTubeUploadMetadata("Title", "Description", ()), on_session=save_receipt,
                )
            self.assertEqual(["post"], [call[0] for call in http.calls])

    def test_interrupted_upload_sends_only_google_reported_remainder(self):
        for range_header, expected in ((None, b"video"), ("bytes=0-1", b"deo"),
                                       ("bytes=2-4", None), ("bytes=0-4", None)):
            with self.subTest(range_header=range_header), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "final.mp4"
                path.write_bytes(b"video")
                http = Http()
                events = []

                def put(url, **kwargs):
                    events.append(("put", url))
                    if len(events) == 2:
                        raise Timeout()
                    if len(events) == 3:
                        self.assertEqual(kwargs["headers"]["Content-Range"], "bytes */5")
                        self.assertEqual(kwargs["data"], b"")
                        return Response(308, {"Range": range_header} if range_header is not None else {})
                    self.assertIsNotNone(expected)
                    self.assertEqual(kwargs["data"].read(), expected)
                    self.assertEqual(kwargs["headers"]["Content-Length"], str(len(expected)))
                    self.assertEqual(kwargs["headers"]["Content-Range"], f"bytes {5 - len(expected)}-4/5")
                    return Response(201, payload={"id": "resolved-video"})

                http.put = put
                uploader = YouTubeResumableUploader(http)
                def upload():
                    return uploader.upload(
                        access_token="fixture", video_path=path, metadata=YouTubeUploadMetadata("Title", "Description", ()),
                        on_session=lambda url: events.append(("receipt", url)),
                    )

                if expected is None:
                    with self.assertRaises(UploadOutcomeUnknown):
                        upload()
                    self.assertEqual([kind for kind, _ in events], ["receipt", "put", "put"])
                else:
                    self.assertEqual(upload().video_id, "resolved-video")
                    self.assertEqual([kind for kind, _ in events], ["receipt", "put", "put", "receipt", "put"])
                self.assertEqual(len({url for _, url in events}), 1)
