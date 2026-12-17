"""Tests for the generic AI-assisted adapter: URL discovery heuristics
(sitemap parsing, sitemap-index following, noise filtering, homepage-link
fallback) and page parsing. The Ollama call itself is monkeypatched --
these tests never touch a real LLM or network beyond the mocked HTTP
responses.
"""
from __future__ import annotations

import responses

from manufacturers.base import ManufacturerConfig
from manufacturers.generic_ai.adapter import GenericAIAdapter
from services.http_client import CrawlHttpClient


def make_adapter() -> GenericAIAdapter:
    config = ManufacturerConfig(
        key="acme", display_name="Acme Corp", base_url="https://example.com", request_delay_seconds=0
    )
    http = CrawlHttpClient(user_agent="test", request_delay_seconds=0)
    return GenericAIAdapter(config, http)


@responses.activate
def test_discover_via_sitemap_filters_noise_paths():
    sitemap = """<?xml version="1.0"?>
    <urlset>
      <url><loc>https://example.com/products/widget-a.html</loc></url>
      <url><loc>https://example.com/products/widget-b.html</loc></url>
      <url><loc>https://example.com/news/some-article.html</loc></url>
      <url><loc>https://example.com/about/</loc></url>
      <url><loc>https://example.com/</loc></url>
    </urlset>"""
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", body=sitemap, status=200, content_type="application/xml"
    )

    adapter = make_adapter()
    urls = list(adapter.discover_product_urls())

    assert urls == ["https://example.com/products/widget-a.html", "https://example.com/products/widget-b.html"]


@responses.activate
def test_discover_follows_sitemap_index_one_level():
    index = """<?xml version="1.0"?>
    <sitemapindex>
      <sitemap><loc>https://example.com/sitemap-products.xml</loc></sitemap>
    </sitemapindex>"""
    sub = """<?xml version="1.0"?>
    <urlset><url><loc>https://example.com/products/widget-c.html</loc></url></urlset>"""
    responses.add(responses.GET, "https://example.com/sitemap.xml", body=index, status=200, content_type="application/xml")
    responses.add(responses.GET, "https://example.com/sitemap-products.xml", body=sub, status=200, content_type="application/xml")

    adapter = make_adapter()
    urls = list(adapter.discover_product_urls())

    assert urls == ["https://example.com/products/widget-c.html"]


@responses.activate
def test_discover_falls_back_to_homepage_links_when_no_sitemap():
    responses.add(responses.GET, "https://example.com/sitemap.xml", status=404)
    responses.add(responses.GET, "https://example.com/sitemap_index.xml", status=404)
    responses.add(
        responses.GET,
        "https://example.com",
        body=(
            '<html><body>'
            '<a href="/products/widget-d.html">Widget D</a>'
            '<a href="/contact/">Contact</a>'
            '<a href="https://otherdomain.com/products/x.html">Off-domain</a>'
            "</body></html>"
        ),
        status=200,
    )

    adapter = make_adapter()
    urls = list(adapter.discover_product_urls())

    assert urls == ["https://example.com/products/widget-d.html"]


@responses.activate
def test_discover_respects_max_products_cap():
    sitemap = """<?xml version="1.0"?>
    <urlset>
      <url><loc>https://example.com/products/a.html</loc></url>
      <url><loc>https://example.com/products/b.html</loc></url>
      <url><loc>https://example.com/products/c.html</loc></url>
    </urlset>"""
    responses.add(responses.GET, "https://example.com/sitemap.xml", body=sitemap, status=200, content_type="application/xml")

    config = ManufacturerConfig(
        key="acme", display_name="Acme", base_url="https://example.com", request_delay_seconds=0, max_products=2
    )
    adapter = GenericAIAdapter(config, CrawlHttpClient(user_agent="test", request_delay_seconds=0))

    urls = list(adapter.discover_product_urls())

    assert len(urls) == 2


def test_parse_uses_ollama_extraction_and_collects_images(monkeypatch):
    adapter = make_adapter()
    monkeypatch.setattr(
        adapter._ollama,
        "extract_product",
        lambda url, page_text: {
            "name": "Widget A",
            "model": "WA-1",
            "category": "Widgets",
            "description": "A fine widget.",
            "features": ["Durable"],
            "specifications": {"Color": "Red"},
        },
    )

    html = '<html><body><img src="/a.png"><img src="/b.png"><script>ignored</script></body></html>'
    product = adapter.parse(html, "https://example.com/products/widget-a.html")

    assert product.name == "Widget A"
    assert product.model == "WA-1"
    assert product.specifications == {"Color": "Red"}
    assert product.image_urls == ["/a.png", "/b.png"]
    assert product.raw == {"ai_extracted": True}


def test_parse_raises_when_ai_finds_no_product(monkeypatch):
    adapter = make_adapter()
    monkeypatch.setattr(adapter._ollama, "extract_product", lambda url, page_text: {"name": None})

    try:
        adapter.parse("<html></html>", "https://example.com/news/article.html")
        assert False, "expected ValueError"
    except ValueError:
        pass


