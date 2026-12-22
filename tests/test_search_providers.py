import importlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from research_agent import search_providers
from research_agent.search_providers import (
    SearchResult,
    format_search_results_markdown,
    resolve_search_providers,
    search,
    summarize_search_config,
)

KEYLESS = ["duckduckgo", "semantic_scholar", "arxiv"]
KEYS = {
    "tavily": "TAVILY_API_KEY",
    "serper": "SERPER_API_KEY",
    "bing": "BING_API_KEY",
    "searchapi": "SEARCHAPI_API_KEY",
    "semantic_scholar": "SEMANTIC_SCHOLAR_API_KEY",
}
ARXIV_URL = "https://export.arxiv.org/api/query"
SEMANTIC_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
DUCKDUCKGO_URL = "https://html.duckduckgo.com/html/"
ARXIV_PAPER = "https://arxiv.org/abs/2304.01234v2"
ARXIV_FEED = f"""<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2304.01234v2</id>
    <link rel="related" href="https://arxiv.org/pdf/2304.01234v2" />
    <link rel="alternate" href="{ARXIV_PAPER}" />
    <title>How to cite
     a paper</title>
    <summary>One abstract with   extra whitespace.</summary>
    <author><name>Ada Author</name></author>
    <author><name>Grace Writer</name></author>
    <published>2023-04-05T00:00:00Z</published>
  </entry>
  <entry>
    <id>https://arxiv.org/abs/2304.05678</id>
    <title>Another paper</title>
  </entry>
</feed>"""
DUCKDUCKGO_HTML = """<html><body>
  <div class="result result--ad">
    <a class="result__a" href="https://example.org/ad">Sponsored result</a>
  </div>
  <div class="result">
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fpaper%3Fq%3Da%2520b&amp;rut=ignored">
      Search &amp; <b>discovery</b>
    </a>
    <a class="result__snippet">Read about <b>discovery</b> here.</a>
  </div>
  <div class="result"><a class="result__a" href="https://example.org/direct">Direct link</a></div>
  <div class="result"><a class="result__a" href="javascript:void(0)">Invalid link</a></div>
  <div class="result"><span>Missing link</span></div>
</body></html>"""


def response(body, *, status=200):
    result = requests.Response()
    result.status_code = status
    result.encoding = "utf-8"
    result._content = (body if isinstance(body, str) else json.dumps(body)).encode(
        "utf-8"
    )
    return result


@pytest.fixture(autouse=True)
def clean_search_env(monkeypatch):
    for key in ("SEARCH_PROVIDER", "SEARCHAPI_RESOLVE_LINKS", *KEYS.values()):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def http(monkeypatch):
    request = Mock(side_effect=AssertionError("Unexpected HTTP request"))
    monkeypatch.setattr(requests.Session, "request", request)
    return request


@pytest.fixture
def markdown_browser(monkeypatch):
    # Import the browser and converter without initializing the unrelated LLM runtime.
    environment = (
        Path(__file__).resolve().parents[1] / "research_agent" / "inno" / "environment"
    )
    monkeypatch.syspath_prepend(str(environment))
    return importlib.import_module("markdown_browser")


@pytest.mark.parametrize(
    "keyed",
    [[], ["bing"], ["tavily", "serper"], ["tavily", "serper", "bing", "searchapi"]],
)
def test_resolve_auto_chain(monkeypatch, keyed):
    for name in keyed:
        monkeypatch.setenv(KEYS[name], "fixture-key")
    monkeypatch.setenv(KEYS["semantic_scholar"], "fixture-key")
    assert resolve_search_providers() == keyed + KEYLESS


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("arxiv", ["arxiv"]),
        ("tavily,arxiv", ["tavily", "arxiv"]),
        (
            " TAVILY , Semantic_Scholar, arxiv, duckduckgo ",
            ["tavily", "semantic_scholar", "arxiv", "duckduckgo"],
        ),
        ("academic", ["semantic_scholar", "arxiv"]),
    ],
)
def test_resolve_env_routes(monkeypatch, setting, expected):
    monkeypatch.setenv("SEARCH_PROVIDER", setting)
    assert resolve_search_providers() == expected
    assert resolve_search_providers(["duckduckgo", "arxiv"]) == ["duckduckgo", "arxiv"]
    assert resolve_search_providers("auto") == KEYLESS


