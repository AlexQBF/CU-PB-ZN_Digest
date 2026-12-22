#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Бот-дайджест по меди, свинцу и цинку: Telegram-каналы + RSS-сайты в ОДНОМ дайджесте.

Поток:
  1. Собирает посты из ТГ-каналов (channels.json, через t.me/s/) и записи RSS (feeds_sites.json).
  2. Отсеивает уже отправленное (sent.json) и материалы без упоминания меди/свинца/цинка
     и рынка концентратов (быстрый фильтр по ключевым словам — ИИ получает только профильное).
  3. Gemini возвращает СТРУКТУРУ (JSON): номер материала-источника, заголовок, слово под ссылку,
     описание, металлы, оценка важности. Текст сообщения собирает КОД, а не ИИ:
       - ссылка берётся из самого материала по его номеру — ИИ не может придумать URL;
       - дубли (тот же источник, тот же URL, похожий заголовок, тема из прошлых выпусков) убираются кодом;
       - слабые пункты (оценка ниже MIN_SCORE) в выпуск не попадают.
  4. Добавляет котировки LME (metals.dev), шлёт ОДНИМ сообщением в Telegram.
  5. Журналы (sent.json, recent_digests.json, last_prices.json) и архив (digests/) сохраняются
     ТОЛЬКО после успешной отправки.

Окно сбора считается от прошлого успешного выпуска (+12ч нахлёста, от 36 до 120 часов),
поэтому задержки запуска GitHub Actions и пропущенные дни не приводят к потере новостей.

Секреты (GitHub Actions Secrets):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  — токен бота и id боевого канала
  AI_API_KEY, AI_BASE_URL, AI_MODEL     — Gemini
  METALS_API_KEY                        — metals.dev (котировки LME)
Необязательные переменные:
  DRY_RUN=1    — тестовый прогон: ничего не отправляет и не сохраняет, печатает выпуск в лог
  MIN_SCORE=5  — минимальная оценка важности (1-10), с которой пункт попадает в выпуск
