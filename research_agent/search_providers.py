"""Search the web and academic indexes using the first available provider with results."""

import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import escape
from typing import Any, TypedDict
from urllib.parse import parse_qs, quote, urljoin, urlsplit
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup

DEFAULT_TIMEOUT = 8.0
DEFAULT_MAX_RESULTS = 10
SEARCHAPI_RESOLVE_BUDGET = 30.0
ProviderSelection = str | Sequence[str] | None


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    source: str
    published: str | None = None
    authors: list[str] | None = None
    citation_count: int | None = None


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _web_url(value: object) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return url
    except ValueError:
        pass
    return ""


def _records(value: object) -> list[dict[str, Any]]:
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def _json_object(response: requests.Response) -> dict[str, Any]:
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _web_results(
    records: object,
    source: str,
    *,
    title_field: str = "title",
    url_field: str = "url",
    snippet_field: str = "snippet",
    published_field: str = "publishedDate",
) -> list[SearchResult]:
    results = []
    for record in _records(records):
        title = _text(record.get(title_field))
        url = _web_url(record.get(url_field))
        if title and url:
            results.append(
                SearchResult(
                    title,
                    url,
                    _text(record.get(snippet_field)),
                    source,
                    published=_text(record.get(published_field)) or None,
                )
            )
    return results


def _tavily(query: str, limit: int, timeout: float, api_key: str) -> list[SearchResult]:
    response = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"query": query, "max_results": min(limit, 20)},
        timeout=timeout,
        allow_redirects=False,
    )
    return _web_results(
        _json_object(response).get("results"), "tavily", snippet_field="content"
    )


def _serper(query: str, limit: int, timeout: float, api_key: str) -> list[SearchResult]:
    response = requests.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": api_key},
        json={"q": query, "num": limit},
        timeout=timeout,
        allow_redirects=False,
    )
    return _web_results(
        _json_object(response).get("organic"),
        "serper",
        url_field="link",
        published_field="date",
    )


def _bing(query: str, limit: int, timeout: float, api_key: str) -> list[SearchResult]:
    response = requests.get(
        "https://api.bing.microsoft.com/v7.0/search",
        headers={"Ocp-Apim-Subscription-Key": api_key},
        params={"q": query, "count": min(limit, 50), "textFormat": "raw"},
        timeout=timeout,
        allow_redirects=False,
    )
    pages = _json_object(response).get("webPages")
    return (
        _web_results(pages.get("value"), "bing", title_field="name")
        if isinstance(pages, dict)
        else []
    )


def _searchapi(
    query: str, limit: int, timeout: float, api_key: str
) -> list[SearchResult]:
    response = requests.get(
        "https://www.searchapi.io/api/v1/search",
        headers={"Authorization": f"Bearer {api_key}"},
        params={"engine": "google_light", "q": query},
        timeout=timeout,
        allow_redirects=False,
    )
    data = _json_object(response)
    if error := data.get("error"):
        if error == "Google didn't return any results.":
            return []
        raise ValueError("SearchApi reported an error")
    records = _records(data.get("organic_results"))[:limit]
    if _env_flag("SEARCHAPI_RESOLVE_LINKS", default=True):
        _searchapi_resolve(records, api_key)
    return _web_results(records, "searchapi", url_field="link", published_field="date")


