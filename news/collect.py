"""Збирач стрічки «Вашингтон — Київ».

Двічі на день (GitHub Actions, 09:00 і 19:00 за Києвом) забирає нові матеріали з джерел у sources.yaml,
лишає те, що стосується міжнародних відносин і зовнішньої політики США, обмежує добу 100 матеріалами
і обирає 15 для головної. Результат:
  news.json             — стрічка за останні keep_days днів, головна, стан джерел і кількість новин за кожен день;
  archive/РРРР-ММ.json  — постійний архів за місяцями: сюди матеріали лише додаються, нічого не видаляється.

Запуск:  python news/collect.py --out news.json
Якщо є змінна ANTHROPIC_API_KEY, релевантність додатково оцінює модель Claude.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import difflib
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
KYIV = ZoneInfo("Europe/Kyiv")
WASHINGTON = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0 (compatible; news-digest-collector/1.0; personal news reader)",
      "Accept-Language": "en,uk;q=0.8"}
TIMEOUT = 30
LEAD_MAX = 300          # символів анонсу: на сторінці не показується, лише для пошуку й відбору
TRIAGE_BATCH = 25
PRICES = {  # $ за 1 млн токенів: вхід, вихід, читання з кешу, запис у кеш
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- утиліти
def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None, tz=dt.timezone.utc) -> dt.datetime | None:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=tz)
    except ValueError:
        return None


def canon_url(u: str) -> str:
    p = urlsplit(u.strip())
    q = "&".join(x for x in p.query.split("&") if x and not x.lower().startswith(("utm_", "fbclid", "gclid", "oc=")))
    return urlunsplit(("https", p.netloc.lower().removeprefix("www."), p.path.rstrip("/") or "/", q, ""))


def item_id(url: str) -> str:
    return hashlib.sha1(canon_url(url).encode()).hexdigest()[:16]


def clean_text(s: str | None, limit: int | None = None) -> str:
    if not s:
        return ""
    s = html.unescape(s)
    t = BeautifulSoup(s, "html.parser").get_text(" ", strip=True) if "<" in s else s
    t = re.sub(r"\s+", " ", re.sub("[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", html.unescape(t))).strip()
    if limit and len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
    return t


def norm_title(t: str) -> str:
    return re.sub(r"[^\w ]+", " ", t.lower()).strip()


def get(url: str, waits=(20,)) -> requests.Response:
    """Сервер перевантажений чи просить зачекати (429, 5xx), або звʼязок урвався — чекаємо й пробуємо ще раз."""
    for wait in (*waits, None):
        try:
            r = requests.get(url, headers=UA, timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout):
            if wait is None:
                raise
            time.sleep(5)
            continue
        if wait is None or r.status_code not in (429, 500, 502, 503, 504):
            break
        after = r.headers.get("retry-after", "")
        time.sleep(min(int(after), 90) if after.isdigit() else wait)
    r.raise_for_status()
    if "charset" not in r.headers.get("content-type", "").lower():
        r.encoding = "utf-8"   # без charset requests вгадує latin-1 і псує кирилицю
    return r


# ---------------------------------------------------------------- дати в тексті (для сайтів без RSS)
EN_M = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
UK_M = {m: i + 1 for i, m in enumerate("січ лют бер кві тра чер лип сер вер жов лис гру".split())}
RX_TIME = r"(?:\D{0,12}?(?P<h>[01]?\d|2[0-3]):(?P<mi>[0-5]\d))?"
RX_EN = re.compile(r"\b(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(?P<d>\d{1,2}),?\s+(?P<y>20\d\d)", re.I)
RX_UK = re.compile(r"\b(?P<d>\d{1,2})\s+(?P<mon>січ|лют|бер|кві|тра|чер|лип|сер|вер|жов|лис|гру)[а-яіїє]*,?\s+(?P<y>20\d\d)" + RX_TIME, re.I)
RX_NUM = re.compile(r"\b(?P<d>\d{1,2})\.(?P<m>\d{1,2})\.(?P<y>20\d\d)" + RX_TIME)
RX_US = re.compile(r"\b(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>(?:20)?\d\d)\b")   # місяць/день/рік — лише де us_dates: true
RX_BEFORE = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)\D{0,4}$")


def find_date(text: str, us_dates: bool = False) -> dt.datetime | None:
    """Перша дата в тексті. Дні без години ставимо на полудень за місцевим часом джерела."""
    text = re.sub(r"\s+", " ", text)
    for rx, tz in (((RX_US, WASHINGTON),) if us_dates else ()) + ((RX_EN, WASHINGTON), (RX_UK, KYIV), (RX_NUM, KYIV)):
        m = rx.search(text)
        if not m:
            continue
        g = m.groupdict()
        mon = int(g["m"]) if g.get("m") else (EN_M if rx is RX_EN else UK_M)[g["mon"].lower()]
        h, mi = (int(g["h"]), int(g["mi"])) if g.get("h") else (12, 0)   # рівно 12:00:00 = година невідома
        if not g.get("h") and tz is KYIV and (b := RX_BEFORE.search(text[:m.start()])):   # «15:13, 21 вересня 2026»
            h, mi = int(b.group(1)), int(b.group(2))
        year = int(g["y"]) + (2000 if len(g["y"]) == 2 else 0)
        try:
            return dt.datetime(year, mon, int(g["d"]), h, mi, tzinfo=tz)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- читання джерел
def fetch_rss(feed: dict, waits=(20,)) -> list[dict]:
    out = []
    for e in feedparser.parse(get(feed["url"], waits).content).entries:
        if not e.get("link"):
            continue
        t = e.get("published_parsed") or e.get("updated_parsed")
        at = dt.datetime(*t[:6], tzinfo=dt.timezone.utc) if t else find_date(e.get("published") or "")
        out.append({"url": e["link"], "title": clean_text(e.get("title"), 240),
                    "lead": clean_text(e.get("summary"), LEAD_MAX), "at": at})
    return out


GOOGLE = threading.Lock()
google = {"last": 0.0, "down": False}


def google_rss(url: str) -> list[dict]:
    """Google News відмовляє, коли запити йдуть пачкою, тому звертаємось по черзі з паузою.
    Якщо й після очікування не відповів — решту запитів цього збору робимо без повторів."""
    with GOOGLE:
        time.sleep(max(0.0, google["last"] + 4 - time.time()))
        try:
            return fetch_rss({"url": url}, () if google["down"] else (25, 60))
        except Exception:
            google["down"] = True
            raise
        finally:
            google["last"] = time.time()


def fetch_bing(feed: dict) -> list[dict]:
    """Bing News за адресою сайту; посилання веде через bing.com, справжнє — у параметрі url."""
    out = fetch_rss({"url": f"https://www.bing.com/news/search?q={quote(feed['query'])}&qft=sortbydate%3d%221%22&format=rss"})
    for it in out:
        it["url"] = (parse_qs(urlsplit(it["url"]).query).get("url") or [it["url"]])[0]
        it["title"] = re.sub(r"(\s*\.{3}|…)$", "…", it["title"])
    host = re.search(r"site:([\w.-]+)", feed["query"])
    return [x for x in out if not host or urlsplit(x["url"]).netloc.endswith(host[1])]


def fetch_gnews(feed: dict) -> list[dict]:
    """Google News за адресою сайту. Заголовок приходить як «Назва - Видання», інколи з датою на початку."""
    loc = "hl=uk&gl=UA&ceid=UA:uk" if feed.get("lang") == "uk" else "hl=en-US&gl=US&ceid=US:en"
    out = []
    for it in google_rss(f"https://news.google.com/rss/search?q={quote(feed['query'])}&{loc}"):
        t = re.sub(r"^\[20\d\d-\d\d-\d\d\]\s*", "", it["title"])
        it["title"] = re.sub(r"(^|\s)[-–|]\s[^-–|]{2,90}$", "", t).strip()
        it["lead"] = ""   # тут лише повтор заголовка
        if len(it["title"]) >= 12:
            out.append(it)
    return out


READ_MORE = re.compile(r"(?i)read more|continuar leyendo|докладніше|детальніше")


def fetch_html(feed: dict) -> list[dict]:
    """Сторінка-список без RSS: посилання, його текст і найближча дата; чого бракує — добере enrich()."""
    term = dt.datetime.now(WASHINGTON)
    url = feed["url"].replace("{term}", str((term.year if term.month >= 10 else term.year - 1) % 100))
    r = get(url)
    if feed.get("in_script"):   # список вставляє скрипт: розмітка лежить у рядку JavaScript
        r._content = r.text.replace("\\n", "\n").replace('\\"', '"').replace("<\\/", "</").encode()
        r.encoding = "utf-8"
    pat = re.compile(feed["link_pattern"])
    found: dict[str, dict] = {}
    for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
        u = urljoin(r.url, a["href"]).split("#")[0].split("?")[0]
        if not pat.search(u):
            continue
        it = found.setdefault(u, {"url": u, "title": "", "lead": "", "at": None})
        head = a.find(["h1", "h2", "h3", "h4", "h5"])   # у посиланні-картці заголовок окремо, анонс окремо
        text = clean_text((head or a).get_text(" "), 240)
        text = re.sub(r"\s*\d{1,2}\.\d{1,2}\.20\d\d$", "", text)
        if READ_MORE.match(text) and a.get("aria-label"):
            text = clean_text(a["aria-label"], 240)
        if len(text) > len(it["title"]) and not READ_MORE.match(text):
            it["title"] = text
        it["lead"] = it["lead"] or clean_text(a.get("title"), LEAD_MAX)
        if not it["at"]:   # дата — у найближчому блоці, де ще немає інших матеріалів
            box = a
            for _ in range(5):
                box = box.parent
                if box is None or len({urljoin(r.url, x["href"]).split("#")[0].split("?")[0]
                                       for x in box.find_all("a", href=True) if pat.search(urljoin(r.url, x["href"]))}) > 1:
                    break
                it["at"] = find_date(box.get_text(" ", strip=True), feed.get("us_dates", False))
                if not it["at"] and (tm := box.select_one("time[datetime]")) and (d := parse_iso(tm["datetime"][:10], KYIV)):
                    it["at"] = d.replace(hour=12)   # відомий лише день
                if it["at"]:
                    break
    return list(found.values())[: feed.get("max_links", 25)]


def fetch_federal_register(feed: dict) -> list[dict]:
    today = dt.datetime.now(WASHINGTON)
    since = (today - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    q = "&".join([f"conditions[agencies][]={a}" for a in feed["agencies"]]
                 + [f"fields[]={f}" for f in ("title", "abstract", "html_url", "publication_date")]
                 + [f"conditions[publication_date][gte]={since}", f"conditions[publication_date][lte]={today:%Y-%m-%d}", "per_page=200", "order=newest"])
    data = get("https://www.federalregister.gov/api/v1/documents.json?" + q).json()
    return [{"url": d["html_url"], "title": clean_text(d["title"], 240), "lead": clean_text(d.get("abstract"), LEAD_MAX),
             "at": parse_iso(d["publication_date"] + "T08:45:00", WASHINGTON)} for d in data.get("results", [])]


def fetch_telegram(feed: dict) -> list[dict]:
    """Останні пости публічного каналу (t.me/s/канал): заголовок — перший змістовний рядок."""
    out = []
    for m in BeautifulSoup(get(f"https://t.me/s/{feed['handle']}").text, "html.parser").select(".tgme_widget_message[data-post]"):
        el = m.select_one(".tgme_widget_message_text.js-message_text")
        tm = m.select_one(".tgme_widget_message_date time[datetime]")
        if not el or not tm:
            continue
        for br in el.find_all("br"):
            br.replace_with("\n")
        lines = [re.sub(r"^[^\w«\"„(]+", "", ln).strip() for ln in el.get_text().splitlines()]
        lines = [ln for ln in lines if len(ln) > 2]
        if lines:
            head = re.match(r".{30,}?[.!?…](?=\s+[A-ZА-ЯІЇЄҐ«\"])", lines[0]) if len(lines[0]) > 140 else None   # довгий абзац — лише перше речення
            title = re.sub(r"(?<!\.)[.:]$", "", head[0] if head else lines[0])
            out.append({"url": f"https://t.me/{m['data-post']}", "title": clean_text(title, 200),
                        "lead": clean_text(" ".join(lines if head else lines[1:]), LEAD_MAX), "at": parse_iso(tm["datetime"])})
    return out


FETCHERS = {"rss": fetch_rss, "gnews": fetch_gnews, "bing": fetch_bing, "html": fetch_html,
            "federal_register": fetch_federal_register, "telegram": fetch_telegram}


VIA = {"gnews": "Google News", "bing": "Bing News", "telegram": "офіційного Telegram-каналу"}


def fetch_source(src: dict) -> tuple[list[dict], str | None]:
    """Усі стрічки джерела. Якщо котрась не відповіла — пробуємо запасні: спершу з backup за порядком, далі Google News."""
    got, errs = [], []

    def read(feed: dict) -> int:
        try:
            items = FETCHERS[feed["type"]](feed)
        except Exception as e:  # noqa: BLE001 — одна стрічка не має валити джерело
            errs.append(f"{feed['type']}: {type(e).__name__}: {str(e)[:110]}")
            return 0
        for it in items:
            it["kind"], it["filter"] = feed.get("kind", "news"), feed.get("filter", src.get("filter", "topics"))
            it["us_dates"] = feed.get("us_dates", False)
        got.extend(items)
        return len(items)

    for feed in src["feeds"]:
        read(feed)
    note = "; ".join(errs) or None
    if errs:
        kind = {"kind": src["feeds"][0].get("kind", "news")}
        spare = [{**kind, **f} for f in src.get("backup", [])]
        if src.get("fallback"):
            spare.append({**kind, "type": "gnews", "query": f"site:{src['fallback']} when:7d", "lang": "uk" if src["group"] == "ua" else "en"})
        via = next((VIA[f["type"]] for f in spare if read(f)), None)
        note = "; ".join(errs)
        if via:
            note = f"узято з {via}, бо сайт не відповів ({note})"
        elif not got:
            raise RuntimeError(note)
        log(f"[{src['id']}] {note}")
    return got, note


def enrich(it: dict) -> None:
    """Для матеріалу без заголовка чи дати відкриваємо саму сторінку."""
    try:
        r = get(it["url"])
    except Exception:  # noqa: BLE001
        return
    if "html" not in r.headers.get("content-type", ""):
        return
    soup = BeautifulSoup(r.text, "html.parser")

    def meta(*names):
        for n in names:
            el = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if el and el.get("content"):
                return el["content"].strip()
        return None

    if not it["title"]:
        h1 = soup.find("h1")
        it["title"] = clean_text(h1.get_text(" ") if h1 else None, 240) or clean_text(meta("og:title"), 240)
    it["lead"] = it["lead"] or clean_text(meta("og:description", "description"), LEAD_MAX)
    if not it["at"]:
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', r.text)
        tm = soup.find("time", attrs={"datetime": True})
        it["at"] = (parse_iso(meta("article:published_time", "og:published_time", "pubdate"), KYIV)
                    or parse_iso(m.group(1) if m else None, KYIV) or parse_iso(tm["datetime"] if tm else None, KYIV))
    if not it["at"]:
        for x in soup(["script", "style", "nav", "header", "footer"]):
            x.decompose()
        it["at"] = find_date((soup.find("main") or soup.find("article") or soup).get_text(" ", strip=True)[:4000], it.get("us_dates", False))


# ---------------------------------------------------------------- теми
APOS = re.compile("[’ʼ`´]")


class Topics:
    def __init__(self, cfg: dict, focus: dict | None = None):
        self.rx = {}
        self.focus = (focus or {}).get("topic")
        if self.focus:
            # «країна … дієслово» (China condemns…) або слово, якого досить самого (embassy, Guterres…); exclude — американські посадовці
            who, verb = "|".join(focus["who"]), "|".join(focus["verbs"])
            self.reaction = re.compile(rf"^(?!.*(?:{'|'.join(focus['exclude'])})).*(?:(?<!\w)(?:{'|'.join(focus['always'])})"
                                       rf"|(?<!\w)(?:{who})\w*(?:\W+\w+){{0,4}}?\W+(?:{verb}))", re.I)
        for name, spec in cfg.items():
            rxs = [re.compile(r"(?<![\w'])(?:" + "|".join(re.escape(w.lower()) for w in spec["words"]) + ")", re.I)]
            if spec.get("abbr"):
                rxs.append(re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in spec["abbr"]) + r")(?!\w)"))
            self.rx[name] = rxs

    def in_focus(self, title: str) -> bool:
        """Чи згадано в заголовку тему в центрі уваги (focus у sources.yaml)."""
        return bool(self.focus) and any(rx.search(APOS.sub("'", title)) for rx in self.rx[self.focus])

    def is_reaction(self, title: str) -> bool:
        """Заголовок про те, як на тему в центрі уваги відповідають інші держави, посольства чи міжнародні організації."""
        return bool(self.focus) and bool(self.reaction.search(APOS.sub("'", title)))

    def hits(self, text: str) -> Counter:
        """Скільки різних слів кожної теми трапилось у тексті."""
        t = APOS.sub("'", text)
        c = Counter()
        for name, rxs in self.rx.items():
            n = len({m.lower() for r in rxs for m in r.findall(t)})
            if n:
                c[name] = n
        return c


# Країна сама по собі в заголовку ще не означає зовнішню політику (аварія, кримінал, культура) —
# для суворих джерел потрібен другий сигнал.
POLITY = re.compile(r"(?<!\w)(?:trump|vance|biden|president|prime minister|minister|government|congress|senate|senator|lawmaker|house panel|white house|administration|"
                    r"u\.s\.|us|american?|washington|policy|war|wars|military|army|forces|troops|strike|strikes|attack|attacks|deal|talks|negotiat\w*|agreement|pact|border|oil|navy|"
                    r"intelligence|spy|leader|regime|election|vote|coup|protest\w*|nuclear|drone\w*|weapon\w*|arms|peace|ceasefire|alliance|ally|allies|hostage\w*|prisoner\w*|"
                    r"президент\w*|уряд\w*|міністр\w*|війн\w*|переговор\w*|угод\w*|співпрац\w*|підтримк\w*|допомог\w*)(?!\w)", re.I)


def relevance(it: dict, topics: Topics) -> tuple[int, str | None]:
    """(сила збігу 0–…, головна тема). 0 — не за темою."""
    ht, hl = topics.hits(it["title"]), topics.hits(it["lead"])
    total = ht + ht + hl   # заголовок важить удвічі більше
    if not total:
        return 0, None
    # тема в центрі уваги, якщо вона в заголовку, переважує решту: «Китай засудив удар по Кубі» — це про Кубу
    main = topics.focus if topics.in_focus(it["title"]) else max(total, key=lambda k: (total[k] + (0 if k in ("Дипломатія", "Оборона і безпека") else 0.5)))
    strength = sum(min(v, 4) for v in total.values())
    if it["filter"] == "focus" and main != topics.focus:
        return 0, main
    if it["filter"] == "strict":
        if not ht:
            return 0, main
        if len(ht) < 2 and sum(ht.values()) < 2 and not POLITY.search(it["title"]):
            return 0, main
    return strength, main


# ---------------------------------------------------------------- модель
def build_system_prompt(cfg: dict) -> str:
    interests = "\n".join(f"- {x}" for x in cfg["interests"])
    return f"""Ти — редактор добірки про міжнародні відносини й зовнішню політику США для читача з України.

