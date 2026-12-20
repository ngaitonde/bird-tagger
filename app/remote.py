"""Open pictures from a URL: Nextcloud (signed in, or public share links) or any web image.

Nextcloud access uses its WebDAV API with an app password obtained through Login Flow v2
(https://docs.nextcloud.com/server/latest/developer_manual/client_apis/LoginFlow/),
which works with whatever the Nextcloud login page offers, Google sign-in included.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx
from defusedxml import ElementTree as ET

from .imaging import RAW_EXTENSIONS

APP_NAME = "Bird Tagger"
MAX_DOWNLOAD = int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024
MAX_FOLDER_ITEMS = 5000
# Only for local testing against a Nextcloud on this machine; never set in production.
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_HOSTS") == "1"

IMAGE_EXTENSIONS = {
    "jpg", "jpeg", "jpe", "png", "gif", "webp", "avif", "heic", "heif", "hif", "tif", "tiff",
    "bmp", "ico", "jxl", "jp2", "j2k", "psd", "svg", "tga", "ppm", "pgm", "pbm",
} | RAW_EXTENSIONS

NS = {"d": "DAV:", "oc": "http://owncloud.org/ns", "nc": "http://nextcloud.org/ns"}
PROPFIND_BODY = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop><d:getcontenttype/><d:getetag/><d:getcontentlength/><d:resourcetype/>
  <oc:fileid/><oc:permissions/></d:prop>
</d:propfind>"""


class RemoteError(Exception):
    """A problem to show to the user as is."""

    def __init__(self, message: str, conflict: bool = False):
        super().__init__(message)
        self.conflict = conflict  # the remote file changed since we downloaded it


# ---------------------------------------------------------------- safe HTTP


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise RemoteError("Only http and https links are supported.")
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise RemoteError(f"Couldn't find the server {parts.hostname}.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise RemoteError("That link points to a private or local network address.")


def _request(method: str, url: str, *, auth=None, headers=None, content=None, data=None,
             follow=True, stream_to: Path | None = None) -> httpx.Response:
    """One HTTP request with the private-address guard applied to every redirect hop."""
    headers = {"User-Agent": APP_NAME, **(headers or {})}
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
        for _ in range(6):
            _check_url(url)
            req = client.build_request(method, url, headers=headers, content=content, data=data)
            resp = client.send(req, stream=True, auth=auth)
            if follow and resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                resp.close()
                new = urljoin(url, resp.headers["location"])
                if urlsplit(new).netloc != urlsplit(url).netloc:
                    auth = None  # never send credentials to another host
                url = new
                if resp.status_code == 303:
                    method, content, data = "GET", None, None
                continue
            try:
                if stream_to is not None and resp.status_code == 200:
                    size = 0
                    with stream_to.open("wb") as out:
                        for chunk in resp.iter_bytes(1024 * 1024):
                            size += len(chunk)
                            if size > MAX_DOWNLOAD:
                                raise RemoteError(f"That file is larger than {MAX_DOWNLOAD // 1024 // 1024} MB.")
                            out.write(chunk)
                else:
                    resp.read()
            finally:
                resp.close()
            return resp
    raise RemoteError("Too many redirects.")


def _net(fn):
    """Turn network failures into readable errors."""
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except httpx.TimeoutException:
            raise RemoteError("The server took too long to answer.")
        except httpx.HTTPError as e:
            raise RemoteError(f"Couldn't reach the server ({e.__class__.__name__}).")
    return wrapper


# ---------------------------------------------------------------- Nextcloud sign-in


def normalize_server(url: str) -> str:
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parts = urlsplit(url)
    path = parts.path
    for marker in ("/index.php", "/apps/", "/remote.php", "/public.php", "/s/", "/f/", "/login", "/ocs/"):
        i = path.find(marker)
        if i != -1:
            path = path[:i]
    if not parts.hostname:
        raise RemoteError("That doesn't look like a Nextcloud address.")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path.rstrip('/')}"


@_net
def login_start(server: str) -> dict:
    resp = _request("POST", f"{server}/index.php/login/v2")
    if resp.status_code != 200:
        raise RemoteError("That server didn't respond like a Nextcloud server.")
    try:
        data = resp.json()
        return {"login_url": data["login"], "token": data["poll"]["token"], "endpoint": data["poll"]["endpoint"]}
    except (ValueError, KeyError):
        raise RemoteError("That server didn't respond like a Nextcloud server.")


