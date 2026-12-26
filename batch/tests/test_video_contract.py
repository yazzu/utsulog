import json
from unittest.mock import Mock

import pytest
import requests

from get_videos import collect, get_video_details, load_previous, write_to_ndjson
from get_comments import load_videos
from import_videos import generate_bulk_payload_from_chunk, create_index_if_not_exists, load_index_videos
from video_membership import classify_player, get_membership, get_video_access
from video_policy import is_completed_live
from video_filename import build_video_filename, MAX_VIDEO_FILENAME_BYTES


def item(video_id, live=None):
    row = {'id': video_id, 'snippet': {'title': video_id, 'thumbnails': {},
                                     'publishedAt': '2026-09-01T00:00:00Z'}}
    if live is not None:
        row['liveStreamingDetails'] = live
    return row


def youtube(items):
    api = Mock()
    api.videos.return_value.list.return_value.execute.return_value = {'items': items}
    return api


def payload_doc(row):
    return json.loads(generate_bulk_payload_from_chunk([json.dumps(row)], 'videos').splitlines()[1])['doc']


def test_live_states_and_all_video_comment_input(tmp_path):
    api = youtube([item('upload'), item('scheduled', {}),
                   item('active', {'actualStartTime': '2026-09-01T01:00:00Z'}),
                   item('ended', {'actualStartTime': '2026-09-01T01:00:00Z',
                                  'actualEndTime': '2026-09-01T02:00:00Z'})])
    rows = get_video_details(api, ['upload', 'scheduled', 'active', 'ended'])
    assert [row['isLive'] for row in rows] == [False, True, True, True]
    assert [is_completed_live(row) for row in rows] == [False, False, False, True]
    assert rows[0]['actualStartTime'] is None and rows[0]['actualEndTime'] is None
    assert rows[-1]['actualEndTime'] == '20260901110000'
    api.videos.return_value.list.assert_called_once_with(
        part='snippet,liveStreamingDetails', id='upload,scheduled,active,ended')
    path = tmp_path / 'videos.ndjson'
    write_to_ndjson(rows, path)
    assert len(load_videos(path)) == 4
    assert len(load_previous(path)) == 4


def test_collect_keeps_all_video_types_and_checks_membership():
    api = youtube([item('upload'), item('scheduled', {}),
                   item('active', {'actualStartTime': '2026-09-01T01:00:00Z'}),
                   item('ended', {'actualStartTime': '2026-09-01T01:00:00Z',
                                  'actualEndTime': '2026-09-01T02:00:00Z'})])
    membership = Mock(return_value=(False, 'test'))

    rows = collect(api, ['upload', 'scheduled', 'active', 'ended'], {},
                   membership=membership)

    assert [row['video_url'].split('=')[-1] for row in rows] == [
        'upload', 'scheduled', 'active', 'ended'
    ]
    assert [call.args[0] for call in membership.call_args_list] == [
        'upload', 'scheduled', 'active', 'ended'
    ]


def test_unfinished_live_is_retained_when_player_has_no_end(monkeypatch):
    monkeypatch.setattr(
        'get_videos.get_video_access',
        lambda _: (False, 'watch_player_anonymous_playable', None),
    )

    row = collect(youtube([item('active', {
        'actualStartTime': '2026-09-01T01:00:00Z',
    })]), ['active'], {})[0]

    assert row['isLive'] is True
    assert row['actualStartTime'] == '20260901100000'
    assert row['actualEndTime'] is None
    assert row['membersOnly'] is False


