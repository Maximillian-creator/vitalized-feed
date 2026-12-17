"""
Vitalized — gedeelde scraper-kern
=================================
Twee bronnen, gematcht op product-slug (en EAN als controle):

  1. vitalized.com            (OPENBAAR, Shopware) → verkoopprijs (incl. BTW) +
                               alle productinfo: titel, merk, SKU, EAN, secties,
                               afbeeldingen. Hier enumereren we ook via de sitemap.
  2. partners.vitalized.com   (LOGIN, Shopware)    → inkoopprijs (partner price,
                               excl. BTW) + echte voorraad.

Prijslogica (afgesproken):
  - price = consumentenprijs van vitalized.com, INCL. BTW, 1-op-1 (geen opslag).
  - cost  = partner price van de partnerportal (excl. BTW) → Shopify "kostprijs".
  - Een product zonder partnerpagina/partnerprijs kun je niet inkopen → overslaan.

Login gebruikt jouw partner-inlog uit env vars (in GitHub Actions: Secrets):
  VITALIZED_USER, VITALIZED_PASS
Lokaal achter een SSL-onderscheppende proxy: zet INSECURE_SSL=1.
"""

import os
import re
import gzip
import json
import time
import collections
from html import unescape

import requests

# Vitalized heet sinds 18-08-2026 Vuzimo; de oude domeinen redirecten (301) naar
# de nieuwe. De sitemap gaf daardoor vuzimo-URL's terug die niet meer op de oude
# base matchten -> 0 slugs -> lege feed. Vandaar: nieuwe domeinen als standaard,
# overschrijfbaar via env voor het geval er nog eens verhuisd wordt.
PARTNER_BASE = os.environ.get("PARTNER_BASE", "https://partners.vuzimo.com").rstrip("/")
CONSUMER_BASE = os.environ.get("CONSUMER_BASE", "https://vuzimo.com").rstrip("/")
REQUEST_DELAY = 0.6

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; GoodForYouFeedBot/1.0; +https://goodforyouonline.nl)",
    "Accept-Language": "en;q=0.9,nl;q=0.8",
}

VERIFY_SSL = os.environ.get("INSECURE_SSL") != "1"
if not VERIFY_SSL:
    import urllib3
    urllib3.disable_warnings()

# Accordeon-secties die we (best-effort) van de productpagina plukken
SECTION_HEADINGS = [
    "Health benefits overview",
    "Why this formula works",
    "Backed by science",
    "How to take",
    "Ingredients",
]


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    s.verify = VERIFY_SSL
    return s


def fetch(session, url, retries=3, allow_404=False, verplicht=False):
    """GET met retry. Bij 404 (en allow_404) → None teruggeven zonder herhalen.

    `verplicht=True`: een pagina die na alle pogingen niet komt is een FOUT, geen
    stilzwijgend None. Stock Sync archiveert alles wat niet in de feed staat; een
    stil overgeslagen product verdwijnt dus uit de winkel. Gemeten over juni-aug
    2026: 26 van de 90 gezonde runs lieten SKU's vallen die er de run erna weer
    in stonden — knipperen, geen uitlisting. Een echte 404 blijft None.
    """
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=20)
            if r.status_code == 404 and allow_404:
                return None
            r.raise_for_status()
            return r
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 404 and allow_404:
                return None
            if attempt < retries - 1:
                wait = (attempt + 1) * 20
                print(f"    ⚠️  Fout ({e}) bij {url} — opnieuw in {wait}s...")
                time.sleep(wait)
            else:
                print(f"    ❌ Mislukt na {retries} pogingen: {url} ({e})")
                if verplicht:
                    raise RuntimeError(
                        f"{url} kwam na {retries} pogingen niet binnen ({e}). "
                        "De run stopt: een halve feed wegschrijven laat Stock Sync "
                        "de rest archiveren."
                    )
                return None


