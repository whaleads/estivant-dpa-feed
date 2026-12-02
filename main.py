#!/usr/bin/env python3
"""
Estivant DPA feed crawler
=========================
Crawlt dagelijks estivant.nl en bouwt twee Meta 'destinations'-catalogusfeeds:
  - EOG  (eenoudervakanties)  -> output/feed_eog.xml  + output/feed_eog.csv
  - SNG  (singlereizen)       -> output/feed_sng.xml  + output/feed_sng.csv

Bron van waarheid:
  1. /sitemap.xml  -> lijst met alle reis-URL's  (patroon /<sectie>/<land>/<slug>)
  2. per reis: de GA4 `dataLayer` view_item  (item_id, naam, land, categorie, thema, prijs)
     + <meta name=description> + <link rel=canonical> + hero-afbeelding

Een pagina telt alleen als boekbare reis wanneer er een view_item is MET price > 0.
Zo vallen land-/thema-/overzichtspagina's (price 0) automatisch af.

BELANGRIJK (pixel-matching): destination_id == item_id uit de dataLayer, want dat is
de waarde die de Meta-pixel als content_ids meestuurt. Niet aanpassen/prefixen.

Optioneel: als GOOGLE_SERVICE_ACCOUNT_JSON + SPREADSHEET_ID gezet zijn, worden de
feeds ook naar twee Google Sheet-tabs (EOG / SNG) geschreven.
"""

import asyncio
import csv
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from playwright.async_api import async_playwright

BASE = "https://www.estivant.nl"
SITEMAP_URL = f"{BASE}/sitemap.xml"
OUT_DIR = os.path.join(os.path.dirname(__file__), "output")

# Dutch country slugs used in trip URLs (segment[1]). Vul aan als er landen bijkomen.
COUNTRY_NAME = {
    "belgie": "België", "denemarken": "Denemarken", "duitsland": "Duitsland",
    "frankrijk": "Frankrijk", "griekenland": "Griekenland", "italie": "Italië",
    "kroatie": "Kroatië", "nederland": "Nederland", "oostenrijk": "Oostenrijk",
    "albanie": "Albanië", "egypte": "Egypte", "georgie": "Georgië",
    "portugal": "Portugal", "slovenie": "Slovenië", "spanje": "Spanje",
    "zweden": "Zweden", "turkije": "Turkije", "marokko": "Marokko",
    "malta": "Malta", "cyprus": "Cyprus", "montenegro": "Montenegro",
    "noorwegen": "Noorwegen", "finland": "Finland", "ijsland": "IJsland",
    "zwitserland": "Zwitserland", "tsjechie": "Tsjechië", "polen": "Polen",
    "hongarije": "Hongarije", "roemenie": "Roemenië", "bulgarije": "Bulgarije",
    "kaapverdie": "Kaapverdië", "tunesie": "Tunesië",
}

SEASON_KEYWORDS = [
    "Wintersport", "Voorjaarsvakantie", "Kerstvakantie", "Herfstvakantie",
    "Meivakantie", "Zomervakantie", "Zomer", "Winter", "Hemelvaart", "Pinksteren",
]

# JS die in de gerenderde pagina de feed-velden ophaalt.
EXTRACT_JS = r"""
() => {
  const dl = window.dataLayer || [];
  const vi = dl.find(e => e && e.event === 'view_item' && e.ecommerce && e.ecommerce.items && e.ecommerce.items.length);
  const item = vi ? vi.ecommerce.items[0] : null;
  const currency = vi && vi.ecommerce ? (vi.ecommerce.currency || 'EUR') : 'EUR';
  const metaDesc = (document.querySelector('meta[name="description"]') || {}).content || '';
  const canonical = (document.querySelector('link[rel="canonical"]') || {}).href || location.href;
  const ogImg = (document.querySelector('meta[property="og:image"]') || {}).content || '';
  // hero: liefst een estivant media-afbeelding op 1440px, anders eerste media-afbeelding, anders og:image
  const media = [...document.querySelectorAll('img')].map(i => i.currentSrc || i.src).filter(Boolean);
  const hero =
      media.find(s => /estivant\.(nl|com)\/media/i.test(s) && /width=1440/.test(s)) ||
      media.find(s => /estivant\.(nl|com)\/media/i.test(s)) ||
      ogImg || '';
  // galerij: unieke estivant media-afbeeldingen (zonder query), voor additional_image_link
  const gallery = [...new Set(
      media.filter(s => /estivant\.(nl|com)\/media/i.test(s)).map(s => s.split('?')[0])
  )];
  return { item, currency, metaDesc, canonical, hero, gallery };
}
"""


