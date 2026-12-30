import os
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from elasticsearch import Elasticsearch
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs

# 環境変数からElasticsearchのホストを取得
ELASTICSEARCH_HOST = os.getenv("ELASTICSEARCH_HOST")
ELASTICSEARCH_API_KEY = os.getenv("ELASTICSEARCH_API_KEY")
CF_CLIENT_ID = os.getenv("CF_CLIENT_ID")
CF_CLIENT_SECRET = os.getenv("CF_CLIENT_SECRET")
THUMBNAIL_BASE_URL = os.getenv("THUMBNAIL_BASE_URL")
# タイムゾーンを持たない日時文字列はJST(Asia/Tokyo)として解釈する（batch/vtt_to_csv.pyと同じ規約）
JST = timezone(timedelta(hours=9))
# 環境変数からCORSのオリジンリストを取得。カンマ区切りで複数指定可能。
CORS_ORIGINS = os.getenv("CORS_ORIGINS")
origins = [origin.strip() for origin in CORS_ORIGINS.split(',')]
VIDEOS_INDEX_NAME = os.getenv("VIDEOS_INDEX_NAME")
CHAT_LOGS_INDEX_NAME = os.getenv("CHAT_LOGS_INDEX_NAME")
AUTHOR_ICON_BASE_URL = os.getenv("AUTHOR_ICON_BASE_URL") 
OWNER_CHANNEL_ID = os.getenv("CHANNEL_ID", "UC64MV1Dfq3prs9CccXg09rQ")
SEARCH_TOTAL_HITS = os.getenv("SEARCH_TOTAL_HITS")

from mangum import Mangum

app = FastAPI()
handler = Mangum(app)
# Elasticsearchに接続
if CF_CLIENT_ID:
    es = Elasticsearch(ELASTICSEARCH_HOST, api_key=ELASTICSEARCH_API_KEY,headers={
        "CF-Access-Client-Id": CF_CLIENT_ID,
        "CF-Access-Client-Secret": CF_CLIENT_SECRET
    })
else:
    es = Elasticsearch(ELASTICSEARCH_HOST, api_key=ELASTICSEARCH_API_KEY)

def calculate_thumbnail_url(video_id: str, elapsed_time: str) -> str:
    """
    videoIdとelapsedTimeからサムネイル画像のURLを生成する。
    elapsedTimeは3分ごとに切り捨てられる。
    """
    if not video_id or not elapsed_time:
        return ""

    try:
        parts = list(map(int, elapsed_time.split(':')))
        seconds = 0
        if len(parts) == 3:
            seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
        elif len(parts) == 2:
            seconds = parts[0] * 60 + parts[1]
        elif len(parts) == 1:
            seconds = parts[0]

        # 3分（180秒）単位で切り捨て。秒数がマイナスの場合は0とする。
        if seconds < 0:
            rounded_seconds = 0
        else:
            rounded_seconds = (seconds // 180) * 180
        
        m, s = divmod(rounded_seconds, 60)
        h, m = divmod(m, 60)
        
        timestamp_str = f"{h:02d}{m:02d}{s:02d}"
        filename = f"{video_id}_{timestamp_str}.webp"
        
        # APIサーバーのURLをベースにサムネイルURLを構築
        return f"{THUMBNAIL_BASE_URL}/{filename}"

    except (ValueError, IndexError):
        return ""

def calculate_author_icon_url(author_channel_id: Optional[str]) -> str:
    """
    authorChannelIdから投稿者アイコン画像のURLを生成する。
    YouTube Data API 30日ルール対応のため、アイコン画像は配信者チャンネルのみ保持し、
    視聴者には空文字を返してフロントエンド側でイニシャルアバターを表示させる。
    """
    if not author_channel_id or not AUTHOR_ICON_BASE_URL:
        return ""
    if author_channel_id != OWNER_CHANNEL_ID:
        return ""
    return f"{AUTHOR_ICON_BASE_URL}/{author_channel_id}.webp"


def fetch_video_titles(es_client: Any, video_ids: List[Optional[str]]) -> Dict[str, str]:
    """
    videosインデックスから指定videoId群の最新タイトルを_mgetで一括取得する。
    チャットログに動画タイトルを非正規化保存せず、30日以内に更新・削除される
    videosインデックスを単一の参照元とするため。
    """
    unique_ids = list(dict.fromkeys(vid for vid in video_ids if vid))
    if not unique_ids or es_client is None or not VIDEOS_INDEX_NAME:
        return {}
    try:
        response = es_client.mget(
            index=VIDEOS_INDEX_NAME,
            ids=unique_ids,
            _source=["title"],
        )
    except Exception as e:
        print(f"動画タイトルの取得中にエラーが発生しました: {e}")
        return {}

    titles: Dict[str, str] = {}
    for doc in response.get("docs", []):
        if doc.get("found"):
            title = doc.get("_source", {}).get("title")
            if title:
                titles[doc["_id"]] = title
    return titles

def build_datetime_range_filters(date_from: Optional[str], date_to: Optional[str]) -> List[Dict[str, Any]]:
    """
    date_from/date_toは常に完全なISO日時文字列(例 "2026-07-10T22:00:00")として渡される前提。
    date_from -> gte、date_to -> lte（そのまま、日単位の補正は行わない）。
    オフセットを持たない日時文字列は、サーバーのシステムタイムゾーンではなく
    JST(Asia/Tokyo)として解釈する（フロントエンドはブラウザのローカル時刻の
    数値をそのまま送ってくるため。batch/vtt_to_csv.pyと同じ規約）。
    パースに失敗した値は無視する。
    """
    filters: List[Dict[str, Any]] = []
    if date_from:
        try:
            dt_from = datetime.fromisoformat(date_from)
            if dt_from.tzinfo is None:
                dt_from = dt_from.replace(tzinfo=JST)
            ts_from = int(dt_from.timestamp() * 1000)
            filters.append({"range": {"timestamp": {"gte": ts_from}}})
        except ValueError:
            pass
    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to)
            if dt_to.tzinfo is None:
                dt_to = dt_to.replace(tzinfo=JST)
            ts_to = int(dt_to.timestamp() * 1000)
            filters.append({"range": {"timestamp": {"lte": ts_to}}})
        except ValueError:
            pass
    return filters

