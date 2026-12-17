"""Downloads each product's sheet images to a local `Data/` folder.

Google Sheets is this service's only persistence layer (see
`google_sheets.py`); the "image" column holds newline-separated image
URLs per product (`CanonicalProduct.image_urls`). This pulls those URLs
down to disk into `Data/<manufacturer>/` -- one subfolder per brand sheet
tab so two brands can't collide on the same product title -- named per
`core.image_naming.build_image_filename`.

Each product gets at most `max_images_per_product` images (default 3). A
URL that fails is skipped and the next one is tried, so a product still
reaches its quota when the sheet lists spare URLs. Products that end up
with fewer than `min_images_per_product` (default 2) are reported in
`under_min_images` so they can be fixed before the CMS upload.

Only real images are kept: a response whose Content-Type is not
`image/*` (an HTML error page, a redirect to a login page...) counts as
a failure. Files are written to "<name>.part" first and renamed on
success, so an interrupted download never leaves a broken image under
its final name.

Re-running is cheap: a file already on disk under its deterministic name
is left alone rather than re-downloaded (see `skipped_existing`).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import requests

from core.image_naming import build_image_filename
from core.logging import get_logger
from services.google_sheets import GoogleSheetsExporter

logger = get_logger(__name__)

_TIMEOUT_SECONDS = 20.0
_CHUNK_SIZE = 65536

DEFAULT_MAX_IMAGES_PER_PRODUCT = 3
DEFAULT_MIN_IMAGES_PER_PRODUCT = 2

# A brand folder name is one path segment: no separators, no "..".
_UNSAFE_FOLDER_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


@dataclass
class ImageDownloadResult:
    manufacturer: str
    products_with_images: int = 0
    downloaded: int = 0
    skipped_existing: int = 0
    skipped_no_title: int = 0
    failed: list[str] = field(default_factory=list)  # "<url>: <error>"
    # "<Title>: <n> ảnh" for every product left with fewer than the minimum.
    under_min_images: list[str] = field(default_factory=list)


def brand_folder_name(manufacturer: str) -> str:
    """The manufacturer's sheet tab name as a single safe folder segment.
    Raises ValueError for a name that could escape `data_dir`.
    """
    name = manufacturer.strip()
    if not name or name in {".", ".."} or _UNSAFE_FOLDER_RE.search(name):
        raise ValueError(f"Tên hãng không hợp lệ cho thư mục: {manufacturer!r}")
    return name


def _row_image_urls(row: dict[str, str]) -> list[str]:
    raw = row.get("image") or ""
    seen: set[str] = set()
    urls: list[str] = []
    for line in raw.splitlines():
        url = line.strip()
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _download_to(session: requests.Session, url: str, title: str, index: int, dest_dir: Path) -> tuple[str, str | None]:
    """Downloads one image as image number `index` of `title`.
    Returns ("downloaded" | "existing" | "failed", error message or None).
    """
    try:
        response = session.get(url, timeout=_TIMEOUT_SECONDS, stream=True)
        response.raise_for_status()
    except requests.RequestException as exc:
        return "failed", str(exc)

    try:
        content_type = response.headers.get("content-type") or ""
        if not content_type.split(";")[0].strip().lower().startswith("image/"):
            return "failed", f"không phải ảnh (Content-Type: {content_type or 'không rõ'})"

        # Only differs from the provisional name when the URL itself had no
        # recognizable image extension (content-type fills that gap).
        dest_path = dest_dir / build_image_filename(title, index, url, content_type=content_type)
        if dest_path.exists():
            return "existing", None

        part_path = dest_path.with_name(dest_path.name + ".part")
        try:
            size = 0
            with open(part_path, "wb") as f:
                for chunk in response.iter_content(_CHUNK_SIZE):
                    f.write(chunk)
                    size += len(chunk)
            if size == 0:
                part_path.unlink(missing_ok=True)
                return "failed", "file rỗng"
            os.replace(part_path, dest_path)
        except (OSError, requests.RequestException) as exc:
            part_path.unlink(missing_ok=True)
            return "failed", str(exc)
        return "downloaded", None
    finally:
        response.close()


def download_manufacturer_images(
    exporter: GoogleSheetsExporter,
    manufacturer: str,
    data_dir: Path,
    *,
    ca_bundle_path: str | None = None,
    max_images_per_product: int = DEFAULT_MAX_IMAGES_PER_PRODUCT,
    min_images_per_product: int = DEFAULT_MIN_IMAGES_PER_PRODUCT,
) -> ImageDownloadResult:
    """Reads every row of `manufacturer`'s sheet tab and downloads up to
    `max_images_per_product` of its "image" column URLs into
    `data_dir/<manufacturer>/`.

    `ca_bundle_path`: same idea as `CrawlHttpClient`'s param of the same
    name (see `manufacturers/eizo/ca_bundle.py`) -- a manufacturer whose
    image host sends an incomplete TLS chain needs a CA bundle beyond
    certifi's default, or every download fails with
    "SSLCertVerificationError: unable to get local issuer certificate"
    even though the sync adapter's own `CrawlHttpClient` (which already
    gets this fix via the manufacturer's `ManufacturerConfig`) works fine.
    """
    result = ImageDownloadResult(manufacturer=manufacturer)
    dest_dir = data_dir / brand_folder_name(manufacturer)
    dest_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    if ca_bundle_path:
        session.verify = ca_bundle_path
    try:
        for row in exporter.get_rows(manufacturer):
            urls = _row_image_urls(row)
            if not urls:
                continue
            result.products_with_images += 1

            title = (row.get("Title") or row.get("product (item)") or "").strip()
            if not title:
                result.skipped_no_title += min(len(urls), max_images_per_product)
                logger.warning("Skipping %d image(s) with no Title/product (item) to name them from", len(urls))
                continue

            # `index` is the next free image slot of this product; a failed
            # URL does not use up a slot, the next URL gets it instead.
            index = 0
            for url in urls:
                if index >= max_images_per_product:
                    break

                # Guess the filename from the URL alone first, so a file
                # already on disk (the common re-run case) is skipped
                # without spending a request on it at all.
                if (dest_dir / build_image_filename(title, index, url)).exists():
                    result.skipped_existing += 1
                    index += 1
                    continue

                status, error = _download_to(session, url, title, index, dest_dir)
                if status == "failed":
                    result.failed.append(f"{url}: {error}")
                    continue
                if status == "existing":
                    result.skipped_existing += 1
                else:
                    result.downloaded += 1
                index += 1

            if index < min_images_per_product:
                result.under_min_images.append(f"{title}: {index} ảnh")
    finally:
        session.close()

    return result