"""

import os
import re
import sys
import json
import time
import html
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import requests
import feedparser
from bs4 import BeautifulSoup

CHANNELS_FILE = "channels.json"
FEEDS_FILE = "feeds_sites.json"
SENT_FILE = "sent.json"
RECENT_DIGESTS_FILE = "recent_digests.json"
LAST_PRICES_FILE = "last_prices.json"  # прошлые котировки для сравнения (стрелки ↑/↓/≈)
DIGESTS_DIR = "digests"
MAX_ITEMS_TO_AI = 150
RECENT_TOPICS_KEEP = 40
SENT_IDS_KEEP = 6000
REQUEST_TIMEOUT = 25
MAX_POINTS = 8
MESSAGE_LIMIT = 4000        # запас до лимита Telegram 4096
ITEM_TEXT_LIMIT = 1200

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

AI_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_BASE = (os.environ.get("AI_BASE_URL", "").strip()
           or "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
AI_MODEL = os.environ.get("AI_MODEL", "").strip() or "gemini-2.5-flash"

METALS_API_KEY = os.environ.get("METALS_API_KEY", "").strip()  # ключ metals.dev для котировок

DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
try:
    MIN_SCORE = int(os.environ.get("MIN_SCORE", "").strip() or 5)
except ValueError:
    MIN_SCORE = 5

RU_BONUS = 1   # надбавка к важности для новостей России и СНГ

MSK = timezone(timedelta(hours=3))

# Сайты, ссылку на статью которых предпочитаем ссылке на пост в Telegram,
# если такая ссылка есть в самом посте (ничего не достраивается — только то, что пришло).
TRUSTED_LINK_DOMAINS = ("metaltorg.ru", "nedradv.ru", "prometall.info")

# Быстрый фильтр: материал идёт к ИИ, только если в нём есть хоть одно из этих слов.
RELEVANT_RE = re.compile(
    r"\bмед(ь|и|ью)\b|\bмедн|\bмедепл|\bмедно|\bсвин(ец|ц)|цинк|\bcopper|\bzinc|"
    r"\blead (price|concentrate|smelter|mine|market|output|stocks)|lead[- ]zinc|"
    r"концентрат|смелтер|плавильн|\bTC/?RC\b|treatment charge|\bLME\b|\bSHFE\b|полиметалл|катод|"
    r"УГМК|\bРМК\b|Русск\w+ медн\w+|Уралэлектромед|Удокан|Малмыж|Быстринск|Баимск|Песчанк|Ак-Суг|"
    r"Челябинск\w+ цинков\w+|\bЧЦЗ\b|Электроцинк|Дальполиметалл|Озерн\w+ ГОК|Казцинк|Kazzinc|Казахмыс|"
    r"KAZ Minerals|Алмалык|\bАГМК\b|Codelco|Freeport|Glencore|Antofagasta|Southern Copper|Teck\b|Boliden|"
    r"Nyrstar|Korea Zinc|Hindustan Zinc|Zijin|Jiangxi Copper|Tongling|Ivanhoe|First Quantum|Lundin|KGHM|"
    r"Aurubis|Escondida|Grasberg|Kamoa|Cobre Panama",
    re.IGNORECASE)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_hours_window(last_published):
    """Окно сбора: от прошлого успешного выпуска + 12ч нахлёста (не меньше 36ч, не больше 120ч).
    Если даты прошлого выпуска ещё нет — старое правило: понедельник 72ч, остальные дни 36ч."""
    try:
        last = datetime.fromisoformat(last_published)
        gap = (datetime.now(timezone.utc) - last).total_seconds() / 3600
        return int(min(120, max(36, gap + 12)))
    except Exception:
        return 72 if datetime.now(MSK).weekday() == 0 else 36


# ---------- Источник 1: Telegram-каналы ----------
def load_channels():
    data = load_json(CHANNELS_FILE, {"channels": []})
    out = []
    for ch in data.get("channels", []):
        if ch.get("enabled", True) and ch.get("username"):
            out.append({"name": ch.get("name", ch["username"]), "username": ch["username"].lstrip("@")})
    return out


def parse_post_time(wrap):
    t = wrap.select_one("time[datetime]")
    if t and t.get("datetime"):
        try:
            return datetime.fromisoformat(t["datetime"].replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def trusted_links(urls):
    """Из ссылок, реально присутствующих в материале, оставляет ссылки на статьи доверенных сайтов."""
    out = []
    for u in urls:
        u = html.unescape(u).strip().rstrip(".,;)")
        try:
            parsed = urlparse(u)
            host = (parsed.hostname or "").lower()
        except Exception:
            continue
        # только ссылки на конкретную статью: без мусорных символов, не главная и не служебные разделы
        if re.search(r"[\\<>\s]|&#", u) or parsed.path.strip("/") == "" or parsed.path.endswith("index.php"):
            continue
        if any(host == d or host.endswith("." + d) for d in TRUSTED_LINK_DOMAINS) and u not in out:
            out.append(u)
    return out


def collect_telegram(channels, cutoff, sent_ids):
    items = []
    for ch in channels:
        try:
            resp = requests.get(f"https://t.me/s/{ch['username']}", timeout=REQUEST_TIMEOUT,
                                headers={"User-Agent": "Mozilla/5.0 (DigestBot/1.0)"})
            if resp.status_code != 200:
                print(f"[!] TG @{ch['username']}: HTTP {resp.status_code}")
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
        except Exception as e:
            print(f"[!] TG {ch['name']}: ошибка — {e}")
            continue

        fresh = 0
        for wrap in soup.select(".tgme_widget_message_wrap"):
            msg = wrap.select_one(".tgme_widget_message")
            if not msg:
                continue
            post_id = msg.get("data-post", "")
            if not post_id or post_id in sent_ids:
                continue
            ts = parse_post_time(wrap)
            if ts and ts < cutoff:
                continue
            tb = wrap.select_one(".tgme_widget_message_text")
            if not tb:
                continue
            hrefs = [a.get("href", "") for a in tb.find_all("a")]
            for br in tb.find_all("br"):
                br.replace_with("\n")
            text = tb.get_text().strip()
            if not text:
                continue
            hrefs += re.findall(r"https?://[^\s<>\"']+", text)
            if len(text) > ITEM_TEXT_LIMIT:
                text = text[:ITEM_TEXT_LIMIT] + "…"
            items.append({
                "id": post_id,
                "source": ch["name"],
                "type": "Telegram-канал",
                "title": "",
                "text": text,
                "link": "https://t.me/" + post_id,
                "alt_links": trusted_links(hrefs),
                "ts": ts,
            })
            fresh += 1
        print(f"[i] TG {ch['name']}: новых {fresh}")
        time.sleep(0.3)
    return items


# ---------- Источник 2: RSS-сайты ----------
def load_feeds():
    data = load_json(FEEDS_FILE, {"feeds": []})
    out = []
    for it in data.get("feeds", []):
        if it.get("enabled", True) and it.get("url"):
            out.append({"name": it.get("name", it["url"]), "url": it["url"]})
    return out


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


def collect_rss(feeds, cutoff, sent_ids):
    items = []
    for feed in feeds:
        try:
            resp = requests.get(feed["url"], timeout=REQUEST_TIMEOUT,
                                headers={"User-Agent": "Mozilla/5.0 (DigestBot/1.0)"})
            parsed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"[!] RSS {feed['name']}: ошибка — {e}")
            continue
        got = len(parsed.entries)
        if got == 0:
            print(f"[!] RSS {feed['name']}: лента не отдала записей (HTTP {resp.status_code}, "
                  f"{len(resp.content)} байт) — источник фактически не работает")
            continue
        fresh = 0
        for entry in parsed.entries:
            eid = entry.get("link") or entry.get("id") or f"{feed['name']}:{entry.get('title','')}"
            if eid in sent_ids:
                continue
            ts = entry_time(entry)
            if ts and ts < cutoff:
                continue
            title = html.unescape(entry.get("title", "").strip())
            summary = html.unescape(re.sub(r"<[^>]+>", "", entry.get("summary", ""))).strip()
            if len(summary) > ITEM_TEXT_LIMIT:
                summary = summary[:ITEM_TEXT_LIMIT] + "…"
            items.append({
                "id": eid,
                "source": feed["name"],
                "type": "сайт",
                "title": title,
                "text": summary,
                "link": entry.get("link", ""),
                "alt_links": [],
                "ts": ts,
            })
            fresh += 1
        print(f"[i] RSS {feed['name']}: получено {got}, новых {fresh}")
        time.sleep(0.3)
    return items


def collect_all(hours):
    """Возвращает (профильные материалы для ИИ, id ВСЕХ собранных материалов, журнал отправленного)."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    sent_list = [i for i in load_json(SENT_FILE, {"ids": []}).get("ids", []) if i]
    sent_ids = set(sent_list)

    channels = load_channels()
    feeds = load_feeds()
    print(f"[i] Источники: {len(channels)} ТГ-каналов + {len(feeds)} сайтов. Окно {hours}ч. В памяти: {len(sent_ids)}")

    tg_items = collect_telegram(channels, cutoff, sent_ids)
    rss_items = collect_rss(feeds, cutoff, sent_ids)
    all_items = tg_items + rss_items
    all_ids = [p["id"] for p in all_items if p["id"]]

    relevant = [p for p in all_items if RELEVANT_RE.search(p["title"] + " " + p["text"])]
    print(f"[i] Итого новых: {len(all_items)} (ТГ {len(tg_items)} + сайты {len(rss_items)}), "
          f"из них профильных (медь/свинец/цинк/концентраты): {len(relevant)}")
    if len(relevant) > MAX_ITEMS_TO_AI:
        floor = datetime.min.replace(tzinfo=timezone.utc)
        relevant.sort(key=lambda p: p["ts"] or floor, reverse=True)
        relevant = relevant[:MAX_ITEMS_TO_AI]
        print(f"[i] Профильных больше лимита — к ИИ идут {MAX_ITEMS_TO_AI} самых свежих")
    return relevant, all_ids, sent_list


