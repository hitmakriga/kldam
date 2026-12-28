#!/usr/bin/env python3
"""LEGO lojalitātes cenu trakeris: ksenukai.lv -> data/ -> Google Sheets."""
import csv
import html
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

URL = "https://www.ksenukai.lv/c/rotallietas-preces-berniem/lego/dgs?sort=price__asc"
DATA = Path("data")
LATEST = DATA / "latest_prices.json"
PREVIOUS = DATA / "previous_prices.json"
HISTORY = DATA / "history.csv"
DROPS_HTML = DATA / "drops.html"

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DELAY = 1.5          # pauze starp lapām (s), lai nepārslogotu veikalu
RETRIES = 3
TIMEOUT = 30
MIN_COVERAGE = 0.90  # cik daļai no lapā norādītā preču skaita jābūt nolasītai
MIN_VS_PREV = 0.70   # aizsardzība pret salūzušu parseri

PRODUCT_RE = re.compile(r"/p/[^/?#]+/([a-z0-9]+)/?(?:[?#].*)?$", re.I)
LOYALTY_RE = re.compile(r"Lojalitātes cena\s*:?\s*(\d{1,3}(?: \d{3})*|\d+)\s*[,.]\s*(\d{2})\s*€")


# ---------------------------------------------------------------- parsēšana
def lego_code(name: str) -> str:
    """'... John Deere 1470H ... 42218, 117gab.' -> '42218'"""
    base = re.sub(r",?\s*\d+\s*gab\.?\s*$", "", name)
    found = re.findall(r"\b\d{4,7}\b", base)
    return found[-1] if found else ""


def product_id(a) -> str:
    m = PRODUCT_RE.search(a.get("href", ""))
    return m.group(1) if m else ""


def parse_page(html: str):
    """Atgriež (produkti, max_lapa, preču_skaits). Nepaļaujas uz CSS klasēm."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    links = {}
    for a in soup.find_all("a", href=True):
        if pid := product_id(a):
            links.setdefault(pid, []).append(a)

    products = {}
    for pid, anchors in links.items():
        # Kartīte = lielākais vecākelements, kurā ir tikai šī produkta saites
        card = anchors[0]
        while card.parent is not None and card.parent.name not in ("body", "html", "[document]"):
            ids = {product_id(a) for a in card.parent.find_all("a", href=True)} - {""}
            if ids != {pid}:
                break
            card = card.parent

        name = max((a.get_text(" ", strip=True) for a in anchors), key=len)
        if not name:
            img = card.find("img", alt=True)
            name = img["alt"] if img else ""
        name = " ".join(name.split())
        if not name:
            continue

        text = " ".join(card.get_text(" ").split())  # noņem arī \xa0
        m = LOYALTY_RE.search(text)
        price = float(f"{m.group(1).replace(' ', '')}.{m.group(2)}") if m else None
        products[pid] = {
            "name": name,
            "code": lego_code(name),
            "price": price,  # None = nav lojalitātes cenas
            "url": urljoin(URL, anchors[0]["href"]),
        }

    pages = [int(n) for a in soup.find_all("a", href=True)
             for n in re.findall(r"[?&]page=(\d+)", a["href"])]
    totals = [int(re.sub(r"\s", "", n))
              for n in re.findall(r"(\d[\d\s]*)\s+preces\b", soup.get_text(" "))]
    return products, max(pages, default=1), max(totals, default=0)


# ---------------------------------------------------------------- ielāde
class Fetcher:
    """Vispirms requests; ja bloķē vai lapā nav preču - pārslēdzas uz Playwright."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "lv,en;q=0.8"})
        self.use_browser = False
        self.pw = self.browser = self.page = None

    def _requests(self, url):
        r = self.session.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        return r.text

    def _browser(self, url):
        if self.page is None:
            from playwright.sync_api import sync_playwright
            self.pw = sync_playwright().start()
            self.browser = self.pw.chromium.launch()
            self.page = self.browser.new_page(locale="lv-LV", user_agent=USER_AGENT)
        resp = self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        if resp and resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status}")
        self.page.wait_for_selector('a[href*="/p/"]', state="attached", timeout=30_000)
        self.page.wait_for_timeout(1500)
        return self.page.content()

    def get(self, url):
        error = None
        for attempt in range(1, RETRIES + 1):
            if not self.use_browser:
                try:
                    result = parse_page(self._requests(url))
                    if result[0]:
                        return result
                    error = "atbildē nav preču"
                except requests.RequestException as e:
                    error = e
                print(f"requests neizdevās ({error}), pārslēdzos uz Playwright")
                self.use_browser = True
            try:
                result = parse_page(self._browser(url))
                if result[0]:
                    return result
                error = "lapā nav preču"
            except Exception as e:  # Playwright met dažādus izņēmumus
                error = e
            print(f"Mēģinājums {attempt}/{RETRIES} neizdevās: {url}: {error}")
            time.sleep(5 * attempt)
        raise RuntimeError(f"Neizdevās ielādēt {url}: {error}")

    def close(self):
        if self.browser:
            self.browser.close()
        if self.pw:
            self.pw.stop()


