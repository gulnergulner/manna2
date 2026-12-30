from datetime import date, datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from filelock import Timeout
from collector import Collector, KST, LocalStore, State, select, service_kind, single_run, validate_catalog, safe_error, main, run, sanitize, CommandError

DAY = date(2026, 10, 27)
def info(video='test-video', hour=5, minute=0, status='was_live'):
    return {'id': video, 'title': '테스트 새벽예배', 'release_timestamp': datetime(2026, 10, 27, hour, minute, tzinfo=KST).timestamp(), 'live_status': status}

class SelectionTest(unittest.TestCase):
    def test_kst_boundaries_including_previous_utc_day(self):
        self.assertEqual(select(info(hour=0), DAY), 'selected')
        self.assertEqual(select(info(hour=5), DAY), 'selected')
        self.assertEqual(select(info(hour=6, minute=29), DAY), 'selected')
        self.assertEqual(select(info(hour=6, minute=30), DAY), 'outside')
        self.assertEqual(select(info(hour=8), DAY), 'outside')
        self.assertEqual(select(info(), date(2026, 10, 28)), 'outside')
    def test_weekly_service_windows(self):
        for day, hour, expected in [
            (16, 5, 'dawn'), (20, 5, 'dawn'), (20, 16, 'outside'),
            (20, 17, 'evening'), (20, 23, 'evening'), (21, 5, 'outside'),
            (21, 19, 'outside'), (22, 6, 'sunday'), (22, 11, 'sunday'),
            (22, 12, 'outside'), (22, 19, 'outside'),
        ]:
            started = datetime(2026, 11, day, hour, tzinfo=KST)
            meta = dict(info(), release_timestamp=started.timestamp())
            with self.subTest(day=day, hour=hour):
                self.assertEqual(service_kind(meta, started.date()), expected)

    def test_not_ready_and_uncertain_timestamps(self):
        for status in ['is_live', 'is_upcoming', 'post_live', 'not_live', None]:
            self.assertEqual(select(info(status=status), DAY), 'waiting')
        self.assertEqual(select({'upload_date': '20261027'}, DAY), 'review')
        data = info(); data['timestamp'] = data['release_timestamp']; del data['release_timestamp']
        self.assertEqual(select(data, DAY), 'selected')
    def test_secrets_never_in_errors(self):
        self.assertEqual(safe_error(RuntimeError('https://secret?token=private')), 'operation_failed')
    def test_post_live_requires_known_duration(self):
        data = info(status='post_live')
        for duration in [None, False, 0, float('nan'), float('inf')]:
            self.assertEqual(select(dict(data, duration=duration), DAY), 'waiting')
        self.assertEqual(select(dict(data, duration=2616), DAY), 'selected')

