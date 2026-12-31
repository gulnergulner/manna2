from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
from filelock import Timeout
from collector import Collector, KST, LOG, LocalStore, Service, State, http_server, single_run, safe_error, run, sanitize, CommandError

CHANNEL = 'UC' + 'a' * 22
DOWNLOAD = {'format': 'bestaudio', 'bitrate': '192K', 'retries': 3, 'fragmentRetries': 3, 'timeoutSeconds': 7200, 'playerClients': []}
def info(video='test-video', hour=5, status='was_live', **extra):
    return {'id': video, 'title': '테스트 새벽예배', 'channel_id': CHANNEL, 'release_timestamp': datetime(2026, 10, 27, hour, tzinfo=KST).timestamp(), 'live_status': status, **extra}
def command(low=None, high=None, kind='dawn'):
    return {'serviceKind': kind, 'download': DOWNLOAD, 'durationSeconds': low and {'min': low, 'max': high}}

class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state')
        self.store = LocalStore(self.root / 'r2')
        def download(meta, dest, command):
            dest.write_bytes(b'fake-mp3-for-state-test')
        self.download = Mock(side_effect=download)
        self.collector = Collector(self.state, self.store, self.root / 'data', self.download, lambda p: (1200, p.stat().st_size))
    def tearDown(self):
        self.state.db.close()
        self.temp.cleanup()
    def test_idempotent_and_preserves_existing(self):
        self.collector.process(info('one'), command())
        self.collector.process(info('two'), command())
        self.collector.process(info('one'), command())
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(len(self.store.get_json('metadata/catalog.json')['items']), 2)
    def test_publishes_only_when_duration_matches(self):
        self.collector.process(info('complete'), command(1190, 1230))
        with self.assertRaisesRegex(ValueError, 'incomplete_audio'):
            self.collector.process(info('short'), command(1372, 1428))
        self.assertEqual(self.state.row('short')['last_error'], 'incomplete_audio')
        self.assertEqual(self.state.row('short')['failed_stage'], 'downloading')
        self.assertEqual([item['id'] for item in self.store.get_json('metadata/catalog.json')['items']], ['complete'])
        self.collector.process(info('short'), command(1190, 1230))
        self.assertEqual(self.state.row('short')['state'], 'published')
    def test_upload_failure_resumes_without_download(self):
        upload = self.store.upload
        self.store.upload = Mock(side_effect=RuntimeError('network'))
        with self.assertRaises(RuntimeError): self.collector.process(info(), command())
        self.assertEqual(self.state.row('test-video')['state'], 'converted')
        self.assertEqual(self.state.row('test-video')['failed_stage'], 'upload')
        self.store.upload = upload
        self.collector.process(info(), command())
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.state.row('test-video')['state'], 'published')
    def test_local_modification_cannot_be_uploaded_with_old_checksum(self):
        upload = self.store.upload
        self.store.upload = Mock(side_effect=RuntimeError('network'))
        with self.assertRaises(RuntimeError): self.collector.process(info(), command())
        (self.root / 'data/test-video.mp3').write_bytes(b'x' * len(b'fake-mp3-for-state-test'))
        self.store.upload = Mock(side_effect=upload)
        with self.assertRaises(ValueError): self.collector.process(info(), command())
        self.store.upload.assert_not_called()
    def test_catalog_failure_and_put_success_before_crash(self):
        self.collector.process(info('previous'), command())
        original = self.store.put_json
        def put_and_crash(key, value):
            original(key, value)
            raise RuntimeError('process died after remote success')
        self.store.put_json = Mock(side_effect=put_and_crash)
        with self.assertRaises(RuntimeError): self.collector.process(info('next'), command())
        self.assertEqual(self.state.row('next')['state'], 'uploaded')
        self.store.put_json = original
        self.store.upload = Mock(side_effect=AssertionError('should HEAD instead'))
        self.collector.process(info('next'), command())
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual({i['id'] for i in self.store.get_json('metadata/catalog.json')['items']}, {'previous', 'next'})
    def test_corrupt_catalog_not_overwritten(self):
        self.store.put_json('metadata/catalog.json', {'broken': True})
        with self.assertRaises(Exception): self.collector.process(info(), command())
        self.assertEqual(self.store.get_json('metadata/catalog.json'), {'broken': True})
        self.assertEqual(self.state.row('test-video')['failed_stage'], 'catalog')
    def test_download_crash_after_rename_recovers(self):
        self.collector.data.mkdir(exist_ok=True)
        (self.collector.data / 'test-video.mp3').write_bytes(b'already converted')
        self.collector.process(info(), command())
        self.download.assert_not_called()
    def test_remote_upload_success_before_state_crash(self):
        upload = self.store.upload
        def upload_crash(*args):
            upload(*args)
            raise RuntimeError('crash')
        self.store.upload = Mock(side_effect=upload_crash)
        with self.assertRaises(RuntimeError): self.collector.process(info(), command())
        self.store.upload = Mock(side_effect=AssertionError('duplicate upload'))
        self.collector.process(info(), command())
        self.assertEqual(self.download.call_count, 1)
    def test_channel_change_and_lock(self):
        self.state.channel('UC' + 'a' * 22)
        with self.assertRaises(ValueError): self.state.channel('UC' + 'b' * 22)
        with single_run(self.root / 'lock'):
            with self.assertRaises(Timeout):
                with single_run(self.root / 'lock'): pass

