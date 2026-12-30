import json
import os
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from googleapiclient.errors import HttpError

from comment_sync import (
    COMMENTS_NDJSON_SUFFIX,
    SYNC_META_SUFFIX,
    plan_videos_to_sync,
    select_videos_to_sync,
)
import get_comments
import import_comments


def _http_error(status: int, reason: str) -> HttpError:
    resp = Mock(status=status, reason=reason)
    body = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode("utf-8")
    return HttpError(resp=resp, content=body)


def test_select_videos_to_sync_combines_recent_and_stale_rotation():
    now = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
    videos = [
        {"video_id": "recent_1", "publishedAt": "20261225090000"},  # 5 days ago
        {"video_id": "fresh_old", "publishedAt": "20250101090000"},  # synced 10 days ago
        {"video_id": "stale_older", "publishedAt": "20250102090000"},  # synced 25 days ago
        {"video_id": "stale_oldest", "publishedAt": "20250103090000"},  # synced 28 days ago
        {"video_id": "never_synced", "publishedAt": "20250104090000"},  # never synced
    ]
    sync_state = {
        "recent_1": {"last_synced_at": (now - timedelta(hours=3)).isoformat()},
        "fresh_old": {"last_synced_at": (now - timedelta(days=10)).isoformat()},
        "stale_older": {"last_synced_at": (now - timedelta(days=25)).isoformat()},
        "stale_oldest": {"last_synced_at": (now - timedelta(days=28)).isoformat()},
    }

    selected = select_videos_to_sync(
        videos, sync_state, now, recent_days=14, refresh_days=20, max_stale_per_run=2
    )
    assert [v["video_id"] for v in selected] == ["recent_1", "never_synced", "stale_oldest"]


def test_select_videos_to_sync_default_limit_scales_with_video_count():
    now = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
    videos = [{"video_id": f"v{i}", "publishedAt": "20240101090000"} for i in range(913)]

    selected = select_videos_to_sync(videos, {}, now, recent_days=14, refresh_days=20)
    # ceil(913 / 20) == 46
    assert len(selected) == 46


def test_fetch_comments_returns_ok_empty_purge_and_raises_on_quota():
    fetched_at = "2026-12-30T00:00:00+00:00"

    # 1. ok
    yt_ok = Mock()
    yt_ok.commentThreads.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "snippet": {
                    "topLevelComment": {
                        "id": "c1",
                        "snippet": {
                            "textOriginal": "hello",
                            "authorDisplayName": "alice",
                            "authorChannelId": {"value": "UC_ALICE"},
                            "publishedAt": "2026-12-29T12:00:00Z",
                            "likeCount": 2,
                        },
                    },
                    "totalReplyCount": 0,
                }
            }
        ]
    }
    status, records, reason = get_comments.fetch_comments_for_video(
        yt_ok, "vid1", "Title", fetched_at=fetched_at
    )
    assert status == "ok"
    assert reason is None
    assert len(records) == 1
    assert records[0]["id"] == "c1"
    assert records[0]["fetchedAt"] == fetched_at

    # 2. empty
    yt_empty = Mock()
    yt_empty.commentThreads.return_value.list.return_value.execute.return_value = {"items": []}
    assert get_comments.fetch_comments_for_video(yt_empty, "vid2", "Title", fetched_at=fetched_at) == (
        "empty",
        [],
        None,
    )

    # 3. commentsDisabled -> purge
    yt_disabled = Mock()
    yt_disabled.commentThreads.return_value.list.return_value.execute.side_effect = _http_error(
        403, "commentsDisabled"
    )
    assert get_comments.fetch_comments_for_video(
        yt_disabled, "vid3", "Title", fetched_at=fetched_at
    ) == ("purge", [], "commentsDisabled")

    # 4. videoNotFound (404) -> purge
    yt_404 = Mock()
    yt_404.commentThreads.return_value.list.return_value.execute.side_effect = _http_error(
        404, "videoNotFound"
    )
    assert get_comments.fetch_comments_for_video(
        yt_404, "vid4", "Title", fetched_at=fetched_at
    ) == ("purge", [], "videoNotFound")

    # 5. quotaExceeded -> raises (never purge)
    yt_quota = Mock()
    quota_err = _http_error(403, "quotaExceeded")
    yt_quota.commentThreads.return_value.list.return_value.execute.side_effect = quota_err
    assert get_comments.is_quota_exceeded_error(quota_err) is True
    assert get_comments.get_purge_reason(quota_err) is None
    with pytest.raises(HttpError):
        get_comments.fetch_comments_for_video(yt_quota, "vid5", "Title", fetched_at=fetched_at)