def scrape(max_pages=0):
    fetcher = Fetcher()
    products, last, expected, page = {}, 1, 0, 1
    try:
        while page <= last:
            found, seen_last, total = fetcher.get(URL if page == 1 else f"{URL}&page={page}")
            products.update(found)
            last, expected = max(last, seen_last), max(expected, total)
            if max_pages:
                last = min(last, max_pages)
            print(f"Lapa {page}/{last}: kopā {len(products)} preces")
            page += 1
            time.sleep(DELAY)
    finally:
        fetcher.close()
    return products, expected


# ---------------------------------------------------------------- salīdzināšana
def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")


def compare(current, baseline, today):
    """current: {id: produkts}; baseline: iepriekšējās dienas 'products'."""
    rows, state = [], {}
    for pid in sorted(set(current) | set(baseline)):
        new, old = current.get(pid), baseline.get(pid)
        price = new["price"] if new else None
        old_price = old["price"] if old else None
        was_available = bool(old and old.get("available", True))
        info = new or old

        if price is None:
            if not old:
                continue  # nekad nav bijusi lojalitātes cena
            state[pid] = {**old, "available": False}  # atceramies pēdējo cenu
            if not was_available:
                continue  # par pazušanu ziņojam tikai vienreiz
            status = "NAV PIEEJAMS"
        else:
            state[pid] = {**new, "available": True}
            if old_price is None:
                status = "JAUNS"
            elif price < old_price:
                status = "LĒTĀK"
            elif price > old_price:
                status = "DĀRGĀK"
            else:
                status = "BEZ IZMAIŅĀM"

        diff = pct = None
        if price is not None and old_price is not None:
            diff = round(price - old_price, 2)
            pct = round(diff / old_price * 100, 2) if old_price else None
        rows.append({"id": pid, "code": info["code"] or pid, "name": info["name"],
                     "old": old_price, "new": price, "diff": diff, "pct": pct,
                     "status": status, "date": today, "url": info["url"]})

    order = ["LĒTĀK", "DĀRGĀK", "JAUNS", "NAV PIEEJAMS", "BEZ IZMAIŅĀM"]
    rows.sort(key=lambda r: (order.index(r["status"]), r["pct"] or 0, r["name"]))
    return rows, state


def write_history(rows, today):
    """Glabā tikai izmaiņas (citādi fails gada laikā pārsniegtu GitHub 100 MB limitu)."""
    header = ["date", "id", "code", "name", "loyalty_price", "status"]
    kept = []
    if HISTORY.exists():
        with HISTORY.open(encoding="utf-8", newline="") as f:
            kept = [r for r in list(csv.reader(f))[1:] if r and r[0] != today]
    kept += [[today, r["id"], r["code"], r["name"],
              "" if r["new"] is None else f"{r['new']:.2f}", r["status"]]
             for r in rows if r["status"] != "BEZ IZMAIŅĀM"]
    with HISTORY.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(kept)


# ---------------------------------------------------------------- Google Sheets
PRICE_HEADER = ["Produkta kods", "Nosaukums", "Vakardienas lojalitātes cena",
                "Šodienas lojalitātes cena", "Starpība (€)", "Izmaiņas (%)",
                "Statuss", "Datums"]
SUMMARY_HEADER = ["Datums", "Preču skaits", "Cenu kritumi", "Cenu kāpumi",
                  "Jaunas preces", "Nav pieejamas"]


def price_table(rows):
    keys = ["code", "name", "old", "new", "diff", "pct", "status", "date"]
    return [PRICE_HEADER] + [["" if r[k] is None else r[k] for k in keys] for r in rows]