class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = State(self.root / 'state')
        self.store = LocalStore(self.root / 'r2')
        def download(meta, dest):
            dest.write_bytes(b'fake-mp3-for-state-test')
        self.download = Mock(side_effect=download)
        self.collector = Collector(self.state, self.store, self.root / 'data', self.download, lambda p: (1200, p.stat().st_size))
    def tearDown(self):
        self.state.db.close()
        self.temp.cleanup()
    def test_idempotent_and_preserves_existing(self):
        self.collector.process(info('one'))
        self.collector.process(info('two'))
        self.collector.process(info('one'))
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(len(self.store.get_json('metadata/catalog.json')['items']), 2)
    def test_post_live_publishes_only_when_duration_matches(self):
        self.collector.process(dict(info('complete', status='post_live'), duration=1210))
        with self.assertRaisesRegex(ValueError, 'incomplete_audio'):
            self.collector.process(dict(info('short', status='post_live'), duration=1400))
        self.assertEqual(self.state.row('short')['last_error'], 'incomplete_audio')
        self.assertEqual(self.state.row('short')['failed_stage'], 'downloading')
        self.assertTrue(self.state.row('short')['next_retry_at'])
        self.assertEqual([item['id'] for item in self.store.get_json('metadata/catalog.json')['items']], ['complete'])
        self.collector.process(dict(info('short', status='post_live'), duration=1210))
        self.assertEqual(self.state.row('short')['state'], 'published')
    def test_upload_failure_resumes_without_download(self):
        upload = self.store.upload
        self.store.upload = Mock(side_effect=RuntimeError('network'))
        with self.assertRaises(RuntimeError): self.collector.process(info())
        self.assertEqual(self.state.row('test-video')['state'], 'converted')
        self.assertEqual(self.state.row('test-video')['failed_stage'], 'upload')
        self.assertTrue(self.state.row('test-video')['next_retry_at'])
        self.store.upload = upload
        self.collector.process(info())
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.state.row('test-video')['state'], 'published')
    def test_local_modification_cannot_be_uploaded_with_old_checksum(self):
        upload = self.store.upload
        self.store.upload = Mock(side_effect=RuntimeError('network'))
        with self.assertRaises(RuntimeError): self.collector.process(info())
        (self.root / 'data/test-video.mp3').write_bytes(b'x' * len(b'fake-mp3-for-state-test'))
        self.store.upload = Mock(side_effect=upload)
        with self.assertRaises(ValueError): self.collector.process(info())
        self.store.upload.assert_not_called()
    def test_upload_only_needs_no_youtube_metadata(self):
        self.state.channel('UC' + 'a' * 22)
        upload = self.store.upload
        self.store.upload = Mock(side_effect=RuntimeError('network'))
        with self.assertRaises(RuntimeError): self.collector.process(info())
        self.store.upload = upload
        self.state.db.execute("UPDATE jobs SET next_retry_at=NULL")
        self.state.db.commit()
        with patch.dict('os.environ', {'STATE_DIR': str(self.root / 'state'), 'DATA_DIR': str(self.root / 'data'), 'LOG_DIR': str(self.root / 'logs')}), patch('collector.R2Store', return_value=self.store), patch('collector.metadata', side_effect=AssertionError('must not query YouTube')):
            self.assertEqual(main(['--upload-only', '--date', '2026-10-27']), 0)
        self.assertEqual(self.state.row('test-video')['state'], 'published')
        self.assertEqual(self.download.call_count, 1)
    def test_catalog_failure_and_put_success_before_crash(self):
        self.collector.process(info('previous'))
        original = self.store.put_json
        def put_and_crash(key, value):
            original(key, value)
            raise RuntimeError('process died after remote success')
        self.store.put_json = Mock(side_effect=put_and_crash)
        with self.assertRaises(RuntimeError): self.collector.process(info('next'))
        self.assertEqual(self.state.row('next')['state'], 'uploaded')
        self.store.put_json = original
        self.store.upload = Mock(side_effect=AssertionError('should HEAD instead'))
        self.collector.process(info('next'))
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual({i['id'] for i in self.store.get_json('metadata/catalog.json')['items']}, {'previous', 'next'})
    def test_corrupt_catalog_not_overwritten(self):
        self.store.put_json('metadata/catalog.json', {'broken': True})
        with self.assertRaises(Exception): self.collector.process(info())
        self.assertEqual(self.store.get_json('metadata/catalog.json'), {'broken': True})
        self.assertEqual(self.state.row('test-video')['failed_stage'], 'catalog')
    def test_download_crash_after_rename_recovers(self):
        self.collector.data.mkdir(exist_ok=True)
        (self.collector.data / 'test-video.mp3').write_bytes(b'already converted')
        self.collector.process(info())
        self.download.assert_not_called()
    def test_remote_upload_success_before_state_crash(self):
        upload = self.store.upload
        def upload_crash(*args):
            upload(*args)
            raise RuntimeError('crash')
        self.store.upload = Mock(side_effect=upload_crash)
        with self.assertRaises(RuntimeError): self.collector.process(info())
        self.store.upload = Mock(side_effect=AssertionError('duplicate upload'))
        self.collector.process(info())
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
            with patch.dict('os.environ', {'BOT_AUDIO_DIR': str(cache), 'AUDIO_BITRATE': '192K'}):
                dest = data / 'abcdefghijk.mp3'
                self.assertTrue(collector.reuse_bot_audio({'id': 'abcdefghijk', 'duration': 120}, dest))
                self.assertEqual(dest.read_bytes(), b'audio')
                dest.unlink()
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk', 'duration': 300}, dest))
                self.assertFalse(dest.exists())
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk'}, dest))
                self.assertTrue(source.exists())

    def test_ambiguous_files_and_symlinks_are_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            cache.mkdir()
            (cache / 'abcdefghijk.mp3').write_bytes(b'audio')
            (cache / '제목 [abcdefghijk].mp3').write_bytes(b'audio')
            collector = Collector(None, None, root / 'data', prober=lambda p: (120, p.stat().st_size))
            with patch.dict('os.environ', {'BOT_AUDIO_DIR': str(cache), 'AUDIO_BITRATE': '192K'}):
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk', 'duration': 120}, root / 'data/out.mp3'))
                (cache / '제목 [abcdefghijk].mp3').unlink()
                (cache / 'abcdefghijk.mp3').unlink()
                (cache / 'abcdefghijk.mp3').symlink_to(root / 'data/outside.mp3')
                self.assertFalse(collector.reuse_bot_audio({'id': 'abcdefghijk', 'duration': 120}, root / 'data/out.mp3'))

