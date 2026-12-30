import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "patch_script"))

import convert_chat_to_ndjson
import remove_chatlog_video_title


def test_convert_raw_chat_omits_video_title():
    converted = convert_chat_to_ndjson.convert_raw_chat_to_ndjson(
        {
            "message_id": "m1",
            "message": "こんにちは",
            "message_type": "text_message",
            "timestamp": 1700000000000000,
            "time_text": "0:10",
            "author": {"name": "alice", "id": "UC_ALICE"},
        },
        "vid1",
        "Should Not Be Embedded",
    )
    assert converted["videoId"] == "vid1"
    assert "videoTitle" not in converted


def test_run_files_removal_dry_run_and_execute(tmp_path):
    processed = tmp_path / "chat_logs_processed"
    processed.mkdir()
    sample = processed / "vid1.json"
    lines = [
        {"id": "1", "videoId": "vid1", "videoTitle": "Old Title", "message": "hello"},
        {"id": "2", "videoId": "vid1", "message": "already clean"},
    ]
    sample.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    dry = remove_chatlog_video_title.run_files_removal(str(tmp_path), execute=False)
    assert dry == {"files_scanned": 1, "files_modified": 1, "lines_modified": 1}
    assert "Old Title" in sample.read_text(encoding="utf-8")

    real = remove_chatlog_video_title.run_files_removal(str(tmp_path), execute=True)
    assert real == {"files_scanned": 1, "files_modified": 1, "lines_modified": 1}
    rewritten = [json.loads(line) for line in sample.read_text(encoding="utf-8").splitlines()]
    assert rewritten == [
        {"id": "1", "videoId": "vid1", "message": "hello"},
        {"id": "2", "videoId": "vid1", "message": "already clean"},
    ]


def test_run_es_removal_dry_run_and_execute():
    count_resp_before = Mock()
    count_resp_before.json.return_value = {"count": 100}
    count_resp_before.raise_for_status.return_value = None

    with patch.object(remove_chatlog_video_title.requests, "post", return_value=count_resp_before) as mock_post:
        res = remove_chatlog_video_title.run_es_removal("http://es", "youtube-chat-logs_v3", execute=False)
    assert res == {"target_count": 100, "updated": 0}
    assert mock_post.call_count == 1

    ubq_resp = Mock()
    ubq_resp.json.return_value = {"task": "node1:123"}
    ubq_resp.raise_for_status.return_value = None

    count_resp_after = Mock()
    count_resp_after.json.return_value = {"count": 0}
    count_resp_after.raise_for_status.return_value = None

    task_resp = Mock()
    task_resp.json.return_value = {
        "completed": True,
        "task": {"status": {"updated": 100, "total": 100}},
        "response": {"failures": []},
    }
    task_resp.raise_for_status.return_value = None

    with (
        patch.object(
            remove_chatlog_video_title.requests,
            "post",
            side_effect=[count_resp_before, ubq_resp, count_resp_after],
        ) as mock_post,
        patch.object(remove_chatlog_video_title.requests, "get", return_value=task_resp),
    ):
        res = remove_chatlog_video_title.run_es_removal(
            "http://es", "youtube-chat-logs_v3", execute=True, rps=1000, slices="2", poll_interval=0
        )

    assert res == {"target_count": 100, "updated": 100, "remaining": 0}
    ubq_call = mock_post.call_args_list[1]
    assert ubq_call.args[0] == "http://es/youtube-chat-logs_v3/_update_by_query"
    assert ubq_call.kwargs["json"]["script"]["source"] == "ctx._source.remove('videoTitle')"
