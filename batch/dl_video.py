from video_policy import is_completed_live
import os
import json
import time
import yt_dlp
from urllib.parse import urlparse, parse_qs
from video_filename import build_video_filename

# 動画情報が保存されているNDJSONファイルのパス
VIDEOS_NDJSON_PATH = os.getenv('VIDEOS_NDJSON')

# 一時的な403やネットワークエラーに対するリトライ設定
DOWNLOAD_MAX_ATTEMPTS = 3
DOWNLOAD_RETRY_DELAYS = (5, 15)


def _wait(seconds):
    time.sleep(seconds)


def build_ydl_opts(save_path):
    """Build yt-dlp options with supported JS runtime and retry settings."""
    return {
        'format': 'bestvideo[height<=360]+bestaudio/best[height<=360]',
        'outtmpl': save_path,
        'merge_output_format': 'mp4',
        'js_runtimes': {'deno': {}},
        'retries': 5,
        'fragment_retries': 5,
        'extractor_retries': 3,
    }


def find_downloaded_video(save_dir, video_id):
    """Return an existing completed download for the video ID, if any."""
    id_marker = f"_[{video_id}]_"
    try:
        with os.scandir(save_dir) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.endswith('.mp4') and id_marker in entry.name:
                    return entry.path
    except FileNotFoundError:
        return None
    return None


def download_video(video_info, save_dir, max_attempts=DOWNLOAD_MAX_ATTEMPTS, retry_delays=DOWNLOAD_RETRY_DELAYS):
    """
    指定された動画情報を元に、yt-dlpを使用して動画をダウンロードする。
    """
    if not is_completed_live(video_info):
        return
    if video_info.get("membersOnly") is True:
        print(f"Skipping members-only video: {video_info.get('title')}")
        return

    video_url = video_info.get("video_url")
    actual_start_time = video_info.get("actualStartTime")
    video_id = video_info.get("videoId")
    if not video_id and video_url:
        parsed_url = urlparse(video_url)
        query_params = parse_qs(parsed_url.query)
        video_id = query_params.get('v', [None])[0]
    title = video_info.get("title")

    if not all([video_url, actual_start_time, video_id, title]):
        print(f"Skipping due to missing data: {video_info}")
        return

    # yt-dlpが一時サフィックスを追加できる長さでパスを構築
    file_name = build_video_filename(actual_start_time, video_id, title)
    save_path = os.path.join(save_dir, file_name)

    # タイトルの短縮ルールが変わっても、同じ動画IDの完成済みファイルはスキップ
    existing_path = find_downloaded_video(save_dir, video_id)
    if existing_path:
        print(f"File already exists, skipping: {os.path.basename(existing_path)}")
        return

    print(f"Downloading: {title}")
    ydl_opts = build_ydl_opts(save_path)

    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([video_url])
            print(f"Finished downloading: {file_name}")
            return
        except Exception as e:
            if attempt < attempts:
                delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)] if retry_delays else 0
                print(
                    f"Attempt {attempt}/{attempts} failed for {title}: {e}. "
                    f"Retrying in {delay}s..."
                )
                if delay > 0:
                    _wait(delay)
            else:
                print(f"An error occurred while downloading {title}: {e}")

def main():
    """
    メイン処理。環境変数から保存先ディレクトリを取得し、動画のダウンロードを実行する。
    """
    # 保存先ディレクトリを環境変数から取得
    save_dir = os.getenv("VIDEOFILES_DIR")
    if not save_dir:
        print("Error: VIDEOFILES_DIR environment variable is not set.")
        return

    # 保存先ディレクトリが存在しない場合は作成
    os.makedirs(save_dir, exist_ok=True)

    # videos.ndjsonから動画情報を読み込んで処理
    try:
        with open(VIDEOS_NDJSON_PATH, 'r', encoding='utf-8') as f:
            for line in f:
                try:
                    video_info = json.loads(line)
                    download_video(video_info, save_dir)
                except json.JSONDecodeError:
                    print(f"Skipping invalid JSON line: {line.strip()}")
    except FileNotFoundError:
        print(f"Error: {VIDEOS_NDJSON_PATH} not found.")

if __name__ == "__main__":
    main()