@_net
def login_poll(server: str, endpoint: str, token: str) -> dict | None:
    """Returns {server, login, app_password} once the user approved, else None."""
    if urlsplit(endpoint).netloc != urlsplit(server).netloc:
        raise RemoteError("Nextcloud sent an unexpected sign-in address.")
    resp = _request("POST", endpoint, data={"token": token})
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise RemoteError("Nextcloud sign-in failed.")
    data = resp.json()
    return {"server": normalize_server(data.get("server") or server),
            "login": data["loginName"], "app_password": data["appPassword"]}


@_net
def revoke(conn: dict) -> None:
    _request("DELETE", f"{conn['server']}/ocs/v2.php/core/apppassword",
             auth=(conn["login"], conn["app_password"]), headers={"OCS-APIRequest": "true"})


# ---------------------------------------------------------------- WebDAV


def _parse_multistatus(body: bytes, origin: str) -> list[dict]:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise RemoteError("The server sent a folder listing I couldn't read.")
    out = []
    for resp in root.findall("d:response", NS):
        href = resp.findtext("d:href", default="", namespaces=NS)
        props: dict = {}
        for ps in resp.findall("d:propstat", NS):
            if " 200 " not in (ps.findtext("d:status", default="", namespaces=NS) + " "):
                continue
            p = ps.find("d:prop", NS)
            if p is None:
                continue
            props["content_type"] = p.findtext("d:getcontenttype", default=props.get("content_type", ""), namespaces=NS)
            props["etag"] = (p.findtext("d:getetag", default="", namespaces=NS) or props.get("etag", "")).strip('"')
            props["size"] = int(p.findtext("d:getcontentlength", default="0", namespaces=NS) or 0)
            rt = p.find("d:resourcetype", NS)
            props["is_dir"] = rt is not None and rt.find("d:collection", NS) is not None
            props["fileid"] = p.findtext("oc:fileid", default="", namespaces=NS)
            props["permissions"] = p.findtext("oc:permissions", default="", namespaces=NS)
        name = unquote(href.rstrip("/").rsplit("/", 1)[-1])
        out.append({"url": urljoin(origin, href), "name": name, **props})
    return out


def _is_image(entry: dict) -> bool:
    if entry.get("is_dir"):
        return False
    ext = entry["name"].rsplit(".", 1)[-1].lower() if "." in entry["name"] else ""
    return entry.get("content_type", "").startswith("image/") or ext in IMAGE_EXTENSIONS


def _natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


@_net
def _propfind(url: str, auth, depth: str = "1") -> list[dict] | int:
    resp = _request("PROPFIND", url, auth=auth, content=PROPFIND_BODY,
                    headers={"Depth": depth, "Content-Type": "application/xml"})
    if resp.status_code != 207:
        return resp.status_code
    parts = urlsplit(url)
    return _parse_multistatus(resp.content, f"{parts.scheme}://{parts.netloc}")


def _listing_to_result(entries: list[dict], source: dict, title: str) -> dict:
    """First entry is the requested resource itself (PROPFIND convention)."""
    me, children = entries[0], entries[1:]
    if not me.get("is_dir"):
        if not _is_image(me):
            raise RemoteError(f"“{me['name']}” isn't an image.")
        return {"type": "image", "items": [_item(me, source)]}
    images = sorted((e for e in children if _is_image(e)), key=lambda e: _natural_key(e["name"]))
    if not images:
        raise RemoteError(f"There are no images in “{title or me['name'] or 'this folder'}”.")
    return {"type": "folder", "name": title or me["name"],
            "items": [_item(e, source) for e in images[:MAX_FOLDER_ITEMS]],
            "truncated": len(images) > MAX_FOLDER_ITEMS}


def _item(entry: dict, source: dict) -> dict:
    # Nextcloud permissions: W = can write the file. Shares without it are read-only.
    writable = "W" in entry.get("permissions", "") if source["kind"] != "url" else False
    return {**source, "url": entry["url"], "name": entry["name"], "etag": entry.get("etag", ""),
            "size": entry.get("size", 0), "writable": writable}


def _dav_base(conn: dict) -> str:
    return f"{conn['server']}/remote.php/dav/files/{quote(conn['login'])}"