def test_write_sync_output_removes_stale_ndjson_on_empty_or_purge(tmp_path):
    out_dir = str(tmp_path)
    record = {"id": "c1", "videoId": "vid1", "message": "hi"}
    get_comments.write_sync_output(out_dir, "vid1", "ok", [record], "2026-12-30T00:00:00+00:00")
    ndjson_path = tmp_path / f"vid1{COMMENTS_NDJSON_SUFFIX}"
    meta_path = tmp_path / f"vid1{SYNC_META_SUFFIX}"
    assert ndjson_path.exists()
    assert json.loads(meta_path.read_text(encoding="utf-8"))["ndjsonFile"] == f"vid1{COMMENTS_NDJSON_SUFFIX}"

    get_comments.write_sync_output(
        out_dir, "vid1", "purge", [], "2026-12-30T01:00:00+00:00", reason="commentsDisabled"
    )
    assert not ndjson_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["status"] == "purge"
    assert meta["reason"] == "commentsDisabled"
    assert meta["ndjsonFile"] is None


def test_process_sync_task_upserts_deletes_stale_updates_state_and_removes_local_files(tmp_path):
    comments_dir = tmp_path / "comments"
    error_dir = tmp_path / "comments_error"
    comments_dir.mkdir()
    get_comments.write_sync_output(
        str(comments_dir),
        "vid1",
        "ok",
        [{"id": "c1", "videoId": "vid1", "message": "keep", "fetchedAt": "2026-12-30T00:00:00+00:00"}],
        "2026-12-30T00:00:00+00:00",
    )
    tasks = import_comments.discover_sync_tasks(str(comments_dir))
    assert len(tasks) == 1

    bulk_calls = []

    def fake_execute_bulk(payload, es_url=None):
        bulk_calls.append(payload)
        return len([line for line in payload.splitlines() if '"index"' in line or '"delete"' in line])

    sync_state = {}
    with (
        patch.object(import_comments, "execute_bulk", side_effect=fake_execute_bulk),
        patch.object(import_comments, "fetch_existing_comment_ids", return_value={"c1", "c_deleted"}),
    ):
        result = import_comments.process_sync_task(
            tasks[0],
            "youtube-comments_v1",
            threading.Lock(),
            sync_state,
            error_dir=str(error_dir),
        )

    assert "Success: vid1" in result
    assert "upserted=1, deleted=1" in result
    assert len(bulk_calls) == 2
    assert '"index"' in bulk_calls[0] and '"_id": "c1"' in bulk_calls[0]
    assert '"delete"' in bulk_calls[1] and '"_id": "c_deleted"' in bulk_calls[1]
    assert sync_state["vid1"]["status"] == "ok"
    assert list(comments_dir.iterdir()) == []


def test_process_sync_task_purges_all_existing_comments_on_purge_status(tmp_path):
    comments_dir = tmp_path / "comments"
    error_dir = tmp_path / "comments_error"
    comments_dir.mkdir()
    get_comments.write_sync_output(
        str(comments_dir),
        "vid_gone",
        "purge",
        [],
        "2026-12-30T00:00:00+00:00",
        reason="videoNotFound",
    )
    tasks = import_comments.discover_sync_tasks(str(comments_dir))

    bulk_calls = []
    sync_state = {}
    with (
        patch.object(import_comments, "execute_bulk", side_effect=lambda p, es_url=None: bulk_calls.append(p) or 2),
        patch.object(import_comments, "fetch_existing_comment_ids", return_value={"c1", "c2"}),
    ):
        result = import_comments.process_sync_task(
            tasks[0],
            "youtube-comments_v1",
            threading.Lock(),
            sync_state,
            error_dir=str(error_dir),
        )

    assert "Success: vid_gone" in result
    assert "upserted=0, deleted=2" in result
    assert len(bulk_calls) == 1
    assert '"delete"' in bulk_calls[0]
    assert sync_state["vid_gone"]["status"] == "purge"
    assert list(comments_dir.iterdir()) == []