def login(session):
    """
    Log in op het partnerportaal (Shopware storefront).
    Flow: GET /account/login (sessie-cookie) → POST username/password.
    Geeft True bij succes. Geen 2FA/CSRF op dit formulier (gecontroleerd).
    """
    user = os.environ.get("VUZIMO_USER") or os.environ.get("VITALIZED_USER")
    pw = os.environ.get("VUZIMO_PASS") or os.environ.get("VITALIZED_PASS")
    if not user or not pw:
        raise SystemExit(
            "❌ Login-secrets ontbreken. Diagnose (waarden worden NIET getoond):\n"
            f"   VITALIZED_USER gezet: {bool(user)} (lengte {len(user or '')})\n"
            f"   VITALIZED_PASS gezet: {bool(pw)} (lengte {len(pw or '')})\n"
            "   Zet beide als Repository-secret onder Settings -> Secrets and "
            "variables -> Actions (tab 'Secrets'). Zie README."
        )

    login_url = f"{PARTNER_BASE}/account/login"
    fetch(session, login_url)  # sessie-cookie ophalen

    resp = session.post(
        login_url,
        data={
            "username": user,
            "password": pw,
            "redirectTo": "frontend.account.home.page",
        },
        timeout=20,
        allow_redirects=True,
    )

    # Verificatie: de accountpagina mag niet terugsturen naar /login
    check = session.get(f"{PARTNER_BASE}/account", timeout=20, allow_redirects=True)
    ok = "/account/login" not in check.url and resp.status_code < 400
    if ok:
        print("🔐 Ingelogd op partnerportaal.")
    else:
        raise SystemExit(
            "❌ Inloggen mislukt. Controleer VITALIZED_USER/VITALIZED_PASS. "
            f"(eindigde op {check.url})"
        )
    return ok


# --------------------------------------------------------------------------- #
# Enumeratie via sitemap (openbare consumentensite)
# --------------------------------------------------------------------------- #
# Niet-product-pagina's die ook in de sitemap staan
NON_PRODUCT_SLUGS = {
    "delivery-payment", "faq", "about-us", "contact", "contact-us", "terms",
    "privacy", "imprint", "returns", "shipping", "blog", "homepage", "account",
    "wishlist", "search", "sale", "newsletter", "cookie-policy",
}


# Elk adres dat ooit een product opleverde. Groeit alleen aan (zie onthoud_adressen).
ADRESSEN = "adressen.txt"
_noodlijst = {"aan": False}


def bekende_adressen(pad=None):
    pad = pad or ADRESSEN
    if not os.path.exists(pad):
        return []
    with open(pad, encoding="utf-8") as f:
        return [r.strip() for r in f if r.strip()]


def onthoud_adressen(products, pad=None):
    """Nieuwe productadressen erbij; nooit eraf, want een pagina die een dag 404 geeft
    moet de dag erna gewoon weer meedoen."""
    pad = pad or ADRESSEN
    oud = set(bekende_adressen(pad))
    nieuw = sorted({p["slug"] for p in products} - oud)
    if nieuw:
        with open(pad, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(sorted(oud | set(nieuw))) + "\n")
        print(f"🗂️  {len(nieuw)} nieuw(e) adres(sen) onthouden: {nieuw[:10]}")


def iter_product_slugs(base=PARTNER_BASE):
    """
    Haal alle product-slugs uit de sitemap. Standaard de PARTNERSITE
    (partners.vitalized.com) = het volledige inkoopbare assortiment (~366).
    Filtert grofweg content-pagina's eruit; de echte productcheck (JSON-LD)
    gebeurt tijdens het scrapen.

    Sinds 09-12-2026 is die sitemap een lege lijst, terwijl de productpagina's gewoon werken.
    Noemt de sitemap minder dan de helft van wat we kennen, dan gaan de bekende adressen mee.
    Nieuwe producten zien we dan niet; de run meldt dat met een waarschuwing. Bladeren door de
    merkpagina's (?p=2) doen we niet: hun robots.txt sluit adressen met een vraagteken uit.
    """
    session = make_session()
    # Verplicht: gaf dit [] terug, dan volgde er een lege feed.
    idx = fetch(session, f"{base}/sitemap.xml", verplicht=True)
    subs = re.findall(r"<loc>([^<]+)</loc>", idx.text)
    # alleen de hoofd-sitemap (niet de per-land varianten -mt-, -ie-)
    subs = [s for s in subs if re.search(r"-com-\d+\.xml", s)] or subs

    slugs = []
    seen = set()
    for sub in subs:
        raw = fetch(session, sub, verplicht=True)
        content = raw.content
        # Niet op de bestandsnaam afgaan: sinds begin september 2026 serveert de
        # server de .xml.gz met 'Content-Encoding: gzip', waardoor requests hem al
        # uitpakt. Dubbel uitpakken gaf BadGzipFile en liet de Action 3 weken falen.
        # Alleen uitpakken als het nog echt gzip is (magic bytes 1f 8b).
        if content[:2] == b"\x1f\x8b":
            content = gzip.decompress(content)
        xml = content.decode("utf-8", "ignore")
        for loc in re.findall(r"<loc>([^<]+)</loc>", xml):
            # Slugs kunnen punten/underscores bevatten (bv. "dr.-shade-s-bitters-no.9")
            m = re.match(rf"{re.escape(base)}/([a-z0-9][a-z0-9._\-]*)/?$", loc)
            if not m:
                continue
            slug = m.group(1)
            if slug in NON_PRODUCT_SLUGS or slug in seen:
                continue
            seen.add(slug)
            slugs.append(slug)
        time.sleep(REQUEST_DELAY)

    bekend = bekende_adressen()
    if len(slugs) < 0.5 * len(bekend):
        _noodlijst["aan"] = True
        print(f"::warning::Sitemap van de partnersite noemt {len(slugs)} producten; "
              f"{len(bekend)} bekende adressen gebruikt. Nieuwe producten worden zo niet gevonden.")
        slugs += [s for s in bekend if s not in seen]
    return slugs


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
# "Life Extension" en "Life Extension Europe" samenvoegen tot één merk
BRAND_ALIASES = {
    "life extension europe": "Life Extension",
}


