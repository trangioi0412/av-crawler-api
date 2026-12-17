"""Product-image picking for the generic AI adapter.

Without site-specific selectors, taking the first <img src> tags of a page
returns navigation icons, certification badges, download buttons and arrows,
while the real product gallery is often lazy-loaded (data-src,
data-background on a slider <figure>, srcset) and never in a plain `src`.

Strategy (generic, not tuned to one brand):
  1. Collect candidates from <img> (src + lazy attributes + srcset), any
     element carrying a lazy background/zoom attribute or an inline
     background-image, og:image / twitter:image and JSON-LD Product.image.
  2. Drop page chrome (header/nav/footer/forms/modals) and obvious non-photos
     (svg/gif, icons, logos, badges, social buttons, placeholders, thumbs).
  3. Score: inside a gallery/slider/product-image container, declared by the
     page as the product image (meta / JSON-LD), or file name / path matching
     the product slug or model.
Only images with a positive signal are kept when any exist; otherwise the
cleaned candidates in page order are the best-effort fallback.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

_IMAGE_EXT_RE = re.compile(r"\.(jpe?g|png|webp|avif)$", re.IGNORECASE)
_BG_URL_RE = re.compile(r"background(?:-image)?\s*:[^;]*url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Attributes lazy-loaders / sliders / zoom plugins use for the real image,
# best first: `src` is often a 1px placeholder when a lazy attribute exists.
_IMG_URL_ATTRS = (
    "data-zoom-image", "data-large_image", "data-large", "data-full", "data-original",
    "data-lazy-src", "data-lazy", "data-src", "src",
)
_ANY_ELEMENT_URL_ATTRS = (
    "data-background", "data-bg", "data-background-image", "data-image", "data-img",
    "data-zoom-image", "data-large_image", "data-full",
)
_SRCSET_ATTRS = ("data-srcset", "srcset", "data-lazy-srcset")

# Page chrome: never product photos.
_CHROME_SELECTOR = "header, nav, footer, form, noscript, [role=dialog], .modal, .dropdown-menu"
# Ancestor class/id hints.
_GALLERY_HINT_RE = re.compile(
    r"gallery|swiper|slider|slick|carousel|owl-|splide|glide|product[-_]?(image|img|photo|media|pic)|"
    r"main[-_]?image|zoom|lightbox|fancybox",
    re.IGNORECASE,
)
_UNRELATED_HINT_RE = re.compile(
    r"accessor|related|recommend|similar|also[-_]?like|cross[-_]?sell|upsell|download|certif|"
    r"partner|social|share|breadcrumb|cookie|newsletter|review|avatar|award",
    re.IGNORECASE,
)
# File-name / path hints of icons and decorations.
_JUNK_URL_RE = re.compile(
    r"icon|logo|sprite|arrow|btn|button|badge|certified|certification|placeholder|default[-_]?img|"
    r"blank|spacer|loading|loader|pixel|1px|facebook|twitter|x-logo|linkedin|youtube|instagram|"
    r"wechat|weibo|tiktok|whatsapp|totop|back[-_]?to[-_]?top|download_pdf|"
    r"/thumbs?/|[-_]thumb",
    re.IGNORECASE,
)

_SCORE_DECLARED = 6  # og:image / JSON-LD
_SCORE_GALLERY = 5
_SCORE_NAME_MATCH = 4
_SCORE_PATH_MATCH = 2
_SCORE_UNRELATED = -6
_MIN_SIDE_PX = 100


@dataclass
class _Candidate:
    url: str
    order: int
    score: int = 0
    reasons: set[str] = field(default_factory=set)


def _compact(text: str) -> str:
    return _NON_ALNUM_RE.sub("", text.lower())


def _product_keys(source_url: str, model: str | None) -> list[str]:
    """Compact strings an image of this product is likely named after:
    the page slug ("usb-capture-sdi-gen-2" -> "usbcapturesdigen2") and the
    model code. Short keys would match almost anything, so they are dropped."""
    keys: list[str] = []
    slug = urlparse(source_url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug, flags=re.IGNORECASE)
    for raw in (slug, model or ""):
        key = _compact(raw)
        if len(key) >= 4 and key not in keys:
            keys.append(key)
    return keys


def _largest_from_srcset(value: str) -> str | None:
    best, best_w = None, -1.0
    for part in value.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        width = 1.0
        if len(bits) > 1:
            try:
                width = float(bits[1].rstrip("wx"))
            except ValueError:
                width = 1.0
        if width > best_w:
            best, best_w = bits[0], width
    return best


def _too_small(el: Tag) -> bool:
    for attr in ("width", "height"):
        try:
            if int(str(el.get(attr, "")).strip().removesuffix("px")) < _MIN_SIDE_PX:
                return True
        except ValueError:
            continue
    return False


def _ancestor_text(el: Tag, depth: int = 6) -> str:
    parts: list[str] = []
    for i, parent in enumerate(el.parents):
        if i >= depth or parent.name in (None, "body", "html", "[document]"):
            break
        parts.append(" ".join(parent.get("class") or []))
        parts.append(str(parent.get("id") or ""))
    return " ".join(parts)


def _jsonld_images(soup: BeautifulSoup) -> list[str]:
    urls: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" in types:
                image = node.get("image")
                for img in image if isinstance(image, list) else [image]:
                    if isinstance(img, str):
                        urls.append(img)
                    elif isinstance(img, dict) and isinstance(img.get("url"), str):
                        urls.append(img["url"])
            for value in node.values():
                if isinstance(value, (list, dict)):
                    walk(value)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            walk(json.loads(script.string or ""))
        except (ValueError, TypeError):
            continue
    return urls


def _is_photo_url(url: str) -> bool:
    if not url or url.startswith("data:"):
        return False
    return bool(_IMAGE_EXT_RE.search(urlparse(url).path)) and not _JUNK_URL_RE.search(url)


def pick_product_images(html: str, source_url: str, model: str | None = None, limit: int = 10) -> list[str]:
    """Best guess at the product's own photos, most likely first. URLs are
    returned as found on the page (possibly relative); the normalizer
    resolves them against the product URL."""
    soup = BeautifulSoup(html, "lxml")
    keys = _product_keys(source_url, model)
    candidates: dict[str, _Candidate] = {}

    def add(url: str | None, *, score: int = 0, reason: str = "") -> _Candidate | None:
        url = (url or "").strip()
        if not _is_photo_url(url):
            return None
        cand = candidates.get(url)
        if cand is None:
            cand = candidates[url] = _Candidate(url=url, order=len(candidates))
        if reason and reason not in cand.reasons:
            cand.reasons.add(reason)
            cand.score += score
        return cand

    # 1. Declared by the page itself (JSON-LD lives in <script>, read first).
    for meta in soup.select('meta[property="og:image"], meta[property="og:image:url"], meta[name="twitter:image"]'):
        add(meta.get("content"), score=_SCORE_DECLARED, reason="declared")
    for url in _jsonld_images(soup):
        add(url, score=_SCORE_DECLARED, reason="declared")

    for chrome in soup.select(_CHROME_SELECTOR):
        chrome.decompose()

    # 2. Elements in the page body.
    def element_urls(el: Tag) -> list[str]:
        urls: list[str] = []
        attrs = _IMG_URL_ATTRS if el.name in ("img", "source") else _ANY_ELEMENT_URL_ATTRS
        for attr in attrs:
            if el.get(attr):
                urls.append(str(el[attr]))
                break
        for attr in _SRCSET_ATTRS:
            if el.get(attr):
                best = _largest_from_srcset(str(el[attr]))
                if best:
                    urls.append(best)
                break
        urls.extend(m.group(1) for m in _BG_URL_RE.finditer(str(el.get("style") or "")))
        return urls

    for el in soup.find_all(True):
        if el.name in ("script", "style", "meta", "link"):
            continue
        urls = element_urls(el)
        if not urls or (el.name == "img" and _too_small(el)):
            continue
        context = " ".join(el.get("class") or []) + " " + _ancestor_text(el)
        in_gallery = bool(_GALLERY_HINT_RE.search(context))
        unrelated = bool(_UNRELATED_HINT_RE.search(context))
        for url in urls:
            if add(url) is None:
                continue
            if in_gallery:
                add(url, score=_SCORE_GALLERY, reason="gallery")
            if unrelated:
                add(url, score=_SCORE_UNRELATED, reason="unrelated")

    # An image shown in the gallery is the product's even if it is reused in
    # an accessory / related block further down.
    for cand in candidates.values():
        if "gallery" in cand.reasons and "unrelated" in cand.reasons:
            cand.score -= _SCORE_UNRELATED

    # 3. File name / directory names the product.
    for cand in candidates.values():
        directory, _, filename = urlparse(cand.url).path.rpartition("/")
        name = _compact(filename.rsplit(".", 1)[0])
        if any(k in name for k in keys):
            cand.score += _SCORE_NAME_MATCH
        if any(k in _compact(directory) for k in keys):
            cand.score += _SCORE_PATH_MATCH

    ranked = sorted(candidates.values(), key=lambda c: (-c.score, c.order))
    positive = [c.url for c in ranked if c.score > 0]
    if positive:
        return positive[:limit]
    # No signal at all: the cleaned candidates in page order.
    return [c.url for c in sorted(candidates.values(), key=lambda c: c.order) if c.score == 0][:limit]