def test_process_sync_task_preserves_state_and_moves_to_error_dir_on_es_failure(tmp_path):
    comments_dir = tmp_path / "comments"
    error_dir = tmp_path / "comments_error"
    comments_dir.mkdir()
    get_comments.write_sync_output(
        str(comments_dir),
        "vid_err",
        "ok",
        [{"id": "c1", "videoId": "vid_err", "message": "x"}],
        "2026-12-30T00:00:00+00:00",
    )
    tasks = import_comments.discover_sync_tasks(str(comments_dir))

    sync_state = {}
    with patch.object(import_comments, "execute_bulk", side_effect=RuntimeError("ES down")):
        result = import_comments.process_sync_task(
            tasks[0],
            "youtube-comments_v1",
            threading.Lock(),
            sync_state,
            error_dir=str(error_dir),
        )

    assert "Failed: vid_err" in result
    assert "vid_err" not in sync_state
    assert (error_dir / f"vid_err{COMMENTS_NDJSON_SUFFIX}").exists()
    assert (error_dir / f"vid_err{SYNC_META_SUFFIX}").exists()


def test_purge_expired_comments_queries_fetched_at_lt_cutoff():
    now = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
    fake_resp = Mock()
    fake_resp.json.return_value = {"deleted": 7}
    fake_resp.raise_for_status.return_value = None

    with patch.object(import_comments.requests, "post", return_value=fake_resp) as mock_post:
        deleted = import_comments.purge_expired_comments("youtube-comments_v1", ttl_days=29, now=now)

    assert deleted == 7
    _, kwargs = mock_post.call_args
    assert kwargs["json"] == {
        "query": {"range": {"fetchedAt": {"lt": "2026-12-01T00:00:00+00:00"}}}
    }


def test_cleanup_local_comment_artifacts_removes_processed_and_expired_errors(tmp_path):
    processed = tmp_path / "comments_processed"
    errors = tmp_path / "comments_error"
    processed.mkdir()
    errors.mkdir()

    old_proc = processed / "abc_comments.ndjson"
    old_proc.write_text("{}\n", encoding="utf-8")

    old_err = errors / "old_err.ndjson"
    old_err.write_text("{}\n", encoding="utf-8")
    new_err = errors / "new_err.ndjson"
    new_err.write_text("{}\n", encoding="utf-8")

    now = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=31)).timestamp()
    recent_ts = (now - timedelta(days=2)).timestamp()
    os.utime(old_err, (old_ts, old_ts))
    os.utime(new_err, (recent_ts, recent_ts))

    removed_proc, removed_err = import_comments.cleanup_local_comment_artifacts(
        str(processed), str(errors), error_ttl_days=29, now=now
    )

    assert removed_proc == 1
    assert removed_err == 1
    assert not old_proc.exists()
    assert not old_err.exists()
    assert new_err.exists()


