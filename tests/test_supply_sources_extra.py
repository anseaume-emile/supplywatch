import httpx
import pytest
import respx

from supplywatch import config, jobs
from supplywatch.db import Offer, Part
from supplywatch.sources.lcsc import LCSC
from supplywatch.sources.nxp_store import NXPStore
from supplywatch.sources.oemsecrets import OEMSecrets
from supplywatch.sources.st_store import STStore
from supplywatch.sources.ti_store import TIStore
from supplywatch.sources.tme import TME


def lcsc_product(model="LM358DR", brand="TI", code="C5423"):
    return {
        "productCode": code,
        "productModel": model,
        "brandNameEn": brand,
        "productIntroEn": "Dual operational amplifier",
        "productNameEn": "Dual Operational Amplifiers",
        "productCycle": "normal",
        "isRohsCert": True,
        "isEnvironment": True,
        "eccn": "EAR99",
        "pdfUrl": "https://datasheet.example/part.pdf",
        "minBuyNumber": 5,
        "productArrange": "Tape & Reel (TR)",
        "stockNumber": 139430,
        "stockSz": 139430,
        "stockJs": 0,
        "wmStockHk": 0,
        "url": f"https://www.lcsc.com/product-detail/{code}.html",
        "productPriceList": [
            {"ladder": 5, "productPrice": "0.0751", "currencyPrice": 0.0751, "currencySymbol": "$"},
            {"ladder": 50, "productPrice": "0.0601", "currencyPrice": 0.0601, "currencySymbol": "$"},
        ],
    }


def test_lcsc_lookup_prefers_the_bom_manufacturer(env, monkeypatch):
    monkeypatch.setenv("LCSC_SCRAPE_ENABLED", "true")
    config.reload()
    clone = lcsc_product(brand="XBLW", code="C999")
    ti = lcsc_product(brand="TI", code="C5423")

    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://wmsc.lcsc.com/ftps/wm/search/v3/global").mock(
            return_value=httpx.Response(200, json={"code": 200, "result": {"exactMatchResult": [clone, ti]}})
        )
        info = LCSC(sleep=lambda _: None).lookup("LM358DR", "Texas Instruments")

    assert info is not None
    assert info["manufacturer"] == "TI"
    offer = info["offers"][0]
    assert offer["seller"] == "LCSC" and offer["sku"] == "C5423"
    assert offer["stock"] == 139430 and offer["moq"] == 5
    assert offer["authorized"] is None
    assert offer["prices"][0] == {"qty": 5, "price": 0.0751, "currency": "USD"}
    assert offer["warehouse"] == "Shenzhen (139,430)"
    assert info["rohs"] == "RoHS compliant" and info["eccn"] == "EAR99"


def test_lcsc_does_not_use_a_different_manufacturer(env, monkeypatch):
    monkeypatch.setenv("LCSC_SCRAPE_ENABLED", "true")
    config.reload()
    clone = lcsc_product(brand="XBLW", code="C999")

    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://wmsc.lcsc.com/ftps/wm/search/v3/global").mock(
            return_value=httpx.Response(200, json={"code": 200, "result": {"exactMatchResult": [clone]}})
        )
        assert LCSC(sleep=lambda _: None).lookup("LM358DR", "Texas Instruments") is None


def test_lcsc_refusal_is_an_error(env, monkeypatch):
    monkeypatch.setenv("LCSC_SCRAPE_ENABLED", "true")
    config.reload()
    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://wmsc.lcsc.com/ftps/wm/search/v3/global").mock(return_value=httpx.Response(429))
        with pytest.raises(RuntimeError, match="rate-limited"):
            LCSC(sleep=lambda _: None).lookup("LM358DR")


