#!/usr/bin/env python3
"""
既存チャットログ（Elasticsearch およびローカル NDJSON/JSON ファイル）から
YouTube Data API 由来の非正規化フィールド `videoTitle` を除去するワンショット移行スクリプト。

既定は dry-run。`--execute` を付けたときのみ変更を行う。

使用例:
  # ES の対象件数確認 (dry-run)
  python patch_script/remove_chatlog_video_title.py --es

  # ES から videoTitle を除去 (本実行、スロットリング付き非同期タスク + 進捗待機)
  python patch_script/remove_chatlog_video_title.py --es --execute --rps 1500 --slices 2

  # ローカル chat_logs/ 配下の対象確認 (dry-run)
  python patch_script/remove_chatlog_video_title.py --files

  # ローカル chat_logs/ 配下から videoTitle を除去 (本実行)
  python patch_script/remove_chatlog_video_title.py --files --execute
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import time

import requests


def _get_es_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("ELASTICSEARCH_API_KEY")
    admin = os.getenv("ELASTICSEARCH_ADMIN")
    password = os.getenv("ELASTICSEARCH_PASSWORD")
    cf_id = os.getenv("CF_CLIENT_ID")
    cf_secret = os.getenv("CF_CLIENT_SECRET")

    if admin and password:
        encoded = base64.b64encode(f"{admin}:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    elif api_key:
        headers["Authorization"] = f"ApiKey {api_key}"
    if cf_id and cf_secret:
        headers["CF-Access-Client-Id"] = cf_id
        headers["CF-Access-Client-Secret"] = cf_secret
    return headers


def _get_es_verify():
    return os.getenv("ELASTICSEARCH_CA") or True


def count_es_docs_with_video_title(es_url: str, index_name: str) -> int:
    resp = requests.post(
        f"{es_url}/{index_name}/_count",
        json={"query": {"exists": {"field": "videoTitle"}}},
        headers=_get_es_headers(),
        verify=_get_es_verify(),
        timeout=60,
    )
    resp.raise_for_status()
    return int(resp.json()["count"])


def run_es_removal(
    es_url: str,
    index_name: str,
    *,
    execute: bool,
    rps: int = 1500,
    slices: str = "2",
    wait: bool = True,
    poll_interval: int = 15,
) -> dict:
    target_count = count_es_docs_with_video_title(es_url, index_name)
    print(f"[ES] index={index_name} docs_with_videoTitle={target_count}", flush=True)
    if not execute or target_count == 0:
        if not execute:
            print("[ES][DRY-RUN] --execute 未指定のため変更しません。", flush=True)
        return {"target_count": target_count, "updated": 0}

    resp = requests.post(
        f"{es_url}/{index_name}/_update_by_query",
        params={
            "conflicts": "proceed",
            "slices": slices,
            "requests_per_second": rps,
            "wait_for_completion": "false",
        },
        json={
            "query": {"exists": {"field": "videoTitle"}},
            "script": {
                "source": "ctx._source.remove('videoTitle')",
                "lang": "painless",
            },
        },
        headers=_get_es_headers(),
        verify=_get_es_verify(),
        timeout=60,
    )
    resp.raise_for_status()
    task_id = resp.json()["task"]
    print(f"[ES] Started async _update_by_query task: {task_id}", flush=True)

    if not wait:
        return {"target_count": target_count, "task_id": task_id}

    while True:
        task_resp = requests.get(
            f"{es_url}/_tasks/{task_id}",
            headers=_get_es_headers(),
            verify=_get_es_verify(),
            timeout=60,
        )
        task_resp.raise_for_status()
        task_data = task_resp.json()
        status = task_data.get("task", {}).get("status", {})
        updated = status.get("updated", 0)
        total = status.get("total", target_count)
        completed = task_data.get("completed", False)
        print(
            f"[ES] task={task_id} completed={completed} updated={updated}/{total}",
            flush=True,
        )
        if completed:
            failures = task_data.get("response", {}).get("failures", [])
            if failures:
                raise RuntimeError(f"Task {task_id} finished with failures: {failures[:5]}")
            remaining = count_es_docs_with_video_title(es_url, index_name)
            print(f"[ES] Completed. remaining docs_with_videoTitle={remaining}", flush=True)
            return {"target_count": target_count, "updated": updated, "remaining": remaining}
        time.sleep(poll_interval)


def strip_video_title_from_file(file_path: str, *, execute: bool) -> tuple[int, int]:
    """
    1つの NDJSON/JSON ファイルから videoTitle キーを除去する。

    Returns:
        (total_lines, modified_lines)
    """
    total_lines = 0
    modified_lines = 0
    out_lines: list[str] = []

    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            total_lines += 1
            try:
                doc = json.loads(stripped)
            except json.JSONDecodeError:
                out_lines.append(line)
                continue
            if isinstance(doc, dict) and "videoTitle" in doc:
                modified_lines += 1
                if execute:
                    doc.pop("videoTitle", None)
                    out_lines.append(json.dumps(doc, ensure_ascii=False) + "\n")
            elif execute:
                out_lines.append(line)

    if execute and modified_lines > 0:
        directory = os.path.dirname(os.path.abspath(file_path))
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as tmp:
                tmp_path = tmp.name
                tmp.writelines(out_lines)
            mode = os.stat(file_path).st_mode & 0o777
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, file_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    return total_lines, modified_lines


def run_files_removal(base_dir: str, *, execute: bool) -> dict:
    subdirs = ("chat_logs", "chat_logs_processed", "chat_logs_error")
    files_scanned = 0
    files_modified = 0
    lines_modified = 0

    for sub in subdirs:
        target_dir = os.path.join(base_dir, sub)
        if not os.path.isdir(target_dir):
            continue
        for filename in sorted(os.listdir(target_dir)):
            if not filename.endswith((".json", ".ndjson")):
                continue
            path = os.path.join(target_dir, filename)
            if not os.path.isfile(path):
                continue
            files_scanned += 1
            _, mod_lines = strip_video_title_from_file(path, execute=execute)
            if mod_lines > 0:
                files_modified += 1
                lines_modified += mod_lines

    mode_label = "EXECUTE" if execute else "DRY-RUN"
    print(
        f"[FILES][{mode_label}] scanned={files_scanned} files_with_videoTitle={files_modified} "
        f"lines_with_videoTitle={lines_modified}",
        flush=True,
    )
    return {
        "files_scanned": files_scanned,
        "files_modified": files_modified,
        "lines_modified": lines_modified,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Remove denormalized videoTitle field from existing chat logs (ES and/or local files)."
    )
    parser.add_argument("--es", action="store_true", help="Target Elasticsearch chat logs index")
    parser.add_argument("--files", action="store_true", help="Target local LOCAL_CHAT_LOGS_DIR files")
    parser.add_argument("--execute", action="store_true", help="Apply modifications (default is dry-run)")
    parser.add_argument("--rps", type=int, default=1500, help="requests_per_second for ES _update_by_query")
    parser.add_argument("--slices", default="2", help="slices for ES _update_by_query (default: 2)")
    parser.add_argument("--no-wait", action="store_true", help="Do not wait for ES async task completion")
    args = parser.parse_args()

    if not args.es and not args.files:
        parser.error("Specify at least one of --es or --files")

    if args.es:
        es_url = os.getenv("ELASTICSEARCH_URL")
        index_name = os.getenv("CHAT_LOGS_INDEX_NAME", "youtube-chat-logs_v3")
        if not es_url:
            print("Error: ELASTICSEARCH_URL is not set.", file=sys.stderr)
            sys.exit(1)
        run_es_removal(
            es_url,
            index_name,
            execute=args.execute,
            rps=args.rps,
            slices=args.slices,
            wait=not args.no_wait,
        )

    if args.files:
        base_dir = os.getenv("LOCAL_CHAT_LOGS_DIR")
        if not base_dir or not os.path.isdir(base_dir):
            print(f"Error: LOCAL_CHAT_LOGS_DIR is not set or invalid: {base_dir}", file=sys.stderr)
            sys.exit(1)
        run_files_removal(base_dir, execute=args.execute)


if __name__ == "__main__":
    main()