# ---------- Обработка через Gemini ----------
AI_SYSTEM = (
    "Ты — редактор ежедневного дайджеста «Главное за день» по рынку МЕДИ, СВИНЦА и ЦИНКА. "
    "Тебе дают пронумерованные материалы из Telegram-каналов и отраслевых сайтов и список тем прошлых выпусков. "
    "Твоя задача — отобрать значимые новости и вернуть их в виде JSON.\n\n"

    "АУДИТОРИЯ: менеджеры среднего звена и чуть выше в российской горнодобывающей (золотодобывающей) компании, "
    "у которой есть направление КОНЦЕНТРАТОВ меди, свинца и цинка и работа со СМЕЛТЕРАМИ (плавильными заводами). "
    "Читателю нужно быть в контексте: что влияет на доступность и цену сырья, условия переработки, логистику и "
    "регулирование, и ОБЯЗАТЕЛЬНО — что происходит в России и СНГ: производители, проекты, лицензии и аукционы, "
    "решения властей, налоги и пошлины, перевозки, аварии и остановки. Мировой рынок трёх металлов нужен как "
    "контекст. Пиши так, чтобы понял управленец, а не узкий технолог: без лишнего жаргона, редкие термины "
    "и малоизвестные компании поясняй парой слов (чья компания, какая страна или регион).\n\n"

    "ТОЛЬКО ПЕРЕДАННЫЕ МАТЕРИАЛЫ: используй исключительно факты, компании, цифры и события из материалов ниже. "
    "Категорически запрещено добавлять что-либо из своих знаний или памяти. Не добавляй оценок, прогнозов и "
    "«последствий для рынка», которых нет в материале. Если подходящего нет — верни пустой список. "
    "Лучше пустой список, чем одна придуманная новость.\n\n"

    "ФИЛЬТР ТЕМЫ: только медь, свинец и цинк — руда, концентрат, черновой и рафинированный металл. "
    "Выбрасывай золото, серебро, МПГ, никель, алюминий, олово, сталь, уголь, нефть, газ, алмазы, редкозёмы. "
    "Если медь/свинец/цинк упомянуты попутно, а суть про другое — не бери. "
    "Изделия и дальние переделы (кабель, прокат, трубы, аккумуляторы, оцинковка) бери, только если новость "
    "прямо меняет спрос или предложение самого металла в заметном масштабе.\n\n"

    "ТОЛЬКО НОВОСТИ: что-то произошло, изменилось, решено, запущено, остановлено, подписано, опубликовано. "
    "Реклама, вакансии, анонсы конференций, обучающие и технические тексты, поздравления, исторические справки, "
    "частные мнения без нового факта — не брать.\n\n"

    "ОЦЕНКА ВАЖНОСТИ (поле score, целое 1–10) — глазами трейдера концентратов:\n"
    "9–10: бенчмарк или резкое движение TC/RC; остановка, авария, запуск или крупный ремонт смелтера либо "
    "крупного рудника; запрет, пошлина, квота на экспорт/импорт концентрата или руды; крупный контракт на "
    "концентрат; форс-мажор; явный дефицит или профицит сырья.\n"
    "7–8: сильное движение цен меди/свинца/цинка с понятной причиной; данные по складам LME/SHFE; пересмотр "
    "прогноза крупным банком или отраслевым агентством (ICSG, ILZSG); производственные результаты и планы "
    "крупных производителей; решения властей РФ и СНГ по налогам, лицензиям, тарифам, логистике сырья; M&A.\n"
    "5–6: значимые проекты и лицензии (запасы, CAPEX, сроки), региональная статистика производства, "
    "заметные новости средних компаний.\n"
    "3–4: проходное — мелкие штрафы и проверки без остановки работы, назначения, локальные новости "
    "юниоров, рядовые колебания цены за день без причины.\n"
    "1–2: почти не по теме, криминальная хроника (кражи кабеля), пиар.\n"
    "Не завышай оценки, чтобы набрать выпуск. Сильный выпуск из 3 пунктов лучше слабого из 8.\n"
    "РОССИЯ И СНГ: для каждого пункта укажи регион события (поле region): RU — Россия, CIS — страны СНГ, "
    "WORLD — остальной мир. Российские и СНГ-новости по меди, свинцу и цинку не отсекай как «локальные»: "
    "если событие заметно в масштабе российской отрасли (крупный производитель, значимое месторождение, "
    "решение федеральных или региональных властей, тарифы и логистика), оно заслуживает места в выпуске.\n\n"

    "ДУБЛИ: одно событие часто приходит из нескольких источников с разными формулировками и цифрами. "
    "Объединяй их в ОДИН пункт и перечисли номера всех таких материалов в src (первым — самый содержательный). "
    "Никогда не возвращай два пункта об одном событии и никогда не пиши служебных пометок вроде "
    "«дубль», «объединено», «см. выше».\n"
    "ПОВТОРЫ ПО ДНЯМ: если тема уже есть в списке прошлых выпусков — не бери её, кроме случая реально НОВОГО "
    "развития (новая цифра, новое решение, новый этап). Тогда в заголовке и тексте пиши именно новое.\n\n"

    "ЗАГОЛОВОК (title): одно предложение до ~110 знаков, из которого сразу ясно, КТО и ЧТО сделал или что "
    "произошло, желательно с ключевой цифрой. С глаголом. Не обрубок из двух слов и не пересказ пресс-релиза. "
    "Без точки в конце, без кавычек-ёлочек вокруг всего заголовка, без тегов.\n"
    "СЛОВО ДЛЯ ССЫЛКИ (link_word): одно слово ИЗ заголовка, скопированное буква в букву, — предпочтительно "
    "глагол («остановил», «выросли», «запустит»), иначе главное существительное.\n"
    "ОПИСАНИЕ (text): 1–3 предложения, до ~350 знаков. Не повторяй заголовок. Дай то, чего в заголовке нет: "
    "цифры, объёмы, сроки, причину, участников, географию. Сохраняй точные цифры, названия и даты из "
    "материала. Если добавить по существу нечего — одно ёмкое предложение. Без воды и общих фраз "
    "(«это важно для отрасли», «эксперты отмечают»). Без тегов и ссылок.\n"
    "Язык — русский, деловой, без канцелярита; зарубежные материалы переводи, названия компаний оставляй "
    "в оригинале. Единицы и валюты — как в источнике.\n\n"

    "БАЛАНС: не набирай выпуск из однотипных пунктов (несколько прогнозов цены или несколько новостей одной "
    "компании — объединяй или оставляй сильнейший). При прочих равных следи, чтобы были представлены и медь, "
    "и свинец, и цинк. Не больше 10 пунктов в ответе.\n\n"

    "ФОРМАТ ОТВЕТА — строго один JSON-объект, без пояснений и без Markdown:\n"
    "{\"items\": [{\"src\": [12, 40], \"title\": \"...\", \"link_word\": \"...\", \"text\": \"...\", "
    "\"metals\": [\"Cu\"], \"region\": \"RU\", \"score\": 8}]}\n"
    "src — номера материалов в квадратных скобках из списка ниже; metals — из набора Cu, Pb, Zn; "
    "region — RU, CIS или WORLD. "
    "Если значимого нет — верни {\"items\": []}."
)


