"""Shared HTTP helpers for MediaMaster site indexers.

The helpers intentionally keep the existing JSON contract of each indexer
untouched.  Selenium implementations remain as fallbacks; these helpers only
provide faster request/response primitives for sites that can be accessed
without a browser.
"""

import json
import random
import re
import time
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class SiteHttpError(RuntimeError):
    """Raised when an HTTP site path cannot be completed."""


class SiteHttpClient:
    def __init__(self, config, site, verify_ssl=True):
        self.config = config or {}
        self.site = site
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.config.get("site_http_user_agent", DEFAULT_UA),
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        self.timeout = int(self.config.get(f"{site}_http_timeout_seconds", self.config.get("site_http_timeout_seconds", 20)))
        self.verify_ssl = verify_ssl
        self.min_delay = float(self.config.get("site_http_min_delay", 0.5))
        self.max_delay = float(self.config.get("site_http_max_delay", 1.5))
        self.max_retries = int(self.config.get("site_http_max_retries", 3))
        self._last_request = 0.0

    def _pace(self):
        elapsed = time.time() - self._last_request
        wait = random.uniform(self.min_delay, self.max_delay) - elapsed
        if wait > 0:
            time.sleep(wait)

    def request(self, method, url, **kwargs):
        """发送请求并在超时/服务端错误时重试。

        部分站点（BTYS）响应较慢或偶发 5xx，重试可显著降低整条索引
        任务因单次网络抖动而失败的概率；4xx 直接抛出由调用方回退。
        """
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("verify", self.verify_ssl)
        last_error = None
        for attempt in range(max(1, self.max_retries)):
            self._pace()
            try:
                response = self.session.request(method, url, **kwargs)
            except requests.RequestException as e:
                last_error = e
                self._last_request = time.time()
                if attempt + 1 >= max(1, self.max_retries):
                    raise SiteHttpError(f"{self.site} 请求失败: {url}: {e}") from e
                time.sleep(min(2 ** attempt * 1.5, 8))
                continue
            self._last_request = time.time()
            if response.status_code >= 500 and attempt + 1 < max(1, self.max_retries):
                last_error = SiteHttpError(f"{self.site} HTTP {response.status_code}: {url}")
                time.sleep(min(2 ** attempt * 1.5, 8))
                continue
            if response.status_code >= 400:
                raise SiteHttpError(f"{self.site} HTTP {response.status_code}: {url}")
            return response
        raise SiteHttpError(f"{self.site} 请求失败: {url}: {last_error}")

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def _formhash(html):
    match = re.search(r'name=["\']formhash["\']\s+value=["\']([^"\']+)', html or "")
    return match.group(1) if match else None


def discuz_login(client, base_url, username, password):
    """Login to a Discuz-style site using the same form Selenium submits."""
    base = (base_url or "").rstrip("/")
    login_url = f"{base}/member.php?mod=logging&action=login"
    page = client.get(login_url)
    data = {
        "username": username or "",
        "password": password or "",
        "cookietime": "2592000",
        "formhash": _formhash(page.text) or "",
        "loginsubmit": "yes",
        "infloat": "yes",
        "lssubmit": "yes",
    }
    result = client.post(login_url, data=data, allow_redirects=True)
    body = result.text
    logged = any(token in body for token in ("欢迎您回来", "vwmy", "dropdown-avatar"))
    if not logged:
        raise SiteHttpError("Discuz login did not produce a logged-in page")
    return True


def discuz_search(client, base_url, keyword):
    """Return raw thread items from a Discuz forum search."""
    base = (base_url or "").rstrip("/")
    url = f"{base}/search.php?mod=forum&srchtxt={quote(str(keyword))}&searchsubmit=yes"
    response = client.get(url)
    soup = BeautifulSoup(response.text, "html.parser")
    items = []
    for row in soup.select("#threadlist li.pbw"):
        link = row.select_one("h3.xs3 a")
        if not link:
            continue
        views = row.select_one("p.xg1")
        popularity = 0
        if views:
            match = re.search(r"(\d+)\s*次查看", views.get_text(" ", strip=True))
            if match:
                popularity = int(match.group(1))
        items.append({
            "title": link.get_text(" ", strip=True),
            "link": urljoin(base, link.get("href", "")),
            "popularity": popularity,
        })
    return items


