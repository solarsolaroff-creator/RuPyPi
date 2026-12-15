#!/usr/bin/env python3
"""
Простой кэширующий PyPI-зеркало (прокси) для Simple API.
Подходит как локальное зеркало / прокси для обхода проблем с доступом к PyPI.

Запуск:
    python3 server.py --host 0.0.0.0 --port 8080

Использование в pip:
    pip install -i http://127.0.0.1:8080/simple/ --trusted-host 127.0.0.1 <пакет>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_UPSTREAM = "https://pypi.org"
USER_AGENT = "pypi-russia-mirror/1.0"


def safe_name(name: str) -> str:
    # normalize package name for cache folder
    return name.strip("/").lower().replace("_", "-").replace(".", "-")


class MirrorHandler(BaseHTTPRequestHandler):
    server_version = "PyPIRussiaMirror/1.0"

    @property
    def cfg(self):
        return self.server.cfg  # type: ignore[attr-defined]

    def log(self, msg: str) -> None:
        print(f"[{self.log_date_time_string()}] {msg}", flush=True)

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._handle_get()
        except Exception as e:
            self.log(f"ERROR {self.path}: {e}")
            try:
                self.send_error(500, f"Mirror error: {e}")
            except Exception:
                pass

    def _handle_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/" or path == "":
            self._send_text(
                200,
                "PyPI Russia Mirror is running.\nUse: pip install -i http://HOST:PORT/simple/ --trusted-host HOST <package>\n",
            )
            return

        # Simple API: /simple/ or /simple/<name>/
        if path == "/simple" or path == "/simple/":
            self._proxy_simple_index(parsed)
            return

        if path.startswith("/simple/"):
            self._proxy_simple_package(path, parsed)
            return

        # Package files proxy/cache: /packages/<...>
        if path.startswith("/packages/"):
            self._proxy_package_file(path, parsed)
            return

        self.send_error(404, "Not found")

    def _cache_path_for(self, kind: str, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return Path(self.cfg["cache_dir"]) / kind / h[:2] / h

    def _read_cache(self, cache_path: Path) -> bytes | None:
        if cache_path.is_file():
            return cache_path.read_bytes()
        return None

    def _write_cache(self, cache_path: Path, data: bytes) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(cache_path)

    def _upstream_url(self, path: str, query: str = "") -> str:
        base = self.cfg["upstream"].rstrip("/")
        url = base + path
        if query:
            url += "?" + query
        return url

    def _fetch(self, url: str) -> tuple[bytes, dict[str, str]]:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/vnd.pypi.simple.v1+json,application/vnd.pypi.simple.v1+html,*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=self.cfg["timeout"]) as resp:
            data = resp.read()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return data, headers

    def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=600")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        self._send_bytes(status, text.encode("utf-8"), content_type)

    def _proxy_simple_index(self, parsed: urllib.parse.SplitResult) -> None:
        url = self._upstream_url("/simple/", parsed.query)
        cache_path = self._cache_path_for("simple", url)
        cached = self._read_cache(cache_path)
        if cached is not None:
            self.log(f"CACHE HIT {url}")
            self._send_bytes(200, cached, "text/html; charset=utf-8")
            return

        self.log(f"FETCH {url}")
        data, headers = self._fetch(url)
        # index is small; keep as-is
        self._write_cache(cache_path, data)
        ct = headers.get("content-type", "text/html; charset=utf-8")
        self._send_bytes(200, data, ct)

    def _rewrite_simple_html(self, data: bytes, package_name: str) -> bytes:
        """Rewrite package file links so pip downloads through this mirror."""
        try:
            text = data.decode("utf-8", errors="replace")
        except Exception:
            return data

        # Rewrite href="https://files.pythonhosted.org/..." and other absolute URLs
        # to /packages/<escaped-original-url>
        def repl(prefix: str, url: str, suffix: str) -> str:
            # Keep hash fragments (sha256=...) attached to the URL; pip needs them.
            # Route through our /packages/ endpoint.
            encoded = urllib.parse.quote(url, safe="")
            return f'{prefix}/packages/{encoded}{suffix}'

        out = []
        i = 0
        needle = 'href="'
        while True:
            j = text.find(needle, i)
            if j == -1:
                out.append(text[i:])
                break
            out.append(text[i:j])
            k = j + len(needle)
            m = text.find('"', k)
            if m == -1:
                out.append(text[j:])
                break
            href = text[k:m]
            # resolve relative urls against upstream simple page
            abs_url = urllib.parse.urljoin(self._upstream_url(f"/simple/{package_name}/"), href)
            # only proxy remote file links (packages)
            if abs_url.startswith("http://") or abs_url.startswith("https://"):
                encoded = urllib.parse.quote(abs_url, safe="")
                out.append(f'href="/packages/{encoded}"')
            else:
                out.append(f'href="{href}"')
            i = m + 1
        return "".join(out).encode("utf-8")

    def _proxy_simple_package(self, path: str, parsed: urllib.parse.SplitResult) -> None:
        # normalize to have trailing slash for upstream
        name = path[len("/simple/") :].strip("/")
        if not name:
            self._proxy_simple_index(parsed)
            return
        upstream_path = f"/simple/{name}/"
        url = self._upstream_url(upstream_path, parsed.query)
        cache_path = self._cache_path_for("simple", url)
        cached = self._read_cache(cache_path)
        if cached is not None:
            self.log(f"CACHE HIT {url}")
            ct = "application/vnd.pypi.simple.v1+json; charset=utf-8" if cached.lstrip().startswith(b"{") else "text/html; charset=utf-8"
            self._send_bytes(200, cached, ct)
            return

        self.log(f"FETCH {url}")
        try:
            data, headers = self._fetch(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                self.send_error(404, f"Package not found: {name}")
                return
            raise
        ct = headers.get("content-type", "text/html; charset=utf-8")
        # Rewrite only HTML responses. JSON (Simple API v1) is passed through as-is
        # because pip can fetch files from absolute URLs; rewriting JSON would be fragile.
        if "json" in ct or data.lstrip().startswith(b"{"):
            body = data
            if "json" not in ct:
                ct = "application/vnd.pypi.simple.v1+json; charset=utf-8"
        else:
            body = self._rewrite_simple_html(data, name)
            if "html" not in ct:
                ct = "text/html; charset=utf-8"
        self._write_cache(cache_path, body)
        self._send_bytes(200, body, ct)

    def _proxy_package_file(self, path: str, parsed: urllib.parse.SplitResult) -> None:
        # path: /packages/<urlencoded-original-url>
        encoded = path[len("/packages/") :]
        if not encoded:
            self.send_error(404, "Missing package url")
            return
        original_url = urllib.parse.unquote(encoded)
        if not (original_url.startswith("http://") or original_url.startswith("https://")):
            self.send_error(400, "Bad package url")
            return

        # Cache by full URL (includes hash fragment in filename usually; query may matter)
        cache_key = original_url
        if parsed.query:
            cache_key += "?" + parsed.query
        cache_path = self._cache_path_for("files", cache_key)

        if cache_path.is_file():
            self.log(f"CACHE HIT FILE {original_url}")
            self._send_file(cache_path, original_url)
            return

        self.log(f"FETCH FILE {original_url}")
        req = urllib.request.Request(original_url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=self.cfg["timeout"]) as resp:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_suffix(".tmp")
                size = 0
                with open(tmp, "wb") as f:
                    shutil.copyfileobj(resp, f, length=1024 * 256)
                    size = f.tell()
                tmp.replace(cache_path)
                content_type = resp.headers.get("Content-Type", "application/octet-stream")
        except urllib.error.HTTPError as e:
            self.send_error(e.code, f"Upstream error: {e}")
            return

        self.log(f"CACHED FILE ({size} bytes) {original_url}")
        self._send_file(cache_path, original_url, content_type=content_type)

    def _send_file(self, cache_path: Path, original_url: str, content_type: str | None = None) -> None:
        size = cache_path.stat().st_size
        name = os.path.basename(urllib.parse.urlsplit(original_url).path) or "package"
        if content_type is None:
            if name.endswith(".whl") or name.endswith(".zip"):
                content_type = "application/octet-stream"
            elif name.endswith(".tar.gz"):
                content_type = "application/gzip"
            else:
                content_type = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'inline; filename="{name}"')
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        with open(cache_path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, length=1024 * 256)


def _cmd_serve(args: argparse.Namespace) -> None:
    cache_dir = Path(args.cache).resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)

    server = ThreadingHTTPServer((args.host, args.port), MirrorHandler)
    server.cfg = {  # type: ignore[attr-defined]
        "upstream": args.upstream.rstrip("/"),
        "cache_dir": str(cache_dir),
        "timeout": args.timeout,
    }

    print("RuPyPI - caching PyPI mirror/proxy")
    print(f"  Listening:  http://{args.host}:{args.port}/simple/")
    print(f"  Upstream:   {args.upstream.rstrip('/')}")
    print(f"  Cache dir:  {cache_dir}")
    print()
    print("Configure pip:")
    print(f"  pip install -i http://{args.host}:{args.port}/simple/ --trusted-host {args.host} <package>")
    print()
    print("Press Ctrl+C to stop.")
    sys.stdout.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.server_close()


def _cmd_pip_config(args: argparse.Namespace) -> None:
    host = args.host
    port = args.port
    url = f"http://{host}:{port}/simple/"
    print("# pip config (one-time install):")
    print(f"pip install -i {url} --trusted-host {host} <package>")
    print()
    print("# pip config (persistent):")
    print(f"pip config set global.index-url {url}")
    print(f"pip config set global.trusted-host {host}")


def _fetch_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _pypi_json_url(upstream: str, name: str, version: str | None = None) -> str:
    base = upstream.rstrip("/")
    name = urllib.parse.quote(name.strip("/"))
    if version:
        return f"{base}/pypi/{name}/{urllib.parse.quote(version)}/json"
    return f"{base}/pypi/{name}/json"


def _cmd_info(args: argparse.Namespace) -> None:
    url = _pypi_json_url(args.upstream, args.package, args.release)
    try:
        data = _fetch_json(url, timeout=args.timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"Package not found: {args.package}")
            raise SystemExit(1)
        raise
    info = data.get("info", {})
    print(f"Name: {info.get('name', args.package)}")
    print(f"Version: {info.get('version', '-')}")
    print(f"Summary: {info.get('summary') or '-'}")
    print(f"Author: {info.get('author') or info.get('author_email') or '-'}")
    print(f"License: {info.get('license') or '-'}")
    print(f"Home-page: {info.get('home_page') or info.get('project_url') or '-'}")
    print(f"Requires-Python: {info.get('requires_python') or '-'}")
    releases = data.get("releases", {})
    print(f"Releases: {len(releases)}")
    urls = data.get("urls", [])
    print(f"Files (this release): {len(urls)}")
    project_urls = info.get("project_urls") or {}
    if project_urls:
        print("Project URLs:")
        for k, v in project_urls.items():
            print(f"  - {k}: {v}")


def _cmd_versions(args: argparse.Namespace) -> None:
    url = _pypi_json_url(args.upstream, args.package)
    try:
        data = _fetch_json(url, timeout=args.timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"Package not found: {args.package}")
            raise SystemExit(1)
        raise
    releases = data.get("releases", {})
    versions = list(releases.keys())
    if not versions:
        print("No releases found.")
        return
    # PyPI JSON keeps insertion order in practice; show as-is but mark latest.
    latest = (data.get("info") or {}).get("version")
    for v in versions:
        mark = " (latest)" if v == latest else ""
        files = releases.get(v) or []
        print(f"{v}{mark}  [{len(files)} file(s)]")


def _cmd_download(args: argparse.Namespace) -> None:
    url = _pypi_json_url(args.upstream, args.package, args.release)
    data = _fetch_json(url, timeout=args.timeout)
    info = data.get("info", {})
    version = info.get("version")
    files = data.get("urls", [])
    if not files:
        print("No files found for this release.")
        raise SystemExit(1)
    dest = Path(args.dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    print(f"Package: {info.get('name', args.package)} {version}")
    print(f"Downloading {len(files)} file(s) to {dest}")
    for f in files:
        file_url = f.get("url")
        name = f.get("filename") or os.path.basename(urllib.parse.urlsplit(file_url or "").path)
        if not file_url or not name:
            continue
        target = dest / name
        if target.exists() and not args.force:
            print(f"  SKIP {name} (exists)")
            continue
        print(f"  GET  {name}")
        req = urllib.request.Request(file_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=args.timeout) as resp, open(target, "wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 256)
    print("Done.")


def _cmd_files(args: argparse.Namespace) -> None:
    url = _pypi_json_url(args.upstream, args.package, args.release)
    data = _fetch_json(url, timeout=args.timeout)
    info = data.get("info", {})
    version = info.get("version")
    files = data.get("urls", [])
    print(f"Package: {info.get('name', args.package)} {version}")
    for f in files:
        name = f.get("filename") or "-"
        size = f.get("size") or 0
        packagetype = f.get("packagetype") or "-"
        py = f.get("requires_python") or "-"
        print(f"- {name}  ({packagetype}, {size} bytes, requires-python: {py})")


def _cmd_search(args: argparse.Namespace) -> None:
    # PyPI no longer provides official search API; use simple index listing and local match.
    url = args.upstream.rstrip("/") + "/simple/"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=args.timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    # Extract names from <a ...>name</a>
    names = re.findall(r">([^<]+)<\s*/a\s*>", html, flags=re.IGNORECASE)
    q = args.query.lower()
    matches = [n.strip() for n in names if q in n.lower()]
    limit = args.limit
    if not matches:
        print(f"No matches for: {args.query}")
        return
    for name in matches[:limit]:
        print(name)
    if len(matches) > limit:
        print(f"... and {len(matches) - limit} more (use --limit to show more)")


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _fmt_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f} {u}" if u != "B" else f"{int(v)} {u}"
        v /= 1024
    return f"{n} B"


def _cmd_cache(args: argparse.Namespace) -> None:
    cache_dir = Path(args.cache).resolve()
    if args.cache_action == "path":
        print(cache_dir)
        return
    if args.cache_action == "size":
        if not cache_dir.exists():
            print("0 B")
            return
        print(_fmt_size(_dir_size(cache_dir)))
        return
    if args.cache_action == "clear":
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
            print(f"Cache cleared: {cache_dir}")
        else:
            print("Cache is already empty.")
        cache_dir.mkdir(parents=True, exist_ok=True)
        return
    if args.cache_action == "list":
        if not cache_dir.exists():
            print("Cache is empty.")
            return
        files = [p for p in cache_dir.rglob("*") if p.is_file()]
        if not files:
            print("Cache is empty.")
            return
        print(f"Cached files: {len(files)}")
        for p in sorted(files)[: args.limit]:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            print(f"- {p.relative_to(cache_dir)} ({_fmt_size(size)})")
        if len(files) > args.limit:
            print(f"... and {len(files) - args.limit} more")
        return
    raise SystemExit("Unknown cache action")


def _cmd_doctor(args: argparse.Namespace) -> None:
    print("RuPyPI doctor")
    print(f"Python: {sys.version.split()[0]}")
    upstream = args.upstream.rstrip("/")
    print(f"Upstream: {upstream}")
    # check upstream
    try:
        req = urllib.request.Request(upstream + "/simple/", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            code = resp.status
        print(f"Upstream /simple/: OK (HTTP {code})")
    except Exception as e:
        print(f"Upstream /simple/: FAIL ({e})")
    cache_dir = Path(args.cache).resolve()
    print(f"Cache dir: {cache_dir}")
    if cache_dir.exists():
        files = [p for p in cache_dir.rglob("*") if p.is_file()]
        print(f"Cache: {len(files)} file(s), {_fmt_size(_dir_size(cache_dir))}")
    else:
        print("Cache: not created yet")
    print("Status: ready")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rupypi",
        description="RuPyPI - caching PyPI mirror/proxy for Russia",
    )
    parser.add_argument("--version", action="version", version="rupypi 0.2.0")

    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run the caching PyPI mirror/proxy")
    serve.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8080, help="Port to bind (default: 8080)")
    serve.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream PyPI base URL (default: https://pypi.org)")
    serve.add_argument("--cache", default="./cache", help="Cache directory (default: ./cache)")
    serve.add_argument("--timeout", type=int, default=60, help="Upstream timeout in seconds (default: 60)")
    serve.set_defaults(func=_cmd_serve)

    cfg = sub.add_parser("pip-config", help="Print pip configuration for this mirror")
    cfg.add_argument("--host", default="127.0.0.1", help="Mirror host (default: 127.0.0.1)")
    cfg.add_argument("--port", type=int, default=8080, help="Mirror port (default: 8080)")
    cfg.set_defaults(func=_cmd_pip_config)

    info = sub.add_parser("info", help="Show package info from PyPI")
    info.add_argument("package", help="Package name")
    info.add_argument("--release", help="Specific release version")
    info.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    info.add_argument("--timeout", type=int, default=30, help="Request timeout (default: 30)")
    info.set_defaults(func=_cmd_info)

    versions = sub.add_parser("versions", help="List package versions")
    versions.add_argument("package", help="Package name")
    versions.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    versions.add_argument("--timeout", type=int, default=30, help="Request timeout (default: 30)")
    versions.set_defaults(func=_cmd_versions)

    files = sub.add_parser("files", help="List files for a package release")
    files.add_argument("package", help="Package name")
    files.add_argument("--release", help="Specific release version")
    files.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    files.add_argument("--timeout", type=int, default=30, help="Request timeout (default: 30)")
    files.set_defaults(func=_cmd_files)

    dl = sub.add_parser("download", help="Download package release files")
    dl.add_argument("package", help="Package name")
    dl.add_argument("--release", help="Specific release version")
    dl.add_argument("--dest", default="./downloads", help="Destination directory (default: ./downloads)")
    dl.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    dl.add_argument("--timeout", type=int, default=60, help="Request timeout (default: 60)")
    dl.add_argument("--force", action="store_true", help="Overwrite existing files")
    dl.set_defaults(func=_cmd_download)

    search = sub.add_parser("search", help="Search package names in the simple index")
    search.add_argument("query", help="Search query (substring match)")
    search.add_argument("--limit", type=int, default=50, help="Max results (default: 50)")
    search.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    search.add_argument("--timeout", type=int, default=60, help="Request timeout (default: 60)")
    search.set_defaults(func=_cmd_search)

    cache = sub.add_parser("cache", help="Manage local cache (path/size/list/clear)")
    cache.add_argument("cache_action", choices=["path", "size", "list", "clear"], help="Cache action")
    cache.add_argument("--cache", default="./cache", help="Cache directory (default: ./cache)")
    cache.add_argument("--limit", type=int, default=50, help="Max items for list (default: 50)")
    cache.set_defaults(func=_cmd_cache)

    doctor = sub.add_parser("doctor", help="Check RuPyPI environment and upstream connectivity")
    doctor.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="Upstream base URL (default: https://pypi.org)")
    doctor.add_argument("--cache", default="./cache", help="Cache directory (default: ./cache)")
    doctor.add_argument("--timeout", type=int, default=15, help="Request timeout (default: 15)")
    doctor.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    # Default to `serve` when no subcommand is provided, preserving simple usage.
    known = {"serve", "pip-config", "info", "versions", "files", "download", "search", "cache", "doctor", "-h", "--help", "--version"}
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] not in known:
        raw = ["serve"] + raw
    args = parser.parse_args(raw)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return
    func(args)


if __name__ == "__main__":
    main()