def normalize_brand(brand):
    if not brand:
        return ""
    return BRAND_ALIASES.get(brand.strip().lower(), brand.strip())


def clean_text(fragment):
    if not fragment:
        return ""
    t = re.sub(r"<[^>]+>", " ", fragment)
    t = unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _find_product_ld(html):
    for block in re.findall(
        r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.DOTALL
    ):
        try:
            data = json.loads(block.strip())
        except Exception:
            continue

        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if node.get("@type") == "Product":
                    return node
                stack.extend(node.values())
    return None


def extract_ean(html):
    m = re.search(r"(?:ean|gtin1?3?)[^0-9]{0,12}(\d{12,14})", html, re.IGNORECASE)
    return m.group(1) if m else ""


def extract_partner_price(html):
    """
    De getoonde "Partner price" (product-member-price) van de partnerpagina.
    Ingelogd is dit de NETTO inkoopprijs (excl. BTW) — dus jouw echte kostprijs.
    Betrouwbaarder dan JSON-LD (dat soms bruto = incl. BTW teruggeeft).

    Sinds september 2026 staat bij producten met korte-THT-voorraad een verborgen
    blok 'low-expiration-top-price' ("Short expiration", -30%) vóór de gewone
    prijs. Dat is een partij, niet de inkoopprijs: overslaan. Staat er daarna geen
    gewone partnerprijs, dan None en valt de aanroeper terug op JSON-LD (= Regular).
    """
    for m in re.finditer(
        r'product-member-price--price[^>]*>\s*€?\s*([0-9]+[.,][0-9]{2})',
        html, re.IGNORECASE,
    ):
        blok = html.rfind("product-detail-price-container", 0, m.start())
        if blok != -1 and "low-expiration" in html[blok:blok + 80]:
            continue
        return round(float(m.group(1).replace(",", ".")), 2)
    return None


def extract_regular_price(html):
    """
    De 'Regular' consumentenprijs (product-normal-price, incl. BTW) op vitalized.com.
    Bewust NIET de sale- of members-prijs. Valt terug op JSON-LD als het element ontbreekt.
    """
    m = re.search(
        r'product-normal-price--price[^>]*>\s*€?\s*([0-9]+[.,][0-9]{2})',
        html, re.IGNORECASE,
    )
    if m:
        return round(float(m.group(1).replace(",", ".")), 2)
    p = parse_product(html).get("price")
    return p


def extract_images(html, sku=None):
    """
    Product-afbeeldingen (Shopware media op b-cdn), lazy-load via data-src.
    De bestandsnaam begint met de SKU (bv. 02040eu_...), dus daarop filteren we
    om foto's van aanbevolen producten uit te sluiten.
    """
    urls = []
    for m in re.findall(r'(?:data-src|src|content)="([^"]*?/media/[^"]+?\.(?:png|jpe?g|webp))', html, re.IGNORECASE):
        u = unescape(m).split("?")[0]
        u = re.sub(r"(?<!:)//media/", "/media/", u)  # dubbele slash normaliseren
        if u.startswith("//"):
            u = "https:" + u
        if u.startswith("/media/"):
            # relatief → host onbekend; sla over (we hebben liever absolute)
            continue
        if "logo" in u.lower() or "icon" in u.lower():
            continue
        if u not in urls:
            urls.append(u)

    if sku:
        matched = [u for u in urls if sku.lower() in u.rsplit("/", 1)[-1].lower()]
        if matched:
            return matched
    return urls[:6]  # veilige fallback als de SKU niet in de bestandsnaam zit