def btys_search(client, base_url, keyword):
    base = (base_url or "").rstrip("/")
    url = f"{base}/search/{quote(str(keyword))}"
    response = client.get(url)
    soup = BeautifulSoup(response.text, "html.parser")
    items = []
    seen = set()
    for card in soup.select(".module-item a[href]"):
        title = card.get_text(" ", strip=True)
        link = urljoin(base, card.get("href", ""))
        if not title or link in seen:
            continue
        seen.add(link)
        items.append({"title": title, "link": link, "popularity": 0})
    return items


def btys_detail_resources(client, detail_url, retries=2):
    """Return the torrent resource rows of a BTYS detail page.

    Each row lives in ``.module-row-info`` and links to the download page
    ``/tdown/{id}.html``; the release name is in ``h4`` and the download
    counter in ``.btn-down span``.  Rows are grouped by the resolution tab
    they belong to (``data-dropdown-value``).

    The site occasionally answers with a stripped-down page that contains no
    resource rows, so the page is re-fetched a couple of times before the
    empty result is reported.
    """
    response = None
    soup = None
    for attempt in range(max(1, retries)):
        response = client.get(detail_url)
        soup = BeautifulSoup(response.text, "html.parser")
        if soup.select(".module-row-info"):
            break
        if attempt + 1 < max(1, retries):
            time.sleep(2)

    tab_labels = []
    for tab in soup.select(".module-tab-item.downtab-item"):
        span = tab.select_one("span")
        label = (span.get("data-dropdown-value") if span else None) or tab.get_text(" ", strip=True)
        label = str(label or "").strip()
        if "网盘" not in label:
            tab_labels.append(label)

    rows = []
    for index, container in enumerate(soup.select(".module-downlist")):
        tab_label = tab_labels[index] if index < len(tab_labels) else ""
        for row in container.select(".module-row-info"):
            anchor = row.select_one("a.module-row-text.copy") or row.select_one("a[href]")
            if anchor is None:
                continue
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            title_node = row.select_one(".module-row-title h4") or row.select_one(".module-row-title")
            title = title_node.get_text(" ", strip=True) if title_node is not None else ""
            if not title:
                title = (anchor.get("title") or "").strip()
            popularity = 0
            counter = row.select_one(".btn-down span") or row.select_one(".module-row-shortcuts span")
            if counter is not None:
                try:
                    popularity = int(counter.get_text(" ", strip=True) or 0)
                except ValueError:
                    popularity = 0
            rows.append({
                "title": title,
                "link": urljoin(detail_url, href),
                "popularity": popularity,
                "tab": tab_label,
            })
    return rows


def bt0_search(client, base_url, keyword, media_type="movie"):
    """Query the public BT0 API used by the site frontend.

    ``media_type`` accepts movie/tv; empty string means both.
    """
    base = (base_url or "").rstrip("/")
    params = {
        "app_id": "83768d9ad4",
        "identity": "23734adac0301bccdcb107c4aa21f96c",
        "sb": str(keyword),
        "sk": "movie" if media_type == "movie" else "tv" if media_type == "tv" else "",
        "page": 1,
        "limit": 50,
    }
    response = client.get(f"{base}/prod/api/v1/getVideoList", params=params)
    payload = response.json()
    if not payload.get("success"):
        raise SiteHttpError(f"BT0 API error: {payload.get('message')}")
    rows = (payload.get("data") or {}).get("data") or []
    items = []
    for row in rows:
        quality = row.get("quality") or row.get("definition") or ""
        link = f"{base}/movie/{row.get('idcode', '')}.html"
        for part in [q.strip() for q in re.split(r"[,\s]+", quality) if q.strip()]:
            items.append({
                "title": f"{row.get('title', '')} {part}",
                "link": link,
                "popularity": int(row.get("seed_num") or 0),
                "year": row.get("years", ""),
                "resolution_hint": part,
                "source_item": row,
            })
        if not quality:
            items.append({
                "title": row.get("title", ""),
                "link": link,
                "popularity": int(row.get("seed_num") or 0),
                "year": row.get("years", ""),
                "resolution_hint": "",
                "source_item": row,
            })
    return items