def build_user_prompt(items, recent_topics, hours):
    today = datetime.now(MSK)
    blocks = []
    for i, p in enumerate(items, 1):
        when = p["ts"].astimezone(MSK).strftime("%d.%m %H:%M") if p.get("ts") else "дата неизвестна"
        head = f"[{i}] {p['type']} | {p['source']} | {when} МСК"
        if p["title"]:
            head += f"\nЗаголовок: {p['title']}"
        head += f"\nТекст: {p['text']}"
        blocks.append(head)
    user = (f"Сегодня {today.strftime('%d.%m.%Y')}. Материалы за последние ~{hours} часов "
            f"({len(items)} шт.).\n\nМАТЕРИАЛЫ:\n\n" + "\n\n".join(blocks))
    if recent_topics:
        user += "\n\nТЕМЫ ПРОШЛЫХ ВЫПУСКОВ (не повторять без нового развития):\n" + \
                "\n".join(f"- {t}" for t in recent_topics)
    return user


def call_ai(user):
    """Запрос к ИИ с повторами. Возвращает сырой текст ответа."""
    payload = {"model": AI_MODEL, "messages": [
        {"role": "system", "content": AI_SYSTEM}, {"role": "user", "content": user}],
        "temperature": 0.2, "response_format": {"type": "json_object"}}
    backoff = [30, 60, 90]
    last_err = None
    total = len(backoff) + 1
    for attempt in range(1, total + 1):
        try:
            resp = requests.post(f"{AI_BASE}/chat/completions",
                                 headers={"Authorization": f"Bearer {AI_KEY}", "Content-Type": "application/json"},
                                 json=payload, timeout=180)
            if resp.status_code == 400 and "response_format" in payload:
                # модель/endpoint не принимает JSON-режим — повторяем без него (формат задан и в инструкции)
                print(f"[i] ИИ отклонил JSON-режим ({resp.text[:150]}), повторяю без него")
                payload.pop("response_format")
                resp = requests.post(f"{AI_BASE}/chat/completions",
                                     headers={"Authorization": f"Bearer {AI_KEY}",
                                              "Content-Type": "application/json"},
                                     json=payload, timeout=180)
            if resp.status_code >= 500 or resp.status_code == 429:
                last_err = f"HTTP {resp.status_code} {resp.text[:200]}"
                if attempt <= len(backoff):
                    print(f"[i] ИИ ответил {resp.status_code}, попытка {attempt}/{total}, жду {backoff[attempt-1]}с…")
                    time.sleep(backoff[attempt-1])
                continue
            if not resp.ok:
                raise RuntimeError(f"ИИ вернул HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            usage = data.get("usage") or {}
            if usage:
                print(f"[i] ИИ: токены запрос {usage.get('prompt_tokens')}, ответ {usage.get('completion_tokens')}")
            return (data["choices"][0]["message"].get("content") or "").strip()
        except requests.exceptions.RequestException as e:
            last_err = str(e)
            if attempt <= len(backoff):
                print(f"[i] Сбой ИИ ({attempt}/{total}): {e}, жду {backoff[attempt-1]}с…")
                time.sleep(backoff[attempt-1])
    raise RuntimeError(f"ИИ недоступен после {total} попыток: {last_err}")


def parse_ai_json(raw):
    """Достаёт список пунктов из ответа ИИ. Возвращает list или None, если ответ не разобрать."""
    if not raw:
        return None
    if raw.strip() == "НЕТ_НОВОСТЕЙ":
        return []
    txt = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw.strip())
    for candidate in (txt, txt[txt.find("{"):txt.rfind("}") + 1], txt[txt.find("["):txt.rfind("]") + 1]):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            data = data.get("items")
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    return None


