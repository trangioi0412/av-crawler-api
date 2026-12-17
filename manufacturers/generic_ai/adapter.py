"""Generic, AI-assisted manufacturer adapter.

Used for manufacturers with no hand-written adapter yet: instead of
site-specific CSS selectors verified by a human, an LLM (via a local Ollama
server) reads the page's visible text and extracts product fields. This is
inherently lower-accuracy than a verified adapter like
`manufacturers/hdcvt/adapter.py` -- it's meant to be reviewed via the
"request a new manufacturer" -> preview -> approve flow
(`api/routes/manufacturer_requests.py`), not treated as equivalent to a
verified adapter.

One class is reused for every manufacturer that goes through this path;
`ManufacturerConfig.base_url` (and `.key`/`.display_name`) come from the
submitted request, not from code, so this is registered dynamically rather
than self-registering like `manufacturers/hdcvt`.
"""
from __future__ import annotations

import re
from collections import deque
from typing import Iterator
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from core.config import settings
from core.logging import get_logger
from core.models.product import NotAProductPage, RawProduct
from manufacturers.base import BaseManufacturerAdapter
from manufacturers.generic_ai.images import pick_product_images
from services.ollama_client import OllamaClient

logger = get_logger(__name__)

# Path keywords that are almost never individual product pages on any AV/
# electronics manufacturer site. Generic (not tuned to one manufacturer),
# used only to cut obvious noise before spending an LLM call on a page.
_EXCLUDED_PATH_KEYWORDS = (
    "news", "blog", "about", "contact", "support", "solution", "solutions",
    "career", "careers", "privacy", "terms", "sitemap", "search", "cart",
    "checkout", "login", "register", "account", "press", "faq", "policy",
    "warranty", "case-study", "case-studies", "tag", "tags", "tagdetail", "lang",
    "download", "downloads", "article", "articles", "event", "events",
    # Documentation / knowledge base pages (e.g. Magewell /kb/detail/...,
    # /api-docs/..., /tech-specs/<product> duplicating the product page).
    "kb", "knowledge-base", "knowledgebase", "docs", "doc", "api-docs", "documentation",
    "developer", "developers", "tech-specs", "manual", "manuals", "resources", "training",
    "webinar", "webinars", "partner", "partners", "where-to-buy", "dealer", "dealers",
    "legal", "cookie", "cookies", "jobs", "investor", "investors",
)
_SEGMENT_TOKEN_RE = re.compile(r"[-_]")

_MAX_SUB_SITEMAPS = 200  # safety bound if a sitemap index has many children
_MAX_SITEMAP_DEPTH = 3  # sitemap index -> sitemap index -> urlset
_MAX_HOMEPAGE_FALLBACK_LINKS = 500
# Safety bound on category + pagination pages fetched while walking
# listings; product pages themselves are not counted.
_MAX_LISTING_PAGES = 1000
# A crawled page linking to at least this many new pages is treated as a
# listing (category / subcategory), not a product.
_MIN_LISTING_LINKS = 5
_PAGINATION_RE = re.compile(r"([?&](page|p|pg|paged)=\d+)|(/page/\d+/?$)", re.IGNORECASE)
_LOCALE_PREFIX_RE = re.compile(r"^/[a-z]{2}(-[a-z]{2,4})?/", re.IGNORECASE)  # /fr/, /en-us/, /zh-hans/
# Never HTML product pages: sitemaps, feeds, docs, media.
_NON_PAGE_EXTENSIONS = (
    ".xml", ".md", ".txt", ".json", ".pdf", ".zip", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".mp4",
)


def _local_name(tag: str) -> str:
    """'{http://www.sitemaps.org/schemas/sitemap/0.9}loc' -> 'loc'."""
    return tag.rsplit("}", 1)[-1]


