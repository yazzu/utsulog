#!/usr/bin/env python3
"""
YouTube Data API v3 でコメントを取得し、スキーマ形式のNDJSONと同期メタファイルを保存するスクリプト

30日保存ルール準拠のため、直近公開動画の高頻度取得と過去動画の20日ローテーション取得を組み合わせる。
取得結果(ok / empty / purge)を動画単位の *_sync.json として出力し、import_comments.py での
削除同期および comments_sync_state.json 更新につなげる。
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from comment_sync import (
    COMMENTS_NDJSON_SUFFIX,
    DEFAULT_RECENT_DAYS,
    DEFAULT_REFRESH_DAYS,
    SYNC_META_SUFFIX,
    SYNC_STATE_FILENAME,
    atomic_write_json,
    atomic_write_text,
    load_sync_state,
    plan_videos_to_sync,
    select_videos_to_sync,
)

JST = timezone(timedelta(hours=9))

YOUTUBE_API_SERVICE_NAME = 'youtube'
YOUTUBE_API_VERSION = 'v3'

# 動画削除・非公開・コメント無効など、既存コメントを削除すべき恒久エラー理由
PURGE_ERROR_REASONS = frozenset({
    'commentsDisabled',
    'videoNotFound',
    'channelNotFound',
})


def extract_video_id_from_url(url: str) -> str | None:
    """URLからvideo_idを抽出する"""
    try:
        return url.split('v=')[1].split('&')[0]
    except (IndexError, AttributeError):
        return None


def convert_published_at(published_at_iso: str) -> tuple[str, int]:
    """
    ISO8601(UTC)のpublishedAtを、JSTの表示用文字列とエポックミリ秒に変換する

    Returns:
        tuple: (datetime文字列 "YYYY-MM-DD HH:MM:SS", エポックミリ秒)
    """
    dt = datetime.fromisoformat(published_at_iso.replace('Z', '+00:00'))
    dt_jst = dt.astimezone(JST)
    datetime_str = dt_jst.strftime('%Y-%m-%d %H:%M:%S')
    timestamp_ms = int(dt.timestamp() * 1000)
    return datetime_str, timestamp_ms


def extract_http_error_reasons(error: HttpError) -> list[str]:
    """HttpError のレスポンスボディから error.errors[].reason の一覧を抽出する"""
    try:
        content = json.loads(error.content.decode('utf-8'))
    except (json.JSONDecodeError, AttributeError, UnicodeDecodeError):
        return []
    return [
        detail.get('reason', '')
        for detail in content.get('error', {}).get('errors', [])
        if isinstance(detail, dict) and detail.get('reason')
    ]


def is_comments_disabled_error(error: HttpError) -> bool:
    """commentThreads.list が「コメント無効」により失敗したエラーかどうかを判定する"""
    return error.resp.status == 403 and 'commentsDisabled' in extract_http_error_reasons(error)


def is_quota_exceeded_error(error: HttpError) -> bool:
    """YouTube Data API のクォータ超過エラーかどうかを判定する"""
    if error.resp.status != 403:
        return False
    reasons = set(extract_http_error_reasons(error))
    return bool(reasons & {'quotaExceeded', 'dailyLimitExceeded', 'rateLimitExceeded'})


def get_purge_reason(error: HttpError) -> str | None:
    """
    既存コメントを削除すべき恒久エラー（コメント無効・動画削除/非公開等）なら理由文字列を返す。
    一時エラー（quotaExceeded・5xx等）の場合は None を返す。
    """
    reasons = extract_http_error_reasons(error)
    for reason in reasons:
        if reason in PURGE_ERROR_REASONS:
            return reason
    if error.resp.status == 404:
        return 'notFound'
    if error.resp.status == 403 and not is_quota_exceeded_error(error):
        if 'forbidden' in reasons:
            return 'forbidden'
    return None


def load_videos(videos_ndjson_path: str) -> list[dict]:
    """
    videos.ndjson を読み込み、動画情報辞書のリストを返す
    """
    videos = []
    with open(videos_ndjson_path, 'r', encoding='utf-8') as f:
        for line_num, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                video_data = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"  [WARN] 行 {line_num}: 不正なJSON形式です - {e}", file=sys.stderr)
                continue
            url = video_data.get('video_url')
            title = video_data.get('title', '')
            video_id = extract_video_id_from_url(url)
            if not video_id:
                print(f"  [WARN] 行 {line_num}: video_idを抽出できません - {url}", file=sys.stderr)
                continue
            videos.append({
                'video_id': video_id,
                'title': title,
                'publishedAt': video_data.get('publishedAt'),
                'actualStartTime': video_data.get('actualStartTime'),
                'videoDetailsStatus': video_data.get('videoDetailsStatus'),
            })
    return videos


def build_comment_record(
    snippet: dict,
    comment_id: str,
    video_id: str,
    video_title: str,
    is_reply: bool,
    parent_id: str | None,
    fetched_at: str | None = None,
) -> dict:
    """1件のコメントsnippetをスキーマ形式(docs/comment-index-schema.md準拠 + fetchedAt)のdictに変換する"""
    datetime_str, timestamp_ms = convert_published_at(snippet['publishedAt'])
    record = {
        'id': comment_id,
        'videoId': video_id,
        'videoTitle': video_title,
        'type': 'comment',
        'message': snippet.get('textOriginal', ''),
        'authorName': snippet.get('authorDisplayName', ''),
        'authorChannelId': snippet.get('authorChannelId', {}).get('value', ''),
        'publishedAt': snippet['publishedAt'],
        'datetime': datetime_str,
        'timestamp': timestamp_ms,
        'likeCount': snippet.get('likeCount', 0),
        'isReply': is_reply,
        'parentId': parent_id,
    }
    if fetched_at:
        record['fetchedAt'] = fetched_at
    return record


def fetch_video_comment_counts(youtube, video_ids: list[str]) -> dict[str, int | None]:
    """
    videos.list(part="statistics") を50件単位で呼び出し、各動画の commentCount を取得する。

    Returns:
        dict[video_id, int | None]
        - APIレスポンスに含まれ、statistics.commentCount がある動画: int
        - APIレスポンスに含まれたが statistics.commentCount が省略（コメント無効等）: None
        - APIレスポンスに含まれない動画（削除・非公開）: 辞書に含めない
    """
    counts: dict[str, int | None] = {}
    unique_ids = list(dict.fromkeys(video_ids))
    for i in range(0, len(unique_ids), 50):
        chunk = unique_ids[i:i + 50]
        request = youtube.videos().list(
            part='statistics',
            id=','.join(chunk),
        )
        response = request.execute()
        for item in response.get('items', []):
            vid = item.get('id')
            if not vid:
                continue
            raw_count = item.get('statistics', {}).get('commentCount')
            if raw_count is None:
                counts[vid] = None
            else:
                try:
                    counts[vid] = int(raw_count)
                except (ValueError, TypeError):
                    counts[vid] = None
    return counts


def fetch_additional_replies(youtube, parent_id: str) -> list[dict]:
    """
    comments.list を使い、指定した親コメントIDに対する返信を全件取得する
    """
    replies = []
    page_token = None
    while True:
        request = youtube.comments().list(
            part='snippet',
            parentId=parent_id,
            maxResults=100,
            pageToken=page_token
        )
        response = request.execute()
        replies.extend(response.get('items', []))
        page_token = response.get('nextPageToken')
        if not page_token:
            break
    return replies


def fetch_comments_for_video(
    youtube,
    video_id: str,
    video_title: str,
    fetched_at: str | None = None,
) -> tuple[str, list[dict], str | None]:
    """
    1動画分の全コメント(トップレベル+返信)をスキーマ形式で取得する。

    Returns:
        (status, records, reason)
        - ('ok', records, None): 1件以上のコメント取得に成功
        - ('empty', [], None): 正常取得できたがコメント0件
        - ('purge', [], reason): コメント無効化・動画削除/非公開等により既存コメントを削除すべき
    """
    records = []
    page_token = None
    while True:
        try:
            request = youtube.commentThreads().list(
                part='snippet,replies',
                videoId=video_id,
                maxResults=100,
                pageToken=page_token
            )
            response = request.execute()
        except HttpError as e:
            purge_reason = get_purge_reason(e)
            if purge_reason is not None:
                print(
                    f"  [INFO] {video_id}: コメント取得不可 ({purge_reason}) -> ES既存コメント削除対象",
                    file=sys.stderr,
                )
                return ('purge', [], purge_reason)
            raise

        for thread in response.get('items', []):
            top_snippet = thread['snippet']['topLevelComment']['snippet']
            top_id = thread['snippet']['topLevelComment']['id']
            records.append(build_comment_record(
                top_snippet, top_id, video_id, video_title,
                is_reply=False, parent_id=None, fetched_at=fetched_at,
            ))

            total_reply_count = thread['snippet'].get('totalReplyCount', 0)
            embedded_replies = thread.get('replies', {}).get('comments', [])

            if total_reply_count > len(embedded_replies):
                reply_items = fetch_additional_replies(youtube, top_id)
            else:
                reply_items = embedded_replies

            for reply in reply_items:
                records.append(build_comment_record(
                    reply['snippet'], reply['id'], video_id, video_title,
                    is_reply=True, parent_id=top_id, fetched_at=fetched_at,
                ))

        page_token = response.get('nextPageToken')
        if not page_token:
            break

    if not records:
        return ('empty', [], None)
    return ('ok', records, None)


def write_ndjson(records: list[dict], output_path: str) -> None:
    content = ''.join(json.dumps(record, ensure_ascii=False) + '\n' for record in records)
    atomic_write_text(output_path, content)


def write_sync_output(
    output_dir: str,
    video_id: str,
    status: str,
    records: list[dict],
    synced_at: str,
    reason: str | None = None,
    api_comment_count: int | None = None,
    has_api_comment_count: bool = False,
) -> None:
    """動画単位のNDJSON(ある場合)と *_sync.json を原子的に出力する。"""
    ndjson_name = f"{video_id}{COMMENTS_NDJSON_SUFFIX}"
    ndjson_path = os.path.join(output_dir, ndjson_name)
    meta_path = os.path.join(output_dir, f"{video_id}{SYNC_META_SUFFIX}")

    if status == 'ok' and records:
        write_ndjson(records, ndjson_path)
        meta_ndjson = ndjson_name
    else:
        if os.path.exists(ndjson_path):
            os.remove(ndjson_path)
        meta_ndjson = None

    meta = {
        'videoId': video_id,
        'status': status,
        'reason': reason,
        'syncedAt': synced_at,
        'commentCount': len(records),
        'ndjsonFile': meta_ndjson,
    }
    if has_api_comment_count:
        meta['apiCommentCount'] = api_comment_count
    atomic_write_json(meta_path, meta)


def _get_int_env(name: str, default: int | None) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw == '':
        return default
    return int(raw)


def main():
    parser = argparse.ArgumentParser(description='Fetch YouTube video comments with 30-day compliant rotation.')
    parser.add_argument('--all', action='store_true', dest='force_all',
                        help='Ignore rotation and fetch all videos in VIDEOS_NDJSON')
    parser.add_argument('--video-id', action='append', default=[],
                        help='Fetch only the specified video ID(s)')
    args = parser.parse_args()

    api_key = os.getenv('YOUTUBE_API_KEY')
    if not api_key:
        print("Error: YOUTUBE_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    videos_ndjson_path = os.getenv('VIDEOS_NDJSON')
    if not videos_ndjson_path or not os.path.exists(videos_ndjson_path):
        print(f"Error: VIDEOS_NDJSON が見つかりません: {videos_ndjson_path}", file=sys.stderr)
        sys.exit(1)

    local_comments_dir = os.getenv('LOCAL_COMMENTS_DIR')
    if not local_comments_dir:
        print("Error: LOCAL_COMMENTS_DIR environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    output_dir = os.path.join(local_comments_dir, 'comments')
    os.makedirs(output_dir, exist_ok=True)

    state_path = os.path.join(local_comments_dir, SYNC_STATE_FILENAME)
    sync_state = load_sync_state(state_path)

    youtube = build(YOUTUBE_API_SERVICE_NAME, YOUTUBE_API_VERSION, developerKey=api_key)

    all_videos = load_videos(videos_ndjson_path)
    now = datetime.now(timezone.utc)

    # videos.list(part="statistics") でコメント数を一括取得（50動画/1ユニット）し、
    # 過去動画でも新規コメント・削除があれば即座に同期対象にする。
    stat_target_ids = args.video_id if args.video_id else [v['video_id'] for v in all_videos]
    comment_counts: dict[str, int | None] | None = None
    if stat_target_ids:
        try:
            comment_counts = fetch_video_comment_counts(youtube, stat_target_ids)
            print(
                f"videos.list(statistics) 取得完了: 照会 {len(stat_target_ids)} 件 / 応答 {len(comment_counts)} 件"
            )
        except HttpError as e:
            print(
                f"  [WARN] videos.list(statistics) エラー - status={e.resp.status} reason={e.reason}",
                file=sys.stderr,
            )
            if is_quota_exceeded_error(e):
                print(
                    "  [WARN] クォータ上限に達したため、コメント取得を中断します。",
                    file=sys.stderr,
                )
                return
        except Exception as e:
            print(
                f"  [WARN] videos.list(statistics) 予期しないエラー ({type(e).__name__}: {e})。"
                "差分検知なしでローテーション継続します。",
                file=sys.stderr,
            )

    if args.video_id:
        requested = set(args.video_id)
        target_videos = [v for v in all_videos if v['video_id'] in requested]
        print(
            f"動画リストを読み込みました: 全 {len(all_videos)} 件中、指定対象 {len(target_videos)} 件"
        )
    else:
        recent_days = _get_int_env('COMMENTS_RECENT_DAYS', DEFAULT_RECENT_DAYS)
        refresh_days = _get_int_env('COMMENTS_REFRESH_DAYS', DEFAULT_REFRESH_DAYS)
        max_stale_per_run = _get_int_env('COMMENTS_MAX_STALE_PER_RUN', None)
        plan = plan_videos_to_sync(
            all_videos,
            sync_state,
            now,
            recent_days=recent_days,
            refresh_days=refresh_days,
            max_stale_per_run=max_stale_per_run,
            force_all=args.force_all,
            comment_counts=comment_counts,
        )
        target_videos = plan['selected']
        if args.force_all:
            print(f"動画リストを読み込みました: 全 {len(all_videos)} 件を強制同期 (--all)")
        else:
            print(
                f"動画リストを読み込みました: 全 {len(all_videos)} 件中、今回の同期対象 {len(target_videos)} 件 "
                f"(直近: {len(plan['recent'])}, 件数変化: {len(plan['changed'])}, ローテーション: {len(plan['stale'])})"
            )
    print("-" * 60)

    total_count = 0
    success_count = 0
    empty_count = 0
    purge_count = 0
    error_count = 0

    for video in target_videos:
        video_id = video['video_id']
        video_title = video['title']
        total_count += 1
        print(f"[{total_count}/{len(target_videos)}] {video_title} ({video_id})")

        synced_at = datetime.now(timezone.utc).isoformat()
        try:
            status, records, reason = fetch_comments_for_video(
                youtube, video_id, video_title, fetched_at=synced_at
            )
        except HttpError as e:
            print(
                f"  [ERROR] {video_id}: APIエラー - status={e.resp.status} reason={e.reason}",
                file=sys.stderr,
            )
            error_count += 1
            if is_quota_exceeded_error(e):
                print(
                    "  [WARN] クォータ上限に達したため、以降の取得を中断します。",
                    file=sys.stderr,
                )
                break
            continue
        except Exception as e:
            print(f"  [ERROR] {video_id}: 予期しないエラー - {type(e).__name__}: {e}", file=sys.stderr)
            error_count += 1
            continue

        has_api_count = comment_counts is not None
        api_count = comment_counts.get(video_id) if comment_counts is not None else None
        write_sync_output(
            output_dir,
            video_id,
            status,
            records,
            synced_at,
            reason=reason,
            api_comment_count=api_count,
            has_api_comment_count=has_api_count,
        )
        if status == 'ok':
            print(f"  [OK] {video_id}: {len(records)} 件のコメントを保存しました")
            success_count += 1
        elif status == 'empty':
            print(f"  [EMPTY] {video_id}: コメント0件（ES削除同期対象として記録）")
            empty_count += 1
        elif status == 'purge':
            print(f"  [PURGE] {video_id}: 取得不可 ({reason})（ES削除同期対象として記録）")
            purge_count += 1

    print("-" * 60)
    print("処理完了:")
    print(f"  対象動画数: {total_count}")
    print(f"  取得成功(1件以上): {success_count}")
    print(f"  コメント0件: {empty_count}")
    print(f"  削除対象(無効/削除等): {purge_count}")
    print(f"  エラー: {error_count}")


if __name__ == '__main__':
    main()