def get_ai_points(items, recent_topics, hours):
    user = build_user_prompt(items, recent_topics, hours)
    for attempt in (1, 2):
        raw = call_ai(user)
        points = parse_ai_json(raw)
        if points is not None:
            return points
        print(f"[!] Ответ ИИ не похож на JSON (попытка {attempt}/2): {raw[:300]}")
    raise RuntimeError("ИИ дважды вернул ответ не в формате JSON")


# ---------- Проверка и сборка выпуска кодом ----------
def norm_tokens(s):
    """Грубая нормализация заголовка для сравнения: слова от 4 букв, обрезанные до 5 символов, и числа."""
    s = re.sub(r"<[^>]+>", " ", s or "").lower().replace("ё", "е")
    out = set()
    for w in re.findall(r"[a-zа-я]+|\d+", s):
        if w.isdigit():
            out.add(w)
        elif len(w) >= 4:
            out.add(w[:5])
    return out


def similarity(a, b):
    """Доля общих слов относительно более короткого заголовка (0..1)."""
    if len(a) < 4 or len(b) < 4:
        return 0.0   # слишком короткие заголовки не сравниваем — высок риск ложного совпадения
    return len(a & b) / min(len(a), len(b))


def plain(s, limit):
    """Текст от ИИ: без тегов, служебных пометок и лишних пробелов."""
    s = re.sub(r"</?(?:b|i|u|s|a|br|p|strong|em|code)(?:\s[^>]*)?/?>", "", str(s or ""), flags=re.IGNORECASE)
    s = re.sub(r"\[\d+(?:\s*,\s*\d+)*\]", "", s)           # номера материалов вида [12]
    s = re.sub(r"\s+", " ", s).strip().strip("*").strip()
    if len(s) > limit:
        cut = s[:limit]
        dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        s = cut[:dot + 1] if dot > limit * 0.5 else cut.rsplit(" ", 1)[0] + "…"
    return s


