"""Tests zonder netwerk: wat een Vuzimo-partnerpagina betekent voor 'beschikbaar'.

    python -m pytest -q test_feed.py
"""
import vitalized_common as vc

# de verborgen 'houd mij op de hoogte'-tekst staat op elke pagina (ook op leverbare)
MELDING = ("data-notification-form-options='{\"snippets\": {\"successMessage\": "
           "\"Done. You will be notified when the product is in stock again!\"}}'")
UITVERKOCHT = (MELDING + '<div class="out-of-stock-container col-lg-12"> Out of stock </div>'
               '<script type="application/ld+json">{"offers": {"availability": "https:\\/\\/schema.org\\/SoldOut"}}</script>')
LEVERBAAR = (MELDING + '<span>24 in stock</span>'
             '<script type="application/ld+json">{"offers": {"availability": "https://schema.org/InStock"}}</script>')


def test_uitverkocht_is_niet_beschikbaar_ondanks_de_meldingstekst():
    assert vc.parse_stock_shipping(UITVERKOCHT)["available"] is False      # Enhanced Zinc Lozenges, 05-10


def test_leverbaar_blijft_beschikbaar():
    s = vc.parse_stock_shipping(LEVERBAAR)
    assert s["available"] is True and s["stock"] == 24


def test_zonder_ld_alleen_een_getal_telt():
    assert vc.parse_stock_shipping(MELDING + "<span>3 in stock</span>")["available"] is True
    assert vc.parse_stock_shipping(MELDING)["available"] is False
    assert vc.parse_stock_shipping(MELDING + '<span>3 in stock</span><div class="out-of-stock-container">')["available"] is False


# ---- lege sitemap bij de partnersite (sinds 09-12-2026)
class _Pagina:
    def __init__(self, tekst):
        self.text, self.content = tekst, tekst.encode()


def _sitemap(monkeypatch, tmp_path, adressen, producten):
    pad = tmp_path / "adressen.txt"
    pad.write_text("\n".join(adressen) + "\n", encoding="utf-8")
    monkeypatch.setattr(vc, "ADRESSEN", str(pad))
    monkeypatch.setitem(vc._noodlijst, "aan", False)
    monkeypatch.setattr(vc.time, "sleep", lambda s: None)
    index = "<sitemapindex></sitemapindex>" if producten is None else "<loc>https://x/s-com-1.xml</loc>"
    sub = "".join(f"<loc>{vc.PARTNER_BASE}/{s}</loc>" for s in producten or [])
    monkeypatch.setattr(vc, "fetch", lambda s, url, **k: _Pagina(index if url.endswith("/sitemap.xml") else sub))
    return pad


def test_lege_sitemap_gebruikt_de_bekende_adressen(monkeypatch, tmp_path, capsys):
    _sitemap(monkeypatch, tmp_path, ["a", "b", "c"], None)
    assert vc.iter_product_slugs() == ["a", "b", "c"] and vc._noodlijst["aan"]
    assert "::warning::" in capsys.readouterr().out


def test_goede_sitemap_blijft_de_baas(monkeypatch, tmp_path):
    _sitemap(monkeypatch, tmp_path, ["a", "b", "weg"], ["a", "b", "nieuw"])
    assert vc.iter_product_slugs() == ["a", "b", "nieuw"] and not vc._noodlijst["aan"]


def test_strengere_rem_op_de_noodlijst(monkeypatch, tmp_path):
    import pytest
    feed = tmp_path / "f.xml"
    feed.write_text("<product>" * 100, encoding="utf-8")
    monkeypatch.setitem(vc._noodlijst, "aan", False)
    vc.controleer_omvang(80, str(feed))
    monkeypatch.setitem(vc._noodlijst, "aan", True)
    vc.controleer_omvang(95, str(feed))
    with pytest.raises(SystemExit):
        vc.controleer_omvang(80, str(feed))


def test_adressen_groeien_alleen_aan(monkeypatch, tmp_path):
    pad = _sitemap(monkeypatch, tmp_path, ["a", "b"], None)
    vc.onthoud_adressen([{"slug": "c"}])
    assert pad.read_text(encoding="utf-8").split() == ["a", "b", "c"]