@pytest.mark.parametrize(
    (
        "provider",
        "method",
        "url",
        "auth",
        "payload",
        "request_data",
        "body",
        "published",
    ),
    [
        (
            "tavily",
            "post",
            "https://api.tavily.com/search",
            ("Authorization", "Bearer fixture-key"),
            "json",
            {"query": "a paper", "max_results": 1},
            {
                "results": [
                    {
                        "title": "A paper",
                        "url": "https://example.org/paper",
                        "content": "An abstract.",
                    }
                ]
            },
            None,
        ),
        (
            "serper",
            "post",
            "https://google.serper.dev/search",
            ("X-API-KEY", "fixture-key"),
            "json",
            {"q": "a paper", "num": 1},
            {
                "organic": [
                    {
                        "title": "A paper",
                        "link": "https://example.org/paper",
                        "snippet": "An abstract.",
                        "date": "May 1, 2025",
                    }
                ]
            },
            "May 1, 2025",
        ),
        (
            "bing",
            "get",
            "https://api.bing.microsoft.com/v7.0/search",
            ("Ocp-Apim-Subscription-Key", "fixture-key"),
            "params",
            {"q": "a paper", "count": 1, "textFormat": "raw"},
            {
                "webPages": {
                    "value": [
                        {
                            "name": "A paper",
                            "url": "https://example.org/paper",
                            "snippet": "An abstract.",
                        }
                    ]
                }
            },
            None,
        ),
        (
            "searchapi",
            "get",
            "https://www.searchapi.io/api/v1/search",
            ("Authorization", "Bearer fixture-key"),
            "params",
            {"engine": "google_light", "q": "a paper"},
            {
                "organic_results": [
                    {
                        "title": "A paper",
                        "link": "https://example.org/paper",
                        "snippet": "An abstract.",
                        "date": "May 1, 2025",
                    }
                ]
            },
            "May 1, 2025",
        ),
    ],
    ids=["tavily", "serper", "legacy-bing", "searchapi"],
)
def test_keyed_web_parsers(
    monkeypatch,
    http,
    provider,
    method,
    url,
    auth,
    payload,
    request_data,
    body,
    published,
):
    monkeypatch.setenv(KEYS[provider], "fixture-key")
    http.side_effect = [response(body)]

    assert search("a paper", provider, max_results=1, timeout=2) == (
        [
            SearchResult(
                "A paper",
                "https://example.org/paper",
                "An abstract.",
                provider,
                published=published,
            )
        ],
        provider,
        {},
    )
    assert http.call_count == 1
    sent = http.call_args.kwargs
    assert sent["method"] == method
    assert sent["url"] == url
    assert sent["headers"] == dict([auth])
    assert sent[payload] == request_data
    assert sent["timeout"] == 2
    assert sent["allow_redirects"] is False


GOTO = "https://www.google.com/goto?url="


def searchapi_rows(count):
    return response(
        {
            "organic_results": [
                {
                    "title": f"Paper {i}",
                    "link": f"{GOTO}{i}",
                    "link_token": f"token-{i}",
                }
                for i in range(count)
            ]
        }
    )


