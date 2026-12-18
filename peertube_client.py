import os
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
    Logs in again by itself when the access token expires (after a day by default),
    so long runs keep working.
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
        self.login()

    def login(self):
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
        token = resp.json()
        self.session.headers['Authorization'] = f"{token['token_type']} {token['access_token']}"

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
        """Upload a new public video. Returns {'id', 'uuid', 'shortUUID'}."""
        if not os.path.isfile(filepath):
            raise FileNotFoundError(f"File not found: {filepath}")
        video_name = name or os.path.basename(filepath)
        url = f"{self.base_url}/api/v1/videos/upload"

        attempts = 0
        relogged = False
        while True:
            try:
                with open(filepath, 'rb') as f:
                    files = {'videofile': (os.path.basename(filepath), f, 'video/mp4')}
                    data = {'channelId': channel_id, 'name': video_name, 'privacy': 1}
                    logger.info(f"Uploading '{video_name}' to channel {channel_id} (attempt {attempts+1})")
                    resp = self.session.post(url, files=files, data=data, timeout=timeout or self.timeout)
                if resp.status_code == 401 and not relogged:
                    relogged = True
                    self.login()
                    continue
                resp.raise_for_status()
                logger.info(f"Upload completed: {video_name}")
                return resp.json()['video']
            except SSLError as e:
                attempts += 1
                if attempts > self.max_ssl_retries:
                    logger.error(f"Max SSL retries exceeded for {video_name}")
                    raise
                backoff = self.backoff_factor * (2 ** (attempts - 1))
                logger.warning(f"SSL error on upload: {e}. Retrying in {backoff}s...")
                time.sleep(backoff)

    def replace_file(self, video_id, filepath, timeout=None, chunk_size=64 * 1024 * 1024):
        """
        Replace the file of an existing video (PeerTube >= 6.0, has to be enabled by the admin).
        Uses the resumable protocol, so files larger than 2GB work as well.
        """
        if not os.path.isfile(filepath):
            raise FileNotFoundError(f"File not found: {filepath}")
        size = os.path.getsize(filepath)
        url = f"{self.base_url}/api/v1/videos/{video_id}/source/replace-resumable"

        self.login()  # fresh token, the chunked upload can take a while
        resp = self.session.post(
            url,
            json={'filename': os.path.basename(filepath)},
            headers={'X-Upload-Content-Length': str(size), 'X-Upload-Content-Type': 'video/mp4'},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        # Location may be protocol relative
        upload_url = urljoin(url, resp.headers['Location'])
        logger.info(f"Replacing file of video {video_id} with {filepath} ({size} bytes)")

        offset = 0
        attempts = 0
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
                        logger.error(f"Max retries exceeded replacing video {video_id}")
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
                    continue
                resp.raise_for_status()
                logger.info(f"Replace completed: video {video_id}")
                return
