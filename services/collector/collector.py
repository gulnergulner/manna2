"""NAS download service: accepts broadcast URLs, saves each as MP3 and publishes it.

Which broadcasts to request, when, and with which options is decided on Vercel (apps/control).
Anything outside schemas/collect-request.schema.json is refused.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.metadata
import json
import logging
import logging.handlers
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from time import monotonic
import uuid
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout
from jsonschema import Draft7Validator, FormatChecker
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parents[2]
KST = ZoneInfo('Asia/Seoul')
SCHEMA = json.loads((ROOT / 'schemas/catalog.schema.json').read_text(encoding='utf-8'))
VALIDATOR = Draft7Validator(SCHEMA, format_checker=FormatChecker())
REQUEST = Draft7Validator(json.loads((ROOT / 'schemas/collect-request.schema.json').read_text(encoding='utf-8')))
ID = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
FACTS = ['id', 'title', 'channel_id', 'live_status', 'release_timestamp', 'timestamp', 'duration']

def now():
    return datetime.now(KST).isoformat()

class EventLog:
    """One JSON object per line, to stdout/stderr and a size-rotated file. Never interrupts collection."""
    def __init__(self):
        self.run_id = None
        self.file = None

    def open(self, directory):
        self.close()
        self.begin()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self.file = logging.handlers.RotatingFileHandler(directory / 'collector-events.jsonl', maxBytes=5 * 1024 * 1024, backupCount=5, encoding='utf-8')
        except OSError as e:
            self.event('log_file_unavailable', 'warning', errorType=type(e).__name__, detail=sanitize(e))

    def begin(self):
        """A new id groups the lines of one download."""
        self.run_id = f'{datetime.now(KST):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}'

    def close(self):
        if self.file:
            self.file.close()
        self.file = None

    def event(self, name, level='info', **fields):
        line = json.dumps({'time': now(), 'level': level, 'run': self.run_id, 'event': name, **fields}, ensure_ascii=False, default=str)
        print(line, file=sys.stderr if level == 'error' else sys.stdout, flush=True)
        if self.file:
            self.file.emit(logging.makeLogRecord({'msg': line}))

LOG = EventLog()

def sanitize(value, limit=2000):
    """Keep the diagnostic text of an error; drop signed URLs, credentials and addresses."""
    text = re.sub(r'\x1b\[[0-9;]*m', '', str(value))
    for name, secret in os.environ.items():
        if len(secret) >= 8 and re.search(r'SECRET|TOKEN|PASSWORD|ACCESS_KEY|ACCOUNT_ID', name):
            text = text.replace(secret, '[redacted]')
    def url(match):
        host = match[1].rsplit('@', 1)[-1].split(':')[0].lower()
        if host in ('youtube.com', 'www.youtube.com', 'youtu.be'):
            return f'https://{host}{match[2]}'
        return f"https://{'.'.join(host.split('.')[-2:])}/[redacted]"
    text = re.sub(r"""https?://([^\s/?#'"<>]+)([^\s?#'"<>]*)[^\s'"<>]*""", url, text)
    text = re.sub(r'(?i)\b((?:set-)?cookie|authorization)\s*[:=].*', r'\1: [redacted]', text)
    text = re.sub(r'(?i)\b([\w-]*(?:token|secret|password|signature|api[_-]?key))(["\']?\s*[:=]\s*)\S+', r'\1\2[redacted]', text)
    text = re.sub(r'\b\d{1,3}(?:\.\d{1,3}){3}\b|(?i:\b(?:[0-9a-f]{1,4}:){3,}[0-9a-f:]*)', '[ip]', text)
    text = re.sub(r'[A-Za-z0-9_-]{40,}', '[redacted]', text)
    return text.strip()[-limit:]

def describe_error(error):
    """Log fields for a failure. The state DB keeps only the code from safe_error."""
    if isinstance(error, ValidationError):
        detail = {'path': '/'.join(map(str, error.absolute_path)), 'rule': error.validator}
    else:
        detail = getattr(error, 'detail', None) or sanitize(error)
    frame, where = error.__traceback__, None
    while frame:
        if frame.tb_frame.f_code.co_filename == __file__:
            where = f'{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}'
        frame = frame.tb_next
    return {'code': safe_error(error), 'errorType': type(error).__name__, 'detail': detail, 'at': where}