def gy_prepare(client, base_url, username, password):
    """Solve the GY proof-of-work challenge and login."""
    base = (base_url or "").rstrip("/")
    challenge = client.get(f"{base}/res/pow").json()
    y = int(challenge["x"], 16)
    modulus = int(challenge["N"], 16)
    for _ in range(int(challenge["t"])):
        y = (y * y) % modulus
    payload = {"y": format(y, "x")}
    if challenge.get("challenge_id"):
        payload["id"] = challenge["challenge_id"]
    client.post(f"{base}/res/pow", data=payload)
    result = client.post(f"{base}/user/login", data={
        "code": "",
        "siteid": "1",
        "dosubmit": "1",
        "cookietime": "10506240",
        "username": username or "",
        "password": password or "",
    })
    try:
        code = result.json().get("code")
    except ValueError:
        code = None
    if code != 200:
        raise SiteHttpError("GY login failed")
    return True


def _extract_js_object(text, name):
    match = re.search(rf"_obj\.{re.escape(name)}=(\{{.*?\}});", text or "", re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def gy_search(client, base_url, keyword):
    """Return movie candidates from the injected ``_obj.search`` payload."""
    base = (base_url or "").rstrip("/")
    response = client.get(f"{base}/search?q={quote(str(keyword))}")
    data = _extract_js_object(response.text, "search") or {}
    result = data.get("l") or {}
    items = []
    for index, title in enumerate(result.get("title") or []):
        directory = (result.get("d") or [])[index] if index < len(result.get("d") or []) else ""
        identifier = (result.get("i") or [])[index] if index < len(result.get("i") or []) else ""
        year = (result.get("year") or [])[index] if index < len(result.get("year") or []) else ""
        items.append({
            "title": title,
            "year": str(year),
            "url": f"{base}/{directory}/{identifier}",
            "dir": directory,
            "id": identifier,
            "popularity": 0,
        })
    return items


def gy_resources(client, base_url, directory, identifier):
    """Return resource rows from the GY ``/res/downurl`` API.

    The payload stores parallel arrays under ``downlist.list``: ``t`` titles,
    ``s`` sizes, ``e`` seed counts, ``m`` info-hash values, ``u`` resource
    ids and ``k`` resource kinds (0 = magnet, 1 = zip, 2 = folder).  The
    direct torrent link is ``/dbt/{u}/{hex}`` where ``hex`` comes from
    ``downlist.hex``.
    """
    base = (base_url or "").rstrip("/")
    response = client.get(f"{base}/res/downurl/{directory}/{identifier}")
    payload = response.json()
    downlist = (payload.get("downlist") or {})
    items = downlist.get("list") or {}
    hex_key = downlist.get("hex") or ""
    sizes = items.get("s") or []
    seeds = items.get("e") or []
    hashes = items.get("m") or []
    ids = items.get("u") or []
    kinds = items.get("k") or []
    rows = []
    for index, title in enumerate(items.get("t") or []):
        resource_id = ids[index] if index < len(ids) else ""
        info_hash = hashes[index] if index < len(hashes) else ""
        kind = kinds[index] if index < len(kinds) else 0
        row = {
            "title": title,
            "link": f"{base}/{directory}/{identifier}",
            "size": sizes[index] if index < len(sizes) else "",
            "popularity": seeds[index] if index < len(seeds) else 0,
            "resource_id": resource_id,
            "info_hash": info_hash,
            "kind": kind,
        }
        if resource_id and hex_key:
            row["torrent_url"] = f"{base}/dbt/{resource_id}/{hex_key}"
        if info_hash:
            row["magnet"] = f"magnet:?xt=urn:btih:{info_hash}&dn={quote(str(title))}"
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 站点可用性探测
# ---------------------------------------------------------------------------

def probe_discuz_site(client, base_url, keyword, username="", password=""):
    """探测 Discuz 站点（BTHD / HDTV）是否可用。

    先打开登录页确认站点可达，再尝试登录确认账号可用；搜索环节允许
    空结果（探测词未必命中具体资源），以免误判站点异常。
    """
    base = (base_url or "").rstrip("/")
    login_url = f"{base}/member.php?mod=logging&action=login"
    page = client.get(login_url)
    if not _formhash(page.text):
        raise SiteHttpError("登录页未返回 formhash")
    if username and password:
        discuz_login(client, base, username, password)
    items = discuz_search(client, base, keyword)
    return {"items": len(items)}


def probe_btys_site(client, base_url, keyword):
    """探测 BTYS 站点：搜索页可达且能解析出影片卡片。

    搜索词未必命中具体影片，因此以「搜索页可达且结构可解析」为准。
    """
    base = (base_url or "").rstrip("/")
    response = client.get(f"{base}/search/{quote(str(keyword))}")
    soup = BeautifulSoup(response.text, "html.parser")
    if not soup.select(".module-item, .module-items"):
        raise SiteHttpError("搜索页未返回影片卡片结构")
    items = btys_search(client, base, keyword)
    return {"items": len(items)}


def probe_bt0_site(client, base_url, keyword, media_type="movie"):
    """探测 BT0 站点：公开 API 可查询且返回结构化数据。"""
    base = (base_url or "").rstrip("/")
    params = {
        "app_id": "83768d9ad4",
        "identity": "23734adac0301bccdcb107c4aa21f96c",
        "sb": str(keyword),
        "sk": media_type if media_type in ("movie", "tv") else "",
        "page": 1,
        "limit": 5,
    }
    response = client.get(f"{base}/prod/api/v1/getVideoList", params=params)
    payload = response.json()
    if not payload.get("success"):
        raise SiteHttpError(f"BT0 API error: {payload.get('message')}")
    rows = (payload.get("data") or {}).get("data") or []
    return {"items": len(rows)}


def probe_gy_site(client, base_url, username="", password=""):
    """探测 GY 站点：PoW 挑战可解且能完成登录。"""
    base = (base_url or "").rstrip("/")
    if username and password:
        gy_prepare(client, base, username, password)
    else:
        # 未配置账号时至少验证 PoW 挑战可解
        challenge = client.get(f"{base}/res/pow").json()
        if not challenge.get("N") or not challenge.get("x"):
            raise SiteHttpError("PoW 挑战数据不完整")
    return {"items": 1}


def probe_generic_site(client, base_url, keyword):
    """通用探测：首页可达且页面包含预期关键词。"""
    base = (base_url or "").rstrip("/")
    response = client.get(base)
    body = response.text.lower()
    if keyword and keyword.lower() not in body:
        raise SiteHttpError(f"页面未包含关键词 {keyword}")
    return {"items": 1}


def probe_cloudflare_site(client, base_url, keyword):
    """探测受 Cloudflare 保护的站点（SeedHub）。

    Cloudflare 挑战页会返回 403 并包含 ``cf_chl_opt`` 与
    "Just a moment" 等特征，可据此快速判定拦截状态，避免每次检测都
    等待浏览器验证码超时。
    """
    base = (base_url or "").rstrip("/")
    response = client.get(base)
    body = response.text.lower()
    if response.status_code == 403:
        if "cf_chl_opt" in body or "just a moment" in body:
            raise SiteHttpError("Cloudflare 挑战拦截，站点当前不可直连")
        raise SiteHttpError(f"HTTP {response.status_code}")
    if keyword and keyword.lower() not in body:
        raise SiteHttpError(f"页面未包含关键词 {keyword}")
    return {"items": 1}