def test_members_only_archive_uses_player_end_when_data_api_omits_it(monkeypatch):
    player = {
        'videoDetails': {'videoId': 'ykmsXIUyAnE'},
        'playabilityStatus': {
            'status': 'UNPLAYABLE',
            'reason': 'Join this channel to get access to members-only content like this video, and other exclusive perks.',
            'errorScreen': {'playerLegacyDesktopYpcOfferRenderer': {'offerId': 'sponsors_only_video'}},
        },
        'microformat': {'playerMicroformatRenderer': {'liveBroadcastDetails': {
            'isLiveNow': False,
            'startTimestamp': '2026-01-18T08:31:22+00:00',
            'endTimestamp': '2026-01-18T09:40:19+00:00',
        }}},
    }
    response = Mock(status_code=200, headers={},
                    text='var ytInitialPlayerResponse = ' + json.dumps(player) + ';')
    monkeypatch.setattr('video_membership._wait', lambda *args: None)
    monkeypatch.setattr('video_membership.requests.get', Mock(return_value=response))

    assert get_video_access('ykmsXIUyAnE') == (
        True, 'watch_player_members_only', '2026-01-18T09:40:19+00:00')
    monkeypatch.setattr('get_videos.get_video_access', lambda _: get_video_access('ykmsXIUyAnE'))
    row = collect(youtube([item('ykmsXIUyAnE', {
        'actualStartTime': '2026-01-18T08:31:22Z',
    })]), ['ykmsXIUyAnE'], {})[0]
    assert row['membersOnly'] is True
    assert row['membersOnlyEvidence'] == 'watch_player_members_only'
    assert row['actualEndTime'] == '20260118184019'


@pytest.mark.parametrize('verdict', [True, False, None])
def test_membership_updates_preserve_status_and_unknown_flags(verdict):
    previous = {'v': {'title': 'old', 'membersOnly': True, 'isLive': True,
                       'thumbnail_created': False}}
    row = collect(youtube([item('v')]), ['v', 'v'], previous,
                  membership=lambda _: (verdict, 'test'))[0]
    stored = {'membersOnly': True, 'thumbnail_created': True}
    stored.update(payload_doc(row))
    assert stored['membersOnly'] is (True if verdict is None else verdict)
    assert stored['thumbnail_created'] is True
    assert stored['isLive'] is False
    assert row['membersOnly'] is verdict


def test_missing_api_item_does_not_clear_live_or_times():
    row = collect(youtube([]), ['v'], {'v': {'title': 'old', 'isLive': True}},
                  membership=lambda _: (None, 'unavailable'))[0]
    assert row['title'] == 'old'
    assert row['videoDetailsStatus'] == 'unavailable'
    assert 'isLive' not in payload_doc(row)
    assert 'actualStartTime' not in row


def test_api_failure_does_not_replace_file(tmp_path):
    path = tmp_path / 'videos.ndjson'
    path.write_text('previous output')
    api = youtube([])
    api.videos.return_value.list.return_value.execute.side_effect = RuntimeError('quota')
    with pytest.raises(RuntimeError):
        write_to_ndjson(collect(api, ['v'], {}), path)
    assert path.read_text() == 'previous output'


@pytest.mark.parametrize('old,new', [(True, False), (False, True)])
def test_public_scope_changes_and_idempotent_upsert(old, new):
    store = {'v': {'membersOnly': old, 'downloaded': True, 'title': 'original'}}
    row = collect(youtube([item('v')]), ['v'], {}, membership=lambda _: (new, 'test'))[0]
    payload = generate_bulk_payload_from_chunk([json.dumps(row)], 'videos').splitlines()
    for _ in range(2):
        action, update = map(json.loads, payload)
        assert update['doc_as_upsert'] is True
        store[action['update']['_id']].update(update['doc'])
    assert len(store) == 1
    assert store['v']['membersOnly'] is new and store['v']['downloaded'] is True


@pytest.mark.parametrize('status,reason,expected', [
    ('OK', '', False),
    ('UNPLAYABLE', 'Join this channel to get access to members-only content like this video, and other exclusive perks.', True),
    ('UNPLAYABLE', "This video is available to this channel's members on level: member", True),
    ('LOGIN_REQUIRED', 'Sign in to confirm your age', None),
    ('ERROR', 'Video unavailable', None),
    ('UNPLAYABLE', 'This video is private', None),
])
def test_membership_evidence(status, reason, expected):
    assert classify_player({'videoDetails': {'videoId': 'v'},
                            'playabilityStatus': {'status': status, 'reason': reason}}, 'v')[0] is expected