class CommandError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(code)
        self.detail = detail

class AudioLengthError(ValueError):
    def __init__(self, expected, actual):
        super().__init__('incomplete_audio')
        self.detail = {'allowedSeconds': expected, 'actualSeconds': actual}

def verify_duration(limits, actual):
    if limits is not None and not limits['min'] <= actual <= limits['max']:
        raise AudioLengthError(limits, actual)

def validate_catalog(value):
    VALIDATOR.validate(value)
    ids = [i['id'] for i in value['items']]
    if len(set(ids)) != len(ids):
        raise ValueError('duplicate_catalog_id')
    for i in value['items']:
        expected = f"audio/{i['serviceDate'][:4]}/{i['serviceDate'][5:7]}/{i['id']}.mp3"
        if i['objectKey'] != expected or i['sourceUrl'] != f"https://www.youtube.com/watch?v={i['id']}":
            raise ValueError('inconsistent_catalog')
    return value

def started_at(info):
    stamp = info.get('release_timestamp')
    if stamp is None:
        stamp = info.get('timestamp')
    try:
        return datetime.fromtimestamp(stamp, KST).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None

def safe_error(error):
    # Never retain raw exception bodies, CLI stderr, URL query strings, or credentials.
    if isinstance(error, ValidationError):
        return 'invalid_catalog'
    text = str(error).lower()
    if text in ['authentication_required', 'rate_limited', 'access_forbidden', 'format_unavailable', 'source_unavailable', 'network_error', 'operation_failed', 'invalid_mp3', 'incomplete_audio', 'remote_verification_failed', 'local_checksum_mismatch', 'channel_id_changed', 'channel_id_missing_or_invalid', 'unexpected_start_time', 'broadcast_not_ready', 'worker_crashed', 'missing_r2_configuration', 'duplicate_catalog_id', 'inconsistent_catalog']:
        return text
    for needles, code in [(['sign in', 'login', 'cookies', 'bot'], 'authentication_required'),
                           (['http error 429', 'too many requests'], 'rate_limited'),
                           (['http error 403'], 'access_forbidden'),
                           (['requested format', 'no formats'], 'format_unavailable'),
                           (['private video', 'unavailable', 'removed'], 'source_unavailable'),
                           (['timed out', 'timeout', 'connection'], 'network_error')]:
        if any(n in text for n in needles):
            return code
    return 'operation_failed'

def run(command, timeout=7200, event=None, **fields):
    """Failures carry a sanitized stderr tail. With event set, success is logged with its warnings."""
    begun = monotonic()
    def failure(code, stderr, **extra):
        return CommandError(code, {'command': command[0], **extra, 'elapsedSeconds': round(monotonic() - begun, 1), 'stderr': sanitize(stderr)})
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired as e:
        stderr = e.stderr or ''
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', 'replace')
        raise failure('network_error', stderr, timeoutSeconds=timeout) from None
    if result.returncode:
        # Warnings often mention cookies or login; classify by the actual error when there is one.
        errors = [line for line in result.stderr.splitlines() if line.startswith('ERROR')]
        raise failure(safe_error('\n'.join(errors) or result.stderr), result.stderr, exitCode=result.returncode)
    if event:
        LOG.event(event, **fields, elapsedSeconds=round(monotonic() - begun, 1), warnings=sanitize(result.stderr) or None)
    return result.stdout