@pytest.fixture
def clock(monkeypatch):
    """Replace the module clock so that waits advance time without sleeping."""
    now = [0.0]
    sleep = Mock(side_effect=lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(
        search_providers, "time", Mock(monotonic=lambda: now[0], sleep=sleep)
    )
    monkeypatch.setenv(KEYS["searchapi"], "fixture-key")
    return sleep


def test_searchapi_resolves_redirects_in_batches(clock, http):
    http.side_effect = [
        searchapi_rows(4),
        response(
            {
                "retry_after": 3,
                "results": [
                    {"id": "0", "link": "https://example.org/0"},
                    {"id": "1", "link_token": "token-1b"},
                    {"id": "2", "link_token": "token-2", "error": "not resolvable"},
                    {"id": "3", "link": "javascript:void(0)"},
                    {"id": "9", "link": "https://example.org/unknown"},
                ],
            }
        ),
        response({"results": [{"id": "1", "link": "https://example.org/1"}]}),
    ]

    results, provider, errors = search("a paper", "searchapi", max_results=4)

    assert [result.url for result in results] == [
        "https://example.org/0",
        "https://example.org/1",
        f"{GOTO}2",
        f"{GOTO}3",
    ]
    assert (provider, errors) == ("searchapi", {})
    clock.assert_called_once_with(3)
    first, second = (call.kwargs for call in http.call_args_list[1:])
    assert first["method"] == "post"
    assert first["params"] == {"engine": "google_resolve"}
    assert first["headers"] == {"Authorization": "Bearer fixture-key"}
    assert first["allow_redirects"] is False
    assert first["timeout"] == 30
    assert first["json"]["results"] == [
        {"id": str(i), "link_token": f"token-{i}"} for i in range(4)
    ]
    assert second["timeout"] == 27
    assert second["json"] == {"results": [{"id": "1", "link_token": "token-1b"}]}


@pytest.mark.parametrize(
    "failure",
    [
        requests.exceptions.Timeout("internal error with fixture-key"),
        response({"error": "fixture-key"}, status=500),
        response("invalid JSON"),
        response([]),
    ],
)
def test_searchapi_keeps_earlier_links_when_resolving_fails(clock, http, failure):
    http.side_effect = [
        searchapi_rows(2),
        response(
            {
                "retry_after": "soon",
                "results": [
                    {"id": "0", "link": "https://example.org/0"},
                    {"id": "1", "link_token": "token-1"},
                ],
            }
        ),
        failure,
    ]

    results, provider, errors = search("a paper", "searchapi")

    assert [result.url for result in results] == ["https://example.org/0", f"{GOTO}1"]
    assert (provider, errors) == ("searchapi", {})


@pytest.mark.parametrize(("retry_after", "rounds"), [(1, 2), (60, 1)])
def test_searchapi_stops_resolving_without_progress(clock, http, retry_after, rounds):
    http.side_effect = [searchapi_rows(1)] + [
        response(
            {
                "retry_after": retry_after,
                "results": [{"id": "0", "link_token": "token-0"}],
            }
        )
        for _ in range(rounds)
    ]

    results, _, _ = search("a paper", "searchapi")

    assert [result.url for result in results] == [f"{GOTO}0"]
    assert http.call_count == 1 + rounds


def test_searchapi_resolving_can_be_turned_off(clock, monkeypatch, http):
    monkeypatch.setenv("SEARCHAPI_RESOLVE_LINKS", "False")
    http.side_effect = [searchapi_rows(1)]

    assert search("a paper", "searchapi")[0][0].url == f"{GOTO}0"
    assert http.call_count == 1


def test_searchapi_leaves_inline_images_out(monkeypatch, http):
    monkeypatch.setenv(KEYS["searchapi"], "fixture-key")
    image = "data:image/png;base64,iVBORw0KGgo="
    http.side_effect = [
        response(
            {
                "knowledge_graph": {"image": image},
                "organic_results": [
                    {
                        "title": "A paper",
                        "link": "https://example.org/paper",
                        "snippet": "An abstract.",
                        "favicon": image,
                        "thumbnail": image,
                        "images": [{"image": image}],
                    }
                ],
            }
        )
    ]

    results, provider, _ = search("a paper", "searchapi")

    _, text = format_search_results_markdown("a paper", results, provider)
    assert "An abstract." in text
    assert "data:image" not in text + repr(results)


def test_searchapi_no_matches_is_not_an_error_response(monkeypatch, http):
    monkeypatch.setenv(KEYS["searchapi"], "fixture-key")
    http.side_effect = [response({"error": "Google didn't return any results."})]

    assert search("a paper", "searchapi") == ([], None, {"searchapi": "No results."})


def test_duckduckgo_html_parser(http):
    http.side_effect = [response(DUCKDUCKGO_HTML)]

    assert search("search discovery", "duckduckgo") == (
        [
            SearchResult(
                "Search & discovery",
                "https://example.org/paper?q=a%20b",
                "Read about discovery here.",
                "duckduckgo",
            ),
            SearchResult("Direct link", "https://example.org/direct", "", "duckduckgo"),
        ],
        "duckduckgo",
        {},
    )
    assert http.call_args.kwargs["method"] == "get"
    assert http.call_args.kwargs["url"] == DUCKDUCKGO_URL
    assert http.call_args.kwargs["params"] == {"q": "search discovery"}


@pytest.mark.parametrize("key", ["", "fixture-key"])
def test_semantic_scholar_parser_and_optional_key(monkeypatch, http, key):
    if key:
        monkeypatch.setenv(KEYS["semantic_scholar"], key)
    http.side_effect = [
        response(
            {
                "data": [
                    {
                        "title": "A paper",
                        "url": "https://example.org/paper",
                        "abstract": "An abstract.",
                        "publicationDate": "2025-05-01",
                        "year": 2025,
                        "authors": [{"name": "Ada Author"}],
                        "citationCount": 0,
                    },
                    {
                        "title": "Another paper",
                        "url": "https://example.org/other",
                        "abstract": None,
                        "publicationDate": None,
                        "year": 2024,
                        "authors": None,
                    },
                    None,
                ]
            }
        )
    ]

    assert search("a paper", "semantic_scholar") == (
        [
            SearchResult(
                "A paper",
                "https://example.org/paper",
                "An abstract.",
                "semantic_scholar",
                published="2025-05-01",
                authors=["Ada Author"],
                citation_count=0,
            ),
            SearchResult(
                "Another paper",
                "https://example.org/other",
                "",
                "semantic_scholar",
                published="2024",
            ),
        ],
        "semantic_scholar",
        {},
    )
    assert http.call_args.kwargs["method"] == "get"
    assert http.call_args.kwargs["url"] == SEMANTIC_URL
    assert http.call_args.kwargs["headers"] == ({"x-api-key": key} if key else {})
    assert http.call_args.kwargs["params"]["query"] == "a paper"
    assert "publicationDate" in http.call_args.kwargs["params"]["fields"].split(",")


def test_arxiv_atom_parser(http):
    http.side_effect = [response(ARXIV_FEED)]

    assert search("a paper", "arxiv", max_results=2) == (
        [
            SearchResult(
                "How to cite a paper",
                ARXIV_PAPER,
                "One abstract with extra whitespace.",
                "arxiv",
                published="2023-04-05T00:00:00Z",
                authors=["Ada Author", "Grace Writer"],
            ),
            SearchResult(
                "Another paper", "https://arxiv.org/abs/2304.05678", "", "arxiv"
            ),
        ],
        "arxiv",
        {},
    )
    assert http.call_args.kwargs["method"] == "get"
    assert http.call_args.kwargs["url"] == ARXIV_URL
    assert http.call_args.kwargs["params"] == {
        "search_query": "all:a paper",
        "max_results": 2,
    }


@pytest.mark.parametrize(
    ("first_response", "error"),
    [
        (
            requests.exceptions.ConnectionError("internal error with fixture-key"),
            "Request failed.",
        ),
        (
            requests.exceptions.Timeout("internal error with fixture-key"),
            "Request timed out.",
        ),
        (response({"error": "fixture-key"}, status=429), "HTTP 429."),
        (response("invalid JSON"), "Invalid search response."),
        (response({"results": []}), "No results."),
    ],
)
def test_auto_falls_back_to_duckduckgo(monkeypatch, http, first_response, error):
    monkeypatch.setenv(KEYS["tavily"], "fixture-key")
    http.side_effect = [first_response, response(DUCKDUCKGO_HTML)]

    results, provider, errors = search("a paper", max_results=1)

    assert len(results) == 1
    assert provider == "duckduckgo"
    assert errors == {"tavily": error}
    assert [call.kwargs["url"] for call in http.call_args_list] == [
        "https://api.tavily.com/search",
        DUCKDUCKGO_URL,
    ]


def test_auto_reaches_arxiv_without_keys(http):
    http.side_effect = [
        response("<html>No matches</html>"),
        response({}, status=429),
        response(ARXIV_FEED),
    ]

    results, provider, errors = search("a paper")

    assert results[0].url == ARXIV_PAPER
    assert provider == "arxiv"
    assert errors == {"duckduckgo": "No results.", "semantic_scholar": "HTTP 429."}
    assert [call.kwargs["url"] for call in http.call_args_list] == [
        DUCKDUCKGO_URL,
        SEMANTIC_URL,
        ARXIV_URL,
    ]


def test_auto_tries_keyed_providers_in_order(monkeypatch, http):
    for name in ("tavily", "serper", "bing", "searchapi"):
        monkeypatch.setenv(KEYS[name], "fixture-key")
    http.side_effect = [
        response({"results": []}),
        response({}, status=403),
        response({}, status=410),
        response({"error": "fixture-key"}),
        response(DUCKDUCKGO_HTML),
    ]

    _, provider, errors = search("a paper")

    assert provider == "duckduckgo"
    assert errors == {
        "tavily": "No results.",
        "serper": "HTTP 403.",
        "bing": "HTTP 410.",
        "searchapi": "Invalid search response.",
    }
    assert [call.kwargs["url"] for call in http.call_args_list] == [
        "https://api.tavily.com/search",
        "https://google.serper.dev/search",
        "https://api.bing.microsoft.com/v7.0/search",
        "https://www.searchapi.io/api/v1/search",
        DUCKDUCKGO_URL,
    ]


def test_explicit_fallback_skips_unconfigured_provider(monkeypatch, http):
    monkeypatch.setenv("SEARCH_PROVIDER", "tavily,arxiv")
    monkeypatch.setenv(KEYS["tavily"], "  ")
    http.side_effect = [response(ARXIV_FEED)]

    results, provider, errors = search("a paper")

    assert results[0].url == ARXIV_PAPER
    assert provider == "arxiv"
    assert errors == {"tavily": "Set TAVILY_API_KEY to use this provider."}
    assert http.call_count == 1


def test_academic_route_reports_exhausted_chain(monkeypatch, http):
    monkeypatch.setenv("SEARCH_PROVIDER", "academic")
    http.side_effect = [response({"data": []}), response("<not-valid-xml")]

    results, provider, errors = search("a paper")
    title, markdown = format_search_results_markdown(
        "a paper", results, provider, errors
    )

    assert results == [] and provider is None
    assert title == "a paper - Search"
    assert "No search results found." in markdown
    assert "No results." in markdown and "Invalid search response." in markdown
    assert [call.kwargs["url"] for call in http.call_args_list] == [
        SEMANTIC_URL,
        ARXIV_URL,
    ]


def test_markdown_links_escape_titles_and_urls():
    result = SearchResult(
        "A [paper]", "https://example.org/a (draft)?q=a%20b", "An abstract.", "tavily"
    )
    title, markdown = format_search_results_markdown("a paper", [result], "tavily")

    assert title == "a paper - Search"
    assert markdown == (
        "## Search results for 'a paper'\n\n"
        "Results from tavily (1).\n\n"
        r"1. [A \[paper\]](https://example.org/a%20%28draft%29?q=a%20b)"
        "\n    An abstract."
    )


def test_markdown_adapter_uses_explicit_provider(monkeypatch, http, markdown_browser):
    monkeypatch.setenv("SEARCH_PROVIDER", "bing")
    http.side_effect = [response(ARXIV_FEED)]
    adapter = markdown_browser.MultiProviderMarkdownSearch(providers="arxiv")

    markdown = adapter.search("a paper")

    assert f"1. [How to cite a paper]({ARXIV_PAPER})" in markdown
    assert "Authors: Ada Author, Grace Writer" in markdown
    assert "Published: 2023-04-05T00:00:00Z" in markdown
    assert http.call_args.kwargs["url"] == ARXIV_URL


def test_default_browser_is_quiet_and_searches_without_keys(
    markdown_browser, tmp_path, http, capsys, caplog
):
    browser = markdown_browser.RequestsMarkdownBrowser(str(tmp_path), "workspace")
    http.assert_not_called()
    captured = capsys.readouterr()
    assert "No Bing API key provided" not in captured.out + captured.err + caplog.text

    http.side_effect = [response(DUCKDUCKGO_HTML)]
    page = browser.visit_page("search:C%2B%2B papers")

    assert browser.address == "search:C%2B%2B papers"
    assert browser.page_title == "C++ papers - Search"
    assert page == browser.page_content
    assert "[Search &amp; discovery](https://example.org/paper?q=a%20b)" in page
    assert http.call_args.kwargs["params"] == {"q": "C++ papers"}


def test_start_page_uses_explicit_search_engine(markdown_browser, tmp_path, http):
    class CustomSearch(markdown_browser.AbstractMarkdownSearch):
        def search(self, query):
            return f"# Result for {query}"

    browser = markdown_browser.RequestsMarkdownBrowser(
        str(tmp_path),
        "workspace",
        start_page="search:a paper",
        search_engine=CustomSearch(),
    )

    assert browser.viewport == "# Result for a paper"
    assert browser.page_title == "a paper - Search"
    http.assert_not_called()


def test_explicit_legacy_bing_is_quiet_and_keeps_keyless_fallback(
    markdown_browser, monkeypatch, caplog, capsys
):
    monkeypatch.setenv(KEYS["bing"], "")
    engine = markdown_browser.BingMarkdownSearch()
    fallback = Mock(return_value="Bing results")
    monkeypatch.setattr(engine, "_fallback_search", fallback)

    assert engine.search("a paper") == "Bing results"
    fallback.assert_called_once_with("a paper")
    captured = capsys.readouterr()
    assert "No Bing API key provided" not in captured.out + captured.err + caplog.text


def test_config_summary_redacts_keys(monkeypatch):
    keys = {name: f"fixture-value-for-{name}" for name in KEYS}
    for name, value in keys.items():
        monkeypatch.setenv(KEYS[name], value)

    summary = summarize_search_config()
    assert summary == {
        "provider": "auto",
        "resolved_chain": ["tavily", "serper", "bing", "searchapi", *KEYLESS],
        "api_key_configured": dict.fromkeys(KEYS, True),
    }
    assert all(value not in json.dumps(summary) for value in keys.values())

    monkeypatch.setenv("SEARCH_PROVIDER", keys["tavily"])
    invalid = summarize_search_config()
    assert invalid["provider"] == "invalid" and invalid["resolved_chain"] == []
    assert keys["tavily"] not in json.dumps(invalid)
