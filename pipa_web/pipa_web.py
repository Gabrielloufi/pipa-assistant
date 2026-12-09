"""PiPA's web tools for nanobot: nanobot's own web_search and web_fetch, with a search that tries again.

nanobot 0.4.1 searches through the ddgs library, which asks several engines at once. From the Pi some
of them refuse (duckduckgo, brave and mojeek on 2026-12-07) and about one search in five ends in "No
results found", which nanobot reports as "Web search unavailable (ddgs; cause unknown)". qwen3.5-9b
took that as the end of the internet and guessed a chocolate bar's calories. Asked again, or asked of
the engines that answered (google, bing, yahoo), the same search finds pages.

nanobot registers a plugin tool only when no built-in tool has its name, and its web tools go on and
off together (tools.web.enable). So configure.py turns them off and this plugin registers both again:
web_fetch as it is, web_search trying up to three times. It drops results without a usable link (some
engines give relative /go/v1/... redirects), ads, and FatSecret's pages, whose terms don't allow using
its data (see openNutrition's README). With tools.web.enable on, nanobot's own tools win and this plugin
is skipped.
"""

import asyncio
from typing import Any
from urllib.parse import urlparse

from loguru import logger

from nanobot.agent.tools.base import ToolResult
from nanobot.agent.tools.web import WebFetchTool, WebSearchTool, _format_results

# The engines ddgs picks itself; then the ones that answered from the Pi; then ddgs's pick again
ATTEMPTS = ("auto", "google,bing,yahoo", "auto")
ATTEMPT_TIMEOUT_S = 20
BLOCKED_HOSTS = ("fatsecret.",)
AD_PATHS = ("/aclick", "/y.js")  # Bing's and DuckDuckGo's ad redirects


def usable(url: str) -> bool:
    parts = urlparse(url or "")
    host = parts.netloc.lower()
    return (parts.scheme in ("http", "https") and bool(host) and not any(b in host for b in BLOCKED_HOSTS)
            and not parts.path.startswith(AD_PATHS))


def results(raw: Any) -> list[dict[str, str]]:
    items, seen = [], set()
    for r in raw or []:
        url = str(r.get("href") or "")
        if usable(url) and url not in seen:
            seen.add(url)
            items.append({"title": r.get("title", ""), "url": url, "content": r.get("body", "")})
    return items


class PipaWebSearch(WebSearchTool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return True

    async def _search_duckduckgo(self, query: str, n: int) -> str:
        from ddgs import DDGS

        problems = []
        for backend in ATTEMPTS:
            search = DDGS(timeout=10, proxy=self.proxy).text
            try:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(search, query, max_results=n + 4, backend=backend),
                    timeout=min(self.config.timeout, ATTEMPT_TIMEOUT_S))
            except Exception as e:
                problems.append(f"{backend}: {type(e).__name__}")
                logger.warning("web_search ({}) failed: {}", backend, type(e).__name__)
                continue
            items = results(raw)
            if items:
                return _format_results(query, items, n)
            problems.append(f"{backend}: no usable links")
        return ToolResult.error(
            f"Error: web search found nothing usable after {len(ATTEMPTS)} tries with different engines "
            f"({'; '.join(problems)}). The free search fails like this now and then; it doesn't mean the "
            "page doesn't exist. Try once more with other words, or read a page you know with web_fetch.")


class PipaWebFetch(WebFetchTool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return True