@_net
def _find_by_fileid(conn: dict, fileid: str) -> str:
    body = f"""<?xml version="1.0"?>
<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
 <d:basicsearch>
  <d:select><d:prop><oc:fileid/></d:prop></d:select>
  <d:from><d:scope><d:href>/files/{quote(conn['login'])}</d:href><d:depth>infinity</d:depth></d:scope></d:from>
  <d:where><d:eq><d:prop><oc:fileid/></d:prop><d:literal>{int(fileid)}</d:literal></d:eq></d:where>
 </d:basicsearch>
</d:searchrequest>"""
    resp = _request("SEARCH", f"{conn['server']}/remote.php/dav/", auth=(conn["login"], conn["app_password"]),
                    content=body, headers={"Content-Type": "text/xml"})
    if resp.status_code == 207:
        parts = urlsplit(conn["server"])
        found = _parse_multistatus(resp.content, f"{parts.scheme}://{parts.netloc}")
        if found:
            return found[0]["url"]
    # Folders aren't always returned by SEARCH; the Files app's own redirect finds them.
    resp = _request("GET", f"{conn['server']}/index.php/f/{int(fileid)}", follow=False,
                    auth=(conn["login"], conn["app_password"]))
    loc = resp.headers.get("location", "")
    if loc:
        q = parse_qs(urlsplit(loc).query)
        if q.get("dir"):
            return f"{_dav_base(conn)}{quote(q['dir'][0].rstrip('/'))}/"
    raise RemoteError("Couldn't find that file in your Nextcloud.")


# ---------------------------------------------------------------- opening a URL

SHARE_RE = re.compile(r"^(?P<prefix>.*?)/(?:index\.php/)?s/(?P<token>[A-Za-z0-9]+)(?P<rest>/.*)?$")


def _open_share(server: str, token: str, sub: str) -> dict:
    sub = "/".join(quote(p) for p in sub.strip("/").split("/") if p)
    tries = [
        (f"{server}/public.php/dav/files/{token}/{sub}", None, "share"),          # Nextcloud 29+
        (f"{server}/public.php/webdav/{sub}", (token, ""), "share-legacy"),        # older servers
    ]
    status = None
    for url, auth, kind in tries:
        result = _propfind(url, auth)
        if isinstance(result, list) and result:
            source = {"kind": kind, "server": server, "token": token}
            return _listing_to_result(result, source, "")
        status = result
    if status == 401:
        raise RemoteError("That share is password-protected, which isn't supported. "
                          "Connect your Nextcloud and open the folder from the Files app instead.")
    raise RemoteError("Couldn't open that share link. It may have expired.")


def open_url(url: str, conn: dict | None) -> dict:
    """Work out what a URL points at. Returns {"type": "image"|"folder", "items": [...]}."""
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        raise RemoteError("Paste a full link starting with https://")
    parts = urlsplit(url)
    path, query = parts.path, parse_qs(parts.query)

    m = SHARE_RE.match(path)
    if m and (m["rest"] or "/").rstrip("/") in ("", "/download"):
        server = f"{parts.scheme}://{parts.netloc}{m['prefix']}"
        return _open_share(server, m["token"], query.get("path", [""])[0])

    looks_nextcloud = bool(re.search(r"/remote\.php/|/apps/files|/f/\d+", path))
    if conn and url.lower().startswith(conn["server"].lower() + "/"):
        return _open_nextcloud(conn, path[len(urlsplit(conn["server"]).path):], query)
    if looks_nextcloud:
        if conn:
            raise RemoteError(f"That link is on a different Nextcloud than the one you're connected to "
                              f"({urlsplit(conn['server']).netloc}).")
        raise RemoteError("That's a Nextcloud link. Connect your Nextcloud first, then open it again.")

    # Any other web address: treat it as a single image; downloading it will check.
    name = unquote(path.rstrip("/").rsplit("/", 1)[-1]) or parts.hostname
    return {"type": "image", "items": [{"kind": "url", "url": url, "name": name, "etag": "",
                                        "size": 0, "writable": False}]}