def _env_flag(name: str, *, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    return value not in ("0", "false", "no", "off") if value else default


def _searchapi_resolve(records: list[dict[str, Any]], api_key: str) -> None:
    """Swap google.com/goto redirects for publisher URLs in place.

    The redirects often open a Google page instead of the site. This step is best
    effort: a link that is not resolved within the budget keeps its redirect.
    """
    pending = {
        str(index): token
        for index, record in enumerate(records)
        if isinstance(token := record.get("link_token"), str) and token
    }
    deadline = time.monotonic() + SEARCHAPI_RESOLVE_BUDGET
    stalled = 0
    while pending and stalled < 2 and (left := deadline - time.monotonic()) > 0:
        try:
            response = requests.post(
                "https://www.searchapi.io/api/v1/search",
                headers={"Authorization": f"Bearer {api_key}"},
                params={"engine": "google_resolve"},
                json={
                    "results": [
                        {"id": key, "link_token": token}
                        for key, token in pending.items()
                    ]
                },
                timeout=left,
                allow_redirects=False,
            )
            data = _json_object(response)
        except (requests.exceptions.RequestException, ValueError):
            return
        waiting = {}
        for item in _records(data.get("results")):
            key, token = item.get("id"), item.get("link_token")
            if not isinstance(key, str) or key not in pending or item.get("error"):
                continue
            if isinstance(token, str) and token:
                waiting[key] = token
            elif url := _web_url(item.get("link")):
                records[int(key)]["link"] = url
        stalled = stalled + 1 if len(waiting) == len(pending) else 0
        pending = waiting
        if pending and stalled < 2:
            retry_after = data.get("retry_after")
            delay = max(retry_after, 1) if type(retry_after) in (int, float) else 1
            if delay >= deadline - time.monotonic():
                return
            time.sleep(delay)


def _duckduckgo(
    query: str, limit: int, timeout: float, _api_key: str
) -> list[SearchResult]:
    endpoint = "https://html.duckduckgo.com/html/"
    response = requests.get(endpoint, params={"q": query}, timeout=timeout)
    response.raise_for_status()
    page = BeautifulSoup(response.text, "html.parser")
    results = []
    for result in page.select(".result:not(.result--ad)"):
        link = result.select_one("a.result__a[href]")
        if (
            link is None
            or not isinstance(href := link.get("href"), str)
            or not href.strip()
        ):
            continue
        try:
            url = _web_url(urljoin(endpoint, href))
        except ValueError:
            continue
        target = urlsplit(url)
        if (
            target.hostname in {"duckduckgo.com", "html.duckduckgo.com"}
            and target.path == "/l/"
        ):
            url = _web_url(parse_qs(target.query).get("uddg", [""])[0])
        title = _text(link.get_text(" ", strip=True))
        if title and url:
            snippet = result.select_one(".result__snippet")
            results.append(
                SearchResult(
                    title,
                    url,
                    _text(snippet.get_text(" ", strip=True)) if snippet else "",
                    "duckduckgo",
                )
            )
            if len(results) == limit:
                break
    return results


def _semantic_scholar(
    query: str, limit: int, timeout: float, api_key: str
) -> list[SearchResult]:
    response = requests.get(
        "https://api.semanticscholar.org/graph/v1/paper/search",
        headers={"x-api-key": api_key} if api_key else {},
        params={
            "query": query,
            "limit": min(limit, 100),
            "fields": "title,url,abstract,publicationDate,year,authors,citationCount",
        },
        timeout=timeout,
        allow_redirects=False,
    )
    results = []
    for paper in _records(_json_object(response).get("data")):
        title = _text(paper.get("title"))
        url = _web_url(paper.get("url"))
        if title and url:
            names = [
                name
                for author in _records(paper.get("authors"))
                if (name := _text(author.get("name")))
            ]
            year = paper.get("year")
            citations = paper.get("citationCount")
            results.append(
                SearchResult(
                    title,
                    url,
                    _text(paper.get("abstract")),
                    "semantic_scholar",
                    published=_text(paper.get("publicationDate"))
                    or (str(year) if type(year) is int else None),
                    authors=names or None,
                    citation_count=citations if type(citations) is int else None,
                )
            )
    return results


def _arxiv(query: str, limit: int, timeout: float, _api_key: str) -> list[SearchResult]:
    response = requests.get(
        "https://export.arxiv.org/api/query",
        params={"search_query": f"all:{query}", "max_results": limit},
        timeout=timeout,
    )
    response.raise_for_status()
    feed = ElementTree.fromstring(response.content)
    atom = {"": "http://www.w3.org/2005/Atom"}
    results = []
    for entry in feed.findall("entry", atom):
        identifier = _web_url(entry.findtext("id", namespaces=atom))
        if urlsplit(identifier).path == "/api/errors":
            raise ValueError("arXiv returned an error feed")
        link = entry.find("link[@rel='alternate']", atom)
        url = (_web_url(link.get("href")) if link is not None else "") or identifier
        title = _text(entry.findtext("title", namespaces=atom))
        if title and url:
            names = [
                name
                for author in entry.findall("author/name", atom)
                if (name := _text(author.text))
            ]
            results.append(
                SearchResult(
                    title,
                    url,
                    _text(entry.findtext("summary", namespaces=atom)),
                    "arxiv",
                    published=_text(entry.findtext("published", namespaces=atom))
                    or None,
                    authors=names or None,
                )
            )
    return results


@dataclass(frozen=True)
class _Provider:
    search: Callable[[str, int, float, str], list[SearchResult]]
    key_env: str | None = None
    requires_key: bool = False

    def api_key(self, env: Mapping[str, str] | None = None) -> str:
        env = os.environ if env is None else env
        return env.get(self.key_env, "").strip() if self.key_env else ""


# The registry order defines the auto preset.
_PROVIDERS = {
    "tavily": _Provider(_tavily, "TAVILY_API_KEY", requires_key=True),
    "serper": _Provider(_serper, "SERPER_API_KEY", requires_key=True),
    "bing": _Provider(_bing, "BING_API_KEY", requires_key=True),
    "searchapi": _Provider(_searchapi, "SEARCHAPI_API_KEY", requires_key=True),
    "duckduckgo": _Provider(_duckduckgo),
    "semantic_scholar": _Provider(_semantic_scholar, "SEMANTIC_SCHOLAR_API_KEY"),
    "arxiv": _Provider(_arxiv),
}


def _configured_provider(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env.get("SEARCH_PROVIDER", "auto").strip().lower() or "auto"


def resolve_search_providers(providers: ProviderSelection = None, *, env: Mapping[str, str] | None = None) -> list[str]:
    """Resolve a preset or an ordered list. Explicit routes may include unconfigured providers."""
    if providers is None:
        providers = _configured_provider(env)
    names = [
        name.strip().lower()
        for name in (providers.split(",") if isinstance(providers, str) else providers)
    ]
    if names == ["auto"]:
        return [
            name
            for name, provider in _PROVIDERS.items()
            if not provider.requires_key or provider.api_key(env)
        ]
    if names == ["academic"]:
        return ["semantic_scholar", "arxiv"]
    if not names or any(name not in _PROVIDERS for name in names):
        raise ValueError(
            "Choose auto, academic, or a comma-separated list of search providers: "
            + ", ".join(_PROVIDERS)
        )
    return list(dict.fromkeys(names))


def search(
    query: str,
    providers: ProviderSelection = None,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[list[SearchResult], str | None, dict[str, str]]:
    """Return results, the successful provider, and brief diagnostics for earlier attempts."""
    if max_results < 1:
        raise ValueError("max_results must be positive")
    if not (query := query.strip()):
        return [], None, {}

    errors = {}
    for name in resolve_search_providers(providers):
        provider = _PROVIDERS[name]
        api_key = provider.api_key()
        if provider.requires_key and not api_key:
            errors[name] = f"Set {provider.key_env} to use this provider."
            continue
        try:
            results = provider.search(query, max_results, timeout, api_key)
        except requests.exceptions.Timeout:
            errors[name] = "Request timed out."
        except requests.exceptions.HTTPError as error:
            code = error.response.status_code if error.response is not None else None
            errors[name] = f"HTTP {code}." if code else "HTTP error."
        except requests.exceptions.JSONDecodeError:
            errors[name] = "Invalid search response."
        except requests.exceptions.RequestException:
            errors[name] = "Request failed."
        except (ElementTree.ParseError, ValueError):
            errors[name] = "Invalid search response."
        else:
            if results:
                return results[:max_results], name, errors
            errors[name] = "No results."
    return [], None, errors


def _markdown_text(value: str) -> str:
    return re.sub(r"[\\`*_\[\]]", r"\\\g<0>", escape(_text(value), quote=False))


def format_search_results_markdown(
    query: str,
    results: Sequence[SearchResult],
    provider_used: str | None,
    errors: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Render a browser page title and Markdown body, with diagnostics when no results remain."""
    page_title = f"{_text(query)} - Search"
    lines = [f"## Search results for '{_markdown_text(query)}'", ""]
    if results:
        provider = _markdown_text(provider_used or results[0].source)
        lines.extend([f"Results from {provider} ({len(results)}).", ""])
        for index, result in enumerate(results, 1):
            title = _markdown_text(result.title)
            url = _web_url(result.url)
            if url:
                destination = quote(url, safe=":/?#[]@!$&'*+,;=%")
                title = f"[{title}]({destination})"
            lines.append(f"{index}. {title}")
            if result.snippet:
                lines.append(f"    {_markdown_text(result.snippet)}")
            if result.authors:
                lines.append(
                    f"    Authors: {_markdown_text(', '.join(result.authors))}"
                )
            if result.published:
                lines.append(f"    Published: {_markdown_text(result.published)}")
            if result.citation_count is not None:
                lines.append(f"    Citations: {result.citation_count}")
            lines.append("")
    else:
        lines.append(
            "No search results found." if query.strip() else "Enter a search query."
        )
        if errors:
            lines.append("")
            lines.extend(
                f"- {_markdown_text(name)}: {_markdown_text(error)}"
                for name, error in errors.items()
            )

    return page_title, "\n".join(lines).rstrip()


class SearchConfigSummary(TypedDict):
    provider: str
    resolved_chain: list[str]
    api_key_configured: dict[str, bool]


def summarize_search_config(env: Mapping[str, str] | None = None) -> SearchConfigSummary:
    """Report the configured route and credential availability without exposing credentials."""
    configured = _configured_provider(env)
    try:
        chain = resolve_search_providers(configured, env=env)
        provider = ",".join(name.strip() for name in configured.split(","))
    except ValueError:
        provider = "invalid"
        chain = []
    return {
        "provider": provider,
        "resolved_chain": chain,
        "api_key_configured": {
            name: bool(item.api_key(env))
            for name, item in _PROVIDERS.items()
            if item.key_env
        },
    }
