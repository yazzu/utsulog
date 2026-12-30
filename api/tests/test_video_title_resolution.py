from types import SimpleNamespace
from unittest.mock import Mock

from main import fetch_video_titles, search_chat_logs


def test_fetch_video_titles_deduplicates_ids_and_returns_found_titles():
    es = Mock()
    es.mget.return_value = {
        "docs": [
            {"_id": "v1", "found": True, "_source": {"title": "Latest Title 1"}},
            {"_id": "v2", "found": False},
        ]
    }

    titles = fetch_video_titles(es, ["v1", "v2", "v1", None, ""])

    es.mget.assert_called_once_with(index="videos", ids=["v1", "v2"], _source=["title"])
    assert titles == {"v1": "Latest Title 1"}


def test_fetch_video_titles_returns_empty_on_mget_error():
    es = Mock()
    es.mget.side_effect = RuntimeError("es timeout")
    assert fetch_video_titles(es, ["v1"]) == {}


def test_search_chat_logs_resolves_video_title_from_videos_index_not_chatlog_source():
    es = Mock()
    es.search.return_value = {
        "hits": {
            "total": {"value": 2},
            "hits": [
                {
                    "_id": "m1",
                    "_source": {
                        "videoId": "v1",
                        "videoTitle": "Stale Embedded Title",
                        "datetime": "2026-12-30 10:00:00",
                        "elapsedTime": "0:05",
                        "timestamp": 1798592400000,
                        "message": "hello",
                        "type": "chat",
                        "authorName": "alice",
                        "authorChannelId": "UC_VIEWER",
                    },
                },
                {
                    "_id": "m2",
                    "_source": {
                        "videoId": "v_deleted",
                        "videoTitle": "Deleted Video Old Title",
                        "datetime": "2026-12-30 10:01:00",
                        "elapsedTime": "1:05",
                        "timestamp": 1798592460000,
                        "message": "world",
                        "type": "chat",
                        "authorName": "bob",
                        "authorChannelId": "UC_VIEWER_2",
                    },
                },
            ],
        }
    }
    es.mget.return_value = {
        "docs": [
            {"_id": "v1", "found": True, "_source": {"title": "Fresh Title From Videos Index"}},
            {"_id": "v_deleted", "found": False},
        ]
    }
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(es=es)))

    res = search_chat_logs(q="hello", request=req)

    assert res["total"] == 2
    assert res["results"][0]["videoTitle"] == "Fresh Title From Videos Index"
    assert res["results"][1]["videoTitle"] == ""