class BotCacheTest(unittest.TestCase):
    def test_matching_output_is_copied_and_duration_is_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            cache.mkdir()
            source = cache / '예배 [abcdefghijk].mp3'
            source.write_bytes(b'audio')
            data = root / 'data'
            data.mkdir()
            collector = Collector(None, None, data, prober=lambda p: (120, p.stat().st_size))
            with patch.dict('os.environ', {'BOT_AUDIO_DIR': str(cache)}):
                dest = data / 'abcdefghijk.mp3'
                self.assertTrue(collector.reuse_bot_audio({'id': 'abcdefghijk'}, dest, command(110, 130)))
                self.assertEqual(dest.read_bytes(), b'audio')
                dest.unlink()
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk'}, dest, command(290, 310)))
                self.assertFalse(dest.exists())
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk'}, dest, command()))
                self.assertTrue(source.exists())

    def test_ambiguous_files_and_symlinks_are_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            cache.mkdir()
            (cache / 'abcdefghijk.mp3').write_bytes(b'audio')
            (cache / '제목 [abcdefghijk].mp3').write_bytes(b'audio')
            collector = Collector(None, None, root / 'data', prober=lambda p: (120, p.stat().st_size))
            with patch.dict('os.environ', {'BOT_AUDIO_DIR': str(cache)}):
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk'}, root / 'data/out.mp3', command(110, 130)))
                (cache / '제목 [abcdefghijk].mp3').unlink()
                (cache / 'abcdefghijk.mp3').unlink()
                (cache / 'abcdefghijk.mp3').symlink_to(root / 'data/outside.mp3')
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk'}, root / 'data/out.mp3', command(110, 130)))