def test_tme_lookup(env, monkeypatch):
    monkeypatch.setenv("TME_API_TOKEN", "token")
    monkeypatch.setenv("TME_API_SECRET", "secret")
    config.reload()
    search_response = {
        "data": {
            "products": {
                "elements": [
                    {
                        "symbol": "LM358DR",
                        "manufacturer_symbols": ["LM358DR"],
                        "manufacturer": {"name": "TEXAS INSTRUMENTS"},
                        "description": "Dual operational amplifier",
                        "product_status": ["AVAILABLE_WHILE_STOCKS_LAST"],
                    }
                ]
            }
        }
    }
    data_response = {
        "data": {
            "elements": [
                {
                    "symbol": "LM358DR",
                    "stock_quantity": 1234,
                    "prices": {
                        "currency": "CHF",
                        "type": "NET",
                        "elements": [{"amount": 1, "price": 0.12}, {"amount": 10, "price": 0.09}],
                    },
                }
            ]
        }
    }

    with respx.mock(assert_all_mocked=True) as router:
        auth = router.post("https://api.tme.eu/auth/token").mock(
            return_value=httpx.Response(200, json={"access_token": "bearer", "expires_in": 600})
        )
        router.get(url__startswith="https://api.tme.eu/products/search").mock(
            return_value=httpx.Response(200, json=search_response)
        )
        router.get(url__startswith="https://api.tme.eu/products/data").mock(
            return_value=httpx.Response(200, json=data_response)
        )
        info = TME(sleep=lambda _: None).lookup("LM358DR", "Texas Instruments")

    assert auth.called
    assert info is not None
    assert info["lifecycle"] == "EOL" and info["manufacturer"] == "TEXAS INSTRUMENTS"
    offer = info["offers"][0]
    assert offer["seller"] == "TME" and offer["stock"] == 1234
    assert offer["authorized"] is True
    assert offer["prices"] == [
        {"qty": 1, "price": 0.12, "currency": "CHF"},
        {"qty": 10, "price": 0.09, "currency": "CHF"},
    ]
    assert "/details/LM358DR/" in offer["url"]


def test_only_authorised_stock_counts_in_total_stock():
    part = Part(key="x", mpn="X", manufacturer="M")
    part.offers = [
        Offer(source="lcsc", seller="LCSC", authorized=None, stock=1000),
        Offer(source="nexar", seller="Broker", authorized=False, stock=500),
        Offer(source="digikey", seller="DigiKey", authorized=True, stock=7),
    ]

    jobs._aggregate(part, {}, None)

    assert part.total_stock == 7


def oem_row(seller="Future Electronics", stock=1250, part="LM358DR", manufacturer="Texas Instruments"):
    return {
        "manufacturer": manufacturer,
        "part_number": part,
        "description": "Dual operational amplifier",
        "quantity_in_stock": str(stock),
        "distributor": {
            "distributor_common_name": seller,
            "distributor_name": seller,
            "distributor_country": "United States",
        },
        "distributor_authorisation_status": "authorised",
        "sku": seller.split()[0].upper() + "-SKU",
        "moq": 1,
        "packaging": "Cut Tape",
        "lead_time": 2,
        "buy_now_url": "https://example.com/buy",
        "datasheet_url": "https://example.com/datasheet.pdf",
        "life_cycle": "active",
        "compliance": {"rohs": True},
        "source_currency": "USD",
        "prices": {
            "CHF": [{"unit_break": 1, "unit_price": 0.52}, {"unit_break": 10, "unit_price": 0.41}],
            "USD": [{"unit_break": 1, "unit_price": 0.55}],
        },
    }


def test_oemsecrets_lookup_returns_multiple_distributors(env, monkeypatch):
    monkeypatch.setenv("OEMSECRETS_API_KEY", "key")
    config.reload()
    rows = [
        oem_row("Future Electronics", 1250),
        oem_row("Verical", 300),
        oem_row("WrongBrand", 9999, manufacturer="ON Semiconductor"),
        oem_row("Variant", 9999, part="LM358DR2G"),
    ]

    with respx.mock(assert_all_mocked=True) as router:
        router.get("https://oemsecretsapi.com/partsearch").mock(
            return_value=httpx.Response(200, json={"status": "ok", "stock": rows})
        )
        info = OEMSecrets(sleep=lambda _: None).lookup("LM358DR", "Texas Instruments")

    assert info is not None
    assert info["manufacturer"] == "Texas Instruments"
    assert info["lead_days"] == 14 and info["lifecycle"] == "Active"
    assert info["rohs"] == "RoHS compliant" and info["datasheet"].endswith("datasheet.pdf")
    assert [o["seller"] for o in info["offers"]] == ["Future Electronics", "Verical"]
    offer = info["offers"][0]
    assert offer["authorized"] is True and offer["stock"] == 1250
    assert offer["seller_country"] == "United States"
    assert offer["lead_days"] == 14 and offer["moq"] == 1
    assert offer["prices"] == [
        {"qty": 1, "price": 0.52, "currency": "CHF"},
        {"qty": 10, "price": 0.41, "currency": "CHF"},
    ]