class LoggingTest(unittest.TestCase):
    CHANNEL = 'UC' + 'a' * 22
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = {'STATE_DIR': str(self.root / 'state'), 'DATA_DIR': str(self.root / 'data'), 'LOG_DIR': str(self.root / 'logs'),
                    'NAS_LIBRARY_DIR': str(self.root / 'library'), 'STORAGE_MODE': 'nas'}
    def tearDown(self):
        self.temp.cleanup()
    def collect(self, entries, expected='evening', download=None, args=()):
        def saved(collector, meta, final):
            final.write_bytes(b'audio')
        listing = {'side_effect': entries} if isinstance(entries, Exception) else {'return_value': (self.CHANNEL, entries)}
        with patch.dict('os.environ', {**self.env, 'EXPECTED_SERVICE': expected}), patch('collector.metadata', **listing), \
                patch('collector.probe', side_effect=lambda p: (1200, p.stat().st_size)), \
                patch.object(Collector, 'download', download or saved), \
                patch.object(Collector.__init__, '__defaults__', (None, lambda p: (1200, p.stat().st_size))):
            code = main(['--date', '2026-10-27', '--retry-pending', *args])
        lines = (self.root / 'logs/collector-events.jsonl').read_text(encoding='utf-8').splitlines()
        events = [json.loads(line) for line in lines]
        return code, [e for e in events if e['run'] == events[-1]['run']]
    def test_missing_evening_is_visible_although_dawn_is_published(self):
        code, events = self.collect([info('dawn')])
        self.assertEqual((code, events[0]['event'], events[-1]['event']), (0, 'run_started', 'run_finished'))
        self.assertEqual((events[-1]['state'], events[-1]['expectedResult'], events[-1]['level']), ('ready', 'missing', 'warning'))
        code, events = self.collect([info('dawn')], expected='dawn')
        self.assertEqual((events[-1]['expectedResult'], events[-1]['level']), ('already_published', 'info'))
    def test_waiting_reason_is_logged(self):
        _, events = self.collect([info('night', hour=20, status='post_live')])
        candidate = next(e for e in events if e['event'] == 'candidate')
        self.assertEqual((candidate['selection'], candidate['reason']), ('waiting', 'post_live_without_duration'))
        self.assertEqual(candidate['startedAt'], '2026-10-27T20:00:00+09:00')
        self.assertEqual(events[-1]['expectedResult'], 'waiting')
    def test_failure_and_backoff_are_explained(self):
        def broken(collector, meta, final):
            raise CommandError('access_forbidden', {'command': 'yt-dlp', 'exitCode': 1, 'stderr': 'ERROR: HTTP Error 403'})
        code, events = self.collect([info('night', hour=20)], download=broken)
        failure = next(e for e in events if e['event'] == 'collection_failed')
        self.assertEqual((code, failure['stage'], failure['code'], failure['detail']['exitCode']), (1, 'downloading', 'access_forbidden', 1))
        self.assertTrue(failure['nextRetryAt'])
        self.assertEqual(events[-1]['failures'], [{'id': 'night', 'stage': 'downloading', 'code': 'access_forbidden'}])
        code, events = self.collect([info('night', hour=20)])
        self.assertEqual((code, events[-1]['expectedResult'], events[-1]['failures'][0]['code']), (1, 'backoff', 'access_forbidden'))
    def test_listing_failure_is_unknown_not_missing(self):
        code, events = self.collect(CommandError('network_error', {'stderr': 'timed out'}))
        self.assertEqual((code, events[-1]['expectedResult'], events[-2]['event'], events[-2]['detail']), (1, 'unknown', 'run_failed', {'stderr': 'timed out'}))
    def test_unwritable_log_does_not_stop_collection(self):
        self.env['LOG_DIR'] = str(self.root / 'file')
        (self.root / 'file').write_text('not a directory')
        with self.assertRaises(FileNotFoundError):  # only reading the log back fails
            self.collect([info('dawn')])
        self.assertEqual(LocalStore(self.root / 'library').get_json('metadata/catalog.json')['items'][0]['id'], 'dawn')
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