def upload_service_account(table, summary):
    import gspread
    gc = gspread.service_account_from_dict(json.loads(os.environ["GCP_SA_KEY"]))
    book = gc.open_by_key(os.environ["SPREADSHEET_ID"])

    def sheet(title, rows, cols):
        try:
            return book.worksheet(title)
        except gspread.WorksheetNotFound:
            return book.add_worksheet(title, rows=rows, cols=cols)

    prices = sheet("Prices", len(table), len(PRICE_HEADER))
    prices.clear()
    prices.resize(rows=max(len(table), 2), cols=len(PRICE_HEADER))
    prices.update(values=table, range_name="A1", value_input_option="RAW")
    prices.freeze(rows=1)

    s = sheet("Summary", 100, len(SUMMARY_HEADER))
    dates = s.col_values(1)
    s.update(values=[SUMMARY_HEADER], range_name="A1", value_input_option="RAW")
    if summary[0] in dates:  # atkārtots skrējiens tajā pašā dienā
        s.update(values=[summary], range_name=f"A{dates.index(summary[0]) + 1}",
                 value_input_option="RAW")
    else:
        s.append_row(summary, value_input_option="RAW", table_range="A1")


def upload_webhook(table, summary):
    r = requests.post(os.environ["GSHEETS_WEBHOOK_URL"], timeout=180, json={
        "token": os.environ.get("GSHEETS_WEBHOOK_TOKEN", ""),
        "prices": table, "summaryHeader": SUMMARY_HEADER, "summary": summary})
    r.raise_for_status()
    if r.text.strip() != "OK":
        raise RuntimeError(f"Apps Script atbilde: {r.text[:200]}")


def upload(table, summary):
    if os.getenv("GCP_SA_KEY") and os.getenv("SPREADSHEET_ID"):
        upload_service_account(table, summary)
    elif os.getenv("GSHEETS_WEBHOOK_URL"):
        upload_webhook(table, summary)
    else:
        print("::warning::Google Sheets nav nokonfigurēts - izlaižu augšupielādi.")
        return
    print("Google Sheets atjaunināts.")


# ---------------------------------------------------------------- ziņojumi
def price_drops(rows):
    """Tikai preces, kuru cena kritusies pret vakardienu (lielākā atlaide pirmā)."""
    return sorted((r for r in rows if r["status"] == "LĒTĀK"), key=lambda r: r["pct"])


def euro(value):
    return f"{value:.2f}".replace(".", ",") + " €"


def build_html(drops, today):
    items = "".join(
        f'<tr><td><a href="{html.escape(r["url"])}">Lego {html.escape(r["code"])}</a></td>'
        f'<td class="old">{euro(r["old"])}</td><td class="new">{euro(r["new"])}</td></tr>\n'
        for r in drops)
    body = (f"<table><tr><th>Komplekts</th><th>Cena no</th><th>Cena uz</th></tr>\n{items}</table>"
            if drops else "<p>Šodien nevienai precei cena nav kritusies.</p>")
    return f"""<!doctype html>
<html lang="lv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LEGO cenu kritumi {today}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font-family: system-ui, sans-serif; max-width: 32rem; margin: 2rem auto; padding: 0 1rem; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ padding: .5rem; text-align: left; border-bottom: 1px solid #8884; }}
.old {{ text-decoration: line-through; opacity: .6; }}
.new {{ font-weight: 700; }}
</style>
</head>
<body>
<h1>LEGO cenu kritumi</h1>
<p>{today} · {len(drops)} preces</p>
{body}
</body>
</html>
"""


def page_url():
    owner, _, repo = os.getenv("GITHUB_REPOSITORY", "").partition("/")
    return f"https://{owner.lower()}.github.io/{repo}/" if repo else ""


