#!/usr/bin/env python3
"""
配信者チャンネル（CHANNEL_ID）1件のみのアイコンを YouTube Data API v3 から取得し、
WebP 変換してローカルと S3 に保存・定期リフレッシュするスクリプト。

YouTube API Services Developer Policies (III.E.4) の 30日ルールに準拠するため:
- 視聴者アイコンの収集・保存は廃止（フロントエンド側でイニシャルアバターを描画）。
- 配信者アイコンは最終更新から AUTHOR_ICON_REFRESH_DAYS (デフォルト25日) 以上経過したときに
  再取得・上書き更新する。チャンネルが取得できなくなった場合はローカルと S3 から削除する。
- --cleanup-viewers オプションで、過去に保存済みの視聴者アイコンをローカルと S3 から安全に削除できる。
"""

import argparse
import os
import sys
import time
from io import BytesIO

import boto3
import requests
from botocore.exceptions import ClientError
from googleapiclient.discovery import build
from PIL import Image

DEFAULT_CHANNEL_ID = "UC64MV1Dfq3prs9CccXg09rQ"
DEFAULT_REFRESH_DAYS = 25


def needs_refresh(local_path: str, refresh_days: int, now_ts: float | None = None, force: bool = False) -> bool:
    """ローカルファイルが未存在または refresh_days 日以上経過していれば True を返す。"""
    if force or not os.path.exists(local_path):
        return True
    current_ts = now_ts if now_ts is not None else time.time()
    age_seconds = current_ts - os.path.getmtime(local_path)
    return age_seconds >= refresh_days * 86400


def get_channel_thumbnail_url(youtube, channel_id: str) -> str | None:
    """YouTube Data API v3 (channels.list) で対象チャンネルのアイコンURLを取得する（1ユニット）。"""
    request = youtube.channels().list(part="snippet", id=channel_id)
    response = request.execute()
    items = response.get("items", [])
    if not items:
        return None
    thumbnails = items[0].get("snippet", {}).get("thumbnails", {})
    return (
        thumbnails.get("high", {}).get("url")
        or thumbnails.get("medium", {}).get("url")
        or thumbnails.get("default", {}).get("url")
    )


