import base64
import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests

from comment_sync import (
    COMMENTS_NDJSON_SUFFIX,
    DEFAULT_TTL_DAYS,
    SYNC_META_SUFFIX,
    SYNC_STATE_FILENAME,
    load_sync_state,
    save_sync_state,
)

# --- 設定 ---
ELASTICSEARCH_URL = os.getenv("ELASTICSEARCH_URL")
INDEX_NAME = os.getenv("COMMENTS_INDEX_NAME", "youtube-comments_v1")
LOCAL_COMMENTS_BASE_DIR = os.getenv('LOCAL_COMMENTS_DIR')
LOCAL_COMMENTS_DIR = os.path.join(LOCAL_COMMENTS_BASE_DIR, "comments") if LOCAL_COMMENTS_BASE_DIR else None
LOCAL_COMMENTS_PROCESSED_DIR = (
    os.path.join(LOCAL_COMMENTS_BASE_DIR, "comments_processed") if LOCAL_COMMENTS_BASE_DIR else None
)
LOCAL_COMMENTS_ERROR_DIR = (
    os.path.join(LOCAL_COMMENTS_BASE_DIR, "comments_error") if LOCAL_COMMENTS_BASE_DIR else None
)
SYNC_STATE_PATH = (
    os.path.join(LOCAL_COMMENTS_BASE_DIR, SYNC_STATE_FILENAME) if LOCAL_COMMENTS_BASE_DIR else None
)
ELASTICSEARCH_CA = os.getenv('ELASTICSEARCH_CA') or True
ELASTICSEARCH_ADMIN = os.getenv('ELASTICSEARCH_ADMIN')
ELASTICSEARCH_PASSWORD = os.getenv('ELASTICSEARCH_PASSWORD')
CF_CLIENT_ID = os.getenv('CF_CLIENT_ID')
CF_CLIENT_SECRET = os.getenv('CF_CLIENT_SECRET')
COMMENTS_TTL_DAYS = int(os.getenv("COMMENTS_TTL_DAYS", str(DEFAULT_TTL_DAYS)))

if not ELASTICSEARCH_URL:
    raise ValueError("ELASTICSEARCH_URL environment variable is not set.")

BULK_ENDPOINT = f"{ELASTICSEARCH_URL}/_bulk"
MAX_WORKERS = 4
BULK_CHUNK_SIZE = 500
# --- 設定ここまで ---


def _get_auth_headers(content_type: str = "application/x-ndjson"):
    headers = {"Content-Type": content_type}
    if ELASTICSEARCH_ADMIN and ELASTICSEARCH_PASSWORD:
        auth_str = f"{ELASTICSEARCH_ADMIN}:{ELASTICSEARCH_PASSWORD}"
        encoded_auth = base64.b64encode(auth_str.encode()).decode()
        headers["Authorization"] = f"Basic {encoded_auth}"
    if CF_CLIENT_ID and CF_CLIENT_SECRET:
        headers["CF-Access-Client-Id"] = CF_CLIENT_ID
        headers["CF-Access-Client-Secret"] = CF_CLIENT_SECRET
    return headers


def create_index_if_not_exists(index_name, es_url) -> bool:
    """
    指定されたインデックスが存在しない場合、作成する。
    """
    index_url = f"{es_url}/{index_name}"
    headers = _get_auth_headers("application/json")
    try:
        response = requests.head(index_url, headers=headers, verify=ELASTICSEARCH_CA, timeout=30)
        if response.status_code == 404:
            print(f"Index '{index_name}' does not exist. Creating...")
            settings = {
                "mappings": {
                    "properties": {
                        "message": {
                            "type": "text",
                            "analyzer": "kuromoji"
                        },
                        "fetchedAt": {
                            "type": "date"
                        }
                    }
                }
            }
            create_response = requests.put(
                index_url, headers=headers, json=settings, verify=ELASTICSEARCH_CA, timeout=30
            )
            create_response.raise_for_status()
            print(f"Index '{index_name}' created successfully.")
            return True
        elif response.status_code == 200:
            print(f"Index '{index_name}' already exists.")
            return True
        else:
            print(f"Unexpected status code when checking index '{index_name}': {response.status_code}")
            return False
    except requests.exceptions.RequestException as e:
        print(f"Error checking/creating index '{index_name}': {e}")
        return False


