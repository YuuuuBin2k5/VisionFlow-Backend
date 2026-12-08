import unittest
from pathlib import Path
from unittest.mock import Mock

import edge_tts
from modal_worker import normalize_psycopg_dsn, resolve_audio_asset_file, resolve_voice
from worker.services import visionflow_object_storage


class ModalVoiceTests(unittest.TestCase):
    def test_reported_structured_voice_is_accepted_by_edge_tts(self):
        voice = {'language':'vi-VN','voice_code':'vi-VN-HoaiMyNeural',
                 'style':'calm_documentary','pace':'medium'}
        resolved = resolve_voice(voice)
        self.assertEqual('vi-VN-HoaiMyNeural', resolved)
        # The real provider validates voice before any network operation.
        edge_tts.Communicate('Xin chào.', resolved, rate='+6%', pitch='-10Hz')
        self.assertEqual('calm_documentary', voice['style'])

    def test_legacy_and_structured_aliases(self):
        for value in ('edge-nam-minh', {'voice_code':'edge-nam-minh'},
                      {'voiceCode':'edge-nam-minh'}, None, {}):
            with self.subTest(value=value):
                self.assertEqual('vi-VN-NamMinhNeural', resolve_voice(value))

    def test_english_native_voice(self):
        self.assertEqual('en-US-AndrewMultilingualNeural', resolve_voice('en-US-AndrewMultilingualNeural'))

    def test_invalid_nested_voice_type_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_voice({'voice_code':{'unexpected':'vi-VN-HoaiMyNeural'}})

    def test_sqlalchemy_postgres_url_is_normalized_for_psycopg(self):
        url = 'postgresql+psycopg://visionflow_app:secret@127.0.0.1:55432/visionflow?sslmode=disable'
        self.assertEqual(
            'postgresql://visionflow_app:secret@127.0.0.1:55432/visionflow?sslmode=disable',
            normalize_psycopg_dsn(url),
        )

    def test_standard_postgres_url_is_unchanged(self):
        url = 'postgresql://visionflow_app:secret@127.0.0.1:55432/visionflow'
        self.assertEqual(url, normalize_psycopg_dsn(url))


def test_audio_asset_uses_configured_storage_and_skips_it_without_credentials(tmp_path, monkeypatch):
    values = {
        "VISIONFLOW_OBJECT_STORE_ENDPOINT": "https://storage.fixture.invalid",
        "VISIONFLOW_OBJECT_STORE_BUCKET": "fixture-audio",
        "VISIONFLOW_OBJECT_STORE_ACCESS_KEY_ID": "fixture-key",
        "VISIONFLOW_OBJECT_STORE_SECRET_ACCESS_KEY": "fixture-secret",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    sdk = Mock()
    sdk.client.return_value.download_file.side_effect = lambda bucket, key, destination: Path(destination).write_bytes(b"x" * 1024)
    monkeypatch.setattr(visionflow_object_storage, "boto3", sdk)
    asset = "fixture-audio-731b.mp3"
    output = resolve_audio_asset_file(asset, "fixture-category", str(tmp_path))
    assert output is not None
    assert sdk.client.call_args.kwargs["endpoint_url"] == values["VISIONFLOW_OBJECT_STORE_ENDPOINT"]
    sdk.client.return_value.download_file.assert_called_once_with(
        "fixture-audio", f"audio/fixture-category/{asset}", output,
    )
    sdk.reset_mock()
    monkeypatch.delenv("VISIONFLOW_OBJECT_STORE_SECRET_ACCESS_KEY")
    assert resolve_audio_asset_file(asset, "fixture-category", str(tmp_path)) is None
    sdk.client.assert_not_called()