def test_title_is_not_membership_evidence_and_wrong_video_is_unknown():
    player = {'videoDetails': {'videoId': 'v', 'title': "This video is available to this channel's members"},
              'playabilityStatus': {'status': 'UNPLAYABLE'}}
    assert classify_player(player, 'v')[0] is None
    player['playabilityStatus']['status'] = 'OK'
    assert classify_player(player, 'other')[0] is None


def test_watch_failure_and_parser(monkeypatch):
    monkeypatch.setattr('video_membership._wait', lambda *args: None)
    get = Mock(side_effect=requests.Timeout)
    monkeypatch.setattr('video_membership.requests.get', get)
    assert get_membership('v')[0] is None
    get.side_effect = None
    get.return_value.status_code = 200
    get.return_value.text = 'var ytInitialPlayerResponse = ' + json.dumps({
        'videoDetails': {'videoId': 'v'}, 'playabilityStatus': {'status': 'OK'}}) + ';'
    assert get_membership('v')[0] is False
    get.return_value.text = '<html>consent</html>'
    assert get_membership('v')[0] is None


def test_existing_index_mapping_and_failure(monkeypatch):
    head, put = Mock(), Mock()
    head.return_value.status_code = 200
    monkeypatch.setattr('import_videos.requests.head', head)
    monkeypatch.setattr('import_videos.requests.put', put)
    create_index_if_not_exists('videos', 'http://es')
    assert put.call_args.args[0] == 'http://es/videos/_mapping'
    assert put.call_args.kwargs['json']['properties']['membersOnly'] == {'type': 'boolean'}
    put.return_value.raise_for_status.side_effect = requests.HTTPError('mapping conflict')
    with pytest.raises(requests.HTTPError):
        create_index_if_not_exists('videos', 'http://es')


def test_index_only_backfill_scroll(monkeypatch):
    post, delete = Mock(), Mock()
    first, second = Mock(), Mock()
    first.json.return_value = {'_scroll_id': 's', 'hits': {'hits': [
        {'_id': 'index-only', '_source': {'title': 'retained'}}]}}
    second.json.return_value = {'_scroll_id': 's', 'hits': {'hits': []}}
    post.side_effect = [first, second]
    monkeypatch.setattr('import_videos.requests.post', post)
    monkeypatch.setattr('import_videos.requests.delete', delete)
    assert load_index_videos()['index-only']['title'] == 'retained'
    delete.assert_called_once()


def test_download_skips_unfinished_and_regular_videos(tmp_path, monkeypatch):
    from dl_video import download_video
    downloader = Mock()
    monkeypatch.setattr('dl_video.yt_dlp.YoutubeDL', downloader)
    for row in ({'isLive': False}, {'isLive': True}, {}):
        download_video(row, str(tmp_path))
    downloader.assert_not_called()


def test_download_skips_members_only_video(tmp_path, monkeypatch, capsys):
    from dl_video import download_video
    downloader = Mock()
    monkeypatch.setattr('dl_video.yt_dlp.YoutubeDL', downloader)

    download_video({
        'isLive': True,
        'actualStartTime': '20260914205957',
        'actualEndTime': '20260915000000',
        'membersOnly': True,
        'videoId': 'qmQ4VJ5TfxY',
        'video_url': 'https://www.youtube.com/watch?v=qmQ4VJ5TfxY',
        'title': 'members-only stream',
    }, str(tmp_path))

    downloader.assert_not_called()
    assert 'Skipping members-only video: members-only stream' in capsys.readouterr().out