Що потрібно читачеві:
{interests}

Доступні теми (обирай рівно одну, дослівно): {", ".join(cfg["topics"])}.

Кожен рядок — матеріал: id | джерело | заголовок | анонс.

Оцінка score, ціле 0–100, — наскільки матеріал стосується міжнародних відносин або зовнішньої політики США і наскільки він вагомий:
- 80–100: рішення, переговори, угоди, санкції, військова допомога, важлива аналітика.
- 50–79: стосується теми, але вужче: заяви, огляди, другорядні події.
- 20–49: побічно (внутрішня політика чи подія за кордоном без міжнародного виміру).
- 0–19: не за темою (кримінал, спорт, культура, побут, привітання).
Оцінюй за змістом, а не за джерелом.

Відповідай лише JSON за схемою. Для кожного переданого id — рівно один запис, id копіюй без змін."""


TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "score": {"type": "integer"}, "topic": {"type": "string"}},
        "required": ["id", "score", "topic"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}


def triage(items: list[dict], cfg: dict, names: dict, spent: float) -> dict:
    """Оцінює матеріали моделлю; повертає витрати. Помилка моделі не зупиняє збір."""
    import anthropic  # імпорт тут, щоб збирач працював і без бібліотеки

    client = anthropic.Anthropic(max_retries=3, timeout=120.0)
    model = cfg["llm"]["model"]
    price = PRICES.get(model, PRICES["claude-haiku-5-5"])
    system = [{"type": "text", "text": build_system_prompt(cfg), "cache_control": {"type": "ephemeral"}}]
    cost = 0.0
    for i in range(0, len(items), TRIAGE_BATCH):
        if spent + cost >= float(cfg["llm"].get("monthly_budget_usd") or 1e9):
            log("модель зупинена: місячний бюджет вичерпано")
            break
        chunk = items[i:i + TRIAGE_BATCH]
        lines = "\n".join(f"{x['id']} | {names[x['s']]} | {x['title']} | {x['lead']}" for x in chunk)
        try:
            resp = client.messages.create(
                model=model, max_tokens=60 * len(chunk) + 200, system=system, thinking={"type": "disabled"},
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": TRIAGE_SCHEMA}},
                messages=[{"role": "user", "content": "Оціни ці матеріали:\n\n" + lines}])
            u = resp.usage
            cost += ((u.input_tokens or 0) * price[0] + (u.output_tokens or 0) * price[1]
                     + (getattr(u, "cache_read_input_tokens", 0) or 0) * price[2]
                     + (getattr(u, "cache_creation_input_tokens", 0) or 0) * price[3]) / 1e6
            res = {r["id"]: r for r in json.loads(next(b.text for b in resp.content if b.type == "text"))["items"]}
        except (anthropic.APIError, ValueError, KeyError, StopIteration) as e:
            log("модель: помилка", type(e).__name__, str(e)[:200])
            continue
        for x in chunk:
            if r := res.get(x["id"]):
                x["ai"] = max(0, min(100, int(r["score"])))
                if r["topic"] in cfg["topics"] and x["topic"] != (cfg.get("focus") or {}).get("topic"):
                    x["topic"] = r["topic"]
    return {"model": model, "cost_usd": round(cost, 4), "rated": sum("ai" in x for x in items)}


# ---------------------------------------------------------------- відбір
def stems(title: str) -> set[str]:
    return {w[:5] for w in norm_title(title).split() if len(w) > 3} - {"trump", "presi", "state", "unite", "прези", "украї"}


def balanced(items: list[dict], n: int, src: dict, score, per_source: int, src_step: float, group_step: float,
             one_per_story: bool = False) -> list[dict]:
    """Беремо найсильніше, але кожен наступний матеріал того самого джерела чи групи коштує дорожче.
    one_per_story — не брати другий матеріал про ту саму подію (три спільні слова в заголовках)."""
    left, out, by_src, by_grp = list(items), [], Counter(), Counter()
    while left and len(out) < n:
        best = max(left, key=lambda x: score(x) - src_step * by_src[x["s"]] - group_step * by_grp[src[x["s"]]["group"]])
        left.remove(best)
        if by_src[best["s"]] >= min(per_source, src[best["s"]].get("per_run", per_source)):
            continue
        if one_per_story and any(len(stems(best["title"]) & stems(o["title"])) >= 3 for o in out):
            continue
        by_src[best["s"]] += 1
        by_grp[src[best["s"]]["group"]] += 1
        out.append(best)
    return out


# ---------------------------------------------------------------- постійний архів
def kyiv_day(at: str) -> str:
    return parse_iso(at).astimezone(KYIV).strftime("%Y-%m-%d")


def read_archive(folder: Path) -> dict[str, dict]:
    """Усі місяці архіву. Пошкоджений файл зупиняє збір: краще пропустити оновлення, ніж перезаписати архів."""
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("20??-??.json"))}


def write_archive(folder: Path, archive: dict[str, dict], items: list[dict], src: dict) -> Counter:
    """Додає матеріали в місячні файли (за датою публікації в Києві). Повертає кількість новин за кожен день."""
    folder.mkdir(parents=True, exist_ok=True)
    changed: dict[str, dict] = {}
    for it in items:
        month = kyiv_day(it["at"])[:7]
        if month not in changed:
            changed[month] = {x["id"]: x for x in archive.get(month, {}).get("items", [])}
        changed[month][it["id"]] = it
    for month, by_id in changed.items():
        rows = sorted(by_id.values(), key=lambda x: (x["at"], x["id"]), reverse=True)
        # назви джерел зберігаємо тут же: якщо джерело колись приберуть зі списку, архів лишиться читабельним
        srcs = {**archive.get(month, {}).get("sources", {}),
                **{x["s"]: {"name": src[x["s"]]["name"], "group": src[x["s"]]["group"]} for x in rows if x["s"] in src}}
        archive[month] = {"version": 1, "month": month, "sources": srcs, "items": rows}
        body = ",\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in rows)
        head = json.dumps({"version": 1, "month": month, "sources": srcs}, ensure_ascii=False, separators=(",", ":"))
        tmp = folder / f"{month}.tmp"
        tmp.write_text(f'{head[:-1]},"items":[\n{body}\n]}}\n', encoding="utf-8", newline="\n")
        tmp.replace(folder / f"{month}.json")
    return Counter(kyiv_day(x["at"]) for m in archive.values() for x in m["items"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "sources.yaml"))
    ap.add_argument("--out", default="news.json")
    ap.add_argument("--no-llm", action="store_true", help="не викликати модель навіть за наявності ключа")
    args = ap.parse_args()
    t0 = time.time()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    lim, src = cfg["limits"], {s["id"]: s for s in cfg["sources"]}
    names = {k: s["name"] for k, s in src.items()}
    topics = Topics(cfg["topics"], cfg.get("focus"))
    excluded = re.compile(r"(?<![\w'])(?:" + "|".join(re.escape(w) for w in cfg["exclude_words"]) + ")", re.I)

    out_path, prev = Path(args.out), {}
    if out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
        except ValueError:
            log("попередній news.json пошкоджений — починаю з нуля")
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(KYIV).strftime("%Y-%m-%d")
    keep_from = now - dt.timedelta(days=cfg["keep_days"])
    take_from = now - dt.timedelta(days=cfg["keep_days"] if prev else cfg["first_run_days"])
    archive = read_archive(out_path.parent / "archive")
    stored = [x for m in archive.values() for x in m["items"]] + prev.get("items", [])
    # тему в центрі уваги могли додати пізніше — переглядаємо й раніше зібране (в архіві змінюється лише позначка)
    retagged = {}
    for it in stored:
        if topics.in_focus(it["title"]) and it["topic"] != topics.focus:
            it["topic"] = topics.focus
            retagged[it["id"]] = it
        if it["topic"] == topics.focus and topics.is_reaction(it["title"]) != it.get("world", False):
            it["world"] = topics.is_reaction(it["title"])
            retagged[it["id"]] = it
    known = {it["id"]: it for it in stored if it["s"] in src and parse_iso(it["at"]) >= keep_from}
    seen = dict(prev.get("seen", {}))   # уже розглянуті й відсіяні — щоб не аналізувати вдруге
    stats_prev = prev.get("stats", {})
    by_day = {k: v for k, v in stats_prev.get("taken_by_day", {}).items() if k >= (now - dt.timedelta(days=40)).strftime("%Y-%m-%d")}

    # 1. забрати списки з джерел (паралельно)
    status, fresh = {}, {}
    with cf.ThreadPoolExecutor(8) as ex:
        futs = {ex.submit(fetch_source, s): s for s in cfg["sources"]}
        for f in cf.as_completed(futs):
            s = futs[f]
            st = {"ok": True, "note": None, "fetched": 0, "last_ok": (prev.get("sources", {}).get(s["id"]) or {}).get("last_ok")}
            try:
                got, st["note"] = f.result()
                st["fetched"], st["last_ok"] = len(got), iso(now)
                for it in got:
                    it["id"], it["s"] = item_id(it["url"]), s["id"]
                    if it["id"] not in known and it["id"] not in seen:
                        fresh.setdefault(it["id"], it)
            except Exception as e:  # noqa: BLE001 — одне джерело не має валити весь збір
                st.update(ok=False, note=f"{type(e).__name__}: {str(e)[:200]}")
                log(f"[{s['id']}] помилка: {st['note']}")
            status[s["id"]] = st

    # 2. добрати дату чи заголовок зі сторінки матеріалу (для вузьких джерел — лише якщо заголовок за темою)
    for k in [k for k, x in fresh.items() if x["filter"] == "focus" and x["title"] and not topics.in_focus(x["title"])]:
        del fresh[k]
    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(enrich, [x for x in fresh.values() if not x["at"] or not x["title"]]))

    # 3. тема, стоп-слова, дублікати
    cand, reasons = [], Counter()
    titles = [(norm_title(x["title"]), x) for x in known.values()]
    for it in sorted(fresh.values(), key=lambda x: x["at"] or now):
        s = src[it["s"]]
        if not it["at"] or it["at"] > now + dt.timedelta(days=1) or len(it["title"]) < 6:
            reasons["без дати чи заголовка"] += 1
            continue   # не запам'ятовуємо: наступного разу сторінка може відкритися
        loc = it["at"].astimezone(it["at"].tzinfo)
        it["day"] = (loc.hour, loc.minute, loc.second) == (12, 0, 0) and loc.tzinfo in (KYIV, WASHINGTON)   # відомий лише день
        if it["at"] > now:   # день без години може «випередити» поточний час
            it["at"] = now
        if it["at"] < take_from:
            reasons["старе"] += 1
            continue
        for rule in s.get("kind_rules", []):
            if it["kind"] != "video" and re.search(rule["pattern"], it["url"]):
                it["kind"] = rule["kind"]
        strength, topic = relevance(it, topics)
        if excluded.search(it["title"]) or s.get("exclude_pattern") and re.search(s["exclude_pattern"], it["title"]):
            why = "стоп-слово"
        elif it["filter"] != "none" and not strength:
            why = "не за темою"
        else:
            why = None
        if why:
            reasons[why] += 1
            seen[it["id"]] = iso(it["at"])
            continue
        nt = norm_title(it["title"])
        # «Security Alert (December 28)» і «Security Alert (December 29)» одного посольства — різні повідомлення
        nums = re.findall(r"\d+", nt)
        dup = next((o for t, o in titles if not (o["s"] == it["s"] and re.findall(r"\d+", t) != nums) and abs((parse_iso(o["at"]) if isinstance(o["at"], str) else o["at"]) - it["at"]) < dt.timedelta(days=2)
                    and difflib.SequenceMatcher(None, t, nt).ratio() >= 0.85), None)
        if dup:
            reasons["дублікат"] += 1
            if dup["s"] != it["s"] and all(a["s"] != it["s"] for a in dup["also"]):
                dup["also"].append({"s": it["s"], "url": it["url"]})
            seen[it["id"]] = iso(it["at"])
            continue
        it.update(topic=topic or "Дипломатія", also=[],
                  rs=min(100, 40 + 4 * min(strength, 10) + s.get("weight", 0) + (6 if topic == "Україна" else 0)))
        titles.append((nt, it))
        cand.append(it)

    # 4. добовий ліміт: за день не більше per_day, до 14:00 — разом не більше morning (решта — на вечір).
    #    Ручні запуски кнопкою «Оновити» рахуються в той самий ліміт.
    quota = max(0, lim["per_day"] - by_day.get(today, 0))
    if prev and now.astimezone(KYIV).hour < 14:
        quota = min(quota, max(0, lim["morning"] - by_day.get(today, 0)))

    def age(x):
        return (now - (parse_iso(x["at"]) if isinstance(x["at"], str) else x["at"])).total_seconds() / 3600

    per_src = lim["per_source_run"]
    picked = balanced(cand, quota, src, lambda x: x["rs"] - 0.35 * age(x), per_src, 4, 0.3)
    picked_ids = {x["id"] for x in picked}
    for x in cand:
        if x["id"] not in picked_ids:
            reasons["понад ліміт"] += 1
            if src[x["s"]]["group"] != "world":   # заяви посольств і держав не губимо: спробуємо ще раз наступного збору
                seen[x["id"]] = iso(x["at"])
    # найперший збір наповнює архів за кілька днів — у сьогоднішній ліміт ідуть лише сьогоднішні матеріали
    by_day[today] = by_day.get(today, 0) + (len(picked) if prev else sum(x["at"].astimezone(KYIV).strftime("%Y-%m-%d") == today for x in picked))

    # 5. модель (якщо є ключ)
    month, llm = now.strftime("%Y-%m"), None
    costs = dict(stats_prev.get("cost_by_month", {}))
    if picked and os.environ.get("ANTHROPIC_API_KEY") and not args.no_llm:
        llm = triage(picked, cfg, names, costs.get(month, 0))
        costs[month] = round(costs.get(month, 0) + llm["cost_usd"], 4)
        for x in [x for x in picked if x.get("ai", 100) < cfg["llm"]["min_score"]]:
            reasons["низька оцінка моделі"] += 1
            seen[x["id"]] = iso(x["at"])
            picked.remove(x)

    # 6. зібрати стрічку й 15 матеріалів головної
    for x in picked:
        known[x["id"]] = {"id": x["id"], "s": x["s"], "kind": x["kind"], "url": x["url"], "title": x["title"], "lead": x["lead"],
                          "at": iso(x["at"]), "day": x["day"], "topic": x["topic"], "score": int(x.get("ai", x["rs"])), "also": x["also"]}
        if x["topic"] == topics.focus and topics.is_reaction(x["title"]):
            known[x["id"]]["world"] = True
    items = sorted(known.values(), key=lambda x: x["at"], reverse=True)
    days = write_archive(out_path.parent / "archive", archive, [*(x for x in retagged.values() if x["id"] not in known), *items], src)
    top = balanced(items, lim["home"], src, lambda x: x["score"] - 0.9 * age(x), 2, 12, 3, one_per_story=True)
    top.sort(key=lambda x: x["at"], reverse=True)
    for k, s in src.items():
        status[k].update(name=s["name"], group=s["group"], url=s["home"], items=sum(x["s"] == k for x in items))

    out = {
        "version": 1, "generated_at": iso(now), "schedule_kyiv": cfg["schedule_kyiv"],
        "limits": {"home": lim["home"], "per_day": lim["per_day"]}, "topics": list(cfg["topics"]), "focus": topics.focus,
        "sources": {k: status[k] for k in src}, "top": [x["id"] for x in top], "items": items,
        "keep_days": cfg["keep_days"], "days": dict(sorted(days.items())),
        "seen": {k: v for k, v in seen.items() if parse_iso(v) and parse_iso(v) >= keep_from},
        "stats": {"fetched": sum(s["fetched"] for s in status.values()), "new": len(picked), "skipped": dict(reasons),
                  "taken_by_day": by_day, "llm": llm, "cost_by_month": costs, "duration_s": round(time.time() - t0, 1)},
    }
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(out_path)
    log(f"готово: нових {len(picked)}, у стрічці {len(items)}, в архіві {sum(days.values())} за {len(days)} дн., за сьогодні {by_day[today]}/{lim['per_day']}, "
        f"відсіяно {dict(reasons)}, {out['stats']['duration_s']} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
