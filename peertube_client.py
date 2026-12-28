import os
import threading
import time
import requests
from urllib.parse import urljoin
from requests.exceptions import SSLError, ConnectionError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from logger import logger


class PeerTubeClient:
    """
    PeerTube API client with OAuth2 password login and a resilient HTTP session.
    Logs in again by itself shortly before the access token expires (after a day by
    default), so long runs keep working.
    """
    def __init__(self, base_url, username, password, timeout=60, max_retries=3, backoff_factor=1):
        self.base_url = base_url.rstrip('/')
        self.username = username
        self.password = password
        self.timeout = timeout
        self.max_ssl_retries = max_retries
        self.backoff_factor = backoff_factor

        self.session = requests.Session()
        retries = Retry(
            total=max_retries,
            backoff_factor=backoff_factor,
            status_forcelist=[429, 502, 503, 504],
            allowed_methods=["GET", "POST"],
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        self._login_lock = threading.Lock()  # upload workers share this client
        self.token_expires_at = 0
        self.login()

    def login(self, attempts=5):
        """Password login. Retries on server errors, e.g. a short 502 from the proxy."""
        with self._login_lock:
            for attempt in range(1, attempts + 1):
                try:
                    resp = requests.get(f"{self.base_url}/api/v1/oauth-clients/local", timeout=self.timeout)
                    resp.raise_for_status()
                    client = resp.json()
                    resp = requests.post(f"{self.base_url}/api/v1/users/token", timeout=self.timeout, data={
                        'client_id': client['client_id'],
                        'client_secret': client['client_secret'],
                        'grant_type': 'password',
                        'response_type': 'code',
                        'username': self.username,
                        'password': self.password,
                    })
                    resp.raise_for_status()
                    break
                except requests.RequestException as e:
                    status = getattr(e.response, 'status_code', None)
                    retryable = status is None or status == 429 or status >= 500
                    if not retryable or attempt == attempts:
                        raise
                    backoff = 5 * 2 ** (attempt - 1)
                    logger.warning(f"PeerTube login failed ({e}), retrying in {backoff}s")
                    time.sleep(backoff)
            token = resp.json()
            self.session.headers['Authorization'] = f"{token['token_type']} {token['access_token']}"
            self.token_expires_at = time.time() + token.get('expires_in', 3600)

    def ensure_token(self, valid_for=3600):
        """Log in again if the token expires within valid_for seconds."""
        if time.time() + valid_for > self.token_expires_at:
            self.login()

    def _get(self, path, **params):
        """GET with one retry after logging in again on 401 (expired token)."""
        for attempt in (1, 2):
            resp = self.session.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
            if resp.status_code == 401 and attempt == 1:
                self.login()
                continue
            return resp

    # ---------- reading

    def channel(self, handle):
        resp = self._get(f"/api/v1/video-channels/{handle}")
        resp.raise_for_status()
        return resp.json()

    def my_videos(self):
        """All videos of the logged in user, any channel and privacy."""
        videos, start = [], 0
        while True:
            resp = self._get("/api/v1/users/me/videos", start=start, count=100, sort="-publishedAt")
            resp.raise_for_status()
            data = resp.json()
            videos.extend(data['data'])
            start += len(data['data'])
            if not data['data'] or start >= data['total']:
                return videos

    def source_filename(self, video_id):
        """Name of the file the video was originally uploaded from, or None."""
        resp = self._get(f"/api/v1/videos/{video_id}/source")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json().get('inputFilename')

    # ---------- writing

    def upload_file(self, filepath, channel_id, name=None, timeout=None):
        """
        Upload a new public video with the resumable protocol (any file size).
        Returns {'id', 'uuid', 'shortUUID'}.
        """
        video_name = name or os.path.basename(filepath)
        resp = self._resumable_upload(
            f"{self.base_url}/api/v1/videos/upload-resumable",
            {'channelId': channel_id, 'name': video_name, 'privacy': 1,
             'filename': os.path.basename(filepath)},
            filepath, f"'{video_name}' to channel {channel_id}", timeout,
        )
        return resp.json()['video']

    def replace_file(self, video_id, filepath, timeout=None):
        """
        Replace the file of an existing video (PeerTube >= 6.0, has to be enabled by the admin).
        """
        self._resumable_upload(
            f"{self.base_url}/api/v1/videos/{video_id}/source/replace-resumable",
            {'filename': os.path.basename(filepath)},
            filepath, f"new file of video {video_id}", timeout,
        )

    def add_caption(self, video_id, language, filepath):
        """Add or replace the caption track of a video in one language (.srt or .vtt)"""
        self.ensure_token()
        with open(filepath, 'rb') as f:
            resp = self.session.put(
                f"{self.base_url}/api/v1/videos/{video_id}/captions/{language}",
                files={'captionfile': (os.path.basename(filepath), f, 'text/plain')},
                timeout=self.timeout,
            )
        resp.raise_for_status()

    def _resumable_upload(self, init_url, init_json, filepath, label, timeout=None,
                          chunk_size=64 * 1024 * 1024):
        """
        PeerTube's resumable upload: one POST to open an upload session, then the
        file in chunks with Content-Range. A failed chunk is sent again; the server
        says with each 308 how much it has. Returns the response to the last chunk.
        """
        if not os.path.isfile(filepath):
            raise FileNotFoundError(f"File not found: {filepath}")
        size = os.path.getsize(filepath)

        self.ensure_token(valid_for=6 * 3600)  # big uploads can take hours
        resp = self.session.post(
            init_url,
            json=init_json,
            headers={'X-Upload-Content-Length': str(size), 'X-Upload-Content-Type': 'video/mp4'},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        # Location may be protocol relative
        upload_url = urljoin(init_url, resp.headers['Location'])
        logger.info(f"Uploading {label}: {filepath} ({size / 1e9:.2f} GB)")

        offset = 0
        attempts = 0
        try:
            with open(filepath, 'rb') as f:
                while True:
                    f.seek(offset)
                    chunk = f.read(chunk_size)
                    end = offset + len(chunk) - 1
                    try:
                        resp = self.session.put(
                            upload_url,
                            data=chunk,
                            headers={
                                'Content-Type': 'application/octet-stream',
                                'Content-Range': f"bytes {offset}-{end}/{size}",
                            },
                            timeout=timeout or self.timeout,
                        )
                    except (SSLError, ConnectionError) as e:
                        attempts += 1
                        if attempts > self.max_ssl_retries:
                            logger.error(f"Max retries exceeded uploading {label}")
                            raise
                        backoff = self.backoff_factor * (2 ** (attempts - 1))
                        logger.warning(f"Error on chunk upload: {e}. Retrying in {backoff}s...")
                        time.sleep(backoff)
                        continue

                    if resp.status_code == 308:
                        # server reports what it has received so far, e.g. "bytes=0-262143"
                        received = resp.headers.get('Range')
                        offset = int(received.split('-')[1]) + 1 if received else end + 1
                        attempts = 0
                        logger.debug(f"  {offset / size:.0%} of {label}")
                        continue
                    resp.raise_for_status()
                    logger.info(f"Upload completed: {label}")
                    return resp
        except Exception:
            # let PeerTube drop the half uploaded file
            try:
                self.session.delete(upload_url, timeout=self.timeout)
            except Exception:
                pass
            raise