def test_download_skips_existing_video_id_with_different_title(tmp_path, monkeypatch):
    from dl_video import download_video
    existing = tmp_path / '20260914205957_[video-id]_legacy-long-title.mp4'
    existing.touch()
    downloader = Mock()
    monkeypatch.setattr('dl_video.yt_dlp.YoutubeDL', downloader)

    download_video({
        'isLive': True,
        'actualStartTime': '20260914205957',
        'actualEndTime': '20260915000000',
        'videoId': 'video-id',
        'video_url': 'https://www.youtube.com/watch?v=video-id',
        'title': 'new title that produces a different filename',
    }, str(tmp_path))

    downloader.assert_not_called()


def test_download_opts_use_top_level_deno_js_runtime(tmp_path):
    from dl_video import build_ydl_opts
    opts = build_ydl_opts(str(tmp_path / 'video.mp4'))
    assert opts['js_runtimes'] == {'deno': {}}
    assert 'extractor_args' not in opts
    assert opts['retries'] >= 3
    assert opts['fragment_retries'] >= 3
    assert opts['extractor_retries'] >= 2


def test_download_retries_and_succeeds_after_transient_error(tmp_path, monkeypatch, capsys):
    from dl_video import download_video
    created_opts = []
    waits = []
    attempts = {'count': 0}

    class FakeYoutubeDL:
        def __init__(self, opts):
            created_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def download(self, urls):
            attempts['count'] += 1
            if attempts['count'] < 2:
                raise RuntimeError('HTTP Error 403: Forbidden')

    monkeypatch.setattr('dl_video.yt_dlp.YoutubeDL', FakeYoutubeDL)
    monkeypatch.setattr('dl_video._wait', waits.append)

    download_video({
        'isLive': True,
        'actualStartTime': '20261221210029',
        'actualEndTime': '20261222000427',
        'videoId': 'ZvrDK0ERrs4',
        'video_url': 'https://www.youtube.com/watch?v=ZvrDK0ERrs4',
        'title': 'test stream',
    }, str(tmp_path), max_attempts=3, retry_delays=(5, 15))

    assert attempts['count'] == 2
    assert len(created_opts) == 2
    assert created_opts[0]['js_runtimes'] == {'deno': {}}
    assert waits == [5]
    out = capsys.readouterr().out
    assert 'Attempt 1/3 failed' in out
    assert 'Finished downloading:' in out


def test_download_logs_error_after_exhausting_retries(tmp_path, monkeypatch, capsys):
    from dl_video import download_video
    waits = []

    class FailingYoutubeDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def download(self, urls):
            raise RuntimeError('HTTP Error 403: Forbidden')

    monkeypatch.setattr('dl_video.yt_dlp.YoutubeDL', FailingYoutubeDL)
    monkeypatch.setattr('dl_video._wait', waits.append)

    download_video({
        'isLive': True,
        'actualStartTime': '20261221210029',
        'actualEndTime': '20261222000427',
        'videoId': 'ZvrDK0ERrs4',
        'video_url': 'https://www.youtube.com/watch?v=ZvrDK0ERrs4',
        'title': 'test stream',
    }, str(tmp_path), max_attempts=3, retry_delays=(5, 15))

    assert waits == [5, 15]
    out = capsys.readouterr().out
    assert 'Attempt 1/3 failed' in out
    assert 'Attempt 2/3 failed' in out
    assert 'An error occurred while downloading test stream: HTTP Error 403: Forbidden' in out


def test_video_filename_leaves_room_for_downloader_suffixes():
    filename = build_video_filename(
        '20260914205957', '_wEeQejGDy8',
        '【トルネコの大冒険】' * 30,
    )
    assert len(filename.encode('utf-8')) <= MAX_VIDEO_FILENAME_BYTES
    assert filename.startswith('20260914205957_[_wEeQejGDy8]_')
    assert filename.endswith('.mp4')
    filename.encode('utf-8')


def test_failed_api_details_do_not_overwrite_existing_metadata():
    row = {'video_url': 'https://www.youtube.com/watch?v=v', 'title': 'stale',
           'videoDetailsStatus': 'unavailable', 'membersOnly': True}
    assert 'title' not in payload_doc(row)
    assert payload_doc(row)['membersOnly'] is True


