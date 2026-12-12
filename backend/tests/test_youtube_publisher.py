"""Unit tests for YouTube Direct Upload publisher (Data API v3)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from backend.services import upload_post_publisher as up
from backend.services import youtube_publisher as yt


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._json = json_data
        self.text = text if text or json_data is None else "json"
        self.headers = headers or {}

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        return self._json if self._json is not None else {}


class _FakeHttpClient:
    """Records POST/PUT calls and replays scripted responses (or raises exceptions)."""

    def __init__(self, responses: list[_FakeResp | Exception]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def _next(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        assert self._responses, f"Unexpected {method} {url}"
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url: str, **kwargs):
        return self._next("POST", url, **kwargs)

    def put(self, url: str, **kwargs):
        return self._next("PUT", url, **kwargs)

    def get(self, url: str, **kwargs):
        return self._next("GET", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self._next("DELETE", url, **kwargs)

    def close(self):
        pass


@pytest.fixture
def isolated_data_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    for var in (
        "YOUTUBE_OAUTH_CLIENT_ID",
        "YOUTUBE_OAUTH_CLIENT_SECRET",
        "YOUTUBE_OAUTH_REFRESH_TOKEN",
        "YOUTUBE_CHANNEL_ID",
        "YOUTUBE_CHANNEL_TITLE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("backend.core.path_utils.get_data_directory", lambda: tmp_path)
    return tmp_path


def test_config_save_multichannel_env_and_clear(isolated_data_dir: Path, monkeypatch):
    assert not yt.load_config().configured
    cfg1 = yt.save_config(
        client_id="cid_1234567890",
        client_secret="csec_abcdefghij",
        refresh_token="rtok_ch1",
        channel_id="UC_CH1",
        channel_title="Channel Satu",
    )
    assert cfg1.configured
    assert cfg1.source == "file"
    assert cfg1.channel_id == "UC_CH1"
    assert cfg1.channel_title == "Channel Satu"
    assert len(cfg1.channels) == 1

    # Add second channel (multi-channel support)
    cfg2 = yt.save_config(
        refresh_token="rtok_ch2",
        channel_id="UC_CH2",
        channel_title="Channel Dua",
    )
    assert cfg2.channel_id == "UC_CH2"
    assert len(cfg2.channels) == 2

    # Switch active channel back to UC_CH1
    cfg3 = yt.save_config(active_channel_id="UC_CH1")
    assert cfg3.channel_id == "UC_CH1"
    assert cfg3.resolve_channel("UC_CH2") == ("UC_CH2", "Channel Dua", "rtok_ch2")

    # public() never leaks refresh_token or raw secret
    pub = cfg3.public()
    assert "refresh_token" not in str(pub)
    assert "csec_abcdefghij" not in str(pub)
    assert pub["client_secret_masked"] == "csec…ghij"

    # Env override
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_ID", "env_cid")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "env_csec")
    monkeypatch.setenv("YOUTUBE_OAUTH_REFRESH_TOKEN", "env_rtok")
    env_cfg = yt.load_config()
    assert env_cfg.source == "env"
    assert env_cfg.refresh_token == "env_rtok"

    monkeypatch.delenv("YOUTUBE_OAUTH_CLIENT_ID")
    monkeypatch.delenv("YOUTUBE_OAUTH_CLIENT_SECRET")
    monkeypatch.delenv("YOUTUBE_OAUTH_REFRESH_TOKEN")
    yt.clear_config()
    assert not yt.load_config().configured


def test_build_video_metadata_mapping():
    # Default privacyStatus is public (2026 rule, private-lock removed Nov 2, 2026)
    long_title = "A" * 130
    meta = yt.build_video_metadata(
        title=long_title,
        description="Hello world",
        extra={"tags": ["shorts", "autoclip"], "made_for_kids": False},
    )
    assert len(meta["snippet"]["title"]) == 100
    assert meta["snippet"]["description"] == "Hello world"
    assert "categoryId" not in meta["snippet"]
    assert meta["snippet"]["tags"] == ["shorts", "autoclip"]
    assert meta["status"]["privacyStatus"] == "public"
    assert meta["status"]["selfDeclaredMadeForKids"] is False

    # Scheduled publish forces privacyStatus=private + RFC 3339 publishAt
    sched = yt.build_video_metadata(
        title="Scheduled Short",
        scheduled_date="2026-12-20T09:00:00",
        tz_name="Asia/Jakarta",
        visibility="public",
        extra={"category_id": "22"},
    )
    assert sched["status"]["privacyStatus"] == "private"
    assert sched["status"]["publishAt"].startswith("2026-12-20T09:00:00")
    assert sched["snippet"]["categoryId"] == "22"


def test_daily_quota_guard_blocks_101st_upload(isolated_data_dir: Path, tmp_path: Path):
    yt.save_config(
        client_id="cid_test",
        client_secret="csec_test",
        refresh_token="rtok_test",
        channel_id="UC_1",
        channel_title="Chan 1",
    )
    # Simulate 100 uploads already done today
    today = yt._pacific_today_str()
    yt.quota_path().write_text(f'{{"date": "{today}", "count": 100}}', encoding="utf-8")

    with pytest.raises(yt.YouTubePublishError, match="100/hari") as exc_info:
        yt.upload_video(yt.YouTubePublishRequest(project_id="p1", clip_id="c1"))
    assert exc_info.value.status_code == 429
    assert exc_info.value.error_reason == "quotaExceeded"


def test_resumable_upload_308_resume_and_thumbnail_playlist(isolated_data_dir: Path, tmp_path: Path):
    yt.save_config(
        client_id="cid_test",
        client_secret="csec_test",
        refresh_token="rtok_ch1",
        channel_id="UC_1",
        channel_title="Chan 1",
    )
    video = tmp_path / "short.mp4"
    # 512 KB video -> 2 chunks of 256 KB
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * (512 * 1024 - 12))
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0" + b"j" * 64)

    # Session for token refresh, thumbnail, playlist
    api_sess = _FakeHttpClient([
        _FakeResp(200, {"access_token": "ya29.test_token", "expires_in": 3600}),
        _FakeResp(200, {"items": []}),  # thumbnails.set
        _FakeResp(200, {"id": "pli_1"}),  # playlistItems.insert
    ])
    # Upload client: init -> chunk1 308 -> network drop -> probe 308 -> chunk2 200
    upload_client = _FakeHttpClient([
        _FakeResp(200, headers={"Location": "https://upload.example/session/1"}),
        _FakeResp(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        httpx.ConnectError("connection dropped"),
        _FakeResp(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        _FakeResp(200, {"id": "vid_abc123"}),
    ])

    progress_events: list[tuple[int, int]] = []
    with (
        patch("backend.services.publish_export.load_clip_meta", autospec=True, return_value={"id": "c1", "title": "My Short"}),
        patch("backend.services.publish_export.export_clip", autospec=True, return_value={"ok": True, "path": str(video), "preset": "shorts"}),
    ):
        res = yt.upload_video(
            yt.YouTubePublishRequest(
                project_id="proj-yt",
                clip_id="c1",
                extra={"cover_path": str(cover), "playlist_id": "PL_123"},
            ),
            session=api_sess,
            http_client=upload_client,
            chunk_size=256 * 1024,
            on_progress=lambda u, t: progress_events.append((u, t)),
        )

    assert res["ok"] is True
    assert res["video_id"] == "vid_abc123"
    assert res["url"] == "https://www.youtube.com/watch?v=vid_abc123"
    assert res["privacy_status"] == "public"
    assert res["thumbnail_set"] is True
    assert res["playlist_added"] is True
    assert res["daily_quota"]["count"] == 1
    assert progress_events[-1] == (512 * 1024, 512 * 1024)
    # Verify resume probe used Content-Range: bytes */524288
    assert upload_client.calls[3]["headers"]["Content-Range"] == f"bytes */{512 * 1024}"


def test_error_mapping_401_and_403_quota_and_upload_limit():
    with pytest.raises(yt.YouTubePublishError, match="Hubungkan ulang") as e401:
        yt._raise_for_google_response(
            _FakeResp(401, {"error": {"code": 401, "message": "Invalid Credentials"}}),
            "Upload",
        )
    assert e401.value.status_code == 401

    with pytest.raises(yt.YouTubePublishError, match="100/hari") as e403_q:
        yt._raise_for_google_response(
            _FakeResp(403, {"error": {"errors": [{"reason": "quotaExceeded"}], "message": "Quota exceeded"}}),
            "Upload",
        )
    assert e403_q.value.error_reason == "quotaExceeded"

    with pytest.raises(yt.YouTubePublishError, match="uploadLimitExceeded") as e403_u:
        yt._raise_for_google_response(
            _FakeResp(403, {"error": {"errors": [{"reason": "uploadLimitExceeded"}], "message": "Limit"}}),
            "Upload",
        )
    assert e403_u.value.error_reason == "uploadLimitExceeded"


def test_cancel_scheduled_deletes_video_and_is_idempotent(isolated_data_dir: Path):
    yt.save_config(
        client_id="cid_test",
        client_secret="csec_test",
        refresh_token="rtok_ch1",
        channel_id="UC_1",
        channel_title="Chan 1",
    )
    up._write_record("proj-sched", {
        "request_id": "yt_vid_sched1",
        "provider": "youtube_direct",
        "video_id": "vid_sched1",
        "channel_id": "UC_1",
        "status": "scheduled",
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    })
    sess = _FakeHttpClient([
        _FakeResp(200, {"access_token": "ya29.tok", "expires_in": 3600}),
        _FakeResp(204, text=""),
    ])
    cancelled = up.cancel_record("proj-sched", "yt_vid_sched1", session=sess)
    assert cancelled["status"] == "cancelled"
    assert sess.calls[1]["method"] == "DELETE"
    assert sess.calls[1]["params"] == {"id": "vid_sched1"}

    # Second cancel is idempotent without network calls
    again = up.cancel_record("proj-sched", "yt_vid_sched1", session=_FakeHttpClient([]))
    assert again["status"] == "cancelled"


def test_real_clip_meta_export_request_and_output_variant_boundary(isolated_data_dir: Path, tmp_path: Path):
    """Regression: load_clip_meta takes (project_id, clip_id) only, export_clip takes ExportRequest,
    and output_variant_id resolves through studio.publishing.output_variant_meta."""
    import json as _json
    from backend.core.path_utils import get_project_directory
    from backend.services.publish_export import ExportRequest

    yt.save_config(
        client_id="cid_test",
        client_secret="csec_test",
        refresh_token="rtok_ch1",
        channel_id="UC_1",
        channel_title="Chan 1",
    )
    video = tmp_path / "real_export.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048)

    # 1. Real clips_metadata.json on disk -> real load_clip_meta (no mock!) + ExportRequest verification
    proj_dir = get_project_directory("proj-real")
    meta_dir = proj_dir / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "clips_metadata.json").write_text(
        _json.dumps([{"id": "1", "generated_title": "Judul Dari Metadata", "outline": "Fallback"}]),
        encoding="utf-8",
    )

    captured_export_reqs: list[ExportRequest] = []

    def _fake_export(export_req: ExportRequest):
        assert isinstance(export_req, ExportRequest)
        captured_export_reqs.append(export_req)
        return {"ok": True, "path": str(video), "preset": export_req.preset}

    api_sess_1 = _FakeHttpClient([_FakeResp(200, {"access_token": "ya29.tok1", "expires_in": 3600})])
    up_client_1 = _FakeHttpClient([
        _FakeResp(200, headers={"Location": "https://upload.example/s1"}),
        _FakeResp(200, {"id": "vid_real_1"}),
    ])
    with patch("backend.services.publish_export.export_clip", autospec=True, side_effect=_fake_export):
        res1 = yt.upload_video(
            yt.YouTubePublishRequest(project_id="proj-real", clip_id="1"),
            session=api_sess_1,
            http_client=up_client_1,
        )
    assert res1["video_id"] == "vid_real_1"
    assert res1["title"] == "Judul Dari Metadata"
    assert len(captured_export_reqs) == 1
    assert captured_export_reqs[0].preset == "shorts"

    # 2. Studio output_variant_id -> output_variant_meta (no re-export, uses clip['video_path'] & post kit)
    variant_cover = tmp_path / "variant_cover.jpg"
    variant_cover.write_bytes(b"\xff\xd8\xff\xe0" + b"c" * 64)
    variant_meta = {
        "video_path": str(video),
        "strategy_id": "youtube_shorts",
        "studio_job_id": "job123",
        "revision": 2,
        "source_type": "studio",
        "warnings": [],
        "post": {"title": "Studio Variant Title", "description": "Studio desc", "tags": ["ai", "clip"]},
    }
    api_sess_2 = _FakeHttpClient([
        _FakeResp(200, {"access_token": "ya29.tok2", "expires_in": 3600}),
        _FakeResp(200, {"items": []}),  # thumbnails.set from variant cover
    ])
    up_client_2 = _FakeHttpClient([
        _FakeResp(200, headers={"Location": "https://upload.example/s2"}),
        _FakeResp(200, {"id": "vid_variant_2"}),
    ])
    with (
        patch("backend.services.studio.publishing.output_variant_meta", autospec=True, return_value=variant_meta),
        patch("backend.services.studio.publish_kit.cover_file", autospec=True, return_value=(variant_cover, "image/jpeg")),
    ):
        res2 = yt.upload_video(
            yt.YouTubePublishRequest(
                project_id="proj-real",
                clip_id="studio-job123",
                output_variant_id="var_yt_1",
            ),
            session=api_sess_2,
            http_client=up_client_2,
        )
    assert res2["video_id"] == "vid_variant_2"
    assert res2["title"] == "Studio Variant Title"
    assert res2["thumbnail_set"] is True
    assert "#ai" in up_client_2.calls[0]["json"]["snippet"]["description"]