def generate_bulk_payload(file_path, index_name):
    """
    NDJSONファイルからBulk API用のペイロードを生成する。
    各ドキュメントの `id` フィールドを _id に指定し、同一IDのドキュメントは上書きされる。
    """
    lines = []
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                doc = json.loads(line)
                doc_id = doc.get('id')
                action_meta = json.dumps({"index": {"_index": index_name, "_id": doc_id}})
                lines.append(action_meta)
                lines.append(line)
        if not lines:
            return None
        return "\n".join(lines) + "\n"
    except Exception as e:
        print(f"Error reading file {os.path.basename(file_path)}: {e}")
        return None


def read_ndjson_docs(file_path: str) -> tuple[list[tuple[str, str]], set[str]]:
    """
    NDJSONファイルを読み込み、[(doc_id, raw_json_line), ...] と doc_id集合を返す。
    """
    docs: list[tuple[str, str]] = []
    doc_ids: set[str] = set()
    with open(file_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            doc = json.loads(line)
            doc_id = doc.get('id')
            if not doc_id:
                raise ValueError(f"Missing comment id in {os.path.basename(file_path)}")
            docs.append((doc_id, line))
            doc_ids.add(doc_id)
    return docs, doc_ids


def build_index_bulk_chunks(docs: list[tuple[str, str]], index_name: str, chunk_size: int = BULK_CHUNK_SIZE) -> list[str]:
    """コメントリストをチャンク分割した Bulk index ペイロードのリストに変換する。"""
    payloads: list[str] = []
    for i in range(0, len(docs), chunk_size):
        chunk = docs[i:i + chunk_size]
        lines = []
        for doc_id, raw_line in chunk:
            lines.append(json.dumps({"index": {"_index": index_name, "_id": doc_id}}))
            lines.append(raw_line)
        payloads.append("\n".join(lines) + "\n")
    return payloads


def build_delete_bulk_chunks(doc_ids: list[str], index_name: str, chunk_size: int = BULK_CHUNK_SIZE) -> list[str]:
    """削除対象 _id リストをチャンク分割した Bulk delete ペイロードのリストに変換する。"""
    payloads: list[str] = []
    for i in range(0, len(doc_ids), chunk_size):
        chunk = doc_ids[i:i + chunk_size]
        lines = [json.dumps({"delete": {"_index": index_name, "_id": doc_id}}) for doc_id in chunk]
        payloads.append("\n".join(lines) + "\n")
    return payloads


def execute_bulk(payload: str, es_url: str = ELASTICSEARCH_URL) -> int:
    """Bulkリクエストを送信し、処理件数を返す。エラー時は RuntimeError を送出する。"""
    headers = _get_auth_headers("application/x-ndjson")
    response = requests.post(
        f"{es_url}/_bulk",
        data=payload.encode('utf-8'),
        headers=headers,
        timeout=60,
        verify=ELASTICSEARCH_CA,
    )
    response.raise_for_status()
    resp_json = response.json()
    if resp_json.get("errors"):
        errors = []
        for item in resp_json.get("items", []):
            action_key = next(iter(item))
            action_res = item[action_key]
            # delete で既に存在しない(404)場合は冪等とみなして無視
            if action_key == "delete" and action_res.get("status") == 404:
                continue
            if action_res.get("error"):
                errors.append(
                    f"{action_key} {action_res.get('_id', 'unknown')}: "
                    f"{action_res['error'].get('reason', 'Unknown error')}"
                )
        if errors:
            raise RuntimeError("; ".join(errors[:5]))
    return len(resp_json.get("items", []))


def fetch_existing_comment_ids(video_id: str, index_name: str, es_url: str = ELASTICSEARCH_URL) -> set[str]:
    """ESから指定 videoId に紐づく既存コメントの _id 集合を取得する。"""
    headers = _get_auth_headers("application/json")
    kwargs = dict(headers=headers, verify=ELASTICSEARCH_CA, timeout=60)
    response = requests.post(
        f"{es_url}/{index_name}/_search",
        params={"scroll": "2m"},
        json={
            "size": 1000,
            "_source": False,
            "query": {"term": {"videoId.keyword": video_id}},
        },
        **kwargs,
    )
    response.raise_for_status()
    page = response.json()
    scroll_id = page.get("_scroll_id")
    existing_ids: set[str] = set()
    try:
        while page.get("hits", {}).get("hits"):
            for hit in page["hits"]["hits"]:
                existing_ids.add(hit["_id"])
            if not scroll_id:
                break
            response = requests.post(
                f"{es_url}/_search/scroll",
                json={"scroll": "2m", "scroll_id": scroll_id},
                **kwargs,
            )
            response.raise_for_status()
            page = response.json()
            scroll_id = page.get("_scroll_id", scroll_id)
    finally:
        if scroll_id:
            try:
                requests.delete(
                    f"{es_url}/_search/scroll",
                    json={"scroll_id": [scroll_id]},
                    **kwargs,
                )
            except requests.exceptions.RequestException:
                pass
    return existing_ids


def sync_video_comments_to_es(
    video_id: str,
    status: str,
    ndjson_path: str | None,
    index_name: str,
    es_url: str = ELASTICSEARCH_URL,
) -> tuple[int, int]:
    """
    1動画分のコメントをESへ同期する（upsert + 削除されたコメントの差分削除）。

    Returns:
        (upserted_count, deleted_count)
    """
    upserted_count = 0
    current_ids: set[str] = set()

    if status == "ok":
        if not ndjson_path or not os.path.isfile(ndjson_path):
            raise FileNotFoundError(f"NDJSON file not found for {video_id}: {ndjson_path}")
        docs, current_ids = read_ndjson_docs(ndjson_path)
        for payload in build_index_bulk_chunks(docs, index_name):
            upserted_count += execute_bulk(payload, es_url=es_url)
    elif status not in ("empty", "purge"):
        raise ValueError(f"Unknown sync status for {video_id}: {status}")

    existing_ids = fetch_existing_comment_ids(video_id, index_name, es_url=es_url)
    stale_ids = sorted(existing_ids - current_ids)
    deleted_count = 0
    if stale_ids:
        for payload in build_delete_bulk_chunks(stale_ids, index_name):
            execute_bulk(payload, es_url=es_url)
            deleted_count += len(payload.strip().splitlines())

    return upserted_count, deleted_count


def purge_expired_comments(
    index_name: str,
    ttl_days: int = COMMENTS_TTL_DAYS,
    now: datetime | None = None,
    es_url: str = ELASTICSEARCH_URL,
) -> int:
    """
    安全網: fetchedAt が ttl_days 日より古いドキュメントを ES から削除する。
    fetchedAt が未設定の既存ドキュメントは初回ローテーション完了まで保護するため対象外。
    """
    now_utc = now or datetime.now(timezone.utc)
    cutoff_iso = (now_utc - timedelta(days=ttl_days)).isoformat()
    headers = _get_auth_headers("application/json")
    response = requests.post(
        f"{es_url}/{index_name}/_delete_by_query",
        params={"conflicts": "proceed"},
        json={
            "query": {
                "range": {
                    "fetchedAt": {"lt": cutoff_iso}
                }
            }
        },
        headers=headers,
        verify=ELASTICSEARCH_CA,
        timeout=120,
    )
    response.raise_for_status()
    return int(response.json().get("deleted", 0))


def _remove_file_if_exists(path: str | None) -> None:
    if path and os.path.exists(path):
        os.remove(path)


def _move_local_file(source_path: str | None, destination_dir: str | None) -> None:
    if not source_path or not os.path.exists(source_path):
        return
    if not destination_dir:
        print(f"Warning: Destination directory not set. Cannot move {os.path.basename(source_path)}")
        return
    try:
        os.makedirs(destination_dir, exist_ok=True)
        destination_path = os.path.join(destination_dir, os.path.basename(source_path))
        shutil.move(source_path, destination_path)
        print(f"Moved {os.path.basename(source_path)} to {destination_dir}")
    except Exception as e:
        print(f"Error moving file {source_path} to {destination_dir}: {e}")


def cleanup_local_comment_artifacts(
    processed_dir: str | None,
    error_dir: str | None,
    error_ttl_days: int = COMMENTS_TTL_DAYS,
    now: datetime | None = None,
) -> tuple[int, int]:
    """
    30日ルール準拠のため、ローカルに残存する処理済みファイル（全件）と
    error_ttl_days 日を超過したエラーファイルを削除する。
    """
    removed_processed = 0
    if processed_dir and os.path.isdir(processed_dir):
        for filename in os.listdir(processed_dir):
            if filename.endswith(('.json', '.ndjson')):
                path = os.path.join(processed_dir, filename)
                if os.path.isfile(path):
                    os.remove(path)
                    removed_processed += 1

    removed_errors = 0
    if error_dir and os.path.isdir(error_dir):
        now_ts = (now or datetime.now(timezone.utc)).timestamp()
        cutoff_ts = now_ts - error_ttl_days * 86400
        for filename in os.listdir(error_dir):
            if filename.endswith(('.json', '.ndjson')):
                path = os.path.join(error_dir, filename)
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff_ts:
                    os.remove(path)
                    removed_errors += 1

    return removed_processed, removed_errors


def discover_sync_tasks(comments_dir: str) -> list[dict]:
    """
    comments/ ディレクトリから処理対象タスクを収集する。
    *_sync.json を優先し、*_sync.json が存在しない単独の *_comments.ndjson も後方互換で扱う。
    """
    tasks: list[dict] = []
    covered_ndjson: set[str] = set()

    entries = sorted(os.listdir(comments_dir))
    for filename in entries:
        if not filename.endswith(SYNC_META_SUFFIX):
            continue
        meta_path = os.path.join(comments_dir, filename)
        if not os.path.isfile(meta_path):
            continue
        with open(meta_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        ndjson_name = meta.get('ndjsonFile')
        ndjson_path = os.path.join(comments_dir, ndjson_name) if ndjson_name else None
        if ndjson_name:
            covered_ndjson.add(ndjson_name)
        tasks.append({
            'video_id': meta['videoId'],
            'status': meta['status'],
            'synced_at': meta.get('syncedAt') or datetime.now(timezone.utc).isoformat(),
            'meta_path': meta_path,
            'ndjson_path': ndjson_path,
            'has_api_comment_count': 'apiCommentCount' in meta,
            'api_comment_count': meta.get('apiCommentCount'),
        })

    # 後方互換: *_sync.json なしで単独配置された *_comments.ndjson
    for filename in entries:
        if not filename.endswith(('.json', '.ndjson')) or filename.endswith(SYNC_META_SUFFIX):
            continue
        if filename in covered_ndjson:
            continue
        file_path = os.path.join(comments_dir, filename)
        if not os.path.isfile(file_path) or os.path.getsize(file_path) == 0:
            continue
        video_id = filename[:-len(COMMENTS_NDJSON_SUFFIX)] if filename.endswith(COMMENTS_NDJSON_SUFFIX) else None
        tasks.append({
            'video_id': video_id,
            'status': 'ok',
            'synced_at': datetime.now(timezone.utc).isoformat(),
            'meta_path': None,
            'ndjson_path': file_path,
        })

    return tasks


def process_sync_task(
    task: dict,
    index_name: str,
    state_lock: threading.Lock,
    sync_state: dict,
    error_dir: str | None = LOCAL_COMMENTS_ERROR_DIR,
    es_url: str = ELASTICSEARCH_URL,
) -> str:
    video_id = task['video_id']
    status = task['status']
    ndjson_path = task['ndjson_path']
    meta_path = task['meta_path']
    label = video_id or (os.path.basename(ndjson_path) if ndjson_path else 'unknown')

    try:
        if video_id:
            upserted, deleted = sync_video_comments_to_es(
                video_id=video_id,
                status=status,
                ndjson_path=ndjson_path,
                index_name=index_name,
                es_url=es_url,
            )
            with state_lock:
                prev_entry = sync_state.get(video_id)
                new_entry = {
                    'last_synced_at': task['synced_at'],
                    'status': status,
                }
                if task.get('has_api_comment_count'):
                    new_entry['api_comment_count'] = task['api_comment_count']
                elif isinstance(prev_entry, dict) and 'api_comment_count' in prev_entry:
                    new_entry['api_comment_count'] = prev_entry['api_comment_count']
                sync_state[video_id] = new_entry
        else:
            # video_id が特定できないレガシーファイルのみ単純upsert
            payload = generate_bulk_payload(ndjson_path, index_name)
            if not payload:
                raise ValueError(f"Empty or unreadable file: {label}")
            upserted = execute_bulk(payload, es_url=es_url)
            deleted = 0

        # ES反映成功後、30日ルール準拠のためローカルの一時ファイルを削除する
        _remove_file_if_exists(ndjson_path)
        _remove_file_if_exists(meta_path)
        return f"Success: {label} (status={status}, upserted={upserted}, deleted={deleted})"

    except Exception as e:
        _move_local_file(ndjson_path, error_dir)
        _move_local_file(meta_path, error_dir)
        return f"Failed: {label} - {type(e).__name__}: {e}"


def main():
    if not LOCAL_COMMENTS_DIR or not os.path.isdir(LOCAL_COMMENTS_DIR):
        print("Error: LOCAL_COMMENTS_DIR is not set or not a valid directory.")
        return

    index_ready = create_index_if_not_exists(INDEX_NAME, ELASTICSEARCH_URL)
    if not index_ready:
        print(f"Error: Failed to ensure index '{INDEX_NAME}' exists. Aborting import.")
        return

    tasks = discover_sync_tasks(LOCAL_COMMENTS_DIR)
    sync_state = load_sync_state(SYNC_STATE_PATH) if SYNC_STATE_PATH else {}
    state_lock = threading.Lock()

    if not tasks:
        print("No comment sync tasks to process.")
    else:
        print(f"Found {len(tasks)} video sync tasks. Starting sync to index '{INDEX_NAME}'...")
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = {
                executor.submit(process_sync_task, task, INDEX_NAME, state_lock, sync_state): task
                for task in tasks
            }
            for future in as_completed(futures):
                try:
                    print(future.result())
                except Exception as exc:
                    print(f"An error occurred processing task: {exc}")

        if SYNC_STATE_PATH:
            save_sync_state(SYNC_STATE_PATH, sync_state)
            print(f"Updated sync state: {SYNC_STATE_PATH} ({len(sync_state)} videos tracked)")

    # 安全網: fetchedAt が 29日超の期限切れドキュメントを削除
    try:
        expired_deleted = purge_expired_comments(INDEX_NAME, ttl_days=COMMENTS_TTL_DAYS)
        if expired_deleted:
            print(f"Purged {expired_deleted} expired comments older than {COMMENTS_TTL_DAYS} days.")
    except requests.exceptions.RequestException as e:
        print(f"Warning: Failed to purge expired comments: {e}")

    # ローカルの旧処理済みファイル・期限切れエラーファイルを削除
    removed_processed, removed_errors = cleanup_local_comment_artifacts(
        LOCAL_COMMENTS_PROCESSED_DIR, LOCAL_COMMENTS_ERROR_DIR, error_ttl_days=COMMENTS_TTL_DAYS
    )
    if removed_processed or removed_errors:
        print(
            f"Cleaned local comment artifacts: processed={removed_processed}, expired_errors={removed_errors}"
        )

    print("\nImport process finished.")
    try:
        count_url = f"{ELASTICSEARCH_URL}/{INDEX_NAME}/_count"
        response = requests.get(count_url, headers=_get_auth_headers("application/json"), verify=ELASTICSEARCH_CA)
        if response.ok:
            total_docs = response.json().get('count', 'N/A')
            print(f"Total documents in index '{INDEX_NAME}': {total_docs}")
    except requests.exceptions.RequestException as e:
        print(f"Could not retrieve document count for index '{INDEX_NAME}'. Is Elasticsearch running? Error: {e}")


if __name__ == "__main__":
    main()
