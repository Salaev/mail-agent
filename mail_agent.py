#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Фоновый почтовый помощник для mail.ru (Raspberry Pi, systemd timer).

Только стандартная библиотека Python 3.11+: imaplib, email, sqlite3,
urllib.request, zoneinfo, json, fcntl.

Режимы:
  mail_agent.py run [--dry-run]   — основной проход по таймеру (раз в 60 минут)
  mail_agent.py digest [--dry-run]— принудительно отправить сводку
  mail_agent.py test-telegram     — тестовое сообщение в Telegram
  mail_agent.py status            — состояние БД
"""
from __future__ import annotations

import argparse
import base64
import email
import fcntl
import html as html_mod
import imaplib
import json
import os
import random
import re
import socket
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from zoneinfo import ZoneInfo

DEFAULT_CONFIG = os.environ.get("MAIL_AGENT_CONFIG", "/etc/mail-agent/config.json")
DEFAULT_STATE_DIR = os.environ.get("MAIL_AGENT_STATE_DIR", "/var/lib/mail-agent")

DEFAULT_AUTO_LOCAL = (
    r"^(no-?reply|noreply|robot|inform|informant|notice|notify|service|support|info|"
    r"mailer|news|marketing|digest|promo|offers|billing|account-security|security|"
    r"orders|shop|tickets|checkin|webmaster|updates|welcome|recommendations|admin|"
    r"bonus|sales|hr|internet|lab|login|doc|rbs|tconfapp|rosbankdominformation|"
    r"ipoteka|echeck|report|client|cardretail|sf)([-_.@0-9]|$)"
)


# --------------------------------------------------------------------------- utils

def log(*a):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def short(s, n):
    s = (s or "").strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def tz_of(cfg):
    return ZoneInfo(cfg.get("schedule", {}).get("timezone", "Europe/Moscow"))


def sql_dt(dt):
    """datetime -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC, лексикографически сравнимо)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_sql_dt(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        try:
            d = datetime.fromisoformat(s)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except Exception:
            return None


# ------------------------------------------------------------------- IMAP UTF-7

def imap_utf7_encode(s: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            b64 = base64.b64encode("".join(buf).encode("utf-16-be")).decode("ascii").rstrip("=")
            out.append("&" + b64.replace("/", ",") + "-")
            buf.clear()

    for ch in s:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def imap_utf7_decode(s: str) -> str:
    res, i, n = [], 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "&":
            j = s.find("-", i + 1)
            if j == -1:
                res.append(s[i:])
                break
            if j == i + 1:
                res.append("&")
                i = j + 1
                continue
            b64 = s[i + 1 : j].replace(",", "/")
            b64 += "=" * ((4 - len(b64) % 4) % 4)
            try:
                res.append(base64.b64decode(b64).decode("utf-16-be"))
            except Exception:
                res.append(s[i : j + 1])
            i = j + 1
        else:
            res.append(ch)
            i += 1
    return "".join(res)


def quote_mailbox(name: str) -> str:
    enc = imap_utf7_encode(name)
    if re.fullmatch(r"[A-Za-z0-9._/-]+", enc):
        return enc
    return '"%s"' % enc


def acct_folder(cfg, name):
    """Переводит путь папки с «/» в разделитель ящика (imap.separator, напр. «|» у Яндекса)."""
    sep = ((cfg.get("imap", {}) or {}).get("separator") or "/")
    if not name or sep == "/":
        return name
    return name.replace("/", sep)


# -------------------------------------------------------------------------- config

def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# -------------------------------------------------------------------------- sqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS messages (
  uid INTEGER NOT NULL,
  folder TEXT NOT NULL,
  message_id TEXT,
  date TEXT,
  sender TEXT,
  sender_name TEXT,
  subject TEXT,
  category TEXT,
  summary TEXT,
  importance INTEGER DEFAULT 0,
  needs_reply INTEGER DEFAULT 0,
  notified INTEGER DEFAULT 0,
  processed_at TEXT,
  PRIMARY KEY (folder, uid)
);
CREATE INDEX IF NOT EXISTS idx_msg_date ON messages(date);
CREATE INDEX IF NOT EXISTS idx_msg_proc ON messages(processed_at);
CREATE TABLE IF NOT EXISTS alerts (message_id TEXT PRIMARY KEY, sent_at TEXT);
"""


def state_dir_of(cfg):
    return cfg.get("state_dir") or DEFAULT_STATE_DIR


def db_open(cfg, create=True):
    sdir = state_dir_of(cfg)
    path = os.path.join(sdir, "state.db")
    if not create and not os.path.exists(path):
        return None
    if create:
        os.makedirs(sdir, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    con.commit()
    return con


def meta_get(con, key):
    if con is None:
        return None
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def meta_set(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(value)))


class AlreadyRunning(Exception):
    pass


def acquire_lock(cfg):
    sdir = state_dir_of(cfg)
    os.makedirs(sdir, exist_ok=True)
    fh = open(os.path.join(sdir, ".lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise AlreadyRunning()
    return fh


# ---------------------------------------------------------------------------- IMAP

class ImapClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mail = None

    def connect(self, retries=3):
        im = self.cfg["imap"]
        last = None
        for attempt in range(retries):
            try:
                socket.setdefaulttimeout(40)
                m = imaplib.IMAP4_SSL(
                    im.get("host", "imap.mail.ru"),
                    int(im.get("port", 993)),
                    ssl_context=ssl.create_default_context(),
                )
                try:
                    m.xatom("ID", '("name" "mail-agent" "version" "1.0" "vendor" "mail-agent")')
                except Exception:
                    pass
                m.login(im["user"], im["password"])
                self.mail = m
                return m
            except Exception as e:  # noqa: BLE001
                last = e
                log("IMAP connect attempt %d failed: %r" % (attempt + 1, e)[:200])
                time.sleep(2 * (attempt + 1))
        raise last

    def close(self):
        if self.mail is not None:
            try:
                self.mail.logout()
            except Exception:
                pass
            self.mail = None


def select_folder(mail, name, readonly=True):
    typ, dat = mail.select(quote_mailbox(name), readonly=readonly)
    if typ != "OK":
        raise RuntimeError("SELECT %s failed: %r" % (name, dat))
    return dat


def response_value(mail, key):
    try:
        _typ, dat = mail.response(key)
        if dat and dat[0] is not None:
            return dat[0].decode() if isinstance(dat[0], bytes) else str(dat[0])
    except Exception:
        pass
    return None


def uid_search(mail, criteria):
    typ, dat = mail.uid("SEARCH", None, criteria)
    if typ != "OK":
        raise RuntimeError("SEARCH %r failed: %r" % (criteria, dat))
    if not dat or not dat[0]:
        return []
    return [int(x) for x in dat[0].split()]


def _fetch_parts(dat):
    """Пары (meta_bytes, literal|None) из ответа imaplib FETCH."""
    items = []
    for it in dat or []:
        if isinstance(it, tuple):
            items.append((it[0] if isinstance(it[0], (bytes, bytearray)) else str(it[0]).encode(), it[1]))
        elif isinstance(it, (bytes, bytearray)):
            s = bytes(it).strip()
            if s:
                items.append((s, None))
    return items


def _biggest_literal(dat):
    best = b""
    for _meta, lit in _fetch_parts(dat):
        if lit is not None and len(lit) > len(best):
            best = lit
    return best


def ensure_folder(mail, name):
    """Проверяет/создаёт папку по пути (modified UTF-7)."""
    try:
        typ, dat = mail.list('""', quote_mailbox(name))
        if typ == "OK" and dat and dat[0]:
            return True
    except Exception:
        pass
    try:
        typ, dat = mail.create(quote_mailbox(name))
        if typ == "OK":
            log("создана папка: %s" % name)
            return True
        log("не удалось создать папку %s: %s %r" % (name, typ, dat))
    except Exception as e:  # noqa: BLE001
        log("ошибка create %s: %r" % (name, e))
    return False


def imap_move(mail, uids, dest_name):
    """Перемещает UID из текущей открытой папки в dest_name (MOVE, fallback COPY+DELETE)."""
    if not uids:
        return True
    uidlist = ",".join(str(u) for u in uids)
    dest = quote_mailbox(dest_name)
    try:
        typ, dat = mail.uid("MOVE", uidlist, dest)
        if typ == "OK":
            return True
        log("MOVE не сработал: %s %r" % (typ, dat))
    except Exception as e:  # noqa: BLE001
        log("MOVE исключение: %r" % (e,))
    # fallback
    try:
        typ, dat = mail.uid("COPY", uidlist, dest)
        if typ != "OK":
            log("COPY не сработал: %s %r" % (typ, dat))
            return False
        mail.uid("STORE", uidlist, "+FLAGS.SILENT", r"(\Deleted)")
        try:
            mail.expunge()
        except Exception as e:  # noqa: BLE001
            log("EXPUNGE ошибка: %r" % (e,))
        return True
    except Exception as e:  # noqa: BLE001
        log("COPY исключение: %r" % (e,))
        return False


def get_folder_counts(mail, name):
    """(всего, непрочитанных) для папки через STATUS (с fallback на SELECT)."""
    try:
        typ, dat = mail.status(quote_mailbox(name), "(MESSAGES UNSEEN)")
        if typ == "OK":
            s = b" ".join(x for x in dat if isinstance(x, bytes)).decode("ascii", "ignore")
            m1 = re.search(r"MESSAGES\s+(\d+)", s)
            m2 = re.search(r"UNSEEN\s+(\d+)", s)
            if m1:
                return int(m1.group(1)), int(m2.group(1) or 0)
    except Exception as e:  # noqa: BLE001
        log("STATUS %s: %r" % (name, e))
    try:
        typ, dat = mail.select(quote_mailbox(name), readonly=True)
        if typ == "OK":
            total = int(dat[0]) if dat and dat[0] else 0
            try:
                unseen = len(uid_search(mail, "UNSEEN"))
            except Exception:
                unseen = 0
            return total, unseen
    except Exception as e:  # noqa: BLE001
        log("SELECT(fallback) %s: %r" % (name, e))
    return 0, 0


# ------------------------------------------------------------------- message parse

def html_to_text(h):
    if not h:
        return ""
    h = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?is)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    return html_mod.unescape(h)


def clean_snippet(text, limit=1200):
    lines = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith(">"):
            continue
        if s in ("--", "-- "):
            break
        if re.match(r"^(--|__)\s*$", s):
            continue
        lines.append(s)
    t = " ".join(lines)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit]


def _part_text(part):
    try:
        c = part.get_content()
        if isinstance(c, bytes):
            c = c.decode("utf-8", "replace")
        return c or ""
    except Exception:
        try:
            payload = part.get_payload(decode=True) or b""
            return payload.decode("utf-8", "replace")
        except Exception:
            return ""


def extract_snippet(msg, limit=1200):
    texts, htmls = [], []
    try:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_maintype() == "multipart":
                    continue
                try:
                    if part.get_content_disposition() == "attachment":
                        continue
                except Exception:
                    pass
                ctype = part.get_content_type()
                if ctype == "text/plain":
                    texts.append(_part_text(part))
                elif ctype == "text/html":
                    htmls.append(_part_text(part))
        else:
            ctype = msg.get_content_type()
            if ctype == "text/html":
                htmls.append(_part_text(msg))
            else:
                texts.append(_part_text(msg))
    except Exception:
        pass
    text = "\n".join(t for t in texts if t and t.strip())
    if not text:
        text = html_to_text("\n".join(htmls))
    return clean_snippet(text, limit)


def extract_fields(msg, uid):
    def h(name):
        try:
            v = msg.get(name) if msg is not None else None
            return str(v) if v is not None else ""
        except Exception:
            return ""

    from_hdr = h("From")
    name, addr = parseaddr(from_hdr)
    addr = (addr or "").lower()
    subject = re.sub(r"\s+", " ", h("Subject")).strip()[:300]
    mid = h("Message-ID").strip()
    if mid.startswith("<") and mid.endswith(">"):
        mid = mid[1:-1]
    mid = mid[:250] or ("uid-%s@localhost" % uid)
    date = None
    if h("Date"):
        try:
            d = parsedate_to_datetime(h("Date"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            date = d.astimezone(timezone.utc)
        except Exception:
            date = None
    if date is None:
        date = datetime.now(timezone.utc)
    try:
        has_unsub = msg is not None and msg.get("List-Unsubscribe") is not None
    except Exception:
        has_unsub = False
    return {
        "uid": uid,
        "sender": addr,
        "sender_name": re.sub(r"\s+", " ", name).strip()[:80],
        "subject": subject,
        "message_id": mid,
        "date": date,
        "has_unsub": has_unsub,
        "precedence": h("Precedence").lower().strip(),
        "snippet": "",
    }


def fetch_basic(mail, uid):
    """Возвращает (size, fields) — размер письма и разобранные заголовки."""
    typ, dat = mail.uid("FETCH", str(uid), "(RFC822.SIZE BODY.PEEK[HEADER])")
    size, hdr = 0, b""
    for meta, lit in _fetch_parts(dat):
        m = re.search(rb"RFC822\.SIZE\s+(\d+)", meta)
        if m:
            size = int(m.group(1))
        if lit is not None and len(lit) > len(hdr):
            hdr = lit
    msg = None
    if hdr:
        try:
            msg = email.message_from_bytes(hdr, policy=policy.default)
        except Exception:
            try:
                msg = email.message_from_bytes(hdr)
            except Exception:
                msg = None
    return size, extract_fields(msg, uid)


def fetch_and_parse(mail, uid, cfg):
    limit = int(cfg["imap"].get("large_message_bytes", 500000))
    size, fields = fetch_basic(mail, uid)
    if size and size <= limit:
        typ, dat = mail.uid("FETCH", str(uid), "(BODY.PEEK[])")
        raw = _biggest_literal(dat)
        snippet = ""
        if raw:
            try:
                msg = email.message_from_bytes(raw, policy=policy.default)
                snippet = extract_snippet(msg)
            except Exception:
                snippet = clean_snippet(html_to_text(raw[:8000].decode("utf-8", "replace")))
        fields["snippet"] = snippet
    elif size:
        # большое письмо: только начало тела
        typ, dat = mail.uid("FETCH", str(uid), "(BODY.PEEK[TEXT]<0.6000>)")
        part = _biggest_literal(dat)
        txt = part.decode("utf-8", "replace") if part else ""
        fields["snippet"] = clean_snippet(html_to_text(txt))
    return fields


# ------------------------------------------------------------------- classification

def classify_hint(cfg, addr, has_unsub, precedence):
    rules = cfg.get("rules", {}) or {}
    addr = (addr or "").lower()
    local, _, domain = addr.partition("@")
    if has_unsub and precedence in ("bulk", "list", "junk"):
        return "newsletter"
    for pat in rules.get("newsletter_patterns", []) or []:
        try:
            if re.search(pat, addr, re.I):
                return "newsletter"
        except re.error:
            pass
    important_addrs = {a.lower() for a in rules.get("important_addresses", []) or []}
    important_domains = [d.lower() for d in rules.get("important_domains", []) or []]
    if addr and (
        addr in important_addrs
        or any(domain == d or domain.endswith("." + d) for d in important_domains)
    ):
        return "candidate"
    human = {d.lower() for d in rules.get("human_domains", []) or []}
    try:
        auto_re = re.compile(rules.get("auto_local_regex") or DEFAULT_AUTO_LOCAL, re.I)
    except re.error:
        auto_re = re.compile(DEFAULT_AUTO_LOCAL, re.I)
    if domain in human:
        return "auto_candidate" if auto_re.match(local) else "personal_candidate"
    if has_unsub:
        return "newsletter"
    return "ambiguous"


def match_ephemeral(cfg, m):
    """Правила «временных» писем (options.ephemeral): папка, не важные, удаление через N дней."""
    rules = (cfg.get("options", {}) or {}).get("ephemeral", []) or []
    addr = (m.get("sender") or "").lower()
    subj = m.get("subject") or ""
    for r in rules:
        sp = r.get("sender_patterns") or []
        sbp = r.get("subject_patterns") or []
        if not sp and not sbp:
            continue
        if sp and not any(re.search(p, addr, re.I) for p in sp):
            continue
        if sbp and not any(re.search(p, subj, re.I) for p in sbp):
            continue
        return r
    return None


# ------------------------------------------------------- авторазбор входящих (autoroute)

AR_HUMAN = ["mail.ru", "gmail.com", "yandex.ru", "ya.ru", "list.ru", "bk.ru", "inbox.ru", "icloud.com", "rambler.ru", "me.com", "outlook.com", "live.com", "hotmail.com", "shaw.ca"]
AR_AUTO_LOCAL = re.compile(
    r"^(no-?reply|noreply|robot|inform|informant|notice|notify|service|support|info|mailer|mailer-daemon|news|marketing|digest|promo|offers|billing|security|account-security|orders|order|shop|admin|bonus|sales|hr|client|clients|postmaster|sysadmin|donotreply|do_not_reply|do-not-reply|account|accounts|sender|feedback|welcome|hello|help|team|events?|bounce|bounces|post|mail|office|press|partner|contact|contacts|care|noreply-iam|check_email|checkin|wings|eticket|postservice|tickets|ticket|zakaz|zakazonline|sale|kassa|kassaonline|edu|study|school|abon|reg|registration|request|request-|webmaster|profile|secure_payment|reminder|reminder\.online|no_reply|crm|check|reclamat|report|inforeports|recruitment|robot@|store|stored?|billing|welcome|account-update|msonline|notifications?|notify-?|newsletter|support-?agent|help|callcentre|hr-?|job|jobs)([-_.@0-9]|$)",
    re.I,
)
AR_BANK = ["sberbank.ru", "sberbank.com", "sber.ru", "tinkoff.ru", "tbank.ru", "mtsbank.ru", "rosbank.ru", "domclick.ru", "vtb.ru", "sovcombank.ru", "alfabank.ru", "gazprombank.ru", "raiffeisen.ru", "uralsibbank.ru", "psbank.ru", "homecredit.ru", "rshb.ru", "otkritie.com", "mkb.ru", "bspb.ru", "akbars.ru", "pochtabank.ru", "halvacard.ru", "tcsbank.ru", "otpbank.ru", "rencredit.ru", "scoring.ru", "paykeeper.ru", "robokassa.ru", "uniteller.ru", "assist.ru", "rsb.ru", "money.yandex.ru", "yoomoney.ru", "testograf.net", "paygateway.ru"]
AR_WORK_DOMAINS = ["gctc.ru", "mtsbank.ru", "rosbank.ru", "mts.ru", "sberbank.ru", "pm-sv.ru", "incbt.ru", "sea-practice.ru", "sfoc.ru", "partnercmd.ru", "flex.ru", "utlab.ru", "retrius.ru", "scz.ru", "elcat.kg", "rosbank-dom.ru", "vkteam.ru", "gazprombank.ru", "raiffeisen.ru", "alfabank.ru", "vtb.ru", "sovcombank.ru", "tinkoff.ru", "luxoft.com", "ibs.ru", "usetech.ru", "bellintegrator.com", "mis.mts.ru"]
AR_SHOPS = ["market.yandex.ru", "booking.email.ikea.ru", "ikea.com", "mixtech.biz", "audiomania.ru", "mdm-complect.ru", "skdesign.ru", "skdesign.bitrix24.ru", "zapodarkom.ru", "panasonic.ru", "l-rus.ru", "cdek.ru", "mircli.ru", "florist.ru", "vk-mall.ru", "dupenrussia.ru", "megamarket.ru", "happylook.ru", "service-m2.ru", "lavatop.app", "peg-perego.ru", "moon.ru"]
AR_RECRUITER_DOMAINS = ["hh.ru", "cvrecruitment.ru", "gotoit.team", "gmsservices.ru", "getmatch.ru", "potok.io", "selecty.ru", "kellyservices.ru", "exemter.com", "digitalhr.ru", "digitalleague.ru", "haas-platform.com", "7job.ru", "huntflow.com", "atsearch.ru", "turing.cx", "star-staff.ru", "unity.ru", "kamagames.ru", "bpcbt.com", "skillfactory.ru", "x5.ru", "it-platforma.ru", "inpglobal.com", "it.ecommpay.com", "ecommpay.com", "tsconsulting.com", "solit-clouds.ru", "ibss.ru", "inno.tech", "rabota.ru", "superjob.ru", "career.ru", "talenty.ru", "in-house.ru", "premiumitsolution.com", "softlab.ru", "pecom.ru", "v6services.ru", "it-atlas.ru", "a-tf.cc"]
AR_RECRUIT_RE = re.compile(r"(ваканс|vacanc|собеседовани|оффер|offer|резюме|тестовое задан|тестирование|интервью|предложение о работе|предложение по работе|предложение от компании|предложение вакансии|от компании|есть проект для|новая команда|день открытых дверей|открытых дверей|хотите присоединиться|школа java|java-?школа|стажёр|стажер|рекрут|hiring|ищем|в поиске|рассматрива|feedback|обратн[а-яё]* связь|приглашени[ея] на (вакансию|тех|собесед|работу)|приглашение в компанию|приглашение к диалогу|приглашаем в команду|присоединиться к команде|анкет[аы] кандидата|заполнени[ея] анкеты|заполните анкету|откликнулись на нашу ваканс|хочу к вам|ваша кандидатура|сообщение от работодателя|первый шаг к новой работе|job\b|позиция в|позиция на|ищем java|ищем разработчика|java dev|java-?разработчик|java team|java tech|team lead|тимлид|tech lead|разработчик java|backend developer|java developer|программист|hr@|опрос по результатам встречи|просим предоставить необходимые данные|анкета vk|приглашение на тех\.?интервью|приглашение на собеседование)", re.I)


def _ar_dm(d, lst):
    return any(d == x or d.endswith("." + x) for x in lst)


def autoroute_dest(cfg, m):
    """Правила авторазбора нового письма в папку-категорию (порт classify_inbox.js)."""
    ar = cfg.get("autoroute", {}) or {}
    f = (m.get("sender") or "").lower()
    d = f.split("@", 1)[1] if "@" in f else ""
    l = f.split("@", 1)[0] if "@" in f else f
    s = m.get("subject") or ""
    human = AR_HUMAN
    own = (cfg.get("imap", {}) or {}).get("user", "").lower()
    self_addresses = set(x.lower() for x in (ar.get("self_addresses") or [own]))
    personal = set(x.lower() for x in (ar.get("personal_addresses") or []))
    kd = set(x.lower() for x in (ar.get("kindergarten_domains") or []))
    dacha = set(x.lower() for x in (ar.get("dacha_addresses") or []))
    human_dom = d in human

    # 1. себе / ToMyself
    if f in self_addresses:
        return "05_Документы и чеки/ToMyself"
    # 2. семья / личная переписка
    if f in personal:
        return "04_Личное/Переписка"
    # 3. садик / школа
    if d in kd:
        return "04_Личное/Детский садик"
    if human_dom and re.search(r"Д/с\b|детский сад|дошкольн|ГКП|о зачислении", s, re.I):
        return "04_Личное/Детский садик"
    # 4. СНТ / дача
    if f in dacha or re.search(r"СНТ|Дружба", s, re.I):
        return "04_Личное/Дача"
    # 5. медицина
    if _ar_dm(d, ["medsigroup.ru", "invitro.ru", "m-e-d-s-i.com", "mosmedzdrav.ru", "medsi.ru", "emias.info"]):
        return "04_Личное/Медицина"
    if f == "planb.clinica@mail.ru" or re.search(r"спермограмм|OB_Fetal", s, re.I):
        return "04_Личное/Медицина"
    # 6. путешествия
    if _ar_dm(d, ["booking.com", "travelline-mail.com", "travellinemail.com", "uralairlines.ru", "s7.ru", "amadeus.com", "ostrovok.ru", "hotelbook.su", "tez-tour.com", "luxury-car.gr", "privilegerentacar.com", "sitngo.me", "rzd.ru", "airbnb.com", "airbnb.ru", "emantravel.com", "tzargrad.ru", "kskhouse.ru"]):
        return "04_Личное/Путешествия"
    if re.search(r"(бронирован|посадочн|boarding pass|авиабилет)", s, re.I):
        return "04_Личное/Путешествия"
    # 7. билеты / досуг
    if _ar_dm(d, ["intickets.ru", "kinokassa.ru", "kinoplan.ru", "ponominalu.ru", "redkassa.ru", "kassir.ru", "afisha.ru", "mts-live.ru", "russpass.ru"]):
        return "04_Личное/Досуг"
    if re.search(r"^Билет(ы)? на ", s, re.I):
        return "04_Личное/Досуг"
    # 8. машина / страхование авто
    if _ar_dm(d, ["sberins.ru", "tinsurance.ru", "nsis.ru", "autoins.ru", "autoteka.ru", "favorit-motors.ru", "ivartauto.ru", "bryansk-vw.ru", "autohansa.ru", "autodoc.ru", "zzap.pro", "euro-diski.ru", "starline.ru", "ingos.ru", "reso.ru", "tinkoffinsurance.ru", "rgs.ru"]):
        if re.search(r"ипотек", s, re.I):
            return "03_Финансы и покупки/Банки"
        return "04_Личное/Машина"
    if re.search(r"ОСАГО|КАСКО|Автозащита|МоёКаско|полис\s*[ХX]|электронный полис", s, re.I):
        return "04_Личное/Машина"
    if re.search(r"Hyundai|Mercedes|Volkswagen|Фольксваген|автозапчаст|шиномонтаж", s, re.I):
        return "04_Личное/Машина"
    # 9. ЖКХ
    if _ar_dm(d, ["mosenergosbyt.ru", "mosoblgaz.ru", "mosobleirc.ru", "moek.ru", "rbsgate.com", "rt.ru"]) or re.search(r"mosenergo|mosoblgaz|mosobleirc|moek\.ru|rkc|квартплат|ЕПД|ЖКХ|управляющ|sogaz\.ru", f + " " + s, re.I):
        return "03_Финансы и покупки/ЖКХ"
    # 10. госуслуги / налоги / гос-документы
    if _ar_dm(d, ["gosuslugi.ru", "mos.ru", "nalog.ru", "tax.gov.ru", "nalog.gov.ru", "pfr.gov.ru", "sfr.gov.ru", "mgfoms.ru", "russianhighways.ru", "service-nalog.ru"]):
        return "05_Документы и чеки/Госуслуги"
    if re.search(r"(госуслуг|налогов|ФНС|ИНН|СНИЛС|МФЦ|ГИБДД|штраф|прокуратур|заявление|выписк[аи] из)", s, re.I) and (human_dom or re.search(r"gov|mos\.ru|nalog", d, re.I)):
        return "05_Документы и чеки/Госуслуги"
    # 11. чеки ОФД
    if re.search(r"ofd|checkkontur|taxcom|platformaofd|кассовый чек|check\.yandex\.ru", f + " " + s, re.I) or re.search(r"^чек\b|^ваш чек", s, re.I):
        return "05_Документы и чеки/Чеки ОФД"
    # 13. дизайн квартиры
    if d == "des-in.ru":
        return "07_Архив/Дизайн"
    # 14. ремонт квартиры
    if _ar_dm(d, ["stilkuhni.com", "itsinterior.ru", "regul-vent.ru", "klimaterik.ru"]):
        return "04_Личное/Ремонт"
    if f == "7217549@mail.ru" and re.search(r"Святоозерская", s, re.I):
        return "04_Личное/Ремонт"
    if d in ("retrius.ru", "flex.ru", "wbx.mts.ru"):
        return "02_Работа/Переписка"
    if d == "skyeng.ru":
        return "02_Работа/Обучение"
    if f == "ipoteka@iscons.ru":
        return "03_Финансы и покупки/Банки"
    if f == "welcome@e.mail.ru":
        return "07_Архив/пароли и реги"
    if d == "id.yandex.ru":
        return "07_Архив/пароли и реги"
    if d == "tanker.yandex.ru":
        return "04_Личное/Машина"
    if "codenrock" in d:
        return "07_Архив/пароли и реги" if re.search(r"код|подтвержд|уч[её]тная запись|регистрац", s, re.I) else "06_Рассылки"
    # 15. конференции/митапы
    if _ar_dm(d, ["jugru.org", "jokerconf.com", "ontico.ru", "onticolist.ru", "podlodka.io", "devrelconf.ru"]) or re.search(r"JPoint|JokerConf|Joker Conf|\bJUG\b|конференц|митап|meetup|апгрейд билета|Podlodka|DotNext|HolyJS|TeamLead Conf|DevRel", s, re.I):
        return "02_Работа/Конференции"
    # 16. обучение / курсы
    if d == "otus.ru":
        return "02_Работа/Otus"
    if d == "suhorukov.com" or (re.search(r"тренинг|курс[ыа]?|онлайн-школ|вебинар", s, re.I) and re.search(r"java|1с|аналитик|программ", s, re.I)):
        return "02_Работа/Обучение"
    # 17. вакансии / собеседования / офферы
    if _ar_dm(d, AR_RECRUITER_DOMAINS):
        return "02_Работа/Вакансии"
    if re.search(r"recruit", l, re.I):
        return "02_Работа/Вакансии"
    if AR_RECRUIT_RE.search(s) and not re.search(r"нагрузочное тестирование", s, re.I):
        return "02_Работа/Вакансии"
    # 18. банки и платежи
    if _ar_dm(d, AR_BANK):
        if AR_AUTO_LOCAL.search(l):
            return "03_Финансы и покупки/Банки"
        if human_dom:
            return "04_Личное/Переписка"
        if re.search(r"(кредит|ипотек|вклад|сч[её]т|выписк|документы приняты|плат[её]ж|страховк|положительном решении|кредитной карт|заявк)", s, re.I):
            return "03_Финансы и покупки/Банки"
        return "02_Работа/Переписка"
    if _ar_dm(d, AR_SHOPS):
        return "03_Финансы и покупки/Заказы"
    # 19. заказы / магазины / доставка (не-человеческие домены)
    if (not human_dom) and re.search(r"(заказ|заказа|доставк|отправлен|принят|выдан|получен|оплачен|готов к выдаче|комплектац|отгружен|курьер|сдэк|cdek|boxberry|pickpoint|5post|регистрац|подтверждение заказа|счёт на оплату|счет на оплату|оплата заказа|ваш заказ|order\b)", s, re.I):
        return "03_Финансы и покупки/Заказы"
    # 20. рассылки / соцсети / промо
    if _ar_dm(d, ["notify.vk.com", "vk.com", "steampowered.com", "mail.instagram.com", "facebookmail.com", "facebook.com", "discover.pinterest.com", "explore.pinterest.com", "pinterest.com", "email.pigeonlab.com", "account.evernote.com", "evernote.com", "github.com", "habr.com", "career.habr.com", "t.me", "telegram.org", "youtube.com", "ok.ru", "linkedin.com", "twitter.com", "x.com", "medium.com", "reddit.com", "tiktok.com", "dzen.ru", "e.mail.ru", "notify.docker.com", "gradle.com", "adbappcontrol.com", "keenetic.com", "rosbank-dom.ru", "bagrocks.ru", "amwine.ru", "gipfel.ru", "tzargrad.ru", "21-school.ru", "afisha.yandex.ru", "edadeal.ru", "kinopoisk.ru", "realty.yandex.ru", "sp.yandex.ru", "ozon.ru", "auto.ru", "360.yandex.ru", "plus.yandex.ru", "yandex-team.ru", "adv.yandex.ru", "sportmaster.ru", "hoff.ru", "mail.yandex.ru", "papajohns.ru", "vseinstrumenti.ru", "drive.yandex.ru"]):
        return "06_Рассылки"
    if re.search(r"^(news|newsletter|mailing|rassylka|club|deals|offers)@", l) or re.search(r"отписаться|рассылка|промокод|скидк|акци[яи]|дайджест|newsletter", s, re.I):
        return "06_Рассылки"
    # 21. регистрации / коды / пароли / аккаунты
    if re.search(r"(код подтвержд|код для|ваш код|провер[о]чный код|код безопасности|подтвержд|verify|verification|password|пароль|восстановлен|сброс|регистрац|регистрация|register|активац|активирован|activation|лицензи|trial|добро пожаловать|welcome|complete your|confirm|подтвердите|new sign in|sign in|безопасност|вход в|вход с|выполнен вход|уч[её]тная запись|your account|account|аккаунт|регистрационная информация|завершение регистрации|ссылка для входа|зарегистрирован)", s + " " + l, re.I):
        return "07_Архив/пароли и реги"
    # 22. личные (человеческие домены, не авто-адреса)
    if human_dom and not AR_AUTO_LOCAL.search(l):
        return "04_Личное/Переписка"
    # 23. рабочая переписка с корпоративных доменов
    if _ar_dm(d, AR_WORK_DOMAINS) and not AR_AUTO_LOCAL.search(l):
        return "02_Работа/Переписка"
    # 24. всё остальное — в архив
    return "07_Архив/Разное"


def fallback_classify(m, hint):
    subj = (m.get("subject") or "")[:400]
    if hint == "candidate":
        return {"category": "notification", "summary": subj, "needs_reply": False, "importance": 3, "by": "rules"}
    if hint == "personal_candidate":
        return {"category": "info", "summary": subj, "needs_reply": True, "importance": 3, "by": "rules"}
    if hint == "auto_candidate":
        return {"category": "notification", "summary": subj, "needs_reply": False, "importance": 2, "by": "rules"}
    return {"category": "info", "summary": subj, "needs_reply": False, "importance": 2, "by": "rules"}


LLM_SYSTEM = (
    "Ты — помощник по разбору почты. Верни строго один JSON-объект без пояснений и без markdown: "
    '{"category": "important|info|newsletter|promo|spam|notification", '
    '"summary": "краткий пересказ письма по-русски в 1-2 фразах", '
    '"needs_reply": true|false, "importance": 1-5}. '
    "category: important — требует внимания/действий/денег/сроков/безопасности; "
    "notification — автоматические уведомления сервисов (заказы, доставки, банковские операции, госуслуги); "
    "newsletter — рассылки/новости; promo — реклама и акции; info — прочая информация; spam — явный спам. "
    "importance: 5 — срочно и очень важно (штрафы, блокировки, безопасность аккаунта, здоровье, школа/садик, крупные деньги); "
    "4 — важно, стоит прочитать; 3 — обычное; 2 — малозначимое; 1 — неважно. "
    "needs_reply=true только если отправитель — живой человек и ждёт ответа."
)


def normalize_llm(obj):
    if not isinstance(obj, dict):
        return None
    cat = str(obj.get("category", "")).lower().strip()
    if cat not in ("important", "info", "newsletter", "promo", "spam", "notification"):
        cat = "info"
    try:
        imp = int(obj.get("importance", 2))
    except Exception:
        imp = 2
    imp = max(1, min(5, imp))
    summary = str(obj.get("summary") or "").strip()[:400]
    nr = bool(obj.get("needs_reply"))
    return {"category": cat, "summary": summary, "needs_reply": nr, "importance": imp, "by": "llm"}


def call_llm(cfg, m):
    llm = cfg.get("llm", {}) or {}
    if not llm.get("enabled"):
        return None
    url = str(llm.get("base_url", "https://api.deepseek.com")).rstrip("/") + "/chat/completions"
    user = "От: %s <%s>\nТема: %s\nТекст:\n%s" % (
        m.get("sender_name", ""),
        m.get("sender", ""),
        m.get("subject", ""),
        (m.get("snippet") or "")[:1200],
    )
    payload = json.dumps(
        {
            "model": llm.get("model", "deepseek-chat"),
            "messages": [
                {"role": "system", "content": LLM_SYSTEM},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
            "max_tokens": 300,
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + str(llm.get("api_key", ""))},
    )
    try:
        with urllib.request.urlopen(req, timeout=float(llm.get("timeout", 30))) as r:
            data = json.loads(r.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        mm = re.search(r"\{.*\}", content, re.S)
        if not mm:
            return None
        return normalize_llm(json.loads(mm.group(0)))
    except Exception as e:  # noqa: BLE001
        log("LLM ошибка: %r" % (e,))
        return None


def classify_message(cfg, m, hint, budget):
    if hint == "newsletter":
        return {"category": "newsletter", "summary": (m.get("subject") or "")[:400], "needs_reply": False, "importance": 1, "by": "rules"}
    res = None
    if (cfg.get("llm", {}) or {}).get("enabled") and budget[0] > 0:
        budget[0] -= 1
        res = call_llm(cfg, m)
    if res is None:
        res = fallback_classify(m, hint)
    return res


# ----------------------------------------------------------------------- Telegram

def send_telegram(cfg, text):
    tg = cfg.get("telegram", {}) or {}
    token, chat_id = tg.get("token"), tg.get("chat_id")
    if not token or not chat_id:
        log("Telegram не настроен (нет token/chat_id)")
        return False
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    payload = json.dumps(
        {"chat_id": chat_id, "text": (text or "")[:4096], "disable_web_page_preview": True}
    ).encode("utf-8")
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("ok"):
                return True
            log("Telegram ответ: %s" % str(data)[:200])
            return False
        except Exception as e:  # noqa: BLE001
            log("Telegram ошибка: %r" % (e,))
            time.sleep(2)
    return False


def format_alert(r):
    name = r["sender_name"] or r["sender"] or "?"
    lines = [
        "📬 Важное письмо",
        "От: %s <%s>" % (name, r["sender"]),
        "Тема: %s" % (r["subject"] or "(без темы)"),
    ]
    summ = (r["summary"] or "").strip()
    if summ and summ != (r["subject"] or "").strip():
        lines.append("💬 %s" % summ)
    if r["needs_reply"]:
        lines.append("❓ Нужно ответить")
    return "\n".join(lines)[:4000]


def deliver_pending_alerts(cfg, con):
    opt = cfg.get("options", {}) or {}
    max_n = int(opt.get("max_notifications_per_run", 5))
    if in_quiet_hours(cfg):
        log("тихие часы — уведомления отложены")
        return 0
    inbox = cfg["imap"].get("inbox", "INBOX")
    since = sql_dt(datetime.now(timezone.utc) - timedelta(hours=48))
    rows = con.execute(
        "SELECT * FROM messages WHERE notified=0 AND folder=? AND processed_at >= ? "
        "AND (importance >= 4 OR category='important') "
        "AND category NOT IN ('newsletter','promo','spam','ephemeral') "
        "ORDER BY importance DESC, date DESC LIMIT ?",
        (inbox, since, max_n),
    ).fetchall()
    sent = 0
    for r in rows:
        if con.execute("SELECT 1 FROM alerts WHERE message_id=?", (r["message_id"],)).fetchone():
            con.execute("UPDATE messages SET notified=1 WHERE folder=? AND uid=?", (r["folder"], r["uid"]))
            continue
        if send_telegram(cfg, format_alert(r)):
            con.execute("INSERT OR REPLACE INTO alerts(message_id, sent_at) VALUES(?,?)", (r["message_id"], sql_dt(datetime.now(timezone.utc))))
            con.execute("UPDATE messages SET notified=1 WHERE folder=? AND uid=?", (r["folder"], r["uid"]))
            sent += 1
        else:
            break  # Telegram недоступен — попробуем в следующий запуск
    con.commit()
    return sent


# ----------------------------------------------------------------------- schedule

def in_quiet_hours(cfg, now=None):
    sched = cfg.get("schedule", {}) or {}
    q = sched.get("quiet_hours") or []
    if len(q) < 2:
        return False
    now = now or datetime.now(tz_of(cfg))
    cur = now.hour * 60 + now.minute

    def to_min(s):
        parts = str(s).split(":")
        return int(parts[0]) * 60 + int(parts[1])

    a, b = to_min(q[0]), to_min(q[1])
    if a == b:
        return False
    if a < b:
        return a <= cur < b
    return cur >= a or cur < b


def due_digest_slot(cfg, now_local):
    sched = cfg.get("schedule", {}) or {}
    times = sched.get("digest_times", ["09:00", "19:00"])
    grace = timedelta(hours=float(sched.get("digest_grace_hours", 4)))
    latest = None
    for t in times:
        try:
            hh, mm = map(int, str(t).split(":")[:2])
        except Exception:
            continue
        slot = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if slot <= now_local and (latest is None or slot > latest):
            latest = slot
    if latest is None or (now_local - latest) > grace:
        return None
    return latest


# -------------------------------------------------------------------------- digest

def norm_subject(s):
    s = s or ""
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"^\s*(re|fwd?|fw|ответ|пересл|переслано)\s*(\[\d+\])?\s*:\s*", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()[:120]


def fetch_sent_index(mail, folder, since):
    """Индекс «Отправленные» с даты: список {to:set, subject, date}."""
    index = []
    try:
        select_folder(mail, folder, readonly=True)
        date_str = since.strftime("%d-%b-%Y")
        uids = uid_search(mail, "SINCE %s" % date_str)
        for i in range(0, len(uids), 100):
            chunk = uids[i : i + 100]
            typ, dat = mail.uid(
                "FETCH",
                ",".join(str(u) for u in chunk),
                "(BODY.PEEK[HEADER.FIELDS (TO CC SUBJECT DATE)])",
            )
            if typ != "OK":
                continue
            for _meta, lit in _fetch_parts(dat):
                if not lit:
                    continue
                try:
                    m = email.message_from_bytes(lit, policy=policy.default)
                    tos = {
                        a.lower()
                        for _n, a in getaddresses([str(m.get("To", "") or ""), str(m.get("Cc", "") or "")])
                        if a
                    }
                    subj = norm_subject(str(m.get("Subject", "") or ""))
                    d = None
                    if m.get("Date"):
                        try:
                            d = parsedate_to_datetime(str(m.get("Date")))
                            if d.tzinfo is None:
                                d = d.replace(tzinfo=timezone.utc)
                            d = d.astimezone(timezone.utc)
                        except Exception:
                            d = None
                    index.append({"to": tos, "subject": subj, "date": d})
                except Exception:
                    continue
    except Exception as e:  # noqa: BLE001
        log("fetch_sent_index: %r" % (e,))
    return index


def check_unanswered(cfg, con, mail, now_utc):
    if con is None:
        return []
    opt = cfg.get("options", {}) or {}
    days = int(opt.get("reply_wait_days", 14))
    since = now_utc - timedelta(days=days)
    inbox = cfg["imap"].get("inbox", "INBOX")
    rows = con.execute(
        "SELECT * FROM messages WHERE folder=? AND date >= ? AND needs_reply=1 "
        "AND category NOT IN ('newsletter','promo','spam','notification','ephemeral') "
        "ORDER BY date DESC LIMIT 40",
        (inbox, sql_dt(since)),
    ).fetchall()
    if not rows:
        return []
    sent = fetch_sent_index(mail, cfg["imap"].get("sent", "Отправленные"), since)
    user = cfg["imap"]["user"].lower()
    unanswered = []
    for r in rows:
        if (r["sender"] or "").lower() == user:
            continue
        rdate = parse_sql_dt(r["date"])
        rsubj = norm_subject(r["subject"])
        answered = False
        for sm in sent:
            if sm["date"] is not None and rdate is not None and sm["date"] < rdate - timedelta(hours=1):
                continue
            if r["sender"] in sm["to"] or (rsubj and rsubj == sm["subject"]):
                answered = True
                break
        if not answered:
            unanswered.append(r)
    return unanswered[:5]


def fmt_date_local(sql_date, tz):
    d = parse_sql_dt(sql_date)
    if d is None:
        return ""
    return d.astimezone(tz).strftime("%d.%m")


def render_digest(cfg, con, mail, now_local, now_utc, dry_run=False):
    inbox_name = cfg["imap"].get("inbox", "INBOX")
    imp_name = cfg["imap"].get("important_folder", "01_Важное")
    inbox_total, inbox_unseen = get_folder_counts(mail, inbox_name)
    imp_total, imp_unseen = get_folder_counts(mail, imp_name)

    last_digest = parse_sql_dt(meta_get(con, "last_digest")) if con is not None else None
    since = last_digest or (now_utc - timedelta(hours=24))
    period = []
    if con is not None:
        period = con.execute(
            "SELECT * FROM messages WHERE processed_at > ? ORDER BY importance DESC, date DESC",
            (sql_dt(since),),
        ).fetchall()
    imp_min = int((cfg.get("options", {}) or {}).get("digest_important_min", 3))
    important = [
        r
        for r in period
        if r["category"] not in ("newsletter", "promo", "spam", "ephemeral")
        and (r["importance"] >= imp_min or r["category"] == "important")
    ][:8]
    news_count = sum(1 for r in period if r["category"] in ("newsletter", "promo", "spam"))
    total_new = len(period)

    cleanup = (cfg.get("options", {}) or {}).get("cleanup", {}) or {}
    min_age = int(cleanup.get("min_age_days", 3))
    cutoff = sql_dt(now_utc - timedelta(days=min_age))
    cand = 0
    if con is not None:
        r = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE category IN ('newsletter','promo','spam') AND date < ?",
            (cutoff,),
        ).fetchone()
        cand = r["c"] if r else 0

    unanswered = check_unanswered(cfg, con, mail, now_utc)

    out = []
    title = "📮 Сводка по почте"
    if cfg.get("label"):
        title += " (%s)" % cfg["label"]
    out.append("%s · %s" % (title, now_local.strftime("%d.%m %H:%M")))
    line = "INBOX: %d" % inbox_total
    if inbox_unseen:
        line += ", непрочитанных: %d" % inbox_unseen
    if imp_total:
        line += " · %s: %d" % (imp_name, imp_total)
    out.append(line)
    out.append("")
    out.append("🔥 Важное:")
    if important:
        for r in important:
            name = r["sender_name"] or r["sender"] or "?"
            subj = short(r["subject"], 70) or "(без темы)"
            it = "• %s: %s" % (name, subj)
            summ = (r["summary"] or "").strip()
            if summ and summ != (r["subject"] or "").strip():
                it += " — %s" % short(summ, 160)
            out.append(it)
    else:
        out.append("• —")
    if unanswered:
        out.append("")
        out.append("⏳ Ждут ответа:")
        for r in unanswered:
            out.append(
                "• %s — «%s» (%s)"
                % (r["sender_name"] or r["sender"], short(r["subject"], 60), fmt_date_local(r["date"], now_local.tzinfo))
            )
    out.append("")
    cl = "📰 Рассылки/реклама за период: %d (кандидатов на удаление: %d" % (news_count, cand)
    if cleanup.get("enabled") and not cleanup.get("dry_run"):
        cl += ")"
    else:
        cl += ", автоочистка выключена)"
    out.append(cl)
    out.append("🆕 Новых писем за период: %d" % total_new)
    return "\n".join(out)[:3900]


# -------------------------------------------------------------------------- cleanup

def run_cleanup(cfg, con, mail, dry_run=False):
    cleanup = (cfg.get("options", {}) or {}).get("cleanup", {}) or {}
    if not cleanup.get("enabled"):
        return
    min_age = int(cleanup.get("min_age_days", 3))
    cutoff = sql_dt(datetime.now(timezone.utc) - timedelta(days=min_age))
    inbox = cfg["imap"].get("inbox", "INBOX")
    rows = con.execute(
        "SELECT uid FROM messages WHERE folder=? AND category IN ('newsletter','promo','spam') AND date < ? AND notified=1",
        (inbox, cutoff),
    ).fetchall()
    uids = [r["uid"] for r in rows]
    if not uids:
        return
    if cleanup.get("dry_run") or dry_run:
        log("cleanup (dry-run): кандидатов %d" % len(uids))
        return
    trash = cfg["imap"].get("trash", "Корзина")
    select_folder(mail, inbox, readonly=False)
    moved = 0
    for i in range(0, len(uids), 150):
        chunk = uids[i : i + 150]
        if imap_move(mail, chunk, trash):
            moved += len(chunk)
    log("cleanup: в «%s» перемещено %d писем" % (trash, moved))
    if moved:
        send_telegram(cfg, "🧹 Автоочистка: перемещено в «%s» %d писем (рассылки/реклама старше %d дн.)" % (trash, moved, min_age))


def purge_ephemeral(cfg, mail, now_utc, dry_run=False):
    """Временные письма (options.ephemeral): из их папки в «Корзину» всё старше retention_days."""
    rules = (cfg.get("options", {}) or {}).get("ephemeral", []) or []
    trash = cfg["imap"].get("trash", "Корзина")
    for r in rules:
        folder = acct_folder(cfg, r.get("folder") or "")
        if not folder:
            continue
        days = int(r.get("retention_days", 7))
        cutoff = now_utc - timedelta(days=days)
        date_str = cutoff.strftime("%d-%b-%Y")
        try:
            select_folder(mail, folder, readonly=dry_run)
            uids = uid_search(mail, "BEFORE %s" % date_str)
        except Exception as e:  # noqa: BLE001
            log("purge «%s»: %r" % (folder, e))
            continue
        if not uids:
            continue
        if dry_run:
            log("[dry-run] purge: в «%s» %d писем старше %d дн. — будут перемещены в «%s»" % (folder, len(uids), days, trash))
            continue
        moved = 0
        for i in range(0, len(uids), 100):
            chunk = uids[i : i + 100]
            if imap_move(mail, chunk, trash):
                moved += len(chunk)
        log("purge: из «%s» в «%s» перемещено %d писем старше %d дн." % (folder, trash, moved, days))
    try:
        select_folder(mail, cfg["imap"].get("inbox", "INBOX"), readonly=dry_run)
    except Exception:
        pass


def purge_spam_folder(cfg, mail, dry_run=False):
    """Удаляет письма из папки «Спам» (перемещает в «Корзину»)."""
    ar = cfg.get("autoroute", {}) or {}
    if not ar.get("purge_spam", True):
        return
    im = cfg.get("imap", {}) or {}
    spam_name = im.get("spam", "Спам")
    trash = im.get("trash", "Корзина")
    try:
        select_folder(mail, spam_name, readonly=dry_run)
        uids = uid_search(mail, "ALL")
    except Exception as e:  # noqa: BLE001
        log("purge_spam: %r" % (e,))
        uids = []
    if uids:
        if dry_run:
            log("[dry-run] purge_spam: в «%s» %d писем — будут перемещены в «%s»" % (spam_name, len(uids), trash))
        else:
            moved = 0
            for i in range(0, len(uids), 100):
                chunk = uids[i : i + 100]
                if imap_move(mail, chunk, trash):
                    moved += len(chunk)
            log("purge_spam: из «%s» в «%s» перемещено %d" % (spam_name, trash, moved))
    try:
        select_folder(mail, im.get("inbox", "INBOX"), readonly=dry_run)
    except Exception:
        pass


# ----------------------------------------------------------------------- backfill

def backfill_recent(cfg, con, mail, now_utc, days=14):
    inbox = cfg["imap"].get("inbox", "INBOX")
    select_folder(mail, inbox, readonly=True)
    date_str = (now_utc - timedelta(days=days)).strftime("%d-%b-%Y")
    uids = uid_search(mail, "SINCE %s" % date_str)
    n = 0
    for uid in uids:
        if con.execute("SELECT 1 FROM messages WHERE folder=? AND uid=?", (inbox, uid)).fetchone():
            continue
        try:
            _size, m = fetch_basic(mail, uid)
        except Exception as e:  # noqa: BLE001
            log("backfill uid=%s: %r" % (uid, e))
            continue
        hint = classify_hint(cfg, m["sender"], m["has_unsub"], m["precedence"])
        if match_ephemeral(cfg, m) is not None:
            cat, imp, nr = "ephemeral", 1, 0
        elif hint == "newsletter":
            cat, imp, nr = "newsletter", 1, 0
        elif hint == "candidate":
            cat, imp, nr = "notification", 3, 0
        elif hint == "personal_candidate":
            cat, imp, nr = "info", 3, 1
        elif hint == "auto_candidate":
            cat, imp, nr = "notification", 2, 0
        else:
            cat, imp, nr = "info", 2, 0
        con.execute(
            "INSERT OR REPLACE INTO messages(uid, folder, message_id, date, sender, sender_name, subject, category, summary, importance, needs_reply, notified, processed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, inbox, m["message_id"], sql_dt(m["date"]), m["sender"], m["sender_name"], m["subject"], cat, m["subject"], imp, nr, 1, sql_dt(m["date"])),
        )
        n += 1
    con.commit()
    return n


# --------------------------------------------------------------------------- run

def cmd_run(cfg, dry_run=False):
    lock = None
    if not dry_run:
        try:
            lock = acquire_lock(cfg)
        except AlreadyRunning:
            log("другой экземпляр агента уже работает — пропускаем запуск")
            return
    con = db_open(cfg, create=not dry_run)
    client = ImapClient(cfg)
    try:
        mail = client.connect()
    except Exception as e:  # noqa: BLE001
        log("IMAP недоступен: %r" % (e,))
        return
    try:
        im = cfg["imap"]
        inbox = im.get("inbox", "INBOX")
        imp_folder = acct_folder(cfg, im.get("important_folder", "01_Важное"))
        move_enabled = bool((cfg.get("options", {}) or {}).get("move_important", True))
        select_folder(mail, inbox, readonly=dry_run)
        uv = response_value(mail, "UIDVALIDITY")
        un = response_value(mail, "UIDNEXT")
        stored_uv = meta_get(con, "uidvalidity") if con is not None else None
        last_uid = int(meta_get(con, "last_uid") or 0) if con is not None else 0
        now_utc = datetime.now(timezone.utc)
        baseline_needed = (stored_uv is None) or (uv is not None and str(uv) != str(stored_uv))

        if baseline_needed:
            base_uid = (int(un) - 1) if un and str(un).isdigit() else max(uid_search(mail, "ALL") or [0])
            if con is None:
                log("[dry-run] baseline ещё не задан: при первом запуске будет last_uid=%s и backfill за 14 дней" % base_uid)
                return
            log("baseline: UIDVALIDITY=%s, last_uid=%s" % (uv, base_uid))
            n = backfill_recent(cfg, con, mail, now_utc)
            meta_set(con, "uidvalidity", str(uv))
            meta_set(con, "last_uid", str(base_uid))
            meta_set(con, "last_digest", sql_dt(now_utc))
            con.commit()
            log("backfill: %d писем за 14 дней; baseline установлен" % n)
            last_uid = base_uid
            select_folder(mail, inbox, readonly=dry_run)

        uids = []
        if last_uid:
            uids = [u for u in uid_search(mail, "UID %d:*" % (last_uid + 1)) if u > last_uid]
        log("новых писем: %d" % len(uids))

        budget = [int((cfg.get("llm", {}) or {}).get("max_calls_per_run", 12))]
        ar = cfg.get("autoroute", {}) or {}
        ar_enabled = bool(ar.get("enabled"))
        ar_delete_news = bool(ar.get("delete_newsletters", True))
        trash = im.get("trash", "Корзина")
        to_important = []
        eph_moves = []
        to_route = []
        max_uid = last_uid
        for uid in uids:
            max_uid = max(max_uid, uid)
            try:
                m = fetch_and_parse(mail, uid, cfg)
            except Exception as e:  # noqa: BLE001
                log("ошибка чтения uid=%s: %r" % (uid, e))
                continue
            eph = match_ephemeral(cfg, m)
            if eph is not None:
                eph_folder = acct_folder(cfg, eph.get("folder") or "")
                eph_days = int(eph.get("retention_days", 7))
                if dry_run:
                    log(
                        "[dry-run] uid=%s %s | %s | ephemeral -> «%s» (хранить %d дн.)"
                        % (uid, m["sender"], short(m["subject"], 60), eph_folder, eph_days)
                    )
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO messages(uid, folder, message_id, date, sender, sender_name, subject, category, summary, importance, needs_reply, notified, processed_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        uid, inbox, m["message_id"], sql_dt(m["date"]), m["sender"], m["sender_name"], m["subject"],
                        "ephemeral", (m["subject"] or "")[:400], 1, 0, 1, sql_dt(now_utc),
                    ),
                )
                log("письмо uid=%s %s | %s -> ephemeral -> «%s» (хранить %d дн.)" % (uid, m["sender"], short(m["subject"], 60), eph_folder, eph_days))
                if eph_folder:
                    eph_moves.append((uid, eph_folder))
                continue
            hint = classify_hint(cfg, m["sender"], m["has_unsub"], m["precedence"])
            cls = classify_message(cfg, m, hint, budget)
            important = (cls["category"] == "important" or cls["importance"] >= 4) and cls["category"] not in ("newsletter", "promo", "spam", "ephemeral")
            route = None
            if not important:
                if cls["category"] in ("newsletter", "promo", "spam"):
                    route = "__TRASH__"
                    if cls["category"] == "spam":
                        # защита от ложного спама: письма с «человеческих» доменов не удаляем, а кладём в переписку
                        _sf = (m.get("sender") or "").lower()
                        _sd = _sf.split("@", 1)[1] if "@" in _sf else ""
                        _sl = _sf.split("@", 1)[0] if "@" in _sf else _sf
                        if _sd in AR_HUMAN and not AR_AUTO_LOCAL.search(_sl):
                            route = "04_Личное/Переписка"
                elif ar_enabled:
                    adest = acct_folder(cfg, autoroute_dest(cfg, m))
                    if adest == "06_Рассылки":
                        route = "__TRASH__" if ar_delete_news else "06_Рассылки"
                    else:
                        route = adest
            if dry_run:
                flags = []
                if important:
                    flags.append("УВЕДОМИТЬ")
                    if move_enabled:
                        flags.append("→" + imp_folder)
                elif route:
                    flags.append(("УДАЛИТЬ → " + trash) if route == "__TRASH__" else ("→ " + route))
                log(
                    "[dry-run] uid=%s %s | %s | %s imp=%s reply=%s | %s %s"
                    % (uid, m["sender"], short(m["subject"], 60), cls["category"], cls["importance"], int(bool(cls["needs_reply"])), short(cls["summary"], 90), ("[" + ", ".join(flags) + "]") if flags else "")
                )
                continue
            con.execute(
                "INSERT OR REPLACE INTO messages(uid, folder, message_id, date, sender, sender_name, subject, category, summary, importance, needs_reply, notified, processed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid, inbox, m["message_id"], sql_dt(m["date"]), m["sender"], m["sender_name"], m["subject"],
                    cls["category"], cls["summary"], int(cls["importance"]), int(bool(cls["needs_reply"])),
                    0 if important else 1, sql_dt(now_utc),
                ),
            )
            log("письмо uid=%s %s | %s -> %s imp=%s%s" % (uid, m["sender"], short(m["subject"], 60), cls["category"], cls["importance"], " [важное]" if important else ""))
            if important and move_enabled:
                to_important.append(uid)
            elif route:
                log("  авторазбор: uid=%s -> «%s»%s" % (uid, (trash if route == "__TRASH__" else route), " (удалено)" if route == "__TRASH__" else ""))
                to_route.append((uid, route))

        if dry_run:
            purge_ephemeral(cfg, mail, now_utc, dry_run=True)
            purge_spam_folder(cfg, mail, dry_run=True)
            return

        con.commit()
        if to_important:
            if imap_move(mail, to_important, imp_folder):
                log("в «%s» перенесено: %d" % (imp_folder, len(to_important)))
            else:
                log("не удалось перенести важные письма в «%s»" % imp_folder)
            con.commit()
        if eph_moves:
            by_folder = {}
            for euid, folder in eph_moves:
                by_folder.setdefault(folder, []).append(euid)
            for folder, f_uids in by_folder.items():
                if ensure_folder(mail, folder) and imap_move(mail, f_uids, folder):
                    log("в «%s» перенесено: %d" % (folder, len(f_uids)))
                else:
                    log("не удалось перенести в «%s»: %d" % (folder, len(f_uids)))
            con.commit()
        if to_route:
            by_dest = {}
            for ruid, rdest in to_route:
                by_dest.setdefault(rdest, []).append(ruid)
            for rdest, ruids in by_dest.items():
                target = trash if rdest == "__TRASH__" else rdest
                ok = (True if target == trash else ensure_folder(mail, target)) and imap_move(mail, ruids, target)
                if ok:
                    log("авторазбор: в «%s» перенесено %d%s" % (target, len(ruids), " (удалено)" if rdest == "__TRASH__" else ""))
                else:
                    log("авторазбор: НЕ удалось перенести %d в «%s»" % (len(ruids), target))
            con.commit()

        sent = deliver_pending_alerts(cfg, con)
        log("уведомлений отправлено: %d" % sent)

        if max_uid > last_uid:
            meta_set(con, "last_uid", str(max_uid))
            con.commit()

        now_local = datetime.now(timezone.utc).astimezone(tz_of(cfg))
        slot = due_digest_slot(cfg, now_local)
        last_digest = parse_sql_dt(meta_get(con, "last_digest"))
        if slot and (last_digest is None or last_digest < slot):
            text = render_digest(cfg, con, mail, now_local, datetime.now(timezone.utc))
            if send_telegram(cfg, text):
                meta_set(con, "last_digest", sql_dt(datetime.now(timezone.utc)))
                con.commit()
                log("дайджест отправлен")
            else:
                log("дайджест не отправлен (Telegram недоступен)")
        else:
            log("дайджест не требуется")

        run_cleanup(cfg, con, mail, dry_run=False)
        purge_ephemeral(cfg, mail, datetime.now(timezone.utc))
        purge_spam_folder(cfg, mail)
    finally:
        client.close()
        if con is not None:
            con.close()
        if lock is not None:
            try:
                lock.close()
            except Exception:
                pass


def cmd_loop(cfg):
    """Постоянный цикл (для Docker): run раз в час + случайная задержка."""
    jitter = int((cfg.get("schedule", {}) or {}).get("loop_jitter_seconds", 60))
    log("loop: старт, запуск агента раз в час (+ задержка 0..%d с)" % jitter)
    while True:
        try:
            cmd_run(cfg, dry_run=False)
        except Exception as e:  # noqa: BLE001
            log("loop: ошибка run: %r" % (e,))
        now = datetime.now(timezone.utc)
        nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        delay = (nxt - now).total_seconds() + random.uniform(0, max(0, jitter))
        nxt_local = (now + timedelta(seconds=delay)).astimezone(tz_of(cfg))
        log("loop: следующий запуск через %.0f с (~%s MSK)" % (delay, nxt_local.strftime("%H:%M:%S")))
        time.sleep(delay)


def cmd_digest(cfg, dry_run=False):
    con = db_open(cfg, create=False)
    client = ImapClient(cfg)
    try:
        mail = client.connect()
    except Exception as e:  # noqa: BLE001
        log("IMAP недоступен: %r" % (e,))
        return
    try:
        im = cfg["imap"]
        try:
            select_folder(mail, im.get("inbox", "INBOX"), readonly=True)
        except Exception:
            pass
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone(tz_of(cfg))
        text = render_digest(cfg, con, mail, now_local, now_utc, dry_run=dry_run)
        if dry_run:
            print("--- ПРЕВЬЮ ДАЙДЖЕСТА ---")
            print(text)
            print("------------------------")
        else:
            ok = send_telegram(cfg, text)
            print("отправлено" if ok else "НЕ отправлено")
            if ok and con is not None:
                meta_set(con, "last_digest", sql_dt(datetime.now(timezone.utc)))
                con.commit()
    finally:
        client.close()
        if con is not None:
            con.close()


def cmd_test_telegram(cfg):
    ok = send_telegram(cfg, "✅ Почтовый агент: тест связи. Уведомления о важных письмах и сводки будут приходить сюда.")
    print("OK: сообщение отправлено" if ok else "ОШИБКА: не удалось отправить")


def cmd_status(cfg):
    con = db_open(cfg, create=False)
    if con is None:
        print("БД ещё не создана (агент ни разу не запускался)")
        return
    print("last_uid:", meta_get(con, "last_uid"), "| uidvalidity:", meta_get(con, "uidvalidity"), "| last_digest:", meta_get(con, "last_digest"))
    rows = con.execute("SELECT category, COUNT(*) c FROM messages GROUP BY category ORDER BY c DESC").fetchall()
    print("сообщений в БД:", sum(r["c"] for r in rows), {r["category"]: r["c"] for r in rows})
    pend = con.execute("SELECT COUNT(*) c FROM messages WHERE notified=0").fetchone()["c"]
    alerts = con.execute("SELECT COUNT(*) c FROM alerts").fetchone()["c"]
    print("ожидают уведомления:", pend, "| уведомлений отправлено:", alerts)


# ---------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Почтовый помощник mail.ru")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="путь к config.json")
    sub = ap.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="основной проход")
    p_run.add_argument("--dry-run", action="store_true")
    p_dig = sub.add_parser("digest", help="принудительно отправить сводку")
    p_dig.add_argument("--dry-run", action="store_true")
    sub.add_parser("test-telegram", help="тестовое сообщение в Telegram")
    sub.add_parser("status", help="состояние БД")
    sub.add_parser("loop", help="постоянный цикл: run раз в час (для Docker)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    cmd = args.cmd or "run"
    if cmd == "run":
        cmd_run(cfg, dry_run=bool(args.dry_run))
    elif cmd == "digest":
        cmd_digest(cfg, dry_run=bool(args.dry_run))
    elif cmd == "test-telegram":
        cmd_test_telegram(cfg)
    elif cmd == "status":
        cmd_status(cfg)
    elif cmd == "loop":
        cmd_loop(cfg)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