class State:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / 'collector.sqlite3')
        self.db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT, info TEXT, payload TEXT, attempts INTEGER DEFAULT 0, failed_stage TEXT, last_error TEXT, next_retry_at TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, body TEXT NOT NULL, starts INTEGER DEFAULT 0)')
        self.db.commit()

    def discover(self, info, state='discovered'):
        self.db.execute('INSERT INTO jobs(id,state,info) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET info=excluded.info', (info['id'], state, json.dumps(info)))
        self.db.commit()

    def row(self, video):
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (video,)).fetchone()
        return dict(row) if row else None

    def stage(self, video, stage, payload=None):
        self.db.execute('UPDATE jobs SET state=?,payload=COALESCE(?,payload),failed_stage=NULL,last_error=NULL WHERE id=?', (stage, json.dumps(payload) if payload else None, video))
        self.db.commit()

    def fail(self, video, stage, error):
        self.db.execute('UPDATE jobs SET attempts=attempts+1,failed_stage=?,last_error=? WHERE id=?', (stage, safe_error(error), video))
        self.db.commit()
        self.db.commit()

    def unfinished(self):
        return self.db.execute("SELECT * FROM jobs WHERE state!='published' ORDER BY rowid DESC LIMIT 200").fetchall()

    def published(self):
        return {r['id'] for r in self.db.execute("SELECT id FROM jobs WHERE state='published'")}

    def enqueue(self, video, request):
        added = self.db.execute('INSERT OR IGNORE INTO requests(id,body) VALUES(?,?)', (video, json.dumps(request))).rowcount
        self.db.commit()
        return added

    def queue(self):
        return self.db.execute('SELECT * FROM requests ORDER BY rowid').fetchall()

    def start_request(self, video):
        self.db.execute('UPDATE requests SET starts=starts+1 WHERE id=?', (video,))
        self.db.commit()

    def finish_request(self, video):
        self.db.execute('DELETE FROM requests WHERE id=?', (video,))
        self.db.commit()

    def channel(self, channel_id):
        if not channel_id or not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', channel_id):
            raise ValueError('channel_id_missing_or_invalid')
        row = self.db.execute("SELECT value FROM settings WHERE key='channel_id'").fetchone()
        if row and row[0] != channel_id:
            raise ValueError('channel_id_changed')
        self.db.execute("INSERT OR IGNORE INTO settings VALUES('channel_id',?)", (channel_id,))
        self.db.commit()

class LocalStore:
    """Explicit offline development adapter; never used as a fallback for R2 errors."""
    def __init__(self, root):
        self.root = root

    def get_json(self, key):
        p = self.root / key
        return json.loads(p.read_text(encoding='utf-8')) if p.exists() else None

    def put_json(self, key, value):
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        tmp.replace(p)

    def verified(self, key, size, checksum):
        p = self.root / key
        return p.exists() and p.stat().st_size == size and sha256(p) == checksum

    def upload(self, path, key, checksum):
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.uploading')
        try:
            shutil.copyfile(path, tmp)
            tmp.replace(p)
        finally:
            tmp.unlink(missing_ok=True)

class R2Store:
    def __init__(self):
        import boto3
        from botocore.config import Config
        required = ['R2_ACCOUNT_ID', 'R2_BUCKET_NAME', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY']
        if not all(os.getenv(k) for k in required):
            raise ValueError('missing_r2_configuration')
        self.bucket = os.environ['R2_BUCKET_NAME']
        self.client = boto3.client('s3', endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com", region_name='auto', aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'], aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'], config=Config(retries={'max_attempts': 3, 'mode': 'standard'}, connect_timeout=15, read_timeout=60))

    def missing(self, error):
        from botocore.exceptions import ClientError
        return isinstance(error, ClientError) and error.response.get('Error', {}).get('Code') in ['404', 'NoSuchKey', 'NotFound']

    def get_json(self, key):
        try:
            r = self.client.get_object(Bucket=self.bucket, Key=key)
            return json.loads(r['Body'].read())
        except Exception as e:
            if self.missing(e):
                return None
            raise

    def put_json(self, key, value):
        self.client.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(value, ensure_ascii=False).encode(), ContentType='application/json', CacheControl='no-cache')

    def verified(self, key, size, checksum):
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=key)
            return r['ContentLength'] == size and r.get('Metadata', {}).get('sha256') == checksum and r.get('ContentType') == 'audio/mpeg'
        except Exception as e:
            if self.missing(e):
                return False
            raise

    def upload(self, path, key, checksum):
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs={'ContentType': 'audio/mpeg', 'Metadata': {'sha256': checksum}})

def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()