@app.on_event("startup")
async def startup_event():
    app.state.es = es

# CORSミドルウェアの設定
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def read_root():
    return {"message": "Utsulog API"}


def build_video_list_query() -> Dict[str, Any]:
    """Return only completed live broadcasts for the chat-search video list."""
    return {
        "bool": {
            "filter": [
                {"term": {"membersOnly": False}},
            ],
            "should": [
                {"bool": {"filter": [
                    {"term": {"isLive": True}},
                    {"exists": {"field": "actualEndTime"}}
                ]}},
                # Rows created before isLive was introduced were already limited
                # to completed broadcasts. Keep them visible during migration.
                {"bool": {
                    "must_not": [{"exists": {"field": "isLive"}}],
                    "filter": [{"exists": {"field": "actualStartTime"}}]
                }}
            ],
            "minimum_should_match": 1
        }
    }


@app.get("/videos")
def get_videos(request: Request):
    """
    Elasticsearchから動画のリストを取得するエンドポイント。
    video_urlからvideoIdを抽出し、重複を除外する。
    """
    es = request.app.state.es
    if es is None:
        raise HTTPException(status_code=503, detail="Elasticsearch service is unavailable.")

    search_query = {
        "query": build_video_list_query(),
        "sort": [
            {
                "actualStartTime.keyword": {
                    "order": "desc"
                }
            }
        ],
        "size": 1000 # 取得する動画の最大数
    }

    try:
        response = es.search(
            index=VIDEOS_INDEX_NAME, 
            query=search_query["query"],
            sort=search_query["sort"],
            size=search_query["size"]
        )
        
        videos = []
        for hit in response["hits"]["hits"]:
            source = hit["_source"]
            video_url = source.get("video_url")
            if not video_url:
                continue
            
            try:
                parsed_url = urlparse(video_url)
                # YouTubeのURLから 'v' パラメータを抽出
                video_id = parse_qs(parsed_url.query).get('v', [None])[0]
                if not video_id:
                    continue
            except (KeyError, IndexError):
                continue

            video = {
                "videoId": video_id,
                "title": source.get("title"),
                "thumbnail_url": source.get("thumbnail_url"),
                "actualStartTime": source.get("actualStartTime"),
            }
            videos.append(video)
            
        return {"videos": videos}

    except Exception as e:
        print(f"動画リストの取得中にエラーが発生しました: {e}")
        raise HTTPException(status_code=500, detail="動画リストの取得中にエラーが発生しました。")

