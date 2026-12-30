"""コメント同期バッチ共通の状態管理・対象選定ヘルパー。"""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

JST = timezone(timedelta(hours=9))

SYNC_STATE_FILENAME = "comments_sync_state.json"
SYNC_META_SUFFIX = "_sync.json"
COMMENTS_NDJSON_SUFFIX = "_comments.ndjson"

DEFAULT_RECENT_DAYS = 14
DEFAULT_REFRESH_DAYS = 20
DEFAULT_TTL_DAYS = 29
MIN_STALE_PER_RUN = 20


def atomic_write_text(path: str, content: str) -> None:
    """一時ファイル経由で原子的にテキストを書き込む。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False
        ) as f:
            tmp_path = f.name
            f.write(content)
        mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def atomic_write_json(path: str, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_sync_state(state_path: str) -> dict[str, dict[str, Any]]:
    """comments_sync_state.json を読み込む。未作成時は空dictを返す。"""
    if not state_path or not os.path.exists(state_path):
        return {}
    with open(state_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {}
    return data


def save_sync_state(state_path: str, state: dict[str, dict[str, Any]]) -> None:
    atomic_write_json(state_path, state)


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def parse_video_published_at(video: dict[str, Any]) -> datetime | None:
    """videos.ndjson の publishedAt または actualStartTime (JST YYYYMMDDHHMMSS) を UTC datetime に変換する。"""
    for field in ("publishedAt", "actualStartTime"):
        raw = video.get(field)
        if not raw or not isinstance(raw, str):
            continue
        try:
            dt_jst = datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=JST)
            return dt_jst.astimezone(timezone.utc)
        except ValueError:
            parsed = parse_iso_utc(raw)
            if parsed is not None:
                return parsed
    return None


def has_comment_count_changed(
    entry: dict[str, Any],
    video_id: str,
    comment_counts: dict[str, int | None],
) -> bool:
    """
    同期済み動画エントリと videos.list(part="statistics") の最新 commentCount を比較し、
    即座に再同期すべき変化があるかどうかを判定する。
    """
    prev_status = entry.get("status")
    has_prev_count = "api_comment_count" in entry
    prev_count = entry.get("api_comment_count")

    if video_id not in comment_counts:
        # 動画が削除・非公開になり videos.list から返らなくなった
        return prev_status != "purge"

    current_count = comment_counts[video_id]
    if current_count is None:
        # コメント無効化等で statistics.commentCount が省略された
        if prev_status == "purge" and prev_count is None:
            return False
        return True

    if not has_prev_count:
        # 過去に api_comment_count 未記録で同期されていた既存エントリ（初回ベースライン取得）
        return True

    return prev_count != current_count


def plan_videos_to_sync(
    videos: list[dict[str, Any]],
    sync_state: dict[str, dict[str, Any]],
    now: datetime,
    *,
    recent_days: int = DEFAULT_RECENT_DAYS,
    refresh_days: int = DEFAULT_REFRESH_DAYS,
    max_stale_per_run: int | None = None,
    force_all: bool = False,
    comment_counts: dict[str, int | None] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """
    同期対象動画をカテゴリ別（recent / changed / stale）に分類して返す。

    - force_all=True の場合は全動画を 'all' として返す。
    - recent: 直近 recent_days 日以内に公開された動画（毎回対象）。
    - changed: sync_state 登録済みの過去動画で、videos.list(part="statistics") の
      commentCount に変化（または削除/コメント無効化）があった動画（上限なしで即時対象）。
    - stale: 上記以外で、未同期または最終同期から refresh_days 日以上経過した動画を
      「未同期優先・最終同期が古い順」に並べ、max_stale_per_run 本まで選択する。
    """
    if force_all:
        return {"recent": [], "changed": [], "stale": [], "selected": list(videos)}
    if not videos:
        return {"recent": [], "changed": [], "stale": [], "selected": []}

    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    recent_cutoff = now_utc - timedelta(days=recent_days)
    refresh_cutoff = now_utc - timedelta(days=refresh_days)

    recent_videos: list[dict[str, Any]] = []
    changed_videos: list[dict[str, Any]] = []
    stale_candidates: list[tuple[tuple[int, datetime], dict[str, Any]]] = []

    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    for video in videos:
        video_id = video["video_id"]
        published_dt = parse_video_published_at(video)
        if published_dt is not None and published_dt >= recent_cutoff:
            recent_videos.append(video)
            continue

        entry = sync_state.get(video_id)
        last_synced_at = parse_iso_utc(entry.get("last_synced_at")) if isinstance(entry, dict) else None

        if (
            comment_counts is not None
            and isinstance(entry, dict)
            and last_synced_at is not None
            and has_comment_count_changed(entry, video_id, comment_counts)
        ):
            changed_videos.append(video)
            continue

        if last_synced_at is None:
            stale_candidates.append(((0, epoch), video))
        elif last_synced_at <= refresh_cutoff:
            stale_candidates.append(((1, last_synced_at), video))

    stale_candidates.sort(key=lambda item: item[0])

    if max_stale_per_run is None:
        limit = max(MIN_STALE_PER_RUN, math.ceil(len(videos) / max(1, refresh_days)))
    else:
        limit = max(0, max_stale_per_run)

    selected_stale = [video for _, video in stale_candidates[:limit]]
    return {
        "recent": recent_videos,
        "changed": changed_videos,
        "stale": selected_stale,
        "selected": recent_videos + changed_videos + selected_stale,
    }


def select_videos_to_sync(
    videos: list[dict[str, Any]],
    sync_state: dict[str, dict[str, Any]],
    now: datetime,
    *,
    recent_days: int = DEFAULT_RECENT_DAYS,
    refresh_days: int = DEFAULT_REFRESH_DAYS,
    max_stale_per_run: int | None = None,
    force_all: bool = False,
    comment_counts: dict[str, int | None] | None = None,
) -> list[dict[str, Any]]:
    """
    同期対象の動画リストを選定する。
    """
    return plan_videos_to_sync(
        videos,
        sync_state,
        now,
        recent_days=recent_days,
        refresh_days=refresh_days,
        max_stale_per_run=max_stale_per_run,
        force_all=force_all,
        comment_counts=comment_counts,
    )["selected"]