SERVICE_RE = re.compile(r"дубл|объединен|см\.\s*выше|предыдущ\w+ пункт", re.IGNORECASE)


def pick_link(srcs, items):
    """Ссылка берётся только из самих материалов: сначала статья сайта, затем пост Telegram."""
    for n in srcs:
        p = items[n - 1]
        if p["type"] == "сайт" and p["link"]:
            return p["link"]
    for n in srcs:
        if items[n - 1]["alt_links"]:
            return items[n - 1]["alt_links"][0]
    for n in srcs:
        if items[n - 1]["link"]:
            return items[n - 1]["link"]
    return ""


def validate_points(raw_points, items, recent_topics):
    """Отсев некачественных пунктов. Возвращает список готовых пунктов, отсортированный по важности."""
    recent_tok = [norm_tokens(t) for t in recent_topics]
    good, used_src, used_urls = [], set(), set()

    scored = []
    for order, pt in enumerate(raw_points):
        try:
            score = int(float(pt.get("score", 0)))
        except Exception:
            score = 0
        score = max(0, min(10, score))
        region = str(pt.get("region", "")).strip().upper()
        if region in ("RU", "CIS") and score >= MIN_SCORE - 1:
            score = min(10, score + RU_BONUS)   # читателю важно быть в российском контексте
        scored.append((-score, order, score, pt))
    scored.sort(key=lambda x: (x[0], x[1]))

    for _, _, score, pt in scored:
        title = plain(pt.get("title"), 160).rstrip(".")
        text = plain(pt.get("text"), 420)
        label = title[:70]
        src = pt.get("src")
        if isinstance(src, (int, float, str)):
            src = [src]
        srcs = []
        for n in src or []:
            try:
                n = int(n)
            except Exception:
                continue
            if 1 <= n <= len(items) and n not in srcs:
                srcs.append(n)

        if not title or not text:
            print(f"[-] Отброшен (нет заголовка или описания): {label}")
            continue
        if not srcs:
            print(f"[-] Отброшен (нет ссылки на материал-источник — возможна выдумка): {label}")
            continue
        if SERVICE_RE.search(text) and len(text) < 80 or SERVICE_RE.search(title):
            print(f"[-] Отброшен (служебная пометка вместо новости): {label}")
            continue
        metals = {str(m).strip().capitalize() for m in (pt.get("metals") or [])} & {"Cu", "Pb", "Zn"}
        if not metals:
            print(f"[-] Отброшен (не медь/свинец/цинк): {label}")
            continue
        if score < MIN_SCORE:
            print(f"[-] Отброшен (важность {score} < {MIN_SCORE}): {label}")
            continue
        if srcs[0] in used_src:
            print(f"[-] Отброшен (тот же материал уже в выпуске): {label}")
            continue
        tok = norm_tokens(title)
        if any(similarity(tok, g["tok"]) >= 0.6 for g in good):
            print(f"[-] Отброшен (дубль пункта в этом выпуске): {label}")
            continue
        if any(similarity(tok, r) >= 0.8 for r in recent_tok):
            print(f"[-] Отброшен (тема уже была в прошлых выпусках): {label}")
            continue
        url = pick_link(srcs, items)
        if url and url in used_urls:
            print(f"[-] Отброшен (та же ссылка уже в выпуске): {label}")
            continue

        used_src.update(srcs)
        if url:
            used_urls.add(url)
        good.append({"title": title, "text": text, "url": url, "score": score, "tok": tok,
                     "link_word": plain(pt.get("link_word"), 40), "metals": sorted(metals),
                     "region": str(pt.get("region", "")).strip().upper()})
        if len(good) >= MAX_POINTS:
            break

    print(f"[i] ИИ предложил {len(raw_points)} пунктов, после проверки в выпуске {len(good)}: "
          + ", ".join(f"{g['score']}{'·РФ/СНГ' if g['region'] in ('RU', 'CIS') else ''}" for g in good))
    return good