class ServiceTest(unittest.TestCase):
    """Real HTTP server, queue and state; only yt-dlp and ffprobe are replaced."""
    TOKEN = 't' * 40
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        LOG.open(self.root / 'logs')
        self.store = LocalStore(self.root / 'library')
        self.facts = {}
        def inspector(video):
            found = self.facts[video]
            if isinstance(found, Exception):
                raise found
            return found
        self.download = Mock(side_effect=lambda info, final, command: final.write_bytes(b'audio'))
        (self.root / 'data').mkdir()
        self.service = Service(self.root / 'state', self.root / 'data', self.store, inspector, downloader=self.download, prober=lambda p: (1200, p.stat().st_size))
        self.server = http_server(self.service, self.TOKEN, ('127.0.0.1', 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        LOG.close()
        self.temp.cleanup()
    def call(self, body=None, token=None, path='/jobs'):
        request = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}{path}', data=body if body is None or isinstance(body, bytes) else json.dumps(body).encode(), headers={'Authorization': f'Bearer {token or self.TOKEN}'})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())
    def item(self, video, kind='dawn', start='2026-10-26T15:00:00.000Z', end='2026-10-26T21:30:00.000Z', **extra):
        return {'url': f'https://www.youtube.com/watch?v={video}', 'serviceKind': kind, 'startsBetween': [start, end], 'download': DOWNLOAD, 'tolerance': {'seconds': 10, 'ratio': 0.02}, **extra}
    def request(self, *items, state='waiting'):
        return {'status': {'serviceDate': '2026-10-27', 'state': state}, 'items': list(items)}
    def job(self, video):
        return next((j for j in self.call()[1]['jobs'] if j['id'] == video), None)
    def status(self):
        return self.store.get_json('metadata/collector-status.json')['state']
    def events(self, name):
        lines = (self.root / 'logs/collector-events.jsonl').read_text(encoding='utf-8').splitlines()
        return [e for e in map(json.loads, lines) if e['event'] == name]
    def test_request_is_queued_downloaded_and_published_once(self):
        self.facts['aaaaaaaaaaa'] = info('aaaaaaaaaaa', duration=1210)
        self.assertEqual(self.call(self.request(self.item('aaaaaaaaaaa'))), (200, {'accepted': 1}))
        self.assertEqual(self.call(self.request(self.item('aaaaaaaaaaa'))), (200, {'accepted': 0}))
        self.assertEqual((self.job('aaaaaaaaaaa')['state'], self.status()), ('queued', 'waiting'))
        self.service.drain()
        self.assertEqual((self.call()[1]['published'], self.job('aaaaaaaaaaa'), self.status()), (['aaaaaaaaaaa'], None, 'ready'))
        self.assertEqual(self.store.get_json('metadata/catalog.json')['items'][0]['serviceKind'], 'dawn')
        self.assertEqual(self.call(self.request(self.item('aaaaaaaaaaa')))[1], {'accepted': 0})
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.events('job_finished')[0]['result'], 'published')
    def test_wrong_time_is_refused_and_reported_for_correction(self):
        self.facts['aaaaaaaaaaa'] = info('aaaaaaaaaaa', hour=20, duration=1210)
        self.call(self.request(self.item('aaaaaaaaaaa')))
        self.service.drain()
        job = self.job('aaaaaaaaaaa')
        self.assertEqual((job['state'], job['code'], job['attempts'], job['startedAt']), ('failed', 'unexpected_start_time', 1, '2026-10-27T20:00:00+09:00'))
        self.assertEqual(self.status(), 'failed')
        self.download.assert_not_called()
        self.call(self.request(self.item('aaaaaaaaaaa', 'evening', '2026-10-27T08:00:00.000Z', '2026-10-27T15:00:00.000Z')))
        self.service.drain()
        self.assertEqual(self.store.get_json('metadata/catalog.json')['items'][0]['serviceKind'], 'evening')
    def test_one_failure_does_not_stop_the_queue(self):
        self.facts = {'aaaaaaaaaaa': CommandError('network_error', {'stderr': 'timed out'}), 'bbbbbbbbbbb': info('bbbbbbbbbbb', status='is_live'),
                      'ccccccccccc': info('ccccccccccc', status='post_live'), 'ddddddddddd': info('ddddddddddd', duration=1500), 'eeeeeeeeeee': info('eeeeeeeeeee', duration=1200)}
        self.call(self.request(*map(self.item, self.facts)))
        self.service.drain()
        self.assertEqual({v: self.job(v)['code'] for v in list(self.facts)[:4]}, {'aaaaaaaaaaa': 'network_error', 'bbbbbbbbbbb': 'broadcast_not_ready', 'ccccccccccc': 'broadcast_not_ready', 'ddddddddddd': 'incomplete_audio'})
        self.assertEqual(self.call()[1]['published'], ['eeeeeeeeeee'])
        self.assertEqual(self.events('collection_failed')[0]['detail'], {'stderr': 'timed out'})
    def test_another_channel_is_refused(self):
        self.facts = {'aaaaaaaaaaa': info('aaaaaaaaaaa', duration=1200), 'bbbbbbbbbbb': info('bbbbbbbbbbb', duration=1200, channel_id='UC' + 'b' * 22)}
        self.call(self.request(*map(self.item, self.facts)))
        self.service.drain()
        self.assertEqual(self.job('bbbbbbbbbbb')['code'], 'channel_id_changed')
        self.assertEqual(self.download.call_count, 1)
    def test_conversion_resumes_without_asking_youtube(self):
        self.facts['aaaaaaaaaaa'] = info('aaaaaaaaaaa', duration=1200)
        upload, self.store.upload = self.store.upload, Mock(side_effect=RuntimeError('network'))
        self.call(self.request(self.item('aaaaaaaaaaa')))
        self.service.drain()
        self.assertEqual(self.job('aaaaaaaaaaa')['stage'], 'upload')
        self.store.upload = upload
        self.facts.clear()
        self.call(self.request(self.item('aaaaaaaaaaa')))
        self.service.drain()
        self.assertEqual((self.call()[1]['published'], self.download.call_count), (['aaaaaaaaaaa'], 1))
    def test_queue_survives_restart_but_a_crashing_job_is_dropped(self):
        self.facts['aaaaaaaaaaa'] = info('aaaaaaaaaaa', duration=1200)
        self.call(self.request(self.item('aaaaaaaaaaa')))
        self.download.side_effect = KeyboardInterrupt  # not an Exception, like a killed process
        for _ in range(3):
            with self.assertRaises(KeyboardInterrupt):
                self.service.drain()
            self.assertEqual(self.job('aaaaaaaaaaa')['state'], 'queued')
        self.service.drain()
        self.assertEqual((self.job('aaaaaaaaaaa')['code'], self.call()[1]['worker']['queued']), ('worker_crashed', 0))
    def test_only_authorized_and_well_formed_requests(self):
        good = self.item('aaaaaaaaaaa')
        self.assertEqual(self.call(token='wrong')[0], 401)
        self.assertEqual(self.call(self.request(good), token='wrong')[0], 401)
        self.assertEqual(self.call(path='/other')[0], 404)
        bad = [b'{', b'[]', self.request({**good, 'url': 'https://evil.example/watch?v=aaaaaaaaaaa'}), self.request({**good, 'url': good['url'] + '&x=1'}),
               self.request({**good, 'startsBetween': ['x', 'y']}), *(self.request({**good, 'download': {**DOWNLOAD, **change}}) for change in
               [{'format': '--exec=id'}, {'format': 'best audio'}, {'bitrate': '1K'}, {'playerClients': ['tv;x']}, {'timeoutSeconds': 10 ** 9}])]
        for body in bad:
            self.assertEqual(self.call(body)[0], 400, body)
        self.assertEqual(self.call()[1]['worker']['queued'], 0)