class GenericAIAdapter(BaseManufacturerAdapter):
    def __init__(self, config, http_client) -> None:
        super().__init__(config, http_client)
        self._ollama = OllamaClient(
            host=settings.ollama_host, model=settings.ollama_model, api_key=settings.ollama_api_key
        )
        self._sitemap_cache: list[str] | None = None

    # -- discovery -----------------------------------------------------

    def discover_product_urls(self) -> Iterator[str]:
        """Every product URL by default. With `config.category_paths`, only
        the products listed under those categories (and their pagination).

        Order of sources:
          1. category_paths set -> sitemap URLs under those paths, plus every
             link found walking those category pages;
          2. otherwise the sitemap (nested indexes followed);
          3. no sitemap -> homepage links are treated as categories and walked.
        """
        if self.config.category_paths:
            starts = [urljoin(self.config.base_url, p) for p in self.config.category_paths]
            prefixes = tuple(urlparse(s).path.rstrip("/") + "/" for s in starts)
            urls = [u for u in self._discover_via_sitemap() if (urlparse(u).path.rstrip("/") + "/").startswith(prefixes)]
            urls += self._discover_via_listings(starts)
        else:
            urls = self._prefer_product_directories(self._discover_via_sitemap())
            if not urls:
                urls = self._discover_via_listings(self._discover_via_homepage_links(), starts_are_listings=False)

        seen: set[str] = set()
        filtered: list[str] = []
        for url in urls:
            if url in seen or not self._looks_like_product_url(url):
                continue
            seen.add(url)
            filtered.append(url)
            if self.config.max_products and len(filtered) >= self.config.max_products:
                break

        yield from filtered

    @classmethod
    def _prefer_product_directories(cls, urls: list[str]) -> list[str]:
        """A flat sitemap often mixes products with blog posts, tags and
        translations (e.g. /products_detail/1.html next to /what-is-poe/).
        When most page URLs sit under a directory named like "product",
        keep only those; otherwise every LLM call on a blog post is wasted.
        Below that share the brand may file products elsewhere (/cameras/,
        /software/), so nothing is dropped."""
        pages = [u for u in urls if cls._looks_like_product_url(u)]
        in_product_dir = [
            u for u in pages if any("product" in seg for seg in urlparse(u).path.lower().strip("/").split("/")[:-1])
        ]
        if pages and len(in_product_dir) * 2 >= len(pages):
            return in_product_dir
        return urls

    def _discover_via_sitemap(self) -> list[str]:
        if self._sitemap_cache is not None:
            return self._sitemap_cache
        self._sitemap_cache = []
        for path in ("/sitemap.xml", "/sitemap_index.xml"):
            budget = [_MAX_SUB_SITEMAPS]
            entries = self._read_sitemap(urljoin(self.config.base_url, path), _MAX_SITEMAP_DEPTH, budget)
            if entries:
                self._sitemap_cache = entries
                break
        return self._sitemap_cache

    def _read_sitemap(self, url: str, depth: int, budget: list[int]) -> list[str]:
        """Page URLs in the sitemap at `url`, following nested sitemap
        indexes up to `depth` levels. `budget` caps sub-sitemap fetches."""
        try:
            root = ElementTree.fromstring(self.http.get_text(url))
        except Exception:  # noqa: BLE001 - probing candidate paths / broken children
            return []

        # Only <url>/<loc> or <sitemap>/<loc>: <image:loc> etc. are not pages.
        locs = [
            el.text.strip()
            for entry in root
            for el in entry
            if _local_name(el.tag) == "loc" and el.text and el.text.strip()
        ]
        if _local_name(root.tag) != "sitemapindex":
            return locs
        if depth <= 0:
            return []

        entries: list[str] = []
        for sub_url in self._pick_sub_sitemaps(locs):
            if budget[0] <= 0:
                logger.warning("Sitemap index truncated at %d sub-sitemaps", _MAX_SUB_SITEMAPS)
                break
            budget[0] -= 1
            entries.extend(self._read_sitemap(sub_url, depth - 1, budget))
        return entries

    def _pick_sub_sitemaps(self, locs: list[str]) -> list[str]:
        """Drops translated copies (/fr/sitemap_...xml when the base URL has
        no locale) and, when the index splits by content type (Shopify,
        WordPress, ...), keeps only the product sitemaps."""
        base_has_locale = bool(_LOCALE_PREFIX_RE.match(urlparse(self.config.base_url).path))
        picked = [u for u in locs if base_has_locale or not _LOCALE_PREFIX_RE.match(urlparse(u).path)]
        products = [u for u in picked if "product" in urlparse(u).path.rsplit("/", 1)[-1].lower()]
        return products or picked

    def _discover_via_listings(self, start_urls: list[str], *, starts_are_listings: bool = True) -> list[str]:
        """Walks category pages breadth-first: pagination and subcategory
        pages are followed, every other link is a product candidate.

        A page counts as a listing when it is a start URL (if
        `starts_are_listings`), a pagination link, or links to >=
        _MIN_LISTING_LINKS new pages; listings are never returned as
        products. Homepage links pass `starts_are_listings=False`, since
        a homepage often links straight to featured products.
        """
        forced = set(start_urls) if starts_are_listings else set()
        base_netloc = urlparse(self.config.base_url).netloc
        queue = deque(u for u in dict.fromkeys(start_urls) if self._looks_like_product_url(u))
        queued = set(queue)
        listings: set[str] = set()
        candidates: dict[str, None] = {}
        fetched = 0

        limit = self.config.max_products
        while queue:
            if fetched >= _MAX_LISTING_PAGES:
                logger.warning("Category walk stopped at %d listing pages", _MAX_LISTING_PAGES)
                break
            # Enough candidates for a capped run (e.g. the 3-URL preview):
            # walking the rest of the site would only burn time.
            if limit and sum(1 for u in candidates if self._looks_like_product_url(u)) >= limit:
                break
            page = queue.popleft()
            try:
                html = self.http.get_text(page)
            except Exception:  # noqa: BLE001 - one broken category must not stop discovery
                # Not readable as a listing; still worth a product attempt
                # unless it was a start URL / pagination page.
                if page not in forced and not _PAGINATION_RE.search(page):
                    candidates.setdefault(page)
                continue
            fetched += 1

            links = self._content_links(html, page, base_netloc)
            new_links = [l for l in links if l not in queued and l not in candidates]
            is_listing = page in forced or bool(_PAGINATION_RE.search(page)) or len(new_links) >= _MIN_LISTING_LINKS
            if not is_listing:
                # Few links: a product page (maybe with "related" links) or a
                # small category (e.g. 4 software tools). Keep both readings:
                # the page stays a candidate and the AI rejects it if it is a
                # listing, while its links become candidates too.
                candidates.setdefault(page)
                for link in new_links:
                    candidates.setdefault(link)
                continue
            listings.add(page)
            candidates.pop(page, None)

            for link in new_links:
                if _PAGINATION_RE.search(link) or self._is_subpath(link, page):
                    queued.add(link)
                    queue.append(link)
                else:
                    candidates.setdefault(link)

        return [u for u in candidates if u not in listings]

    @staticmethod
    def _content_links(html: str, page_url: str, netloc: str) -> list[str]:
        soup = BeautifulSoup(html, "lxml")
        # Site-wide menus repeat on every page and would turn every listing
        # into a link to every other category.
        for tag in soup(["header", "nav", "footer", "script", "style"]):
            tag.decompose()
        links: dict[str, None] = {}
        for a in soup.select("a[href]"):
            href = urljoin(page_url, a["href"]).split("#")[0]
            if urlparse(href).netloc == netloc and href.rstrip("/") != page_url.rstrip("/"):
                links.setdefault(href)
        return list(links)

    @staticmethod
    def _is_subpath(url: str, parent: str) -> bool:
        """True for links nested under `parent`'s path with no file
        extension (e.g. /cameras/ptz/ under /cameras/): possibly a
        subcategory, so it is fetched; a leaf page found that way is still
        returned as a product by `_discover_via_listings`."""
        child_path = urlparse(url).path.rstrip("/")
        parent_path = urlparse(parent).path.rstrip("/")
        if not parent_path or not child_path.startswith(parent_path + "/"):
            return False
        return "." not in child_path.rsplit("/", 1)[-1]

    def _discover_via_homepage_links(self) -> list[str]:
        try:
            html = self.http.get_text(self.config.base_url)
        except Exception:  # noqa: BLE001
            logger.warning("Could not fetch homepage for link-based discovery fallback")
            return []

        soup = BeautifulSoup(html, "lxml")
        base_netloc = urlparse(self.config.base_url).netloc
        links: list[str] = []
        for a in soup.select("a[href]"):
            href = urljoin(self.config.base_url, a["href"]).split("#")[0]
            if urlparse(href).netloc == base_netloc and href not in links:
                links.append(href)
            if len(links) >= _MAX_HOMEPAGE_FALLBACK_LINKS:
                break
        return links

    @staticmethod
    def _looks_like_product_url(url: str) -> bool:
        path = urlparse(url).path.lower().strip("/")
        if not path or path.endswith(_NON_PAGE_EXTENSIONS):
            return False
        segments = path.split("/")
        if any(kw in segments for kw in _EXCLUDED_PATH_KEYWORDS):
            return False
        # Directory names like news_detail/ or Solution_dt/ hide the keyword
        # in a token. Only directories are tokenized: a product slug such as
        # "poe-switch-support-kit" must not be rejected for one word.
        dir_tokens = {t for seg in segments[:-1] for t in _SEGMENT_TOKEN_RE.split(seg)}
        return not dir_tokens.intersection(_EXCLUDED_PATH_KEYWORDS)

    # -- fetch + parse ---------------------------------------------------

    def fetch_product(self, url: str) -> str:
        return self.http.get_text(url)

    def parse(self, raw_content: str, source_url: str) -> RawProduct:
        soup = BeautifulSoup(raw_content, "lxml")
        for tag in soup(["script", "style", "nav", "footer"]):
            tag.decompose()
        visible_text = soup.get_text(" ", strip=True)

        extracted = self._ollama.extract_product(url=source_url, page_text=visible_text)

        name = extracted.get("name")
        if not name:
            raise NotAProductPage(f"AI did not identify a product on this page: {source_url}")

        # Heuristic (no site-specific selectors): gallery / lazy-loaded
        # images and files named after the product rank first; icons,
        # badges and page chrome are dropped. Reviewed in the preview step.
        image_urls = pick_product_images(raw_content, source_url, model=extracted.get("model"))

        return RawProduct(
            manufacturer=self.config.key,
            source_url=source_url,
            name=name,
            model=extracted.get("model"),
            category=extracted.get("category"),
            description=extracted.get("description"),
            features=list(extracted.get("features") or []),
            specifications=dict(extracted.get("specifications") or {}),
            image_urls=image_urls,
            raw={"ai_extracted": True},
        )
