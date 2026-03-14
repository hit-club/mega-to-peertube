import os
import time
import requests
from requests.exceptions import SSLError
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from logger import logger


# Load environment variables
load_dotenv(override=True)

API_URL = os.getenv("PEERTUBE_URL", "").rstrip('/')
USERNAME = os.getenv("PEERTUBE_USER")
PASSWORD = os.getenv("PEERTUBE_PASS")
CHANNEL_ID = os.getenv("PEERTUBE_CHANNEL_ID")

class PeerTubeClient:
    """
    Wrapper for uploading videos to a PeerTube instance, with built-in OAuth2 and
    resilient HTTP session. Handles SSL write errors with retries.

    Usage:
        client = PeerTubeClient()
        response = client.upload_file("/path/to/video.mp4")
    """
    def __init__(self, base_url=None, channel_id=None, timeout=60, max_retries=3, backoff_factor=1):
        self.base_url = (base_url or API_URL).rstrip('/')
        if not self.base_url:
            raise ValueError("PeerTube URL must be provided via constructor or PEERTUBE_URL env var")
        self.channel_id = channel_id or CHANNEL_ID
        if not self.channel_id:
            raise ValueError("Channel ID must be provided via constructor or PEERTUBE_CHANNEL_ID env var")
        self.timeout = timeout
        self.max_ssl_retries = max_retries
        self.backoff_factor = backoff_factor

        # Obtain OAuth token
        # Prepare a session with HTTP retries
        self.session = requests.Session()
        retries = Retry(
            total=max_retries,
            backoff_factor=backoff_factor,
            status_forcelist=[429, 502, 503, 504],
            allowed_methods=["POST"]
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        token_type, access_token = self._get_access_token()
        self.session.headers.update({'Authorization': f"{token_type} {access_token}"})

    def _get_oauth_client(self):
        url = f"{self.base_url}/api/v1/oauth-clients/local"
        resp = requests.get(url, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        return data.get('client_id'), data.get('client_secret')

    def _get_access_token(self):
        client_id, client_secret = self._get_oauth_client()
        token_url = f"{self.base_url}/api/v1/users/token"
        payload = {
            'client_id': client_id,
            'client_secret': client_secret,
            'grant_type': 'password',
            'response_type': 'code',
            'username': USERNAME,
            'password': PASSWORD,
        }
        resp = self.session.post(token_url, data=payload, timeout=self.timeout)
        resp.raise_for_status()
        token_data = resp.json()
        return token_data.get('token_type'), token_data.get('access_token')

    def upload_file(self, filepath, timeout=None, name=None):
        if not os.path.isfile(filepath):
            raise FileNotFoundError(f"File not found: {filepath}")
        video_name = name or os.path.basename(filepath)
        url = f"{self.base_url}/api/v1/videos/upload"

        attempts = 0
        while True:
            try:
                with open(filepath, 'rb') as f:
                    files = {'videofile': (video_name, f, 'video/mp4')}
                    data = {'channelId': self.channel_id, 'name': video_name, 'privacy': 1}
                    logger.info(f"Uploading '{video_name}' to {url} (attempt {attempts+1})")
                    resp = self.session.post(url, files=files, data=data, timeout=timeout or self.timeout)
                resp.raise_for_status()
                logger.info(f"Upload completed: {video_name}")
                return resp.json()
            except SSLError as e:
                attempts += 1
                if attempts > self.max_ssl_retries:
                    logger.error(f"Max SSL retries exceeded for {video_name}")
                    raise
                backoff = self.backoff_factor * (2 ** (attempts - 1))
                logger.warning(f"SSL error on upload: {e}. Retrying in {backoff}s...")
                time.sleep(backoff)

# CLI test
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Upload a video file to PeerTube")
    parser.add_argument('filepath', help='Path to the local MP4 file')
    parser.add_argument('--name', help='Optional display name for the video')
    parser.add_argument('--channel', help='Override PeerTube channel ID')
    args = parser.parse_args()

    client = PeerTubeClient(channel_id=args.channel)
    try:
        result = client.upload_file(args.filepath, name=args.name)
        logger.info("Response:", result)
    except Exception as e:
        logger.error("Upload failed:", e)