def notify(text, attachment=None):
    """Neobligāti: Discord / Telegram. Kļūda šeit neaptur skrējienu."""
    targets = []
    if url := os.getenv("DISCORD_WEBHOOK_URL"):
        kwargs = ({"data": {"content": text[:1900]},
                   "files": {"files[0]": (attachment.name, attachment.read_bytes(), "text/html")}}
                  if attachment else {"json": {"content": text[:1900]}})
        targets.append(("Discord", url, kwargs))
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        api = f"https://api.telegram.org/bot{token}/"
        if attachment:
            targets.append(("Telegram", api + "sendDocument", {
                "data": {"chat_id": chat, "caption": text[:1000]},
                "files": {"document": (attachment.name, attachment.read_bytes(), "text/html")}}))
        else:
            targets.append(("Telegram", api + "sendMessage",
                            {"json": {"chat_id": chat, "text": text[:4000]}}))
    for label, url, kwargs in targets:
        try:
            requests.post(url, timeout=30, **kwargs).raise_for_status()
        except requests.RequestException as e:
            # izņēmuma tekstā ir URL ar tokenu, tāpēc drukājam tikai tipu
            print(f"::warning::{label} paziņojums neizdevās ({type(e).__name__})")


def report(rows, today):
    """Uzraksta HTML un atgriež paziņojuma tekstu (vai None, ja kritumu nav)."""
    drops = price_drops(rows)
    DROPS_HTML.write_text(build_html(drops, today), encoding="utf-8")
    title = f"LEGO cenu kritumi {today}: {len(drops)}"
    lines = [f"Lego {r['code']}: {euro(r['old'])} -> {euro(r['new'])}" for r in drops]
    print("\n".join([title] + lines))
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"### {title}\n")
            if drops:
                f.write("| Komplekts | Cena no | Cena uz |\n|---|---|---|\n" + "".join(
                    f"| Lego {r['code']} | {euro(r['old'])} | {euro(r['new'])} |\n" for r in drops))
    if not drops:
        return None
    short = lines[:15] + ([f"... un vēl {len(lines) - 15} (skat. HTML)"] if len(lines) > 15 else [])
    return "\n".join([title] + short + ([page_url()] if page_url() else []))


# ---------------------------------------------------------------- main
def run():
    today = datetime.now(ZoneInfo("Europe/Riga")).date().isoformat()
    max_pages = int(os.getenv("MAX_PAGES") or 0)
    current, expected = scrape(max_pages)
    priced = sum(p["price"] is not None for p in current.values())
    print(f"Nolasītas {len(current)} preces (lapā norādīts {expected}), "
          f"ar lojalitātes cenu {priced}")

    if max_pages:
        for p in list(current.values())[:10]:
            print(p["code"], p["price"], p["name"])
        if not priced:
            raise RuntimeError("Tests: nav atrasta neviena lojalitātes cena.")
        print("Testa režīms: nekas netiek saglabāts.")
        return

    latest = load(LATEST)
    # Atkārtots skrējiens tajā pašā dienā joprojām salīdzina ar iepriekšējo dienu
    same_day = bool(latest and latest["date"] == today)
    base = load(PREVIOUS) if same_day else latest
    baseline = base["products"] if base else {}

    # Drošības pārbaudes - nepilnu datu dēļ nebojājam vēsturi
    if not priced:
        raise RuntimeError("Nav atrasta neviena lojalitātes cena (mainījusies lapa?).")
    if expected and len(current) < expected * MIN_COVERAGE:
        raise RuntimeError(f"Nolasītas tikai {len(current)} no {expected} precēm.")
    before = sum(p.get("available", True) for p in baseline.values())
    if priced < before * MIN_VS_PREV:
        raise RuntimeError(f"Lojalitātes cenas tikai {priced} precēm (iepriekš {before}).")

    rows, state = compare(current, baseline, today)
    counts = {s: sum(r["status"] == s for r in rows)
              for s in ("JAUNS", "LĒTĀK", "DĀRGĀK", "NAV PIEEJAMS")}
    counts["total"] = priced

    DATA.mkdir(exist_ok=True)
    if base:
        save(PREVIOUS, base)
    save(LATEST, {"date": today, "products": state})
    write_history(rows, today)

    message = report(rows, today)
    upload(price_table(rows), [today, priced, counts["LĒTĀK"], counts["DĀRGĀK"],
                               counts["JAUNS"], counts["NAV PIEEJAMS"]])
    if message:
        notify(message, DROPS_HTML)


def main():
    try:
        run()
    except Exception as e:
        message = f"LEGO trakera kļūda: {type(e).__name__}: {e}"
        print(f"::error::{message}")
        if path := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"### ❌ {message}\n")
        notify(message)
        sys.exit(1)


if __name__ == "__main__":
    main()