def probe(path):
    raw = json.loads(run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name:format=duration,size', '-of', 'json', str(path)], timeout=60))
    duration = float(raw['format']['duration'])
    size = int(raw['format']['size'])
    if not any(s.get('codec_name') == 'mp3' for s in raw['streams']) or duration <= 0 or size <= 0 or size != path.stat().st_size:
        raise ValueError('invalid_mp3')
    return duration, size

class Collector:
    def __init__(self, state, store, data, downloader=None, prober=probe):
        self.state, self.store, self.data = state, store, data
        self.downloader = downloader or self.download
        self.prober = prober
        data.mkdir(parents=True, exist_ok=True)

    def reuse_bot_audio(self, info, final, command):
        """Copy an explicitly configured bot output; validate before publication."""
        directory = os.getenv('BOT_AUDIO_DIR', '')
        if not directory or command['download']['bitrate'] != '192K' or command['durationSeconds'] is None:
            return False
        directory = Path(directory)
        if not directory.is_dir():
            return False
        video = info['id']
        try:
            candidates = [p for p in directory.iterdir()
                          if (p.name == f'{video}.mp3' or p.name.endswith(f' [{video}].mp3'))
                          and not p.is_symlink() and p.is_file()]
        except OSError:
            return False
        if len(candidates) != 1:
            return False
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.data, prefix='.bot-audio-', suffix='.mp3', delete=False) as target:
                temporary = Path(target.name)
                with candidates[0].open('rb') as source:
                    shutil.copyfileobj(source, target)
            actual, _ = self.prober(temporary)
            verify_duration(command['durationSeconds'], actual)
            temporary.replace(final)
            LOG.event('bot_audio_reused', id=video)
            return True
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as e:
            LOG.event('bot_audio_rejected', 'warning', id=video, **describe_error(e))
            return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def download(self, info, final, command):
        if self.reuse_bot_audio(info, final, command):
            return
        # yt-dlp chooses an audio-only track, then FFmpeg converts it. Fragment loss is fatal.
        options = command['download']
        # A replay still in processing may serve a different set of fragments on retry.
        fresh = info.get('live_status') == 'post_live'
        work = self.data / 'tmp' / info['id']
        if fresh:
            work /= 'post_live'
        work.mkdir(parents=True, exist_ok=True)
        extra = ['--force-overwrites'] if fresh else []
        if options['playerClients']:
            extra += ['--extractor-args', f"youtube:player_client={','.join(options['playerClients'])}"]
        run(['yt-dlp', *extra, '--no-playlist', '--js-runtimes', 'deno', '--abort-on-unavailable-fragments', '--retries', str(options['retries']), '--fragment-retries', str(options['fragmentRetries']), '--socket-timeout', '30', '--retry-sleep', 'http:exp=1:20', '-f', options['format'], '-x', '--audio-format', 'mp3', '--audio-quality', options['bitrate'], '--no-progress', '-o', str(work / 'source.%(ext)s'), watch_url(info['id'])], timeout=options['timeoutSeconds'], event='audio_downloaded', id=info['id'])
        candidate = work / 'source.mp3'
        duration, _ = self.prober(candidate)
        verify_duration(command['durationSeconds'], duration)
        candidate.replace(final)

    def process(self, info, command):
        video = info['id']
        if not ID.fullmatch(video):
            raise ValueError('invalid_video_id')
        self.state.discover(info)
        row = self.state.row(video)
        if row['state'] == 'published':
            return
        stage = row['state']
        begun = monotonic()
        try:
            payload = json.loads(row['payload']) if row['payload'] else None
            if not payload:
                stage = 'downloading'
                self.state.stage(video, stage)
                LOG.event('stage_started', id=video, stage=stage, attempt=row['attempts'] + 1, liveStatus=info.get('live_status'), expectedSeconds=info.get('duration'))
                final = self.data / f'{video}.mp3'
                # A crash after atomic local rename is recovered without another download.
                if final.exists():
                    try:
                        duration, _ = self.prober(final)
                        verify_duration(command['durationSeconds'], duration)
                    except Exception as e:
                        LOG.event('local_audio_invalid', 'warning', id=video, **describe_error(e))
                        final.replace(final.with_suffix('.invalid'))
                if not final.exists():
                    self.downloader(info, final, command)
                duration, size = self.prober(final)
                verify_duration(command['durationSeconds'], duration)
                started = datetime.fromtimestamp(info.get('release_timestamp') or info['timestamp'], KST)
                payload = {'item': {'id': video, 'title': info.get('title') or video, 'sourceUrl': watch_url(video), 'broadcastStartedAt': started.isoformat(), 'serviceDate': started.date().isoformat(), 'durationSeconds': duration, 'sizeBytes': size, 'bitrateKbps': int(command['download']['bitrate'].removesuffix('K')), 'objectKey': f'audio/{started:%Y/%m}/{video}.mp3', 'publishedAt': now(), 'audioScope': 'full_service', 'availability': 'available'}, 'sha256': sha256(final)}
                self.state.stage(video, 'converted', payload)
                LOG.event('stage_finished', id=video, stage='converted', elapsedSeconds=round(monotonic() - begun, 1), expectedSeconds=info.get('duration'), actualSeconds=duration, sizeBytes=size)
            item = payload['item']
            item['serviceKind'] = command['serviceKind']
            validate_catalog({'schemaVersion': 1, 'updatedAt': now(), 'items': [item]})
            stage = 'upload'
            if not self.store.verified(item['objectKey'], item['sizeBytes'], payload['sha256']):
                local = self.data / f'{video}.mp3'
                if not local.exists() or local.stat().st_size != item['sizeBytes'] or sha256(local) != payload['sha256']:
                    raise ValueError('local_checksum_mismatch')
                self.store.upload(local, item['objectKey'], payload['sha256'])
                if not self.store.verified(item['objectKey'], item['sizeBytes'], payload['sha256']):
                    raise ValueError('remote_verification_failed')
            self.state.stage(video, 'uploaded', payload)
            LOG.event('stage_finished', id=video, stage='uploaded', elapsedSeconds=round(monotonic() - begun, 1))
            stage = 'catalog'
            existing = self.store.get_json('metadata/catalog.json')
            if existing is None:
                existing = {'schemaVersion': 1, 'updatedAt': now(), 'items': []}
            validate_catalog(existing)  # Fail closed: never erase a corrupt catalog.
            previous = next((i for i in existing['items'] if i['id'] == video), None)
            if previous:
                item['publishedAt'] = previous['publishedAt']
            else:
                item['publishedAt'] = now()
            existing['items'] = [i for i in existing['items'] if i['id'] != video] + [item]
            existing['items'].sort(key=lambda i: i['broadcastStartedAt'], reverse=True)
            existing['updatedAt'] = now()
            validate_catalog(existing)
            self.store.put_json('metadata/catalog.json', existing)
            self.state.stage(video, 'published', payload)
            LOG.event('published', id=video, state='published', serviceKind=item['serviceKind'], serviceDate=item['serviceDate'], elapsedSeconds=round(monotonic() - begun, 1))
        except Exception as e:
            self.state.fail(video, stage, e)
            row = self.state.row(video)
            LOG.event('collection_failed', 'error', id=video, state='failed', stage=stage, **describe_error(e), attempts=row['attempts'], elapsedSeconds=round(monotonic() - begun, 1))
            raise