def extract_sections(html):
    """
    Best-effort: pak per bekende kop de tekst tot de volgende kop.
    Shopware-accordeons variëren; dit vangt de meeste 'Ingredients' e.d.
    """
    result = {}
    for heading in SECTION_HEADINGS:
        m = re.search(
            rf'>{re.escape(heading)}\s*<[^>]*>(.*?)(?=<(?:h[1-6]|button|summary|/div>\s*</div>\s*</div>))',
            html, re.DOTALL | re.IGNORECASE,
        )
        if m:
            txt = clean_text(m.group(1))
            if txt and len(txt) > 2:
                result[heading] = txt
    return result


def extract_short_description(html):
    """
    De 'product-detail-short-description' (Top benefits + intro) uit de pagina-body.
    Consistent aanwezig en rijker/betrouwbaarder dan de JSON-LD description (die
    soms leeg is). Behoudt een whitelist van basis-tags.
    """
    m = re.search(
        r'product-detail-short-description[^>]*>\s*<span>(.*?)</span>', html, re.DOTALL
    )
    if not m:
        return ""
    b = m.group(1)
    keep = {"p", "ul", "ol", "li", "strong", "b", "em", "br", "h3", "h4"}

    def _tag(mo):
        slash = "/" if mo.group(1) else ""
        tag = mo.group(2).lower()
        return f"<{slash}{tag}>" if tag in keep else ""

    b = re.sub(r"<(/?)(\w+)[^>]*>", _tag, b)
    b = re.sub(r"[ \t]+", " ", b)
    b = re.sub(r"\s*\n\s*", "", b)
    b = re.sub(r"<p>\s*</p>", "", b)
    return b.strip()


def extract_supplement_facts(html):
    """
    De supplement facts / ingrediënten (met hoeveelheid + %RI) staan in
    <table class="table"> op de Vitalized-pagina. Pak de eerste.
    """
    m = re.search(r'<table class="table">.*?</table>', html, re.DOTALL)
    if not m:
        return ""
    txt = clean_text(m.group(0))
    return txt if len(txt) > 3 else ""


def parse_product(html):
    """
    Rijke productinfo uit een Shopware-productpagina (werkt op beide sites).
    `price` = de JSON-LD offer-prijs OP DIE PAGINA:
      - op de partnerpagina  = partner price (inkoop, excl. BTW)
      - op de consumentensite = consumentenprijs (verkoop, incl. BTW)
    """
    ld = _find_product_ld(html) or {}
    offers = ld.get("offers")
    offer = offers[0] if isinstance(offers, list) else (offers or {})
    brand = ld.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")

    price = offer.get("price")
    try:
        price = round(float(price), 2) if price is not None else None
    except (TypeError, ValueError):
        price = None

    return {
        "title": ld.get("name") or "",
        "sku": ld.get("sku") or ld.get("mpn") or "",
        "brand": normalize_brand(brand),
        "ean": extract_ean(html),
        "price": price,
        "availability": (offer.get("availability") or "").split("/")[-1],
        "short_desc": extract_short_description(html),
        "description": clean_text(ld.get("description") or ""),
        "ingredients": extract_supplement_facts(html),
        "images": extract_images(html, ld.get("sku") or ld.get("mpn")),
    }


_LD_BESCHIKBAAR = re.compile(r'"availability"\s*:\s*"(?:https?:\\?/\\?/schema\.org\\?/)?(\w+)"')
LEVERBAAR = {"InStock", "LimitedAvailability", "OnlineOnly", "InStoreOnly"}