class DownloadCommandTest(unittest.TestCase):
    def test_options_reach_ytdlp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector = Collector(None, None, root, prober=lambda p: (1200, 1))
            def fake(args, **_):
                Path(args[args.index('-o') + 1].replace('%(ext)s', 'mp3')).write_bytes(b'x')
                return ''
            with patch('collector.run', side_effect=fake) as ran:
                chosen = {**DOWNLOAD, 'format': '140', 'bitrate': '128K', 'playerClients': ['tv', 'web_safari']}
                collector.download(info('aaaaaaaaaaa', status='post_live'), root / 'out.mp3', {**command(), 'download': chosen})
            args = ran.call_args.args[0]
            self.assertIn('--force-overwrites', args)
            for flag, value in {'-f': '140', '--audio-quality': '128K', '--extractor-args': 'youtube:player_client=tv,web_safari'}.items():
                self.assertEqual(args[args.index(flag) + 1], value)

class LoggingTest(unittest.TestCase):
    def test_unwritable_log_does_not_stop_the_service(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'file').write_text('not a directory')
            LOG.open(Path(directory) / 'file')
            LOG.event('still_works')
            self.assertIsNone(LOG.file)
    def test_secrets_never_in_error_codes(self):
        self.assertEqual(safe_error(RuntimeError('https://secret?token=private')), 'operation_failed')
    def test_command_error_keeps_sanitized_stderr_and_ignores_warning_for_code(self):
        script = "import sys; print('WARNING: use --cookies\\nERROR: HTTP Error 403: https://r1.googlevideo.com/videoplayback?sig=abc', file=sys.stderr); sys.exit(1)"
        with self.assertRaises(CommandError) as caught:
            run([sys.executable, '-c', script])
        self.assertEqual(str(caught.exception), 'access_forbidden')
        self.assertEqual(caught.exception.detail['exitCode'], 1)
        self.assertIn('ERROR: HTTP Error 403: https://googlevideo.com/[redacted]', caught.exception.detail['stderr'])
        with self.assertRaisesRegex(CommandError, 'network_error'):
            run([sys.executable, '-c', 'import time; time.sleep(5)'], timeout=0.2)
    def test_sanitize_removes_secrets(self):
        with patch.dict('os.environ', {'R2_SECRET_ACCESS_KEY': 'supersecretvalue'}):
            text = sanitize('supersecretvalue https://u:pw@x.example.com/a?token=q1 Cookie: SID=q2; B=q3\nAuthorization: Bearer q4\nip 203.0.113.9 2001:db8:1:2::9 access_token=q5 ' + 'q6' * 30 + ' https://www.youtube.com/watch?v=q7 [youtube] 6RS3KVGHoj8: Video unavailable')
        for secret in ['supersecret', 'pw', '203.0', '2001:db8', *(f'q{n}' for n in range(1, 8))]:
            self.assertNotIn(secret, text)
        self.assertIn('6RS3KVGHoj8: Video unavailable', text)


if __name__ == '__main__': unittest.main()