def watch_url(video):
    return f'https://www.youtube.com/watch?v={video}'

def inspect(video):
    """Public facts about one broadcast. Signed format URLs are never kept."""
    info = json.loads(run(['yt-dlp', '--dump-single-json', '--skip-download', '--no-playlist', '--retries', '3', '--socket-timeout', '30', '--js-runtimes', 'deno', watch_url(video)], timeout=180))
    return {k: info.get(k) for k in FACTS}

@contextmanager
def single_run(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(str(directory / 'collector.lock'), timeout=0):
        yield

def package_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None

def free_bytes(directory):
    try:
        return shutil.disk_usage(directory).free
    except OSError:
        return None

class Service:
    """Accepts requests on HTTP threads and downloads them one at a time on a single worker thread."""
    def __init__(self, state_dir, data_dir, store, inspector=inspect, **collector):
        self.state_dir, self.data_dir, self.store = state_dir, data_dir, store
        self.inspector, self.options = inspector, collector
        self.current = None
        self.wake, self.status_lock = threading.Event(), threading.Lock()

    # --- HTTP side: each call opens its own SQLite connection.
    def report(self):
        state = State(self.state_dir)
        try:
            queued = [r['id'] for r in state.queue()]
            jobs = {}
            for row in state.unfinished():
                jobs[row['id']] = {'id': row['id'], 'state': 'failed' if row['last_error'] else row['state'], 'attempts': row['attempts'], 'stage': row['failed_stage'], 'code': row['last_error'], 'startedAt': started_at(json.loads(row['info']))}
            for video in queued:
                jobs.setdefault(video, {'id': video, 'attempts': 0})['state'] = 'working' if video == self.current else 'queued'
            catalog = self.store.get_json('metadata/catalog.json') or {'items': []}
            published = state.published() | {i['id'] for i in catalog['items']}
            return {'published': sorted(published), 'jobs': list(jobs.values()),
                    'worker': {'queued': len(queued), 'ytDlp': package_version('yt-dlp'), 'collector': VERSION, 'freeBytes': free_bytes(self.data_dir)}}
        finally:
            state.db.close()

    def accept(self, body):
        REQUEST.validate(body)
        state = State(self.state_dir)
        try:
            done = state.published()
            videos = [(item['url'][-11:], item) for item in body['items']]
            accepted = [v for v, item in videos if v not in done and state.enqueue(v, item)]
        finally:
            state.db.close()
        LOG.event('request_received', status=body['status'], requested=[v for v, _ in videos], accepted=accepted)
        self.write_status(body['status']['serviceDate'], body['status']['state'])
        self.wake.set()
        return {'accepted': len(accepted)}

    def write_status(self, day, status):
        with self.status_lock:
            old = self.store.get_json('metadata/collector-status.json') or {}
            catalog = self.store.get_json('metadata/catalog.json')
            if catalog is not None:
                try:
                    validate_catalog(catalog)
                except Exception as e:
                    LOG.event('catalog_invalid', 'error', **describe_error(e))
                    catalog, status = None, 'failed'
            last = max((i['publishedAt'] for i in (catalog or {}).get('items', [])), default=old.get('lastPublishedAt'))
            self.store.put_json('metadata/collector-status.json', {'serviceDate': day, 'state': status, 'lastCheckedAt': now(), 'lastPublishedAt': last})

    # --- Worker side
    def work_forever(self):
        while True:
            self.wake.clear()
            try:
                self.drain()
            except Exception as e:  # e.g. disk full: keep the queue and try again later.
                LOG.event('worker_failed', 'error', **describe_error(e))
                self.wake.clear()
            self.wake.wait(600)

    def drain(self):
        state = State(self.state_dir)
        try:
            collector = Collector(state, self.store, self.data_dir, **self.options)
            while queue := state.queue():
                row = queue[0]
                self.current = row['id']
                state.start_request(row['id'])
                request = json.loads(row['body'])
                begun = monotonic()
                LOG.begin()
                LOG.event('job_started', id=row['id'], serviceKind=request['serviceKind'], startsBetween=request['startsBetween'], ytDlp=package_version('yt-dlp'), collector=VERSION, freeBytes=free_bytes(self.data_dir))
                error = self.handle(collector, row['id'], request, crashed=row['starts'] >= 3)
                state.finish_request(row['id'])
                LOG.event('job_finished', 'error' if error else 'info', id=row['id'], result='failed' if error else 'published', code=error and safe_error(error), elapsedSeconds=round(monotonic() - begun, 1))
                day = datetime.fromisoformat(request['startsBetween'][0]).astimezone(KST).date().isoformat()
                if (self.store.get_json('metadata/collector-status.json') or {}).get('serviceDate') == day:
                    self.write_status(day, 'failed' if error else 'ready')
        finally:
            self.current = None
            state.db.close()

    def handle(self, collector, video, request, crashed=False):
        """Returns the error, or None once published. Vercel decides whether to ask again."""
        state = collector.state
        info = {'id': video}
        try:
            if crashed:
                raise RuntimeError('worker_crashed')
            row = state.row(video)
            if row and row['state'] in ('converted', 'uploaded'):
                info = json.loads(row['info'])  # Resume publishing without asking YouTube again.
            else:
                info = self.inspector(video)
            state.channel(info.get('channel_id'))
            started = started_at(info)
            first, last = map(datetime.fromisoformat, request['startsBetween'])
            LOG.event('broadcast', id=video, title=info.get('title'), startedAt=started, live_status=info.get('live_status'), duration=info.get('duration'))
            if started is None or not first <= datetime.fromisoformat(started) < last:
                raise ValueError('unexpected_start_time')
            seconds, status = info.get('duration'), info.get('live_status')
            if status not in ('was_live', 'post_live') or (status == 'post_live' and not seconds):
                raise ValueError('broadcast_not_ready')
        except Exception as e:
            state.discover(info)
            state.fail(video, 'metadata', e)
            LOG.event('collection_failed', 'error', id=video, stage='metadata', **describe_error(e))
            return e
        slack = max(request['tolerance']['seconds'], (seconds or 0) * request['tolerance']['ratio'])
        limits = {'min': max(1, seconds - slack), 'max': seconds + slack} if seconds else None
        try:
            collector.process(info, {'serviceKind': request['serviceKind'], 'download': request['download'], 'durationSeconds': limits})
        except Exception as e:  # Already stored and logged by process.
            return e

def http_server(service, token, address=('0.0.0.0', 8080)):
    class Handler(BaseHTTPRequestHandler):
        timeout = 30
        def reply(self, status, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def answer(self, action):
            given = self.headers.get('Authorization', '').encode()
            if self.path != '/jobs':
                return self.reply(404, {'error': 'not_found'})
            if not hmac.compare_digest(given, f'Bearer {token}'.encode()):
                return self.reply(401, {'error': 'unauthorized'})
            try:
                self.reply(200, action())
            except ValidationError as e:
                self.reply(400, {'error': 'invalid_request', 'path': '/'.join(map(str, e.absolute_path)), 'rule': str(e.validator)})
            except ValueError:
                self.reply(400, {'error': 'invalid_request'})
            except Exception as e:
                LOG.event('request_failed', 'error', **describe_error(e))
                self.reply(500, {'error': safe_error(e)})
        def body(self):
            size = int(self.headers.get('Content-Length') or 0)
            if not 0 < size <= 256 * 1024:
                raise ValueError('invalid_size')
            return json.loads(self.rfile.read(size))
        def do_GET(self):
            self.answer(service.report)
        def do_POST(self):
            self.answer(lambda: service.accept(self.body()))
        def log_message(self, *args):
            pass
    return ThreadingHTTPServer(address, Handler)

VERSION = sha256(Path(__file__))[:12]

def make_store():
    return LocalStore(Path(os.environ['NAS_LIBRARY_DIR'])) if os.getenv('STORAGE_MODE') == 'nas' else R2Store()

def serve(state_dir, data_dir):
    token = os.getenv('COLLECTOR_TOKEN', '')
    if len(token) < 32:
        LOG.event('not_configured', 'error', detail='COLLECTOR_TOKEN must have at least 32 characters')
        return 1
    with single_run(state_dir):
        data_dir.mkdir(parents=True, exist_ok=True)
        service = Service(state_dir, data_dir, make_store())
        server = http_server(service, token)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        threading.Thread(target=service.work_forever, daemon=True).start()
        LOG.event('service_started', ytDlp=package_version('yt-dlp'), collector=VERSION, freeBytes=free_bytes(data_dir))
        server.serve_forever()

def retention_report(data_dir):
    existing = validate_catalog(make_store().get_json('metadata/catalog.json'))
    cutoff = datetime.now(KST).date() - timedelta(days=int(os.getenv('RETENTION_DAYS', '90')))
    print(json.dumps({'deletionEnabled': False, 'candidates': [{'id': i['id'], 'localExists': (data_dir / f"{i['id']}.mp3").exists()} for i in existing['items'] if date.fromisoformat(i['serviceDate']) < cutoff]}))
    return 0

def main(argv=None):
    parser = argparse.ArgumentParser(description='방송 URL을 받아 MP3로 저장·게시하는 NAS 서비스. 무엇을 받을지는 apps/control이 정합니다.')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--serve', action='store_true', help='다운로드 요청을 기다리며 계속 실행')
    mode.add_argument('--retention-report', action='store_true', help='삭제 없이 보관 기간 초과 목록 출력')
    args = parser.parse_args(argv)
    data_dir = Path(os.getenv('DATA_DIR', './data'))
    LOG.open(Path(os.getenv('LOG_DIR', './logs')))
    try:
        return serve(Path(os.getenv('STATE_DIR', './state')), data_dir) if args.serve else retention_report(data_dir)
    except Timeout:
        LOG.event('already_running', 'error', code='already_running')
        return 2
    except Exception as e:
        LOG.event('service_failed', 'error', **describe_error(e))
        return 1
    finally:
        LOG.close()

if __name__ == '__main__':
    sys.exit(main())