def render_point(pt):
    title, url, word = pt["title"], pt["url"], pt["link_word"]
    esc = lambda s: html.escape(s, quote=False)
    if url:
        m = re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", title) if word else None
        if not m:
            # слово не найдено в заголовке — ставим ссылку на первое слово со строчной буквы (обычно глагол)
            m = re.search(r"(?<!\w)[а-яёa-z]{4,}(?!\w)", title) or re.search(r"\w+", title)
        if m:
            a, b = m.span()
            title_html = (esc(title[:a]) + f'<a href="{html.escape(url, quote=True)}">' +
                          esc(title[a:b]) + "</a>" + esc(title[b:]))
        else:
            title_html = esc(title)
    else:
        title_html = esc(title)
    return f"🔸 <b>{title_html}</b>\n{esc(pt['text'])}"


def build_body(points, header, tail):
    """Собирает текст выпуска; если не влезает в одно сообщение — убирает наименее важные пункты с конца."""
    pts = list(points)
    while True:
        body = "\n\n".join(render_point(p) for p in pts)
        if len(header) + len(body) + len(tail) <= MESSAGE_LIMIT or len(pts) <= 1:
            return body, pts
        dropped = pts.pop()
        print(f"[i] Выпуск не влезал в одно сообщение — убран последний пункт ({dropped['title'][:60]}…)")


# ---------- Котировки меди/свинца/цинка (metals.dev, LME, $/тонна) ----------
def fetch_prices():
    """Возвращает (текстовый блок, текущие цены) или (None, None). Цены на диск НЕ пишет —
    это делает main() после успешной отправки, чтобы стрелки сравнивали с опубликованным выпуском."""
    if not METALS_API_KEY:
        return None, None
    try:
        r = requests.get("https://api.metals.dev/v1/latest",
                         params={"api_key": METALS_API_KEY, "currency": "USD", "unit": "mt"},
                         timeout=REQUEST_TIMEOUT)
        if not r.ok:
            print(f"[!] metals.dev: HTTP {r.status_code} {r.text[:200]}")
            return None, None
        data = r.json()
        metals = data.get("metals", {}) or {}
        cur = {
            "copper": metals.get("lme_copper"),
            "lead": metals.get("lme_lead"),
            "zinc": metals.get("lme_zinc"),
        }
        if all(v is None for v in cur.values()):
            print(f"[!] metals.dev: нет цен LME. Ответ: {str(data)[:200]}")
            return None, None

        prev = load_json(LAST_PRICES_FILE, {})

        def arrow(name):
            now, was = cur.get(name), prev.get(name)
            if now is None or was is None or not was:
                return ""  # не с чем сравнивать (первый запуск)
            pct = (now - was) / was * 100
            if abs(pct) < 0.05:
                return " ≈"  # изменение меньше 0,05% — не показываем «+0.0%»
            sign = "↑" if now > was else "↓"
            return f" {sign} ({pct:+.1f}%)"

        ts = (data.get("timestamps", {}) or {}).get("metal", "")
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(MSK).strftime("%d.%m.%Y")
        except Exception:
            d = datetime.now(MSK).strftime("%d.%m.%Y")

        def fmt(v):
            return f"{v:,.0f}".replace(",", " ") if v else "—"

        lines = ["\n———", f"<i>Котировки LME на {d}</i>"]
        if cur["copper"] is not None:
            lines.append(f"<i>Медь: {fmt(cur['copper'])} $/т{arrow('copper')}</i>")
        if cur["lead"] is not None:
            lines.append(f"<i>Свинец: {fmt(cur['lead'])} $/т{arrow('lead')}</i>")
        if cur["zinc"] is not None:
            lines.append(f"<i>Цинк: {fmt(cur['zinc'])} $/т{arrow('zinc')}</i>")

        return "\n".join(lines), {k: v for k, v in cur.items() if v is not None}
    except Exception as e:
        print(f"[!] metals.dev: ошибка — {e}")
        return None, None


