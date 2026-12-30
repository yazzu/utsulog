import io
import os
from unittest.mock import Mock, patch

from PIL import Image

import backup_to_s3
import get_author_icons


def _make_png_bytes() -> bytes:
    img = Image.new("RGB", (16, 16), color=(10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_needs_refresh_checks_existence_age_and_force(tmp_path):
    icon_path = tmp_path / "UC_OWNER.webp"
    now_ts = 1_700_000_000.0
    assert get_author_icons.needs_refresh(str(icon_path), refresh_days=25, now_ts=now_ts) is True

    icon_path.write_bytes(b"webp")
    os.utime(icon_path, (now_ts - 10 * 86400, now_ts - 10 * 86400))
    assert get_author_icons.needs_refresh(str(icon_path), refresh_days=25, now_ts=now_ts) is False
    assert get_author_icons.needs_refresh(str(icon_path), refresh_days=25, now_ts=now_ts, force=True) is True

    os.utime(icon_path, (now_ts - 26 * 86400, now_ts - 26 * 86400))
    assert get_author_icons.needs_refresh(str(icon_path), refresh_days=25, now_ts=now_ts) is True


def test_refresh_owner_icon_skips_when_fresh(tmp_path):
    icon_path = tmp_path / "UC_OWNER.webp"
    icon_path.write_bytes(b"webp")
    now_ts = 1_700_000_000.0
    os.utime(icon_path, (now_ts - 5 * 86400, now_ts - 5 * 86400))

    youtube = Mock()
    s3 = Mock()
    outcome = get_author_icons.refresh_owner_icon(
        youtube=youtube,
        s3_client=s3,
        channel_id="UC_OWNER",
        icons_dir=str(tmp_path),
        bucket="utsulog-author-icons",
        refresh_days=25,
        now_ts=now_ts,
    )
    assert outcome == "skipped"
    youtube.channels.assert_not_called()
    s3.upload_file.assert_not_called()


def test_refresh_owner_icon_downloads_converts_and_uploads_when_stale(tmp_path):
    youtube = Mock()
    youtube.channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "UC_OWNER", "snippet": {"thumbnails": {"high": {"url": "https://img/icon.png"}}}}]
    }
    s3 = Mock()
    fake_resp = Mock(content=_make_png_bytes())
    fake_resp.raise_for_status.return_value = None

    with patch.object(get_author_icons.requests, "get", return_value=fake_resp):
        outcome = get_author_icons.refresh_owner_icon(
            youtube=youtube,
            s3_client=s3,
            channel_id="UC_OWNER",
            icons_dir=str(tmp_path),
            bucket="utsulog-author-icons",
            refresh_days=25,
        )

    assert outcome == "updated"
    saved = tmp_path / "UC_OWNER.webp"
    assert saved.exists()
    s3.upload_file.assert_called_once_with(
        str(saved),
        "utsulog-author-icons",
        "UC_OWNER.webp",
        ExtraArgs={"ContentType": "image/webp"},
    )


def test_refresh_owner_icon_deletes_local_and_s3_when_channel_missing(tmp_path):
    icon_path = tmp_path / "UC_OWNER.webp"
    icon_path.write_bytes(b"old")

    youtube = Mock()
    youtube.channels.return_value.list.return_value.execute.return_value = {"items": []}
    s3 = Mock()

    outcome = get_author_icons.refresh_owner_icon(
        youtube=youtube,
        s3_client=s3,
        channel_id="UC_OWNER",
        icons_dir=str(tmp_path),
        bucket="utsulog-author-icons",
        force=True,
    )

    assert outcome == "deleted"
    assert not icon_path.exists()
    s3.delete_object.assert_called_once_with(Bucket="utsulog-author-icons", Key="UC_OWNER.webp")


def test_cleanup_viewer_icons_keeps_owner_and_deletes_viewers(tmp_path):
    owner_file = tmp_path / "UC_OWNER.webp"
    viewer1 = tmp_path / "UC_VIEWER1.webp"
    viewer2 = tmp_path / "UC_VIEWER2.webp"
    owner_file.write_bytes(b"owner")
    viewer1.write_bytes(b"v1")
    viewer2.write_bytes(b"v2")

    paginator = Mock()
    paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "UC_OWNER.webp"},
                {"Key": "UC_VIEWER1.webp"},
                {"Key": "UC_VIEWER2.webp"},
            ]
        }
    ]
    s3 = Mock()
    s3.get_paginator.return_value = paginator

    # dry-run leaves everything intact
    local_n, s3_n = get_author_icons.cleanup_viewer_icons(
        s3_client=s3,
        channel_id="UC_OWNER",
        icons_dir=str(tmp_path),
        bucket="utsulog-author-icons",
        dry_run=True,
    )
    assert (local_n, s3_n) == (2, 2)
    assert viewer1.exists()
    s3.delete_objects.assert_not_called()

    # actual run removes only viewers
    local_n, s3_n = get_author_icons.cleanup_viewer_icons(
        s3_client=s3,
        channel_id="UC_OWNER",
        icons_dir=str(tmp_path),
        bucket="utsulog-author-icons",
        dry_run=False,
    )
    assert (local_n, s3_n) == (2, 2)
    assert owner_file.exists()
    assert not viewer1.exists()
    assert not viewer2.exists()
    s3.delete_objects.assert_called_once_with(
        Bucket="utsulog-author-icons",
        Delete={
            "Objects": [{"Key": "UC_VIEWER1.webp"}, {"Key": "UC_VIEWER2.webp"}],
            "Quiet": True,
        },
    )


def test_backup_to_s3_excludes_comments_directory(tmp_path, monkeypatch):
    chat_dir = tmp_path / "chat_logs"
    comments_dir = tmp_path / "comments"
    videos_dir = tmp_path / "videos"
    chat_dir.mkdir()
    comments_dir.mkdir()
    videos_dir.mkdir()

    (chat_dir / "v1.json").write_text("{}\n", encoding="utf-8")
    (comments_dir / "v1_comments.ndjson").write_text("{}\n", encoding="utf-8")
    (videos_dir / "videos.ndjson").write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("LOCAL_CHAT_LOGS_DIR", str(chat_dir))
    monkeypatch.setenv("LOCAL_COMMENTS_DIR", str(comments_dir))
    monkeypatch.setenv("VIDEOS_NDJSON", str(videos_dir / "videos.ndjson"))

    s3 = Mock()
    with patch.object(backup_to_s3.boto3, "client", return_value=s3):
        backup_to_s3.main()

    uploaded_keys = {call.args[2] for call in s3.upload_file.call_args_list}
    assert uploaded_keys == {"chat_logs/v1.json", "videos/videos.ndjson"}
