import json
import threading

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class DirectusError(RuntimeError):
    pass


class DirectusClient:
    """
    Minimal Directus REST client (static token). One requests session per thread,
    because the pipeline workers call it concurrently.
    """

    def __init__(self, base_url, token, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._local = threading.local()

    @property
    def session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers["Authorization"] = f"Bearer {self.token}"
            retries = Retry(
                total=5,
                backoff_factor=1,
                status_forcelist=[429, 502, 503, 504],
                allowed_methods=["GET", "POST", "PATCH"],
            )
            s.mount("https://", HTTPAdapter(max_retries=retries))
            s.mount("http://", HTTPAdapter(max_retries=retries))
            self._local.session = s
        return s

    def _request(self, method, path, **kwargs):
        resp = self.session.request(method, f"{self.base_url}{path}", timeout=self.timeout, **kwargs)
        if not resp.ok:
            raise DirectusError(f"{method} {path} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json().get("data") if resp.content else None

    @staticmethod
    def _params(filter=None, fields=None, sort=None, limit=None, offset=None):
        params = {}
        if filter:
            params["filter"] = json.dumps(filter)
        if fields:
            params["fields"] = ",".join(fields)
        if sort:
            params["sort"] = ",".join(sort)
        if limit is not None:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        return params

    def items(self, collection, filter=None, fields=None, sort=None, limit=None):
        """Items matching filter. Without limit, pages through all of them."""
        if limit is not None:
            return self._request("GET", f"/items/{collection}",
                                 params=self._params(filter, fields, sort, limit))
        result, page = [], 500
        while True:
            batch = self._request("GET", f"/items/{collection}",
                                  params=self._params(filter, fields, sort or ["id"], page, len(result)))
            result.extend(batch)
            if len(batch) < page:
                return result

    def item(self, collection, key, fields=None):
        return self._request("GET", f"/items/{collection}/{key}", params=self._params(fields=fields))

    def create(self, collection, items):
        """Create a list of items, returns the created items."""
        created = []
        for i in range(0, len(items), 100):
            created.extend(self._request("POST", f"/items/{collection}", json=items[i:i + 100]))
        return created

    def update(self, collection, key, data):
        return self._request("PATCH", f"/items/{collection}/{key}", json=data)

    def update_many(self, collection, keys, data):
        for i in range(0, len(keys), 100):
            self._request("PATCH", f"/items/{collection}", json={"keys": keys[i:i + 100], "data": data})

    def update_where(self, collection, filter, data, fields=None):
        """
        Update all items matching filter, returns the updated items. Directus applies
        the filter right before writing, which is what claiming a job relies on.
        """
        return self._request("PATCH", f"/items/{collection}",
                             params=self._params(fields=fields),
                             json={"query": {"filter": filter, "limit": -1}, "data": data})

    def aggregate_count(self, collection, group_by):
        params = {"aggregate[count]": "*", "groupBy[]": group_by}
        return self._request("GET", f"/items/{collection}", params=params)