# ---------- Отправка ----------
def send_to_telegram(text):
    """Отправляет выпуск. Возвращает True, только если Telegram принял всё сообщение."""
    if DRY_RUN or not TG_TOKEN or not TG_CHAT:
        why = "тестовый прогон (DRY_RUN)" if DRY_RUN else "нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID"
        print(f"[i] {why} — в канал НЕ отправлено. Текст выпуска:\n" + "-" * 40)
        print(text)
        print("-" * 40)
        return False
    LIMIT = 4096
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > LIMIT:
            if cur: chunks.append(cur); cur = ""
            chunks.append(line[:LIMIT]); line = line[LIMIT:]
        if len(cur) + len(line) + 1 > LIMIT:
            chunks.append(cur); cur = line
        else:
            cur = cur + "\n" + line if cur else line
    if cur: chunks.append(cur)
    ok = True
    for chunk in chunks:
        try:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                              data={"chat_id": TG_CHAT, "text": chunk, "parse_mode": "HTML",
                                    "disable_web_page_preview": "true"}, timeout=30)
            if r.status_code == 400 and "parse" in r.text.lower():
                # Telegram не разобрал разметку — отправляем тот же текст без тегов, чтобы выпуск не пропал
                print(f"[!] Telegram не принял HTML ({r.text[:200]}), отправляю без разметки")
                r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                  data={"chat_id": TG_CHAT, "text": html.unescape(re.sub(r"<[^>]+>", "", chunk)),
                                        "disable_web_page_preview": "true"}, timeout=30)
            if not r.ok:
                print(f"[!] Ошибка отправки: {r.status_code} {r.text[:300]}")
                ok = False
        except requests.exceptions.RequestException as e:
            print(f"[!] Ошибка отправки: {e}")
            ok = False
        time.sleep(1)
    return ok


def main():
    now_msk = datetime.now(MSK)
    months = ["января","февраля","марта","апреля","мая","июня",
              "июля","августа","сентября","октября","ноября","декабря"]
    date_ru = f"{now_msk.day} {months[now_msk.month-1]} {now_msk.year}"
    header = f"<b>🪙 Главное за день · {date_ru}</b>\n\n"

    recent = load_json(RECENT_DIGESTS_FILE, {"topics": []})
    recent_topics = recent.get("topics", [])
    hours = get_hours_window(recent.get("last_published"))
    items, all_ids, sent_list = collect_all(hours)

    ai_failed = False
    points = []
    notice = ""
    if not items:
        # Профильных материалов нет — ИИ не вызываем, иначе он выдумает новости из своих знаний.
        print("[i] Профильных материалов нет — ИИ не вызываем, отправляем уведомление.")
        notice = "За период новых новостей по меди, свинцу и цинку не найдено."
    elif AI_KEY:
        try:
            raw_points = get_ai_points(items, recent_topics, hours)
            points = validate_points(raw_points, items, recent_topics)
            if not points:
                notice = "За период существенных новостей по меди, свинцу и цинку не найдено."
        except Exception as e:
            print(f"[!] Ошибка ИИ: {e}")
            ai_failed = True
            notice = ("⚠️ Дайджест временно недоступен: сервис ИИ перегружен. "
                      "Следующая попытка — в очередном запуске.")
    else:
        ai_failed = True
        notice = "⚠️ Не задан AI_API_KEY."

    # котировки LME в конец — ВСЕГДА (даже если новостей нет), кроме случая сбоя ИИ
    prices_block, prices_now = "", None
    if not ai_failed:
        block, prices_now = fetch_prices()
        if block:
            prices_block = "\n" + block

    if points:
        body, points = build_body(points, header, prices_block)
    else:
        body = notice

    sent_ok = send_to_telegram(header + body + prices_block)

    if DRY_RUN:
        print("[i] Тестовый прогон: журналы и архив не изменены.")
        return
    if not sent_ok:
        print("[!] Выпуск не отправлен — журналы не изменены, материалы попадут в следующий запуск.")
        sys.exit(1)
    if ai_failed:
        print("[i] Сбой ИИ: материалы не помечены как отправленные и попадут в следующий запуск.")
        return

    # --- всё ниже выполняется только после успешной публикации ---
    known = set(sent_list)
    sent_list += [i for i in dict.fromkeys(all_ids) if i not in known]
    save_json(SENT_FILE, {"ids": sent_list[-SENT_IDS_KEEP:]})   # отбрасываются самые старые

    if prices_now:
        save_json(LAST_PRICES_FILE, prices_now)

    if points:
        os.makedirs(DIGESTS_DIR, exist_ok=True)
        path = os.path.join(DIGESTS_DIR, now_msk.strftime("%Y-%m-%d") + ".md")
        if os.path.exists(path):   # второй выпуск за день не затирает первый
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"\n\n---\n\n# Дайджест {date_ru} (выпуск {now_msk.strftime('%H:%M')} МСК)\n\n" + body)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"# Дайджест {date_ru}\n\n" + body)
        recent_topics = (recent_topics + [p["title"] for p in points])[-RECENT_TOPICS_KEEP:]

    save_json(RECENT_DIGESTS_FILE, {"topics": recent_topics,
                                    "last_published": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    print("[i] Готово.")


if __name__ == "__main__":
    main()