def test_oemsecrets_401_is_an_error(env, monkeypatch):
    monkeypatch.setenv("OEMSECRETS_API_KEY", "key")
    config.reload()
    with respx.mock(assert_all_mocked=True) as router:
        router.get("https://oemsecretsapi.com/partsearch").mock(return_value=httpx.Response(401))
        with pytest.raises(RuntimeError, match="quota"):
            OEMSecrets(sleep=lambda _: None).lookup("LM358DR")


def test_oemsecrets_is_deduped_against_direct_and_other_aggregators():
    part = Part(key="x", mpn="X", manufacturer="M")
    part.offers = [
        Offer(source="tme", seller="TME", authorized=True),
        Offer(source="oemsecrets", seller="TME", authorized=True),
        Offer(source="trustedparts", seller="Future Electronics", authorized=True),
        Offer(source="nexar", seller="Future Electronics", authorized=True),
        Offer(source="oemsecrets", seller="Future Electronics", authorized=True),
        Offer(source="oemsecrets", seller="Verical", authorized=True),
    ]

    jobs._dedupe(part)

    assert [(o.source, o.seller) for o in part.offers] == [
        ("tme", "TME"),
        ("trustedparts", "Future Electronics"),
        ("oemsecrets", "Verical"),
    ]


def ti_html(availability="InStock"):
    return f"""
    <html><head>
    <script type="application/ld+json">
    {{
      "@type":"Product", "name":"LM358DR", "brand":"Texas Instruments", "mpn":"LM358DR",
      "sku":"LM358DR", "description":"Dual operational amplifier",
      "offers":{{"@type":"Offer","priceCurrency":"USD","price":"0.088","availability":"https://schema.org/{availability}"}}
    }}
    </script>
    </head><body>
    <ti-product-status status="1"><a>ACTIVE</a></ti-product-status>
    <a href="https://www.ti.com/document-viewer/LM358/datasheet">Datasheet</a>
    <div class="ti_ocb-pricing-table"><table>
      <tr><td><span class="js-range" data-value="1"></span></td><td><span class="js-price-item" data-value="0.088"></span></td></tr>
      <tr><td><span class="js-range" data-value="100"></span></td><td><span class="js-price-item" data-value="0.051"></span></td></tr>
    </table></div>
    </body></html>
    """


def ti_response(html, url="https://www.ti.com/product/LM358/part-details/LM358DR", status=200):
    return httpx.Response(status, text=html, request=httpx.Request("GET", url))