def parse_stock_shipping(html):
    """Echte voorraad + NL-verzendbeperking van de partnerpagina.

    Beschikbaar komt uit de schema.org-gegevens van de pagina (InStock / SoldOut).
    Tot 05-10 was het `"in stock" in html`, en die tekst staat op ELKE pagina in de
    verborgen 'houd mij op de hoogte'-melding ("...notified when the product is in
    stock again"). Daardoor stonden alle producten op leverbaar, ook uitverkochte
    (Life Extension Enhanced Zinc Lozenges: 7 open orders, 16 stuks, 28-09 t/m 05-10).
    """
    stock = None
    m = re.search(r"([0-9][0-9.\s]*)\s*in\s*stock", html, re.IGNORECASE)
    if m:
        try:
            stock = int(re.sub(r"[^\d]", "", m.group(1)))
        except ValueError:
            stock = None
    ld = _LD_BESCHIKBAAR.findall(html)
    if ld:
        available = ld[0] in LEVERBAAR
    else:
        # zonder gestructureerde data telt alleen een getal ("12 in stock"), en nooit
        # als de pagina het uitverkocht-blok toont
        available = bool(stock) and not re.search(r"out-of-stock-container|>\s*out of stock\s*<", html, re.I)

    # "This product cannot be shipped to following countries: ... Netherlands ..."
    block = re.search(
        r"cannot be shipped to (?:the )?following countries[:\s]*([^<]{0,300})",
        html, re.IGNORECASE,
    )
    nl_blocked = bool(block and re.search(r"netherland|nederland", block.group(1), re.IGNORECASE))
    return {"stock": stock, "available": available, "nl_blocked": nl_blocked}


# Prijsmodel:
#   verkoopprijs = max( Vitalized's eigen consumentenprijs (waar die bestaat),
#                       inkoop + merk-marge (vloer) )
# - Waar Vitalized het product zelf verkoopt: neem hun Regular-prijs 1-op-1 over.
# - Waar niet (US-producten): inkoop / (1 - merk-marge) × BTW.
# - Vloer: nooit onder de merk-marge.
# Merk-marges zijn onderzocht over de LE-feed (318 producten) + gecheckt tegen
# Vitalized's eigen prijzen (Quicksilver ~40%, Life Extension ~30%).
VAT_RATE = float(os.environ.get("VAT_RATE", "1.09"))

BRAND_MARGINS = {
    "quicksilver": 0.40,
    "vitalized": 0.40,
    "vuzimo": 0.40,
    "vuzïmo": 0.40,
    "petzpark": 0.37,
    "chewwies": 0.25,
    "biosil": 0.30,
    "life extension": 0.30,
}
DEFAULT_MARGIN = 0.30


def brand_margin(brand):
    bl = (brand or "").lower()
    for key, m in BRAND_MARGINS.items():
        if key in bl:
            return m
    return DEFAULT_MARGIN


def floor_price(cost, brand):
    """Verkoopprijs incl. BTW bij de merk-marge (de vloer)."""
    if cost is None:
        return None
    return round(cost / (1 - brand_margin(brand)) * VAT_RATE, 2)


