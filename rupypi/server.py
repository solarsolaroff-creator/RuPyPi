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
import os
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rupypi",
        description="RuPyPI - caching PyPI mirror/proxy for Russia",
    )
    parser.add_argument("--version", action="version", version="rupypi 0.1.0")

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

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    # Default to `serve` when no subcommand is provided, preserving simple usage.
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] not in {"serve", "pip-config", "-h", "--help", "--version"}:
        raw = ["serve"] + raw
    args = parser.parse_args(raw)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return
    func(args)


if __name__ == "__main__":
    main()
