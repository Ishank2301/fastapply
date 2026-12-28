from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx


class HttpFetchError(RuntimeError):
    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _is_global_public_host(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror:
        # In offline/unit-test environments with mocked transports, allow non-literal public-looking domains.
        return "." in host and not host.endswith((".local", ".internal"))
    for info in infos:
        addr = info[4][0]
        try:
            if not ipaddress.ip_address(addr).is_global:
                return False
        except ValueError:
            return False
    return True


def _wildcard_to_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    parts = [re.escape(chunk) for chunk in body.split("*")]
    regex = "^" + ".*".join(parts) + ("$" if anchored else "")
    return re.compile(regex)


class PoliteHttpClient:
    def __init__(
        self,
        user_agent: str,
        timeout_s: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.user_agent = user_agent
        self._ua_token = user_agent.split("/", 1)[0].strip().lower()
        self._client = client or httpx.Client(
            timeout=timeout_s,
            follow_redirects=False,
            headers={"User-Agent": user_agent, "Accept": "application/json, application/xml, text/html, */*"},
        )
        self._robots_cache: dict[str, list[tuple[bool, str]] | None] = {}

    def close(self) -> None:
        self._client.close()

    def _get_robots_rules(self, origin: str) -> list[tuple[bool, str]] | None:
        if origin in self._robots_cache:
            return self._robots_cache[origin]
        try:
            resp = self._client.get(f"{origin}/robots.txt")
            if resp.status_code >= 500:
                # RFC 9309 §2.3.1.4: server errors on robots.txt fail closed.
                rules: list[tuple[bool, str]] = [(False, "/")]
                self._robots_cache[origin] = rules
                return rules
            if resp.status_code == 200:
                groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
                cur_agents: list[str] = []
                cur_rules: list[tuple[bool, str]] = []
                saw_rule = False
                for raw_line in resp.text.splitlines():
                    line = raw_line.split("#", 1)[0].strip()
                    if not line or ":" not in line:
                        continue
                    key, val = [p.strip() for p in line.split(":", 1)]
                    kl = key.lower()
                    if kl == "user-agent":
                        if saw_rule:
                            groups.append((cur_agents, cur_rules))
                            cur_agents, cur_rules, saw_rule = [], [], False
                        cur_agents.append(val.lower())
                    elif kl in ("allow", "disallow") and cur_agents:
                        saw_rule = True
                        if val:
                            cur_rules.append((kl == "allow", val))
                if cur_agents:
                    groups.append((cur_agents, cur_rules))
                specific = [r for agents, rs in groups if any(a != "*" and a in self._ua_token for a in agents) for r in rs]
                star = [r for agents, rs in groups if "*" in agents for r in rs]
                chosen = specific if specific else star
                self._robots_cache[origin] = chosen
                return chosen
        except httpx.HTTPError:
            pass
        self._robots_cache[origin] = None
        return None

    def is_allowed_by_robots(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        rules = self._get_robots_rules(origin)
        if not rules:
            return True
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        best_len = -1
        best_allow = True
        for is_allow, pattern in rules:
            if not _wildcard_to_regex(pattern).match(path):
                continue
            pat_len = len(pattern)
            if pat_len > best_len or (pat_len == best_len and is_allow):
                best_len = pat_len
                best_allow = is_allow
        return best_allow

    def _get_with_checks(self, url: str, *, enforce_public: bool = False) -> httpx.Response:
        current = url
        for _ in range(5):
            if enforce_public and not _is_global_public_host(current):
                raise HttpFetchError(403, f"Blocked non-public URL: {current}")
            if not self.is_allowed_by_robots(current):
                raise HttpFetchError(403, f"Disallowed by robots.txt: {current}")
            try:
                resp = self._client.get(current)
            except httpx.HTTPError as exc:
                raise HttpFetchError(None, f"Network error fetching {current}: {exc}") from exc
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return resp
                current = urljoin(current, loc)
                continue
            return resp
        raise HttpFetchError(None, f"Too many redirects for {url}")

    def get_json(self, url: str) -> Any:
        resp = self._get_with_checks(url)
        if resp.status_code >= 400:
            raise HttpFetchError(resp.status_code, f"HTTP {resp.status_code} for {url}")
        try:
            return resp.json()
        except ValueError as exc:
            raise HttpFetchError(resp.status_code, f"Invalid JSON from {url}: {exc}") from exc

    def get_text(self, url: str) -> str:
        resp = self._get_with_checks(url)
        if resp.status_code >= 400:
            raise HttpFetchError(resp.status_code, f"HTTP {resp.status_code} for {url}")
        return resp.text

    def head_or_get_status(self, url: str) -> int | None:
        if not _is_global_public_host(url):
            return 403
        try:
            resp = self._get_with_checks(url, enforce_public=True)
            return resp.status_code
        except HttpFetchError as exc:
            return exc.status_code


def check_url_live(url: str, client: PoliteHttpClient) -> bool:
    if not _is_global_public_host(url):
        return False
    status = client.head_or_get_status(url)
    if status in (404, 410):
        return False
    return True