def download_and_convert_image(url: str, output_path: str) -> str:
    """画像をダウンロードして WebP 変換し、output_path に原子的に保存する。"""
    response = requests.get(url, timeout=15)
    response.raise_for_status()

    img = Image.open(BytesIO(response.content))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    tmp_path = f"{output_path}.tmp"
    try:
        img.save(tmp_path, "WEBP")
        os.replace(tmp_path, output_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return output_path


def upload_to_s3(s3_client, file_path: str, bucket: str, object_name: str) -> None:
    s3_client.upload_file(file_path, bucket, object_name, ExtraArgs={"ContentType": "image/webp"})


def delete_from_s3(s3_client, bucket: str, object_name: str) -> None:
    try:
        s3_client.delete_object(Bucket=bucket, Key=object_name)
    except ClientError as e:
        print(f"Error deleting {object_name} from S3: {e}", file=sys.stderr)
        raise


def refresh_owner_icon(
    *,
    youtube,
    s3_client,
    channel_id: str,
    icons_dir: str,
    bucket: str,
    refresh_days: int = DEFAULT_REFRESH_DAYS,
    force: bool = False,
    now_ts: float | None = None,
) -> str:
    """
    配信者アイコンの鮮度を確認し、必要なら再取得・S3アップロードを行う。
    チャンネルが取得できない場合はローカルとS3から削除する。

    Returns:
        'skipped' | 'updated' | 'deleted'
    """
    object_name = f"{channel_id}.webp"
    local_path = os.path.join(icons_dir, object_name)

    if not needs_refresh(local_path, refresh_days=refresh_days, now_ts=now_ts, force=force):
        print(f"Owner icon is fresh (< {refresh_days} days): {local_path}")
        return "skipped"

    thumbnail_url = get_channel_thumbnail_url(youtube, channel_id)
    if not thumbnail_url:
        print(f"Channel {channel_id} not found or has no thumbnail; removing local and S3 icon.")
        if os.path.exists(local_path):
            os.remove(local_path)
        delete_from_s3(s3_client, bucket, object_name)
        return "deleted"

    download_and_convert_image(thumbnail_url, local_path)
    upload_to_s3(s3_client, local_path, bucket, object_name)
    print(f"Refreshed owner icon: {local_path} -> s3://{bucket}/{object_name}")
    return "updated"


def cleanup_viewer_icons(
    *,
    s3_client,
    channel_id: str,
    icons_dir: str,
    bucket: str,
    dry_run: bool = False,
) -> tuple[int, int]:
    """
    配信者 ({channel_id}.webp) 以外の視聴者アイコンをローカルと S3 から削除する。

    Returns:
        (local_deleted_count, s3_deleted_count)
    """
    keep_name = f"{channel_id}.webp"

    local_targets: list[str] = []
    if icons_dir and os.path.isdir(icons_dir):
        for filename in sorted(os.listdir(icons_dir)):
            if filename.endswith(".webp") and filename != keep_name:
                full_path = os.path.join(icons_dir, filename)
                if os.path.isfile(full_path):
                    local_targets.append(full_path)

    s3_targets: list[str] = []
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(".webp") and key != keep_name:
                s3_targets.append(key)

    if dry_run:
        print(
            f"[DRY-RUN] Viewer icons to delete: local={len(local_targets)}, s3={len(s3_targets)} "
            f"(keeping {keep_name})"
        )
        return len(local_targets), len(s3_targets)

    for path in local_targets:
        os.remove(path)

    # S3 delete_objects は1回最大1000件
    for i in range(0, len(s3_targets), 1000):
        chunk = s3_targets[i:i + 1000]
        s3_client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": True},
        )

    print(
        f"Deleted viewer icons: local={len(local_targets)}, s3={len(s3_targets)} "
        f"(kept {keep_name})"
    )
    return len(local_targets), len(s3_targets)


def main():
    parser = argparse.ArgumentParser(
        description="Refresh the channel owner's author icon within 30 days (and optionally clean up viewer icons)."
    )
    parser.add_argument("--force", action="store_true", help="Force refresh even if younger than refresh window")
    parser.add_argument(
        "--cleanup-viewers",
        action="store_true",
        help="Remove non-owner viewer icons from local directory and S3 bucket",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --cleanup-viewers, report how many files would be deleted without deleting",
    )
    args = parser.parse_args()

    channel_id = os.getenv("CHANNEL_ID", DEFAULT_CHANNEL_ID)
    icons_dir = os.getenv("AUTHOR_ICONS_DIR", "/app/author-icons")
    bucket = os.getenv("S3_AUTHOR_ICON_BUCKET_NAME", "utsulog-author-icons")
    refresh_days = int(os.getenv("AUTHOR_ICON_REFRESH_DAYS", str(DEFAULT_REFRESH_DAYS)))

    os.makedirs(icons_dir, exist_ok=True)
    s3_client = boto3.client("s3")

    if args.cleanup_viewers:
        cleanup_viewer_icons(
            s3_client=s3_client,
            channel_id=channel_id,
            icons_dir=icons_dir,
            bucket=bucket,
            dry_run=args.dry_run,
        )
        return

    api_key = os.getenv("YOUTUBE_API_KEY")
    if not api_key:
        print("Error: YOUTUBE_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    # ローカルが最新であれば YouTube クライアント生成すら不要
    local_path = os.path.join(icons_dir, f"{channel_id}.webp")
    if not needs_refresh(local_path, refresh_days=refresh_days, force=args.force):
        print(f"Owner icon is fresh (< {refresh_days} days): {local_path}")
        return

    youtube = build("youtube", "v3", developerKey=api_key)
    refresh_owner_icon(
        youtube=youtube,
        s3_client=s3_client,
        channel_id=channel_id,
        icons_dir=icons_dir,
        bucket=bucket,
        refresh_days=refresh_days,
        force=args.force,
    )


if __name__ == "__main__":
    main()
