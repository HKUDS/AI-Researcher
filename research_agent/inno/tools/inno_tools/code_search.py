import json
from calendar import monthrange
from datetime import date, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote

import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from research_agent.constant import GITHUB_AI_TOKEN
from research_agent.inno.registry import register_tool
from research_agent.inno.tools.github_client import GitHubSearcher


def _search_repository_items(query, limit):
    items = []
    per_page = 10
    page = 1
    encoded_query = quote(query)
    headers = {
        "Authorization": f"token {GITHUB_AI_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }

    while len(items) < limit:
        url = f"https://api.github.com/search/repositories?q={encoded_query}&per_page={per_page}&page={page}"
        response = requests.get(url, headers=headers)
        if response.status_code != 200:
            raise Exception(f"GitHub API request failed with status code {response.status_code}: {response.text}")
        page_items = response.json().get("items", [])
        items.extend(page_items)
        if len(page_items) < per_page:
            break
        page += 1
    return items[:limit]


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception_type((
        requests.exceptions.RequestException,
        requests.exceptions.HTTPError
    ))
)
@register_tool("search_github_repos")
def search_github_repos(context_variables, query, limit=5, min_stars: int = 10, max_age_years: int = 3):
    """
    Search GitHub public repositories based on a keyword.

    :param query: The query to search for in repository names or descriptions.
    :param limit: The total number of repositories to return.
    :param min_stars: Minimum star count. Use zero to disable the threshold.
    :param max_age_years: Maximum time since creation at date_limit. Use zero to disable the age limit.
    :return: Formatted repository details, with a note if the quality filters had to be relaxed.
    """
    date_limit = context_variables.get("date_limit")
    assert date_limit, "Date limit is required"

    if min_stars < 0 or max_age_years < 0:
        raise ValueError("GitHub search quality thresholds must be non-negative.")
    query = f"{query} -user:lucidrains"
    fallback_query = f"{query} created:<{date_limit}"
    return_str = f"The results of searching {query} on GitHub: \n"
    if limit <= 0:
        return return_str

    strict_query = fallback_query
    if max_age_years:
        cutoff = date.fromisoformat(str(date_limit))
        year = max(1, cutoff.year - max_age_years)
        day = min(cutoff.day, monthrange(year, cutoff.month)[1])
        oldest = cutoff.replace(year=year, day=day)
        newest = cutoff - timedelta(days=1)
        strict_query = f"{query} created:{oldest}..{newest}"
    if min_stars:
        strict_query += f" stars:>={min_stars}"

    repos = _search_repository_items(strict_query, limit)
    if not repos and strict_query != fallback_query:
        return_str += "No repositories met the quality filters. Showing results without the star and age filters.\n"
        repos = _search_repository_items(fallback_query, limit)

    for repo in repos:
        return_str += f"""
        Name: {repo['owner']['login']}/{repo['name']}
        Description: {repo['description']}
        Link: {repo['html_url']}
        Stars: {repo['stargazers_count']}
        Created at: {repo['created_at']}
        Language: {repo['language']}
        """

    return return_str


@register_tool("search_github_code")
def search_github_code(repo_owner: str, 
                      repo_name: str, 
                      query: str, 
                      language: Optional[str] = None, 
                      per_page: int = 5, 
                      page: int = 1) -> List[Dict]:
    """
    Search GitHub code based on a keyword.
    
    Args:
        repo_owner: The owner of the repository
        repo_name: The name of the repository
        query: The keyword to search for
        language: The programming language to filter by, optional
        per_page: The number of results per page, optional
        page: The page number, optional
        
    Returns:
        List[Dict]: The search results list
    """
    searcher = GitHubSearcher(GITHUB_AI_TOKEN)
    results = searcher.search_code(repo_owner, repo_name, query, language, per_page, page)
    # print(results)
    if 'items' not in results:
        return []
        
    # Extract useful information
    formatted_results = []
    for item in results['items']:
        response = requests.get(item['url'])
        if response.status_code == 200:
            download_url = response.json()['download_url']
            response = requests.get(download_url)
            if response.status_code == 200:
                content = response.text
            else:
                content = ""
        else:
            content = ""
        formatted_results.append({
            'name': item['name'],
            'path': item['path'],
            'url': item['html_url'],
            'repository': item['repository']['full_name'],
            'content_url': item['url'],
            'content': content
        })
    return json.dumps(formatted_results, indent=4)