# De vertrekkalender bevat een ingebouwd `REIZEN`-script (live uit Grip) met per reis:
# EOG: [tripId, url, naam, land, accommodatie, thema, schoolvakantie, leeftijd-string]
# SNG: [tripId, url, naam, land, accommodatie, thema]
# Dit is de rijkste facet-bron. We evalueren de array-literal in de pagina-context.
REIZEN_JS = r"""
() => {
  const scripts = [...document.querySelectorAll('script')].map(s => s.textContent || '')
      .filter(t => /REIZEN\s*=\s*\[/.test(t));
  const s = scripts.sort((a, b) => b.length - a.length)[0] || '';
  if (!s) return [];
  const i = s.indexOf('[', s.search(/REIZEN\s*=/));
  let depth = 0, end = -1;
  for (let k = i; k < s.length; k++) {
    const c = s[k];
    if (c === '[') depth++;
    else if (c === ']') { depth--; if (!depth) { end = k; break; } }
  }
  if (end < 0) return [];
  try { return Function('"use strict";return (' + s.slice(i, end + 1) + ')')(); }
  catch (e) { return []; }
}
"""


def parse_age_buckets(age_raw):
    """'4-7:2,8 t/m 14:3,15+:3' -> ['4-7','8-14','15+'] (score na ':' valt weg)."""
    out = []
    for part in (age_raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        bucket = part.split(":")[0]
        bucket = re.sub(r"\s*t/m\s*", "-", bucket, flags=re.IGNORECASE).replace(" ", "")
        if bucket:
            out.append(bucket)
    return list(dict.fromkeys(out))   # dedup, volgorde behouden


# JS die de gerenderde vertrek-rijen (.vk-trip) uitleest: per vertrek pad, duur, status.
DEPARTURES_JS = r"""
() => {
  const rowsEls = [...document.querySelectorAll('.vk-trip')];
  const out = [];
  for (const el of rowsEls) {
    const a = el.querySelector('a[href]');
    let path = '';
    if (a) { try { path = new URL(a.href, location.origin).pathname.replace(/\/$/, ''); } catch (e) {} }
    const t = (el.innerText || '').replace(/\s+/g, ' ');
    const dm = t.match(/(\d+)\s*dagen/i);
    let status = '';
    if (/volgeboekt/i.test(t)) status = 'volgeboekt';
    else if (/laatste plekken/i.test(t)) status = 'laatste';
    else if (/beschikbaar/i.test(t)) status = 'beschikbaar';
    // Leeftijd per vertrek (vooral SNG: volwassen-leeftijdsrange, bv. "50–69 jr")
    const ageEl = el.querySelector('.vk-c-age');
    const age = ageEl ? (ageEl.textContent || '').trim() : '';
    out.push({ path, days: dm ? parseInt(dm[1], 10) : 0, status, age });
  }
  return out;
}
"""


def norm_age_range(s):
    """'50–69 jr' -> '50-69' (en-dash -> hyphen, 'jr' en spaties eraf)."""
    s = (s or "").replace("–", "-").replace("—", "-")
    s = re.sub(r"\s*jr\.?\s*", "", s, flags=re.IGNORECASE)
    return s.replace(" ", "").strip()


def merge_age_ranges(buckets):
    """Voeg aaneengesloten/overlappende leeftijdsranges samen tot één span; gaten blijven gesplitst.
    '4-7 | 8-14 | 15+' -> '4+'   | '4-8 | 8-12 | 16+' -> ['4-12','16+']   | '40-59 | 55-75' -> '40-75'.
    Open einde ('N+') heeft geen bovengrens. Niet-parsebare labels blijven ongewijzigd staan.
    """
    nums, raws = [], []
    for b in buckets or []:
        b = (b or "").strip()
        if not b:
            continue
        m = re.match(r"^(\d+)\+$", b)
        if m:
            nums.append((int(m.group(1)), None)); continue
        m = re.match(r"^(\d+)-(\d+)$", b)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            nums.append((min(lo, hi), max(lo, hi))); continue
        raws.append(b)
    # sorteer op ondergrens; open einde (hi None) achteraan bij gelijke lo
    nums.sort(key=lambda t: (t[0], t[1] is None, t[1] or 0))
    merged = []
    for lo, hi in nums:
        if not merged:
            merged.append([lo, hi]); continue
        plo, phi = merged[-1]
        if phi is None:                      # vorige is open einde: alles erna valt erbinnen
            merged[-1][0] = min(plo, lo)
        elif lo <= phi + 1:                  # overlap of aansluitend -> samenvoegen
            merged[-1][1] = None if hi is None else max(phi, hi)
        else:                                # gat -> apart blok
            merged.append([lo, hi])
    out = [f"{lo}+" if hi is None else f"{lo}-{hi}" for lo, hi in merged]
    for r in raws:
        if r not in out:
            out.append(r)
    return out


def aggregate_departures(rows):
    """Vertrek-rijen -> map path -> {availability, duration_days, durations_all, departures, age_ranges}."""
    from collections import Counter
    agg = {}
    for r in rows or []:
        path = (r.get("path") or "").rstrip("/")
        if not path:
            continue
        e = agg.setdefault(path, {"days": [], "bookable": False, "count": 0, "ages": set()})
        e["count"] += 1
        if r.get("days"):
            e["days"].append(r["days"])
        if r.get("status") in ("beschikbaar", "laatste"):
            e["bookable"] = True
        age = norm_age_range(r.get("age"))
        if age:
            e["ages"].add(age)
    res = {}
    for path, e in agg.items():
        dur = Counter(e["days"]).most_common(1)[0][0] if e["days"] else 0
        res[path] = {
            "availability": "in stock" if e["bookable"] else "out of stock",
            "duration_days": dur,
            "durations_all": sorted(set(e["days"])),
            "departures": e["count"],
            "age_ranges": sorted(e["ages"]),
        }
    return res


async def fetch_reizen(page, seg):
    """Laad de vertrekkalender; geef (facetten-map, vertrekken-map) per detail-path."""
    url = f"{BASE}/{'eenoudervakanties' if seg == 'eog' else 'singlereizen'}/vertrekkalender/"
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        # Rijen laden progressief (Grip-data per reis): wacht tot het aantal .vk-trip stabiel is.
        prev, stable = -1, 0
        for _ in range(30):
            cnt = await page.evaluate("document.querySelectorAll('.vk-trip').length")
            if cnt > 0 and cnt == prev:
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
            prev = cnt
            await page.wait_for_timeout(1500)
        reizen_rows = await page.evaluate(REIZEN_JS)
        dep_rows = await page.evaluate(DEPARTURES_JS)
    except Exception as e:
        print(f"[vertrekkalender] {seg}: fout bij laden ({e}) — overgeslagen", flush=True)
        return {}, {}
    facets = {}
    for r in reizen_rows or []:
        try:
            path = str(r[1]).rstrip("/")
            info = {
                "accommodatie": (r[4].strip() if len(r) > 4 and r[4] else ""),
                "kal_thema": (r[5].strip().title() if len(r) > 5 and r[5] else ""),
                "schoolvakantie": (r[6].strip() if len(r) > 6 and r[6] else ""),
                "age_raw": (r[7].strip() if len(r) > 7 and r[7] else ""),
            }
            info["age_buckets"] = parse_age_buckets(info["age_raw"])
            facets[path] = info
        except Exception:
            continue
    departures = aggregate_departures(dep_rows)
    print(f"[vertrekkalender] {seg}: {len(facets)} reizen (REIZEN), "
          f"{len(departures)} met vertrekdata ({len(dep_rows or [])} vertrekken)", flush=True)
    return facets, departures


def fetch_sitemap_paths():
    req = urllib.request.Request(SITEMAP_URL, headers={"User-Agent": "EstivantFeedBot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        xml = r.read().decode("utf-8", "replace")
    locs = re.findall(r"<loc>([^<]+)</loc>", xml)
    paths = []
    for u in locs:
        m = re.match(r"https?://[^/]+(/.*)$", u)
        paths.append(m.group(1) if m else u)
    return paths


def is_trip_path(path):
    """Reis-detailpagina = /<sectie>/<land>/<slug> met land in COUNTRY_NAME."""
    segs = [s for s in path.split("/") if s]
    return (
        len(segs) == 3
        and segs[0] in ("eenoudervakanties", "singlereizen")
        and segs[1] in COUNTRY_NAME
    )


def segment_of(path):
    return "eog" if path.startswith("/eenoudervakanties/") else "sng"


def clean_place(item_name, slug):
    """Zuivere bestemming (stad) afleiden: prefix + seizoenswoorden eraf."""
    if item_name:
        name = re.sub(r"^(Eenoudervakantie|Singlereis|Singlevakantie)\s*", "", item_name).strip()
    else:
        name = slug.replace("-", " ").title()
    # seizoen/periode-achtervoegsels uit de stadsnaam halen (bv. "Vielsalm Herfst" -> "Vielsalm")
    suffixes = SEASON_KEYWORDS + [
        "Herfst", "Kerst", "Voorjaar", "Zomer", "Winter", "Pasen",
        "Feestdagen", "Meivakantie", "Wintersport",
    ]
    changed = True
    while changed:
        changed = False
        for kw in suffixes:
            new = re.sub(rf"\s*\b{re.escape(kw)}\b\s*$", "", name, flags=re.IGNORECASE).strip()
            if new != name and new:
                name, changed = new, True
    return name or slug.replace("-", " ").title()


def derive_season(schoolvakantie, thema):
    """Winter / Zomer afleiden uit schoolvakantie + thema."""
    s = f"{schoolvakantie} {thema}".lower()
    if any(w in s for w in ("kerst", "voorjaar", "wintersport", "winter")):
        return "Winter"
    if any(w in s for w in ("zomer", "herfst", "mei", "hemelvaart", "pinksteren")):
        return "Zomer"
    return ""


async def crawl():
    paths = fetch_sitemap_paths()
    trips = [p for p in paths if is_trip_path(p)]
    print(f"[sitemap] {len(paths)} URL's, {len(trips)} kandidaat-reizen", flush=True)

    listings, skipped = [], []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--no-sandbox"])
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (compatible; EstivantFeedBot/1.0)",
            viewport={"width": 1440, "height": 900},
        )
        page = await ctx.new_page()

        # Verrijking uit de vertrekkalender: facetten (REIZEN) + vertrekken (duur/beschikbaarheid).
        reizen, departures = {}, {}
        for seg in ("eog", "sng"):
            f, d = await fetch_reizen(page, seg)
            reizen.update(f)
            departures.update(d)

        for path in trips:
            url = BASE + path
            slug = path.split("/")[-1]
            seg = segment_of(path)
            country = COUNTRY_NAME.get(path.split("/")[2], "")
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                try:
                    await page.wait_for_function(
                        "() => (window.dataLayer||[]).some(e => e && e.event==='view_item')",
                        timeout=8000,
                    )
                except Exception:
                    pass
                data = await page.evaluate(EXTRACT_JS)
            except Exception as e:
                skipped.append((path, f"error: {e}"))
                print(f"  ! {path} -> {e}", flush=True)
                continue

            item = data.get("item")
            if not item:
                skipped.append((path, "geen view_item"))
                continue
            try:
                price = float(item.get("price") or 0)
            except (TypeError, ValueError):
                price = 0.0
            if price <= 0:
                skipped.append((path, "price 0 (overzichts-/landingpagina)"))
                continue

            place = clean_place(item.get("item_name"), slug)
            hero = data.get("hero") or ""
            hero_base = hero.split("?")[0]
            gallery = data.get("gallery") or []
            additional_images = [g for g in gallery if g != hero_base][:10]

            # Facetten uit REIZEN (vertrekkalender); fallback op dataLayer-categorie.
            rz = reizen.get(path.rstrip("/"), {})
            theme = rz.get("kal_thema") or (item.get("item_category") or "").strip()
            accommodatie = rz.get("accommodatie", "")
            schoolvakantie = rz.get("schoolvakantie", "")
            age_buckets = rz.get("age_buckets", [])
            age_raw = rz.get("age_raw", "")
            season = derive_season(schoolvakantie, theme)

            # Vertrekken uit de kalender: duur + beschikbaarheid (out of stock = alles volgeboekt).
            dep = departures.get(path.rstrip("/"), {})
            availability = dep.get("availability", "in stock")
            duration_days = dep.get("duration_days", 0)
            durations_all = dep.get("durations_all", [])
            departures_count = dep.get("departures", 0)

            # Leeftijd: EOG = fijne kind-buckets uit REIZEN; SNG heeft geen REIZEN-leeftijd,
            # dus daar de volwassen-leeftijdsrange(s) uit de vertrekken (.vk-c-age) gebruiken.
            if not age_buckets:
                age_buckets = dep.get("age_ranges", [])
                if not age_raw:
                    age_raw = " | ".join(age_buckets)

            listing = {
                "destination_id": str(item.get("item_id") or "").strip(),
                "name": (item.get("item_name") or place).strip(),
                "description": (data.get("metaDesc") or "").strip(),
                "url": data.get("canonical") or url,
                "price": f"{price:.2f} {data.get('currency', 'EUR')}",
                "price_number": int(round(price)),
                "image_url": data.get("hero") or "",
                "image_tag": theme,
                "city": place,
                "region": country,
                "country": country,
                "neighborhood": place,
                "type": theme,                      # echte thema -> herstelt product_type
                "segment": "Eenoudervakantie" if seg == "eog" else "Singlereis",
                "season": season,
                "themes": [t for t in [theme, schoolvakantie] if t],
                # fijne facetten uit REIZEN
                "accommodatie": accommodatie,
                "schoolvakantie": schoolvakantie,
                "age_groups": " | ".join(merge_age_ranges(age_buckets)),  # aaneengesloten ranges samengevoegd; gaten blijven gesplitst
                "age_detail": age_raw,                 # ruwe buckets+score (CSV/Sheet)
                # vertrekken (kalender)
                "availability": availability,
                "duration_days": duration_days,
                "durations_all": "|".join(str(x) for x in durations_all),
                "departures": departures_count,
                "additional_images": additional_images,
                "seg": seg,
            }
            if not listing["destination_id"]:
                skipped.append((path, "geen item_id"))
                continue
            listings.append(listing)
            print(f"  + [{seg}] {listing['destination_id']:>5}  {listing['name']}  ({listing['price']})", flush=True)

        await browser.close()

    return listings, skipped


# ---------- feed-writers ----------

def _xml_listing(d):
    themes = d["themes"] + [d["country"], d["segment"]]
    themes = [t for t in dict.fromkeys(themes) if t]  # dedup, non-empty
    parts = ["  <listing>"]
    parts.append("    <image>")
    parts.append(f"      <url>{escape(d['image_url'])}</url>")
    if d["image_tag"]:
        parts.append(f"      <tag>{escape(d['image_tag'])}</tag>")
    parts.append("    </image>")
    parts.append(f"    <destination_id>{escape(d['destination_id'])}</destination_id>")
    parts.append(f"    <url>{escape(d['url'])}</url>")
    parts.append(f"    <name>{escape(d['name'])}</name>")
    parts.append(f"    <description>{escape(d['description'])}</description>")
    parts.append(f"    <price>{escape(d['price'])}</price>")
    parts.append('    <address format="simple">')
    parts.append(f"      <component name=\"city\">{escape(d['city'])}</component>")
    parts.append(f"      <component name=\"region\">{escape(d['region'])}</component>")
    parts.append(f"      <component name=\"country\">{escape(d['country'])}</component>")
    parts.append("    </address>")
    parts.append(f"    <neighborhood>{escape(d['neighborhood'])}</neighborhood>")
    if d["type"]:
        parts.append(f"    <type>{escape(d['type'])}</type>")
    parts.append(f"    <type>{escape(d['segment'])}</type>")
    parts.append(f"    <custom_number_0>{d['price_number']}</custom_number_0>")
    parts.append(f"    <custom_label_0>{escape(d['segment'])}</custom_label_0>")
    if d["type"]:
        parts.append(f"    <custom_label_1>{escape(d['type'])}</custom_label_1>")
    if d["season"]:
        parts.append(f"    <custom_label_2>{escape(d['season'])}</custom_label_2>")
    parts.append(f"    <custom_label_3>{escape(d['country'])}</custom_label_3>")
    for t in themes:
        parts.append(f"    <product_tags>{escape(t)}</product_tags>")
    parts.append("  </listing>")
    return "\n".join(parts)


def write_xml(path, title, rows):
    body = "\n".join(_xml_listing(d) for d in rows)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<listings>\n"
        f"  <title>{escape(title)}</title>\n"
        f"{body}\n"
        "</listings>\n"
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(xml)


CSV_HEADERS = [
    "destination_id", "name", "description", "url", "price",
    "image[0].url", "image[0].tag",
    "address.city", "address.region", "address.country",
    "neighborhood", "types",
    "custom_label_0", "custom_label_1", "custom_label_2", "custom_label_3",
    "custom_number_0", "product_tags",
]


def _csv_row(d):
    themes = [t for t in dict.fromkeys(d["themes"] + [d["country"], d["segment"]]) if t]
    types = ",".join([t for t in [d["type"], d["segment"]] if t])
    return [
        d["destination_id"], d["name"], d["description"], d["url"], d["price"],
        d["image_url"], d["image_tag"],
        d["city"], d["region"], d["country"],
        d["neighborhood"], types,
        d["segment"], d["type"], d["season"], d["country"],
        d["price_number"], ",".join(themes),
    ]


def write_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADERS)
        for d in rows:
            w.writerow(_csv_row(d))


# ---------- products-feed (Meta e-commerce catalogus, RSS 2.0 + g: namespace) ----------

def _product_type(d):
    return " > ".join([x for x in [d["segment"], d["country"], d["type"]] if x])


def _rss_item(d):
    p = ["  <item>"]
    p.append(f"    <g:id>{escape(d['destination_id'])}</g:id>")
    p.append(f"    <g:title>{escape(d['name'])}</g:title>")
    p.append(f"    <g:description>{escape(d['description'])}</g:description>")
    p.append(f"    <g:availability>{d.get('availability') or 'in stock'}</g:availability>")
    p.append("    <g:condition>new</g:condition>")
    p.append(f"    <g:price>{escape(d['price'])}</g:price>")
    p.append(f"    <g:link>{escape(d['url'])}</g:link>")
    p.append(f"    <g:image_link>{escape(d['image_url'])}</g:image_link>")
    for img in d.get("additional_images", []):
        p.append(f"    <g:additional_image_link>{escape(img)}</g:additional_image_link>")
    p.append("    <g:brand>Estivant</g:brand>")
    pt = _product_type(d)
    if pt:
        p.append(f"    <g:product_type>{escape(pt)}</g:product_type>")
    # Detail-mapping (land+thema zitten ook in product_type):
    #   cl0 seizoen · cl1 leeftijd · cl2 accommodatie · cl3 schoolvakantie · cl4 thema
    if d.get("season"):
        p.append(f"    <g:custom_label_0>{escape(d['season'])}</g:custom_label_0>")
    if d.get("age_groups"):
        p.append(f"    <g:custom_label_1>{escape(d['age_groups'])}</g:custom_label_1>")
    if d.get("accommodatie"):
        p.append(f"    <g:custom_label_2>{escape(d['accommodatie'])}</g:custom_label_2>")
    if d.get("schoolvakantie"):
        p.append(f"    <g:custom_label_3>{escape(d['schoolvakantie'])}</g:custom_label_3>")
    if d.get("type"):
        p.append(f"    <g:custom_label_4>{escape(d['type'])}</g:custom_label_4>")
    p.append(f"    <g:custom_number_0>{d['price_number']}</g:custom_number_0>")
    if d.get("duration_days"):
        p.append(f"    <g:custom_number_1>{d['duration_days']}</g:custom_number_1>")
    if d.get("departures"):
        p.append(f"    <g:custom_number_2>{d['departures']}</g:custom_number_2>")
    p.append("  </item>")
    return "\n".join(p)


def write_products_xml(path, title, rows):
    body = "\n".join(_rss_item(d) for d in rows)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">\n'
        "  <channel>\n"
        f"    <title>{escape(title)}</title>\n"
        f"    <link>{escape(BASE)}</link>\n"
        "    <description>Boekbare Estivant-reizen (dagelijks bijgewerkt)</description>\n"
        f"{body}\n"
        "  </channel>\n"
        "</rss>\n"
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(xml)


PRODUCTS_CSV_HEADERS = [
    "id", "title", "description", "availability", "condition", "price",
    "link", "image_link", "additional_image_link", "brand", "product_type",
    "custom_label_0", "custom_label_1", "custom_label_2", "custom_label_3", "custom_label_4",
    "custom_number_0", "custom_number_1", "custom_number_2",
    "age_detail", "durations_all",
]


def _products_csv_row(d):
    return [
        d["destination_id"], d["name"], d["description"], d.get("availability") or "in stock", "new", d["price"],
        d["url"], d["image_url"], ",".join(d.get("additional_images", [])), "Estivant", _product_type(d),
        d.get("season", ""), d.get("age_groups", ""), d.get("accommodatie", ""),
        d.get("schoolvakantie", ""), d["type"],
        d["price_number"], d.get("duration_days", "") or "", d.get("departures", "") or "",
        d.get("age_detail", ""), d.get("durations_all", ""),
    ]


def write_products_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(PRODUCTS_CSV_HEADERS)
        for d in rows:
            w.writerow(_products_csv_row(d))


def push_to_sheets(eog, sng):
    """Optioneel: schrijf naar Google Sheet-tabs als creds aanwezig zijn."""
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    spreadsheet_id = os.environ.get("SPREADSHEET_ID")
    if not creds_json or not spreadsheet_id:
        print("[sheets] overgeslagen (GOOGLE_SERVICE_ACCOUNT_JSON / SPREADSHEET_ID niet gezet)", flush=True)
        return
    import json
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(spreadsheet_id)
    for tab, rows in (("EOG", eog), ("SNG", sng)):
        try:
            ws = sh.worksheet(tab)
            ws.clear()
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=tab, rows=max(10, len(rows) + 5), cols=len(PRODUCTS_CSV_HEADERS))
        values = [PRODUCTS_CSV_HEADERS] + [_products_csv_row(d) for d in rows]
        ws.update(values, "A1")
        print(f"[sheets] tab {tab}: {len(rows)} reizen geschreven", flush=True)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    listings, skipped = asyncio.run(crawl())
    eog = [d for d in listings if d["seg"] == "eog"]
    sng = [d for d in listings if d["seg"] == "sng"]

    # Products-catalogus (primair — matcht huidige pixel content_type=product + content_ids=item_id)
    write_products_xml(os.path.join(OUT_DIR, "feed_eog_products.xml"), "Estivant Eenoudervakanties", eog)
    write_products_xml(os.path.join(OUT_DIR, "feed_sng_products.xml"), "Estivant Singlereizen", sng)
    write_products_csv(os.path.join(OUT_DIR, "feed_eog_products.csv"), eog)
    write_products_csv(os.path.join(OUT_DIR, "feed_sng_products.csv"), sng)

    # Destinations-catalogus (behouden als fallback; vereist content_type=destination in de pixel)
    write_xml(os.path.join(OUT_DIR, "feed_eog.xml"), "Estivant Eenoudervakanties", eog)
    write_xml(os.path.join(OUT_DIR, "feed_sng.xml"), "Estivant Singlereizen", sng)
    write_csv(os.path.join(OUT_DIR, "feed_eog.csv"), eog)
    write_csv(os.path.join(OUT_DIR, "feed_sng.csv"), sng)

    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(os.path.join(OUT_DIR, "last_run.txt"), "w") as f:
        f.write(f"{stamp}\nEOG: {len(eog)}\nSNG: {len(sng)}\nSkipped: {len(skipped)}\n")

    try:
        push_to_sheets(eog, sng)
    except Exception as e:
        print(f"[sheets] fout: {e}", flush=True)

    print(f"\nKLAAR — EOG: {len(eog)} reizen, SNG: {len(sng)} reizen, overgeslagen: {len(skipped)}", flush=True)
    if skipped:
        print("Overgeslagen (eerste 20):", flush=True)
        for p, why in skipped[:20]:
            print(f"  - {p}: {why}", flush=True)
    if not listings:
        sys.exit("FOUT: geen reizen gevonden — site-structuur mogelijk gewijzigd.")


if __name__ == "__main__":
    main()