def test_plan_videos_to_sync_detects_comment_count_changes_for_old_videos():
    now = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
    recent_sync = (now - timedelta(days=2)).isoformat()
    videos = [
        {"video_id": "recent_1", "publishedAt": "20261225090000"},
        {"video_id": "old_unchanged", "publishedAt": "20240101090000"},
        {"video_id": "old_increased", "publishedAt": "20240102090000"},
        {"video_id": "old_decreased", "publishedAt": "20240103090000"},
        {"video_id": "old_disabled_now", "publishedAt": "20240104090000"},
        {"video_id": "old_already_disabled", "publishedAt": "20240105090000"},
        {"video_id": "old_deleted_now", "publishedAt": "20240106090000"},
        {"video_id": "old_already_deleted", "publishedAt": "20240107090000"},
        {"video_id": "old_legacy_no_count", "publishedAt": "20240108090000"},
        {"video_id": "old_never_synced", "publishedAt": "20240109090000"},
    ]
    sync_state = {
        "recent_1": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 5},
        "old_unchanged": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 20},
        "old_increased": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 10},
        "old_decreased": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 5},
        "old_disabled_now": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 8},
        "old_already_disabled": {"last_synced_at": recent_sync, "status": "purge", "api_comment_count": None},
        "old_deleted_now": {"last_synced_at": recent_sync, "status": "ok", "api_comment_count": 3},
        "old_already_deleted": {"last_synced_at": recent_sync, "status": "purge", "api_comment_count": None},
        "old_legacy_no_count": {"last_synced_at": recent_sync, "status": "ok"},
    }
    comment_counts = {
        "recent_1": 5,
        "old_unchanged": 20,
        "old_increased": 11,
        "old_decreased": 4,
        "old_disabled_now": None,
        "old_already_disabled": None,
        # old_deleted_now / old_already_deleted は videos.list から返らない
        "old_legacy_no_count": 12,
        "old_never_synced": 99,
    }

    plan = plan_videos_to_sync(
        videos,
        sync_state,
        now,
        recent_days=14,
        refresh_days=20,
        max_stale_per_run=5,
        comment_counts=comment_counts,
    )

    assert [v["video_id"] for v in plan["recent"]] == ["recent_1"]
    assert [v["video_id"] for v in plan["changed"]] == [
        "old_increased",
        "old_decreased",
        "old_disabled_now",
        "old_deleted_now",
        "old_legacy_no_count",
    ]
    assert [v["video_id"] for v in plan["stale"]] == ["old_never_synced"]


def test_fetch_video_comment_counts_batches_by_50_and_parses_values():
    video_ids = [f"v{i}" for i in range(55)]
    yt = Mock()
    yt.videos.return_value.list.return_value.execute.side_effect = [
        {
            "items": [
                {"id": "v0", "statistics": {"commentCount": "42"}},
                {"id": "v1", "statistics": {"commentCount": "0"}},
                {"id": "v2", "statistics": {}},  # comments disabled
                # v3..v49 omitted (deleted/private)
            ]
        },
        {
            "items": [
                {"id": "v54", "statistics": {"commentCount": "7"}},
            ]
        },
    ]

    counts = get_comments.fetch_video_comment_counts(yt, video_ids)

    assert yt.videos.return_value.list.call_count == 2
    first_call_kwargs = yt.videos.return_value.list.call_args_list[0].kwargs
    second_call_kwargs = yt.videos.return_value.list.call_args_list[1].kwargs
    assert first_call_kwargs["part"] == "statistics"
    assert len(first_call_kwargs["id"].split(",")) == 50
    assert len(second_call_kwargs["id"].split(",")) == 5
    assert counts == {"v0": 42, "v1": 0, "v2": None, "v54": 7}
    assert "v3" not in counts


def test_process_sync_task_persists_api_comment_count_to_sync_state(tmp_path):
    comments_dir = tmp_path / "comments"
    error_dir = tmp_path / "comments_error"
    comments_dir.mkdir()

    get_comments.write_sync_output(
        str(comments_dir),
        "vid_ok",
        "ok",
        [{"id": "c1", "videoId": "vid_ok", "message": "hi"}],
        "2026-12-30T00:00:00+00:00",
        api_comment_count=42,
        has_api_comment_count=True,
    )
    get_comments.write_sync_output(
        str(comments_dir),
        "vid_purge",
        "purge",
        [],
        "2026-12-30T00:00:00+00:00",
        reason="commentsDisabled",
        api_comment_count=None,
        has_api_comment_count=True,
    )
    tasks = import_comments.discover_sync_tasks(str(comments_dir))
    sync_state = {}

    with (
        patch.object(import_comments, "execute_bulk", return_value=1),
        patch.object(import_comments, "fetch_existing_comment_ids", return_value=set()),
    ):
        for task in tasks:
            res = import_comments.process_sync_task(
                task, "youtube-comments_v1", threading.Lock(), sync_state, error_dir=str(error_dir)
            )
            assert res.startswith("Success:")

    assert sync_state["vid_ok"]["api_comment_count"] == 42
    assert "api_comment_count" in sync_state["vid_purge"]
    assert sync_state["vid_purge"]["api_comment_count"] is None