def _listing(*hrefs: str) -> str:
    links = "".join(f'<a href="{h}">{h}</a>' for h in hrefs)
    return f"<html><body><nav><a href='/about/'>About</a></nav><main>{links}</main></body></html>"


def _no_sitemap() -> None:
    responses.add(responses.GET, "https://example.com/sitemap.xml", status=404)
    responses.add(responses.GET, "https://example.com/sitemap_index.xml", status=404)


@responses.activate
def test_discover_has_no_product_cap_by_default():
    locs = "".join(f"<url><loc>https://example.com/products/p{i}.html</loc></url>" for i in range(250))
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", body=f"<urlset>{locs}</urlset>", status=200,
        content_type="application/xml",
    )

    urls = list(make_adapter().discover_product_urls())

    assert len(urls) == 250


@responses.activate
def test_discover_follows_nested_sitemap_indexes():
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", status=200, content_type="application/xml",
        body="<sitemapindex><sitemap><loc>https://example.com/sm-a.xml</loc></sitemap></sitemapindex>",
    )
    responses.add(
        responses.GET, "https://example.com/sm-a.xml", status=200, content_type="application/xml",
        body="<sitemapindex><sitemap><loc>https://example.com/sm-b.xml</loc></sitemap></sitemapindex>",
    )
    responses.add(
        responses.GET, "https://example.com/sm-b.xml", status=200, content_type="application/xml",
        body="<urlset><url><loc>https://example.com/products/deep.html</loc></url></urlset>",
    )

    assert list(make_adapter().discover_product_urls()) == ["https://example.com/products/deep.html"]


@responses.activate
def test_discover_walks_homepage_categories_and_pagination_when_no_sitemap():
    _no_sitemap()
    responses.add(responses.GET, "https://example.com", body=_listing("/cameras/"), status=200)
    responses.add(
        responses.GET, "https://example.com/cameras/", status=200,
        body=_listing(*(f"/item/cam-{i}.html" for i in range(5)), "/cameras/?page=2"),
    )
    responses.add(
        responses.GET, "https://example.com/cameras/?page=2", status=200, body=_listing("/item/cam-9.html"),
    )

    urls = list(make_adapter().discover_product_urls())

    # The category and its pagination are listings, not products; the
    # product pages themselves are never fetched during discovery.
    assert urls == [f"https://example.com/item/cam-{i}.html" for i in (0, 1, 2, 3, 4, 9)]


@responses.activate
def test_discover_limits_to_requested_categories():
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", status=200, content_type="application/xml",
        body=(
            "<urlset>"
            "<url><loc>https://example.com/cameras/cam-a.html</loc></url>"
            "<url><loc>https://example.com/speakers/spk-a.html</loc></url>"
            "</urlset>"
        ),
    )
    responses.add(
        responses.GET, "https://example.com/cameras/", status=200,
        body=_listing("/item/cam-b.html", "/cameras/ptz/"),
    )
    responses.add(
        responses.GET, "https://example.com/cameras/ptz/", status=200,
        body=_listing(*(f"/item/ptz-{i}.html" for i in range(5))),
    )
    config = ManufacturerConfig(
        key="acme", display_name="Acme", base_url="https://example.com", request_delay_seconds=0,
        category_paths=("/cameras/",),
    )
    adapter = GenericAIAdapter(config, CrawlHttpClient(user_agent="test", request_delay_seconds=0))

    urls = list(adapter.discover_product_urls())

    assert "https://example.com/speakers/spk-a.html" not in urls
    assert "https://example.com/cameras/ptz/" not in urls  # subcategory = listing
    assert urls == [
        "https://example.com/cameras/cam-a.html",
        "https://example.com/item/cam-b.html",
        *(f"https://example.com/item/ptz-{i}.html" for i in range(5)),
    ]


@responses.activate
def test_discover_shopify_style_index_keeps_only_product_pages():
    ns = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"'
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", status=200, content_type="application/xml",
        body=(
            f"<sitemapindex {ns}>"
            "<sitemap><loc>https://example.com/sitemap_agentic_discovery.xml</loc></sitemap>"
            "<sitemap><loc>https://example.com/sitemap_products_1.xml?from=1&amp;to=9</loc></sitemap>"
            "<sitemap><loc>https://example.com/sitemap_pages_1.xml?from=1&amp;to=9</loc></sitemap>"
            "<sitemap><loc>https://example.com/fr/sitemap_products_1.xml?from=1&amp;to=9</loc></sitemap>"
            "</sitemapindex>"
        ),
    )
    responses.add(
        responses.GET, "https://example.com/sitemap_products_1.xml?from=1&to=9", status=200,
        content_type="application/xml",
        body=(
            f"<urlset {ns}>"
            "<url><loc>https://example.com/</loc></url>"
            "<url><loc>https://example.com/products/rc08</loc>"
            "<image:image><image:loc>https://cdn.example.com/rc08.jpg</image:loc></image:image></url>"
            "</urlset>"
        ),
    )

    # Only the English product sitemap is fetched (responses would raise on
    # the others), and the <image:loc> is not mistaken for a page.
    assert list(make_adapter().discover_product_urls()) == ["https://example.com/products/rc08"]