def test_collect_skips_unchanged_confirmed_videos_and_checks_new_unknown_and_upload_changes():
    previous = {
        'public_cached': {
            'title': 'old public',
            'membersOnly': False,
            'membersOnlyEvidence': 'watch_player_anonymous_playable',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
            'thumbnail_created': True,
        },
        'member_cached': {
            'title': 'old member',
            'membersOnly': True,
            'membersOnlyEvidence': 'watch_player_members_only',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
        },
        'unknown_prev': {
            'title': 'unknown',
            'membersOnly': None,
            'membersOnlyEvidence': 'watch_player_unknown',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
        },
        'public_dropped': {
            'title': 'became members-only',
            'membersOnly': False,
            'membersOnlyEvidence': 'watch_player_anonymous_playable',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
        },
        'member_published': {
            'title': 'became public',
            'membersOnly': True,
            'membersOnlyEvidence': 'watch_player_members_only',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
        },
        'unfinished_live': {
            'title': 'still live',
            'membersOnly': False,
            'membersOnlyEvidence': 'watch_player_anonymous_playable',
            'membersOnlyCheckedAt': '2026-12-20T00:00:00+00:00',
        },
    }
    api = youtube([
        item('new_video'),
        item('public_cached'),
        item('member_cached'),
        item('unknown_prev'),
        item('public_dropped'),
        item('member_published'),
        item('unfinished_live', {'actualStartTime': '2026-12-26T00:00:00Z'}),
    ])
    upload_ids = {'new_video', 'public_cached', 'unknown_prev', 'member_published', 'unfinished_live'}
    checked = []

    def fake_membership(vid):
        checked.append(vid)
        if vid == 'public_dropped':
            return True, 'watch_player_members_only'
        return False, 'watch_player_anonymous_playable'

    rows = {
        row['video_url'].split('=')[-1]: row
        for row in collect(
            api,
            ['new_video', 'public_cached', 'member_cached', 'unknown_prev',
             'public_dropped', 'member_published', 'unfinished_live'],
            previous,
            membership=fake_membership,
            upload_ids=upload_ids,
        )
    }

    assert checked == ['new_video', 'unknown_prev', 'public_dropped', 'member_published', 'unfinished_live']
    assert rows['public_cached']['membersOnly'] is False
    assert rows['public_cached']['membersOnlyEvidence'] == 'watch_player_anonymous_playable'
    assert rows['public_cached']['membersOnlyCheckedAt'] == '2026-12-20T00:00:00+00:00'
    assert 'thumbnail_created' not in rows['public_cached']
    assert rows['member_cached']['membersOnly'] is True
    assert rows['member_cached']['membersOnlyEvidence'] == 'watch_player_members_only'
    assert rows['member_cached']['membersOnlyCheckedAt'] == '2026-12-20T00:00:00+00:00'
    assert rows['public_dropped']['membersOnly'] is True
    assert rows['member_published']['membersOnly'] is False


def test_classify_player_distinguishes_bot_check_and_unavailable():
    bot_player = {
        'videoDetails': {},
        'playabilityStatus': {
            'status': 'LOGIN_REQUIRED',
            'reason': 'Sign in to confirm you\u2019re not a bot',
        },
    }
    assert classify_player(bot_player, 'v') == (None, 'watch_player_bot_check')

    unavail_live = {
        'videoDetails': {'videoId': 'v'},
        'playabilityStatus': {
            'status': 'UNPLAYABLE',
            'reason': 'This live stream recording is not available.',
        },
    }
    assert classify_player(unavail_live, 'v') == (None, 'watch_player_unavailable')

    unavail_error = {
        'videoDetails': {'videoId': 'v'},
        'playabilityStatus': {
            'status': 'ERROR',
            'reason': 'This video is unavailable',
        },
    }
    assert classify_player(unavail_error, 'v') == (None, 'watch_player_unavailable')