def scrape_products(session, slugs):
    """
    Enumereer het PARTNER-assortiment (ingelogd). Per product levert de
    partnerpagina: titel/EAN/merk/info/afbeeldingen + inkoop (partner price) +
    voorraad. Verkoopprijs = inkoop via marge + BTW (selling_price).
    Slaat over: geen inkoopprijs (niet inkoopbaar) en niet-NL-leverbaar.
    """
    # US/EU-duplicaten: als zowel "X" (US) als "X-eu" (EU) bestaan, houd de
    # EU-versie (compliant label voor de EU-webshop) en laat de US-versie vallen.
    slugset = set(slugs)
    dropped_us = [s for s in slugs if not s.endswith("-eu") and (s + "-eu") in slugset]
    slugs = [s for s in slugs if s not in set(dropped_us)]
    if dropped_us:
        print(f"🔁 {len(dropped_us)} US-duplicaat(en) overgeslagen (EU-versie bestaat): {dropped_us}")

    total = len(slugs)
    skipped_nonproduct = 0
    skipped_no_cost = []
    skipped_nl_blocked = []

    # Testmodus: alleen N producten per opgegeven merk (substring-match, bv.
    # "quicksilver scientific" vangt ook "...europe"). TEST_BRANDS leeg = alles.
    test_brands = [b.strip().lower() for b in os.environ.get("TEST_BRANDS", "").split(",") if b.strip()]
    per_brand = int(os.environ.get("TEST_PER_BRAND", "7") or 7)
    got = collections.Counter()

    def wanted_brand(brand):
        bl = (brand or "").lower()
        for w in test_brands:
            if w in bl:
                return w
        return None

    for i, slug in enumerate(slugs, 1):
        if test_brands and all(got[w] >= per_brand for w in test_brands):
            print("🧪 Testmodus: alle merk-quota gehaald, stoppen.")
            break
        phtml = fetch(session, f"{PARTNER_BASE}/{slug}", allow_404=True, verplicht=True)
        if not phtml:
            continue
        prod = parse_product(phtml.text)          # price hier = INKOOP
        if not prod["title"]:
            skipped_nonproduct += 1
            continue

        # De partnersite toont iedereen (ook zonder login) de BRUTO partnerprijs
        # (incl. BTW). Netto inkoop = bruto / BTW. Dit is consistent — de login
        # gaf soms netto, soms bruto (flaky), dus die gebruiken we niet meer.
        gross = extract_partner_price(phtml.text)
        if gross is None:
            gross = prod["price"]            # JSON-LD is ook bruto
        cost = round(gross / VAT_RATE, 2) if gross is not None else None
        ship = parse_stock_shipping(phtml.text)

        if cost is None:
            skipped_no_cost.append(prod["title"])
            print(f"  [{i}/{total}] {prod['title'][:48]:48} ⏭️  geen inkoopprijs")
            time.sleep(REQUEST_DELAY)
            continue
        if ship["nl_blocked"]:
            skipped_nl_blocked.append(prod["title"])
            print(f"  [{i}/{total}] {prod['title'][:48]:48} 🚫 niet naar NL")
            time.sleep(REQUEST_DELAY)
            continue

        if test_brands:
            w = wanted_brand(prod["brand"])
            if not w or got[w] >= per_brand:
                time.sleep(REQUEST_DELAY)
                continue
            got[w] += 1

        # Vitalized's eigen Regular-prijs (openbaar) = de marktprijs. Neem die 1-op-1
        # over waar hij bestaat. Zonder marktprijs (US-producten): merk-marge.
        chtml = fetch(session, f"{CONSUMER_BASE}/{slug}", allow_404=True)
        retail = extract_regular_price(chtml.text) if chtml else None
        if retail is not None:
            price = retail
            bron = "markt"
        else:
            price = floor_price(cost, prod["brand"])
            bron = f"merk-marge {brand_margin(prod['brand']):.0%}"

        print(f"  [{i}/{total}] {prod['title'][:44]:44} €{price} ({bron}; inkoop €{cost}, {ship['stock']} vrd)")

        prod.update(ship)
        prod["cost"] = cost
        prod["price"] = price
        prod["slug"] = slug
        yield prod
        time.sleep(REQUEST_DELAY)

    print(f"\nℹ️  {total - skipped_nonproduct - len(skipped_no_cost) - len(skipped_nl_blocked)} in feed | "
          f"overgeslagen: {skipped_nonproduct} niet-producten, "
          f"{len(skipped_no_cost)} zonder inkoopprijs, "
          f"{len(skipped_nl_blocked)} niet-NL.")
    if skipped_nl_blocked:
        print("🚫 Niet naar NL (uit feed gelaten):")
        for t in skipped_nl_blocked:
            print(f"     - {t}")


# --------------------------------------------------------------------------- #
# Vangnet: nooit stil een lege/gehalveerde feed wegschrijven
# --------------------------------------------------------------------------- #
def controleer_omvang(aantal, filepath, tag="<product>"):
    """
    Vergelijkt het aantal producten met wat er nu in de feed staat. Bij 0, of bij
    minder dan de helft van de vorige run, stopt de run met een foutcode zodat de
    GitHub Action rood wordt in plaats van Stock Sync een lege feed te voeren.
    Overrulen kan bewust met FORCE_FEED=1 (bv. als de leverancier echt inkrimpt).
    """
    vorig = 0
    if os.path.exists(filepath):
        with open(filepath, encoding="utf-8") as f:
            vorig = f.read().count(tag)
    print(f"🧮 {aantal} feed-regels nu, {vorig} in de vorige feed")
    if os.environ.get("FORCE_FEED") == "1":
        return
    if aantal == 0:
        raise SystemExit(
            "❌ 0 feed-regels gevonden - feed NIET overschreven. "
            "Meestal een verhuisd domein of gewijzigde sitemap (zie PARTNER_BASE)."
        )
    # Op de bekende adressen weten we precies wat er hoort te komen: dan een strengere rem.
    grens = 0.9 if _noodlijst["aan"] else 0.5
    if vorig and aantal < vorig * grens:
        raise SystemExit(
            f"❌ Slechts {aantal} van de {vorig} feed-regels gevonden (<{grens:.0%}) - "
            "feed NIET overschreven. Controleer de bron; forceren kan met FORCE_FEED=1."
        )