@responses.activate
def test_discover_small_category_keeps_its_products():
    # A category with fewer than _MIN_LISTING_LINKS items (Magewell's
    # "Capture Software & Tools" lists 4) must still yield its products.
    _no_sitemap()
    responses.add(responses.GET, "https://example.com", body=_listing("/capture-software-tools"), status=200)
    responses.add(
        responses.GET, "https://example.com/capture-software-tools", status=200,
        body=_listing("/capture-express", "/bridge-for-ndi", "/usb-capture-utility", "/plugin-for-premiere"),
    )

    urls = list(make_adapter().discover_product_urls())

    for slug in ("capture-express", "bridge-for-ndi", "usb-capture-utility", "plugin-for-premiere"):
        assert f"https://example.com/{slug}" in urls


def test_url_filter_rejects_tag_lang_and_tokenized_noise_directories():
    accept = GenericAIAdapter._looks_like_product_url
    assert accept("https://example.com/products_detail/123.html")
    assert accept("https://example.com/Product/poe-switch-support-kit.html")
    assert not accept("https://example.com/tagdetail/2091765086581112832.html")
    assert not accept("https://example.com/news_detail/55.html")
    assert not accept("https://example.com/Solution_dt/7.html")
    assert not accept("https://example.com/lang/fr/products_detail/123.html")
    assert not accept("https://example.com/Download/datasheet.html")
    assert not accept("https://example.com/kb/detail/000020019/usb-capture")
    assert not accept("https://example.com/api-docs/director-api/")
    assert not accept("https://example.com/tech-specs/pro-convert-hdmi-4k-plus")
    assert not accept("https://example.com/developer/24/detail")
    assert accept("https://example.com/capture-software-tools")


@responses.activate
def test_discover_prefers_product_directories_in_mixed_sitemap():
    sitemap = """<?xml version="1.0"?>
    <urlset>
      <url><loc>https://example.com/products_detail/1.html</loc></url>
      <url><loc>https://example.com/products_detail/2.html</loc></url>
      <url><loc>https://example.com/Product/3.html</loc></url>
      <url><loc>https://example.com/what-is-a-poe-switch/</loc></url>
      <url><loc>https://example.com/tagdetail/99.html</loc></url>
    </urlset>"""
    responses.add(
        responses.GET, "https://example.com/sitemap.xml", body=sitemap, status=200, content_type="application/xml"
    )

    urls = list(make_adapter().discover_product_urls())

    assert urls == [
        "https://example.com/products_detail/1.html",
        "https://example.com/products_detail/2.html",
        "https://example.com/Product/3.html",
    ]


def test_pick_product_images_prefers_lazy_gallery_over_icons_and_badges():
    from manufacturers.generic_ai.images import pick_product_images

    html = """<html><head><meta property="og:title" content="x"></head><body>
      <nav><img src="/static/images/global-nav/Support@2x.png"></nav>
      <div class="ov_certified"><img src="/static/images/certified/zoom-certified.png"></div>
      <div class="swiper-container"><div class="swiper-slide">
        <figure class="swiper-lazy" data-background="/p/widget-a/WidgetA_1.png"
                data-thumb="/p/widget-a/thumb/WidgetA_1@1x.png"></figure></div>
        <div class="swiper-slide"><figure class="swiper-lazy" data-background="/p/widget-a/WidgetA_2.png"></figure></div>
      </div>
      <div class="download_icon"><img src="/static/images/Firmware.svg"></div>
      <a class="download_pdf"><img src="/static/images/Download_pdf.png"></a>
      <img src="/static/images/version_Hover@1x.png" alt="Arrow">
      <div class="accessory_item"><img src="/static/accessory/usb-cable.jpg"></div>
      <img width="1" height="1" src="https://px.ads.example.com/collect.gif">
    </body></html>"""

    urls = pick_product_images(html, "https://example.com/products/widget-a")

    assert urls == ["/p/widget-a/WidgetA_1.png", "/p/widget-a/WidgetA_2.png"]


def test_pick_product_images_uses_og_image_and_srcset_largest():
    from manufacturers.generic_ai.images import pick_product_images

    html = """<html><head><meta property="og:image" content="https://cdn.example.com/rc08-main.jpg"></head><body>
      <div class="product-gallery"><img src="/ph.png" data-src="/img/rc08-front.jpg"
           srcset="/img/rc08-side-400.jpg 400w, /img/rc08-side-1200.jpg 1200w"></div>
      <img src="/img/logo.png">
    </body></html>"""

    urls = pick_product_images(html, "https://example.com/products/rc08")

    assert urls[0] == "https://cdn.example.com/rc08-main.jpg"
    assert set(urls) == {"https://cdn.example.com/rc08-main.jpg", "/img/rc08-front.jpg", "/img/rc08-side-1200.jpg"}