@app.get("/search")
def search_chat_logs(
    q: str = "", 
    from_: int = 0, 
    exact: bool = False, 
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    author_name: Optional[str] = None,
    video_id: Optional[str] = None,
    message_type: str = "all",
    sort_order: str = "desc",
    request: Request = None
):
    """
    Elasticsearchを使用してチャットログを検索するエンドポイント。
    ページネーション、完全一致検索、日付範囲フィルター、動画IDフィルターをサポート。
    """
    es = request.app.state.es
    if es is None:
        raise HTTPException(status_code=503, detail="Elasticsearch service is unavailable.")

    must_clauses = []
    # キーワード検索のクエリ部分
    if q:
        if exact:
            must_clauses.append({
                "match_phrase": {
                    "message": q
                }
            })
        else:
            must_clauses.append({
                "multi_match": {
                    "query": q,
                    "fields": ["message", "author"]
                }
            })

    # フィルターの部分
    filters = build_datetime_range_filters(date_from, date_to)

    if author_name:
        # author_nameからauthorChannelIdを特定するためのAggregationクエリ
        # 同一人物が異なる名前（表示名とハンドル名など）で保存されている場合でも、
        # authorChannelIdを通じて全て取得できるようにする。
        try:
            agg_response = es.search(
                index=CHAT_LOGS_INDEX_NAME,
                size=0,
                query={
                    "term": {
                        "authorName.keyword": author_name
                    }
                },
                aggregations={
                    "channel_ids": {
                        "terms": {
                            "field": "authorChannelId.keyword",
                            "size": 10
                        }
                    }
                }
            )
            
            buckets = agg_response.get("aggregations", {}).get("channel_ids", {}).get("buckets", [])
            channel_ids = [b["key"] for b in buckets]
            
            if channel_ids:
                # 特定されたIDのいずれかに一致すればOK
                filters.append({"terms": {"authorChannelId.keyword": channel_ids}})
            else:
                # IDが見つからない場合は従来通り名前で検索
                filters.append({"term": {"authorName.keyword": author_name}})
                
        except Exception as e:
            print(f"Error during author aggregation: {e}")
            # エラー時はフォールバックとして名前で検索
            filters.append({"term": {"authorName.keyword": author_name}})

    if video_id:
        filters.append({"term": {"videoId.keyword": video_id}})

    if message_type and message_type != "all":
        filters.append({"term": {"type.keyword": message_type}})

    # Elasticsearchの検索クエリ全体を構築
    search_query = {
        "from": from_,
        "query": {
            "bool": {
                "must": must_clauses,
                "filter": filters
            }
        },
        "sort": [
            {
                "timestamp": {
                    "order": sort_order
                }
            }
        ],
        "size": 100 # 1回あたりの取得件数
    }

    try:
        response = es.search(
            index=CHAT_LOGS_INDEX_NAME,
            from_=search_query["from"],
            query=search_query["query"],
            sort=search_query["sort"],
            size=search_query["size"],
            track_total_hits=SEARCH_TOTAL_HITS
        )
        
        # 総ヒット件数を取得
        total_hits = response["hits"]["total"]["value"]
        hits = response["hits"]["hits"]
        video_titles = fetch_video_titles(
            es, [hit["_source"].get("videoId") for hit in hits]
        )
        
        # フロントエンド向けの形式にレスポンスを整形
        results = []
        for hit in hits:
            source = hit["_source"]
            hit_video_id = source.get("videoId")
            thumbnail_url = calculate_thumbnail_url(hit_video_id, source.get("elapsedTime"))
            author_icon_url = calculate_author_icon_url(source.get("authorChannelId"))
            result = {
                "id": hit["_id"],
                "videoId": hit_video_id,
                "videoTitle": video_titles.get(hit_video_id, "") if hit_video_id else "",
                "datetime": source.get("datetime"),
                "elapsedTime": source.get("elapsedTime"),
                "timestampSec": source.get("timestamp"),
                "message": source.get("message"),
                "type": source.get("type"),
                "author": source.get("authorName"),
                "authorChannelId": source.get("authorChannelId"),
                "authorIconUrl": author_icon_url,
                "thumbnailUrl": thumbnail_url,
            }
            results.append(result)
            
        return {"total": total_hits, "results": results}

    except Exception as e:
        print(f"検索中にエラーが発生しました: {e}")
        raise HTTPException(status_code=500, detail="検索処理中にエラーが発生しました。")