def test_ti_store_lookup_parses_public_product_page(env, monkeypatch):
    monkeypatch.setenv("TI_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    ti = TIStore(sleep=lambda _: None)
    monkeypatch.setattr(ti, "_get", lambda mpn: ti_response(ti_html("InStock")))

    info = ti.lookup("LM358DR", "Texas Instruments")

    assert info is not None
    assert info["manufacturer"] == "Texas Instruments"
    assert info["lifecycle"] == "ACTIVE" and info["datasheet"].endswith("LM358/datasheet")
    offer = info["offers"][0]
    assert offer["authorized"] is True and offer["seller"] == "Texas Instruments"
    assert offer["stock"] is None and "requires a myTI login" in offer["stock_note"]
    assert offer["prices"] == [
        {"qty": 1, "price": 0.088, "currency": "USD"},
        {"qty": 100, "price": 0.051, "currency": "USD"},
    ]


def test_ti_store_marks_out_of_stock_and_skips_other_manufacturers(env, monkeypatch):
    monkeypatch.setenv("TI_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    ti = TIStore(sleep=lambda _: None)
    monkeypatch.setattr(ti, "_get", lambda mpn: ti_response(ti_html("OutOfStock")))

    assert ti.lookup("LM358DR", "Texas Instruments")["offers"][0]["stock"] == 0
    monkeypatch.setattr(ti, "_get", lambda mpn: pytest.fail("must not request other manufacturers"))
    assert ti.lookup("LM358DR", "Murata") is None


def test_ti_store_refusal_is_an_error(env, monkeypatch):
    monkeypatch.setenv("TI_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    ti = TIStore(sleep=lambda _: None)
    monkeypatch.setattr(ti, "_get", lambda mpn: ti_response("", status=403))
    with pytest.raises(RuntimeError, match="rate-limited|refused"):
        ti.lookup("LM358DR", "Texas Instruments")


def test_ti_missing_store_page_keeps_known_manufacturer_source(env, monkeypatch):
    ti = TIStore(sleep=lambda _: None)
    monkeypatch.setattr(ti, "_get", lambda mpn: ti_response("", status=404))

    offer = ti.lookup("BQ24315DSGR", "Texas Instruments")["offers"][0]
    assert offer["seller"] == "Texas Instruments" and offer["authorized"] is True
    assert offer["stock"] is None and offer["prices"] == []
    assert "Availability unknown" in offer["stock_note"]
    assert "log in to myTI" in offer["stock_note"]
    assert "BQ24315DSGR" in offer["url"]
    assert ti.lookup("UNKNOWN", "") is None

    # A source without verified availability must not hide useful aggregator data.
    part = Part(key="BQ24315DSGR", mpn="BQ24315DSGR")
    part.offers = [Offer(**offer), Offer(source="trustedparts", seller="Texas Instruments", authorized=True, stock=0)]
    jobs._dedupe(part)
    assert len(part.offers) == 2
    assert any(o.source == "trustedparts" and o.stock == 0 for o in part.offers)


def st_html(availability="InStock"):
    return f"""
    <html><head>
    <script type="application/ld+json">
    {{
      "@type":"Product", "name":"BAT54KFILM", "mpn":"BAT54KFILM", "sku":"BAT54KFILM",
      "brand":{{"@type":"Brand","name":"STMicroelectronics"}}, "description":"Small Signal Schottky Diode",
      "offers":[{{"@type":"Offer","priceCurrency":"USD","price":0.35,"availability":"https://schema.org/{availability}",
      "url":"https://estore.st.com/en/bat54kfilm-cpn.html","sku":"BAT54KFILM"}}]
    }}
    </script>
    </head><body>
    <div class="stock available" title="Availability"><span><strong>In stock</strong></span></div>
    <a href="https://www.st.com/resource/en/datasheet/bat54.pdf">Datasheet</a>
    <script>
    var tierPrices = [
      {{"price":"0.350000","price_qty":"1.0000","website_price":"0.350000"}},
      {{"price":"0.249000","price_qty":"10.0000","website_price":"0.249000"}},
      {{"price":"0.157000","price_qty":"100.0000","website_price":"0.157000"}}
    ];
    </script>
    </body></html>
    """


def st_response(html, url="https://estore.st.com/en/bat54kfilm-cpn.html", status=200):
    return httpx.Response(status, text=html, request=httpx.Request("GET", url))


def test_st_store_lookup_parses_public_product_page(env, monkeypatch):
    monkeypatch.setenv("ST_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    st = STStore(sleep=lambda _: None)
    monkeypatch.setattr(st, "_get", lambda mpn: st_response(st_html("InStock")))

    info = st.lookup("BAT54KFILM", "STMicroelectronics")

    assert info is not None
    assert info["manufacturer"] == "STMicroelectronics"
    assert info["datasheet"].endswith("bat54.pdf")
    offer = info["offers"][0]
    assert offer["authorized"] is True and offer["seller"] == "STMicroelectronics"
    assert offer["stock"] is None and "not shown" in offer["stock_note"]
    assert offer["prices"] == [
        {"qty": 1, "price": 0.35, "currency": "USD"},
        {"qty": 10, "price": 0.249, "currency": "USD"},
        {"qty": 100, "price": 0.157, "currency": "USD"},
    ]


def test_st_store_out_of_stock_and_manufacturer_filter(env, monkeypatch):
    monkeypatch.setenv("ST_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    st = STStore(sleep=lambda _: None)
    monkeypatch.setattr(st, "_get", lambda mpn: st_response(st_html("OutOfStock")))

    assert st.lookup("BAT54KFILM", "STMicroelectronics")["offers"][0]["stock"] == 0
    monkeypatch.setattr(st, "_get", lambda mpn: pytest.fail("must not request other manufacturers"))
    assert st.lookup("BAT54KFILM", "Texas Instruments") is None


def test_st_store_404_is_no_result_and_refusal_is_an_error(env, monkeypatch):
    monkeypatch.setenv("ST_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    st = STStore(sleep=lambda _: None)
    monkeypatch.setattr(st, "_get", lambda mpn: st_response("", status=404))
    assert st.lookup("NO-SUCH-PART", "STMicroelectronics") is None
    monkeypatch.setattr(st, "_get", lambda mpn: st_response("", status=429))
    with pytest.raises(RuntimeError, match="rate-limited|refused"):
        st.lookup("BAT54KFILM", "STMicroelectronics")


def test_oemsecrets_404_is_no_result(env, monkeypatch):
    monkeypatch.setenv("OEMSECRETS_API_KEY", "key")
    config.reload()
    with respx.mock(assert_all_mocked=True) as router:
        router.get("https://oemsecretsapi.com/partsearch").mock(return_value=httpx.Response(404))
        assert OEMSecrets(sleep=lambda _: None).lookup("NO-SUCH-PART") is None


def nxp_html(sku="PCA9546ABS,118", availability="InStock"):
    return f"""
    <script type="application/ld+json">{{"@context":"https://schema.org","@graph":[
      {{"@type":"Product","name":"Four-Channel I2C-Bus Switch","description":"I2C switch","mpn":"PCA9546A",
        "offers":[{{"@type":"Offer","priceCurrency":"USD","price":"1.34","sku":"{sku}","availability":"https://schema.org/{availability}","url":"https://www.nxp.com/part/PCA9546ABS"}}],
        "hasPart":{{"@type":"CollectionPage","itemListElement":[{{"item":{{"@type":"DigitalDocument","name":"PCA9546A Data Sheet","url":"https://www.nxp.com/docs/en/data-sheet/PCA9546A.pdf"}}}}]}}
      }}]}}</script>
    """


def nxp_response(html, status=200):
    return httpx.Response(status, text=html, request=httpx.Request("GET", "https://www.nxp.com/products/:PCA9546ABS"))


def test_nxp_store_lookup_parses_jsonld_offer(env, monkeypatch):
    monkeypatch.setenv("NXP_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    nxp = NXPStore(sleep=lambda _: None)
    monkeypatch.setattr(nxp, "_get", lambda mpn: nxp_response(nxp_html()))

    info = nxp.lookup("PCA9546ABS,118", "NXP Semiconductors")

    assert info is not None
    assert info["datasheet"].endswith("PCA9546A.pdf")
    offer = info["offers"][0]
    assert offer["seller"] == "NXP Semiconductors" and offer["authorized"] is True
    assert offer["stock"] is None and "not shown" in offer["stock_note"]
    assert offer["prices"] == [{"qty": 1, "price": 1.34, "currency": "USD"}]


def test_nxp_store_backorder_no_result_and_manufacturer_filter(env, monkeypatch):
    monkeypatch.setenv("NXP_STORE_SCRAPE_ENABLED", "true")
    config.reload()
    nxp = NXPStore(sleep=lambda _: None)
    monkeypatch.setattr(nxp, "_get", lambda mpn: nxp_response(nxp_html(availability="BackOrder")))
    assert nxp.lookup("PCA9546ABS,118", "NXP Semiconductors")["offers"][0]["stock"] == 0
    monkeypatch.setattr(nxp, "_get", lambda mpn: nxp_response("", status=404))
    assert nxp.lookup("NO-SUCH-PART", "NXP Semiconductors") is None
    monkeypatch.setattr(nxp, "_get", lambda mpn: pytest.fail("must not request other manufacturers"))
    assert nxp.lookup("PCA9546ABS,118", "Texas Instruments") is None