class ScheduleScriptTest(unittest.TestCase):
    """Runs the real wrapper with a fake clock and a fake docker."""
    def execute(self, root, slot):
        source = Path(__file__).resolve().parents[2] / 'scripts/collect-scheduled.sh'
        (root / 'scripts').mkdir(exist_ok=True)
        (root / 'bin').mkdir(exist_ok=True)
        script = root / 'scripts/collect-scheduled.sh'
        script.write_bytes(source.read_bytes())
        fake = {'date': '#!/bin/sh\ncase "$*" in *%u-%H*) echo "$SLOT";; *) exec /bin/date "$@";; esac\n',
                'docker': '#!/bin/sh\necho "docker $*"\nexit 7\n'}
        for name, body in fake.items():
            (root / 'bin' / name).write_text(body)
            (root / 'bin' / name).chmod(0o755)
        return subprocess.run(['/bin/sh', str(script)], capture_output=True, text=True,
                              env={'PATH': f'{root}/bin:/usr/bin:/bin', 'SLOT': slot, 'DOCKER_BIN': str(root / 'bin/docker')})
    def test_exit_code_service_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'logs').mkdir()
            log = root / 'logs/collector.log'
            for slot, service in [('1-06', 'dawn'), ('4-23', 'evening'), ('6-00', 'evening'), ('7-13', 'sunday')]:
                log.write_text('')
                self.assertEqual(self.execute(root, slot).returncode, 7)
                text = log.read_text()
                self.assertIn(f'EXPECTED_SERVICE={service} ', text)
                self.assertRegex(text, rf'schedule_finished service={service} date=\S+ exit=7')
            log.write_bytes(b'x' * 5242881)
            self.assertEqual(self.execute(root, '5-22').returncode, 0)
            self.assertIn('schedule_skipped', log.read_text())
            self.assertEqual((root / 'logs/collector.log.1').stat().st_size, 5242881)
    def test_unwritable_log_still_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'logs/collector.log').mkdir(parents=True)
            result = self.execute(root, '1-06')
            self.assertEqual(result.returncode, 7)
            self.assertIn('log_unwritable', result.stderr)
            self.assertIn('docker compose', result.stdout)


if __name__ == '__main__': unittest.main()