def _open_nextcloud(conn: dict, path: str, query: dict) -> dict:
    auth = (conn["login"], conn["app_password"])
    source = {"kind": "nextcloud", "server": conn["server"]}
    target = None
    title = ""

    if "/remote.php/dav/files/" in path or "/remote.php/webdav" in path:
        rel = path.split("/remote.php/", 1)[1]
        if rel.startswith("webdav"):
            rel = rel[len("webdav"):]
            target = f"{_dav_base(conn)}{rel}"
        else:
            target = f"{conn['server']}/remote.php/{rel}"
    else:
        m = re.search(r"/(?:apps/files/files|f)/(\d+)", path)
        fileid = m.group(1) if m else (query.get("fileid") or [None])[0]
        if fileid and str(fileid).isdigit():
            target = _find_by_fileid(conn, fileid)
        elif query.get("dir"):
            d = query["dir"][0]
            title = d.rstrip("/").rsplit("/", 1)[-1] or "Home"
            target = f"{_dav_base(conn)}{quote(d.rstrip('/'))}/"
    if not target:
        raise RemoteError("I couldn't tell which file or folder that Nextcloud link points to. "
                          "Open the folder in the Files app and copy the address from there.")

    result = _propfind(target, auth)
    if result == 401:
        raise RemoteError("Nextcloud refused access. Reconnect your Nextcloud.")
    if not isinstance(result, list) or not result:
        raise RemoteError("That file or folder wasn't found in your Nextcloud.")
    return _listing_to_result(result, source, title)


# ---------------------------------------------------------------- file transfer


def item_auth(item: dict, conn: dict | None):
    if item["kind"] == "nextcloud":
        if not conn or conn["server"] != item["server"]:
            raise RemoteError("Connect your Nextcloud again to open this picture.")
        return (conn["login"], conn["app_password"])
    if item["kind"] == "share-legacy":
        return (item["token"], "")
    return None


def _filename_from(resp: httpx.Response) -> str | None:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd) or re.search(r'filename\s*=\s*"?([^";]+)"?', cd)
    return unquote(m.group(1)).strip() if m else None


@_net
def download(item: dict, conn: dict | None, dest: Path) -> dict:
    """Download the file. Returns its ETag, the server's file name (if it sent one) and type."""
    resp = _request("GET", item["url"], auth=item_auth(item, conn), stream_to=dest)
    if resp.status_code in (401, 403):
        raise RemoteError("Access to that picture was refused.")
    if resp.status_code == 404:
        raise RemoteError("That picture wasn't found. It may have been moved or deleted.")
    if resp.status_code != 200:
        raise RemoteError(f"Downloading the picture failed (HTTP {resp.status_code}).")
    ctype = resp.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        raise RemoteError("That link opens a web page, not an image. Use the image's own address "
                          "(right-click the picture and copy the image address).")
    etag = (resp.headers.get("oc-etag") or resp.headers.get("etag") or "").removeprefix("W/").strip('"')
    return {"etag": etag, "filename": _filename_from(resp), "content_type": ctype}


def sidecar_url(item: dict) -> str:
    base, _, _ = item["url"].rpartition(".")
    return f"{base}.xmp" if base else item["url"] + ".xmp"


@_net
def download_sidecar(item: dict, conn: dict | None, dest: Path) -> bool:
    resp = _request("GET", sidecar_url(item), auth=item_auth(item, conn), stream_to=dest)
    if resp.status_code != 200:
        dest.unlink(missing_ok=True)
        return False
    return True


@_net
def upload(item: dict, conn: dict | None, src: Path, *, url: str | None = None, etag: str | None = None) -> str:
    """Save `src` over the remote file (or `url`). Returns the new ETag."""
    headers = {"Content-Type": "application/octet-stream"}
    if etag:
        headers["If-Match"] = f'"{etag}"'
    resp = _request("PUT", url or item["url"], auth=item_auth(item, conn), headers=headers,
                    content=src.read_bytes(), follow=False)
    if resp.status_code == 412:
        raise RemoteError("This picture was changed in Nextcloud since you opened it, so nothing was saved. "
                          "I've loaded the latest version: check the tags and save again.", conflict=True)
    if resp.status_code in (401, 403):
        raise RemoteError("Nextcloud didn't allow saving this picture (it may be read-only for you).")
    if resp.status_code == 507:
        raise RemoteError("Your Nextcloud is out of storage space.")
    if resp.status_code not in (200, 201, 204):
        raise RemoteError(f"Saving to Nextcloud failed (HTTP {resp.status_code}).")
    return (resp.headers.get("oc-etag") or resp.headers.get("etag") or "").strip('"')
