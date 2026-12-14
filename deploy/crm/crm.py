#!/usr/bin/env python3
"""Носовихинские бани — CRM: брони, шахматка, гости, персонал, аналитика, онлайн-оплата ЮKassa.

Только стандартная библиотека Python + SQLite. Слушает 127.0.0.1:8097, nginx проксирует /crm/ и /api/crm/.

  nosbani-crm serve        — запуск (делает systemd)
  nosbani-crm demo         — пересоздать демо-данные
  nosbani-crm setup-pay    — ввести ключи ЮKassa (shopId и секретный ключ)

Настройки: /etc/nosbani/crm.env  (DEMO=1, YK_SHOP_ID, YK_SECRET, YK_RECEIPT=1, PUBLIC_URL)
"""
import base64, datetime as dt, hashlib, hmac, json, os, random, re, secrets, sqlite3, ssl, sys, threading, time, uuid
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ENV = os.environ.get("CRM_ENV", "/etc/nosbani/crm.env")
DB = os.environ.get("CRM_DB", "/var/lib/nosbani/crm.db")
SITE_JSON = [os.environ.get("SITE_DATA", "/var/lib/nosbani/site.json"), "/var/www/nosbani/build/data/site.json", os.path.join(HERE, "../../build/data/site.json")]
PORT = int(os.environ.get("CRM_PORT", "8097"))
YK_API = "https://api.yookassa.ru/v3"
LOCK = threading.RLock()


def load_env():
    cfg = {"DEMO": "1", "PUBLIC_URL": "http://201.51.1.60:8088", "PREPAY_PCT": "50", "YK_RECEIPT": "0"}
    try:
        for line in open(ENV, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); cfg[k.strip()] = v.strip().strip('"')
    except FileNotFoundError:
        pass
    return cfg


CFG = load_env()
def yk_on(): return bool(CFG.get("YK_SHOP_ID") and CFG.get("YK_SECRET"))
def now(): return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(hours=3)          # Москва
def fmt(t): return t.strftime("%Y-%m-%d %H:%M")
def parse(s): return dt.datetime.strptime(s[:16], "%Y-%m-%d %H:%M")


# ------------------------------------------------------------------ база
SCHEMA = """
create table if not exists resources(id integer primary key, kind text, name text, price integer, unit text, cap integer, min_hours integer, color text, sort integer);
create table if not exists services(id integer primary key, cat text, name text, price integer, dur integer, role text);
create table if not exists staff(id integer primary key, name text, role text, phone text, pct integer, salary_shift integer, active integer default 1);
create table if not exists guests(id integer primary key, name text, phone text unique, birthday text, source text, tags text default '', bonus integer default 0, note text default '', created text);
create table if not exists bookings(id integer primary key, code text unique, guest_id integer, resource_id integer, start text, end text, guests integer, status text,
    source text, total integer, prepay integer, paid integer default 0, comment text default '', created text, updated text);
create table if not exists items(id integer primary key, booking_id integer, service_id integer, staff_id integer, name text, price integer, qty integer default 1, start text);
create table if not exists payments(id integer primary key, booking_id integer, amount integer, method text, status text, ext_id text, url text, created text, paid_at text);
create table if not exists certs(id integer primary key, code text unique, nominal integer, balance integer, buyer text, status text, created text, expires text);
create table if not exists shifts(id integer primary key, staff_id integer, date text, start text, end text);
create table if not exists daily(date text primary key, hall_visits integer, hall_rev integer, rest_rev integer, rest_checks integer);
create table if not exists tasks(id integer primary key, title text, staff_id integer, due text, done integer default 0, created text);
create table if not exists log(id integer primary key, at text, who text, what text);
create table if not exists settings(k text primary key, v text);
create table if not exists stock_items(id integer primary key, cat text, name text, unit text, qty real default 0, min_qty real default 0, cost integer default 0);
create table if not exists stock_moves(id integer primary key, item_id integer, qty real, kind text, cost integer, note text, booking_id integer, at text, who text);
create table if not exists recipes(id integer primary key, target text, item_id integer, qty real, per_guest integer default 0);
create table if not exists expenses(id integer primary key, date text, cat text, amount integer, note text, who text);
create table if not exists reviews(id integer primary key, booking_id integer, rating integer, text text, at text);
create table if not exists messages(id integer primary key, at text, guest_id integer, phone text, channel text, kind text, text text, status text, booking_id integer);
create table if not exists waitlist(id integer primary key, guest_id integer, resource_id integer, date text, from_t text, to_t text, guests integer, status text, created text);
create table if not exists promos(code text primary key, pct integer, active integer default 1, uses integer default 0, max_uses integer default 0, note text, ref_guest_id integer);
create table if not exists passes(id integer primary key, guest_id integer, name text, total integer, used integer default 0, price integer, expires text, created text);
create table if not exists users(id integer primary key, login text unique, name text, role text, staff_id integer, salt text, pw text, active integer default 1);
create index if not exists b_start on bookings(start);
create index if not exists sm_item on stock_moves(item_id);
create index if not exists i_b on items(booking_id);
"""


def db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=10, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("pragma journal_mode=wal")
    return c


CONN = None
def q(sql, args=(), one=False):
    with LOCK:
        cur = CONN.execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()]
        return (rows[0] if rows else None) if one else rows
def x(sql, args=()):
    with LOCK:
        cur = CONN.execute(sql, args); CONN.commit(); return cur.lastrowid
def logw(who, what): x("insert into log(at,who,what) values(?,?,?)", (fmt(now()), who, what))


# ------------------------------------------------------------------ данные сайта → каталог
def site_data():
    for p in SITE_JSON:
        try: return json.load(open(p, encoding="utf-8"))
        except Exception: pass
    return {}


def sync_catalog():
    """Ресурсы и услуги берём из данных сайта — цены меняются в админке сайта, CRM подхватывает."""
    sd = site_data()
    res = [("bath", b["name"], b["price"], "час", b.get("cap", 6), sd.get("minHours", 3)) for b in sd.get("baths", []) if b["name"] in ("Прованс", "Таёжная", "Финская")]
    res += [("cabinet", b["name"], b["price"], "час", b.get("cap", 10), sd.get("minHours", 3)) for b in sd.get("baths", []) if b["name"] not in ("Прованс", "Таёжная", "Финская")]
    ch = sd.get("chan", {"price": 10000, "hours": 4, "cap": 8})
    res.append(("chan", "Молодильный чан", ch["price"], f"{ch.get('hours', 4)} ч", ch.get("cap", 8), ch.get("hours", 4)))
    if not res:
        res = [("bath", "Прованс", 5000, "час", 10, 3), ("bath", "Таёжная", 5000, "час", 8, 3), ("bath", "Финская", 3500, "час", 6, 3),
               ("cabinet", "Баварский домик", 5000, "час", 12, 3), ("cabinet", "Казачья хата", 7000, "час", 14, 3), ("chan", "Молодильный чан", 10000, "4 ч", 8, 4)]
    colors = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#9085e9"]
    for i, (kind, name, price, unit, cap, mh) in enumerate(res):
        r = q("select id from resources where name=?", (name,), one=True)
        if r: x("update resources set kind=?,price=?,unit=?,cap=?,min_hours=?,sort=? where id=?", (kind, price, unit, cap, mh, i, r["id"]))
        else: x("insert into resources(kind,name,price,unit,cap,min_hours,color,sort) values(?,?,?,?,?,?,?,?)", (kind, name, price, unit, cap, mh, colors[i % 6], i))
    svc = []
    for r in sd.get("rituals", []):
        n = r["name"]; cat = "Массаж" if "ассаж" in n else ("Мойки и пилинг" if re.search("ойка|ыльн|илинг", n) else "Парение")
        dur = 60 if "60" in n else 90 if "90" in n else 40 if "40" in n else 30 if ("30" in n or cat == "Массаж") else 25 if cat == "Парение" else 15
        svc.append((cat, n, r["price"], dur, "masseur" if cat == "Массаж" else "banshchik"))
    for e in sd.get("extras", [])[:40]:
        if isinstance(e, dict) and e.get("name") and e.get("price"):
            svc.append(("Дополнительно", e["name"], int(e["price"]), 0, ""))
    if not svc:
        svc = [("Парение", "Классическое парение", 3500, 25, "banshchik"), ("Парение", "Царское парение", 6200, 25, "banshchik"),
               ("Массаж", "Массаж 60 минут", 5000, 60, "masseur"), ("Мойки и пилинг", "Мыльная классика", 3200, 15, "banshchik")]
    for cat, n, p, d, role in svc:
        r = q("select id from services where name=?", (n,), one=True)
        if r: x("update services set cat=?,price=?,dur=?,role=? where id=?", (cat, p, d, role, r["id"]))
        else: x("insert into services(cat,name,price,dur,role) values(?,?,?,?,?)", (cat, n, p, d, role))
    h = sd.get("hall", {})
    if h: x("insert or replace into settings values('hall',?)", (json.dumps(h),))


def setting(k, default=None):
    r = q("select v from settings where k=?", (k,), one=True)
    return json.loads(r["v"]) if r else default


# ------------------------------------------------------------------ демо-данные
FN = "Алексей Андрей Дмитрий Сергей Иван Максим Артём Михаил Николай Павел Роман Евгений Владимир Олег Кирилл Анна Мария Елена Ольга Наталья Ирина Екатерина Татьяна Светлана Юлия Дарья".split()
LN = "Иванов Смирнов Кузнецов Попов Васильев Петров Соколов Михайлов Новиков Фёдоров Морозов Волков Алексеев Лебедев Семёнов Егоров Павлов Козлов Степанов Николаев Орлов Андреев Макаров Никитин Захаров".split()


def make_demo():
    """Правдоподобные данные за 120 дней назад и 21 день вперёд. Помечены как демо."""
    with LOCK:
        for t in ("guests", "bookings", "items", "payments", "certs", "shifts", "daily", "tasks", "log", "staff", "stock_items", "stock_moves", "recipes", "expenses", "reviews", "messages", "waitlist", "promos", "passes"):
            CONN.execute(f"delete from {t}")
        CONN.commit()
    rnd = random.Random(42)
    staff = [("Виктор Громов", "banshchik", 35), ("Степан Белов", "banshchik", 35), ("Артур Каримов", "banshchik", 35), ("Илья Тарасов", "banshchik", 30),
             ("Марина Котова", "masseur", 40), ("Алина Руденко", "masseur", 40), ("Ольга Лаптева", "admin", 0), ("Денис Шаров", "admin", 0)]
    sid = {}
    for n, role, pct in staff:
        sid[n] = x("insert into staff(name,role,phone,pct,salary_shift) values(?,?,?,?,?)", (n, role, "+7 9%02d %03d-%02d-%02d" % (rnd.randint(10, 99), rnd.randint(100, 999), rnd.randint(10, 99), rnd.randint(10, 99)), pct, 2500 if role != "admin" else 3500))
    by_role = {r: [i for (n, rr, _), i in zip(staff, sid.values()) if rr == r] for r in ("banshchik", "masseur", "admin")}
    t0 = now().replace(hour=0, minute=0, second=0, microsecond=0)
    gids = []
    for i in range(520):
        fem = rnd.random() < .35
        f = rnd.choice(FN[15:] if fem else FN[:15]); l = rnd.choice(LN) + ("а" if fem else "")
        ph = "+7 9%02d %03d-%02d-%02d" % (rnd.randint(10, 99), rnd.randint(100, 999), rnd.randint(10, 99), rnd.randint(10, 99))
        bd = f"{rnd.randint(1970, 2002)}-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"
        src = rnd.choices(["Сайт", "Яндекс Карты", "Телефон", "Рекомендация", "2ГИС", "Соцсети"], [30, 28, 20, 12, 5, 5])[0]
        created = fmt(t0 - dt.timedelta(days=rnd.randint(0, 400)))
        gids.append(x("insert into guests(name,phone,birthday,source,bonus,created) values(?,?,?,?,?,?)", (f"{f} {l}", ph, bd, src, 0, created)))
    loyal = gids[:90]
    res = q("select * from resources order by sort")
    svcs = q("select * from services where role!=''")
    par = [s for s in svcs if s["role"] == "banshchik"]; mas = [s for s in svcs if s["role"] == "masseur"]
    code_n = 1000
    for d in range(-120, 22):
        day = t0 + dt.timedelta(days=d)
        wk = day.weekday() >= 5
        season = 1 + .25 * (day.month in (11, 12, 1, 2)) - .2 * (day.month in (6, 7, 8))
        # смены
        for i, s in enumerate(by_role["banshchik"]):
            if (d + i) % 4 in (0, 1) or wk: x("insert into shifts(staff_id,date,start,end) values(?,?,?,?)", (s, day.strftime("%Y-%m-%d"), "09:00" if wk else "10:00", "23:00"))
        for i, s in enumerate(by_role["masseur"] + by_role["admin"]):
            if (d + i) % 2 == 0: x("insert into shifts(staff_id,date,start,end) values(?,?,?,?)", (s, day.strftime("%Y-%m-%d"), "09:00" if wk else "10:00", "23:00"))
        # общий зал и ресторан (в боевой версии — из iiko)
        if d <= 0:
            vis = int(rnd.gauss(115 if wk else 55, 12) * season)
            hall = vis * (4300 if wk else 3400)
            checks = int(vis * .55)
            x("insert or replace into daily values(?,?,?,?,?)", (day.strftime("%Y-%m-%d"), vis, hall, int(checks * rnd.gauss(1900, 150)), checks))
        # брони ресурсов
        for r in res:
            load = (.62 if wk else .34) * season * {"Финская": .7, "Казачья хата": .8, "Молодильный чан": .75}.get(r["name"], 1)
            open_h = 9 if wk else 10
            h = open_h + rnd.randint(0, 2)
            while h < 20:
                if rnd.random() < load:
                    dur = r["min_hours"] + (0 if r["kind"] == "chan" else rnd.choice([0, 0, 1, 1, 2]))
                    if h + dur > 23: break
                    st = day.replace(hour=h); en = st + dt.timedelta(hours=dur)
                    g = rnd.choice(loyal) if rnd.random() < .45 else rnd.choice(gids)
                    total = r["price"] if r["kind"] == "chan" else r["price"] * dur
                    code_n += 1
                    if d < 0: status = rnd.choices(["done", "cancelled", "no_show"], [90, 7, 3])[0]
                    elif d == 0: status = "arrived" if h <= now().hour else rnd.choice(["paid", "confirmed"])
                    else: status = rnd.choices(["paid", "confirmed", "new"], [55, 30, 15])[0]
                    src = rnd.choices(["Сайт", "Яндекс Карты", "Телефон", "2ГИС", "Повторно"], [36, 24, 22, 4, 14])[0]
                    bid = x("insert into bookings(code,guest_id,resource_id,start,end,guests,status,source,total,prepay,paid,created,updated) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (f"NB-{code_n}", g, r["id"], fmt(st), fmt(en), rnd.randint(2, r["cap"]), status, src, 0, 0, 0, fmt(st - dt.timedelta(days=rnd.randint(0, 9), hours=rnd.randint(1, 20))), fmt(st)))
                    extra = 0
                    for _ in range(rnd.choice([0, 0, 1, 1, 2, 3])):
                        s = rnd.choice(par + mas)
                        who = rnd.choice(by_role["masseur"] if s["role"] == "masseur" else by_role["banshchik"])
                        x("insert into items(booking_id,service_id,staff_id,name,price,qty,start) values(?,?,?,?,?,?,?)", (bid, s["id"], who, s["name"], s["price"], 1, fmt(st + dt.timedelta(minutes=30 * rnd.randint(0, dur * 2 - 1)))))
                        extra += s["price"]
                    total += extra
                    pre = round(total * int(CFG["PREPAY_PCT"]) / 100 / 100) * 100
                    paid = total if status in ("done", "arrived") else pre if status == "paid" else 0
                    if status == "no_show": paid = pre
                    x("update bookings set total=?,prepay=?,paid=? where id=?", (total, pre, paid, bid))
                    if paid:
                        x("insert into payments(booking_id,amount,method,status,created,paid_at) values(?,?,?,?,?,?)", (bid, pre if status != "done" else pre, "ЮKassa" if src in ("Сайт", "Яндекс Карты") else "Карта", "succeeded", fmt(st - dt.timedelta(days=1)), fmt(st - dt.timedelta(days=1))))
                        if paid > pre: x("insert into payments(booking_id,amount,method,status,created,paid_at) values(?,?,?,?,?,?)", (bid, paid - pre, rnd.choice(["Карта", "Карта", "Наличные", "Сертификат"]), "succeeded", fmt(en), fmt(en)))
                    h += dur + rnd.choice([0, 1])
                else:
                    h += 1
    # бонусы 5% от оплаченного
    x("update guests set bonus=(select coalesce(sum(b.paid),0)*5/100 from bookings b where b.guest_id=guests.id and b.status='done')")
    for i in range(40):
        nom = rnd.choice([5000, 5000, 10000, 10000, 35000])
        bal = nom if rnd.random() < .6 else rnd.choice([0, nom // 2])
        x("insert into certs(code,nominal,balance,buyer,status,created,expires) values(?,?,?,?,?,?,?)",
          (f"S-{rnd.randint(10000, 99999)}", nom, bal, q("select name from guests where id=?", (rnd.choice(gids),), one=True)["name"], "active" if bal else "used",
           fmt(t0 - dt.timedelta(days=rnd.randint(0, 200)))[:10], (t0 + dt.timedelta(days=rnd.randint(30, 365))).strftime("%Y-%m-%d")))
    for t, s, d in [("Закупить берёзовые веники — осталось 40 шт.", by_role["admin"][0], 1), ("Проверить температуру в купели «Таёжной»", by_role["banshchik"][0], 0),
                    ("Перезвонить гостям без предоплаты на завтра", by_role["admin"][1], 0), ("Обновить фото кабинета в Яндекс Картах", by_role["admin"][0], 3)]:
        x("insert into tasks(title,staff_id,due,created) values(?,?,?,?)", (t, s, (t0 + dt.timedelta(days=d)).strftime("%Y-%m-%d"), fmt(now())))
    demo_extras(rnd, gids, by_role, t0)
    x("insert or replace into settings values('demo','true')")
    logw("система", "Созданы демо-данные")


# ------------------------------------------------------------------ брони
ACTIVE = ("new", "confirmed", "paid", "arrived", "done")
STATUS = {"new": "Новая", "confirmed": "Подтверждена", "paid": "Предоплата", "arrived": "Гости в бане", "done": "Завершена", "cancelled": "Отменена", "no_show": "Не пришли"}


def overlaps(resource_id, start, end, skip=0):
    return q(f"select id,code,start,end from bookings where resource_id=? and status in {ACTIVE} and id!=? and start<? and end>?", (resource_id, skip, end, start))


def day_hours(date):
    wd = dt.datetime.strptime(date, "%Y-%m-%d").weekday()
    return (9 if wd >= 5 else 14 if wd == 2 else 10), 23  # сб–вс с 9, среда с 14


def find_guest(name, phone, source="Сайт"):
    ph = re.sub(r"\D", "", phone or "")[-10:]
    if len(ph) == 10:
        norm = f"+7 {ph[:3]} {ph[3:6]}-{ph[6:8]}-{ph[8:]}"
        g = q("select * from guests where phone=?", (norm,), one=True)
        if g: return g["id"]
        return x("insert into guests(name,phone,source,created) values(?,?,?,?)", (name or "Гость", norm, source, fmt(now())))
    return x("insert into guests(name,phone,source,created) values(?,?,?,?)", (name or "Гость", phone or "", source, fmt(now())))


def recalc(bid):
    b = q("select * from bookings where id=?", (bid,), one=True)
    r = q("select * from resources where id=?", (b["resource_id"],), one=True)
    hours = (parse(b["end"]) - parse(b["start"])).seconds / 3600
    base, _ = base_price(r, parse(b["start"]), hours)
    extra = sum(i["price"] * i["qty"] for i in q("select * from items where booking_id=?", (bid,)))
    p = promo_get(b["promo"]) if b.get("promo") else None
    off = int((base + extra) * p["pct"] / 100) if p else 0
    total = base + extra - off
    x("update bookings set discount=? where id=?", (off, bid))
    pre = round(total * int(CFG["PREPAY_PCT"]) / 100 / 100) * 100
    paid = sum(pp["amount"] for pp in q("select amount from payments where booking_id=? and status='succeeded'", (bid,)))
    x("update bookings set total=?,prepay=?,paid=?,updated=? where id=?", (total, pre, paid, fmt(now()), bid))
    if paid >= pre and b["status"] in ("new", "confirmed"): x("update bookings set status='paid' where id=?", (bid,))


def create_booking(d, who="сайт"):
    rid = int(d["resource_id"]); st = parse(d["start"]); hours = float(d.get("hours") or 0)
    r = q("select * from resources where id=?", (rid,), one=True)
    if not r: raise ValueError("Нет такой бани")
    hours = max(hours, r["min_hours"] or 1)
    en = st + dt.timedelta(hours=hours)
    o, c = day_hours(st.strftime("%Y-%m-%d"))
    if st.hour < o or en > st.replace(hour=c, minute=0): raise ValueError(f"Работаем с {o}:00 до {c}:00")
    if overlaps(rid, fmt(st), fmt(en), int(d.get("id") or 0)): raise ValueError("Это время уже занято")
    gid = int(d["guest_id"]) if d.get("guest_id") else find_guest(d.get("name"), d.get("phone"), d.get("source", "Сайт"))
    if d.get("id"):
        bid = int(d["id"])
        x("update bookings set guest_id=?,resource_id=?,start=?,end=?,guests=?,comment=?,source=? where id=?", (gid, rid, fmt(st), fmt(en), int(d.get("guests") or 2), d.get("comment", ""), d.get("source", "Телефон"), bid))
        x("delete from items where booking_id=?", (bid,))
    else:
        n = (q("select max(id) m from bookings", one=True)["m"] or 0) + 2000
        bid = x("insert into bookings(code,guest_id,resource_id,start,end,guests,status,source,total,prepay,comment,created,updated) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"NB-{n}", gid, rid, fmt(st), fmt(en), int(d.get("guests") or 2), "new", d.get("source", "Сайт"), 0, 0, d.get("comment", ""), fmt(now()), fmt(now())))
    if d.get("promo") is not None:
        pr = promo_get(d.get("promo"))
        if d.get("promo") and not pr: raise ValueError("Промокод не найден или закончился")
        x("update bookings set promo=? where id=?", (pr["code"] if pr else None, bid))
        if pr and not d.get("id"): x("update promos set uses=uses+1 where code=?", (pr["code"],))
    btoken(bid)
    for it in d.get("items", []):
        s = q("select * from services where id=?", (int(it["service_id"]),), one=True)
        if s: x("insert into items(booking_id,service_id,staff_id,name,price,qty,start) values(?,?,?,?,?,?,?)", (bid, s["id"], it.get("staff_id"), s["name"], s["price"], int(it.get("qty") or 1), it.get("start") or fmt(st)))
    recalc(bid)
    b = q("select code from bookings where id=?", (bid,), one=True)
    logw(who, f"Бронь {b['code']}: {r['name']} {fmt(st)} на {hours:g} ч")
    if who == "сайт": send_admin(f"🔥 Онлайн-бронь {b['code']}: {r['name']}, {fmt(st)} на {hours:g} ч — {d.get('name') or 'гость'} {d.get('phone') or ''}")
    return bid


def booking_full(bid):
    b = q("""select b.*, g.name gname, g.phone gphone, g.bonus gbonus, r.name rname, r.kind rkind, r.color rcolor from bookings b
             left join guests g on g.id=b.guest_id left join resources r on r.id=b.resource_id where b.id=?""", (bid,), one=True)
    if not b: return None
    b["items"] = q("select i.*, s.name sname from items i left join staff s on s.id=i.staff_id where booking_id=? order by start", (bid,))
    b["payments"] = q("select * from payments where booking_id=? order by id", (bid,))
    b["status_ru"] = STATUS.get(b["status"], b["status"])
    return b


# ------------------------------------------------------------------ ЮKassa
def yk_req(method, path, body=None, idem=None):
    auth = base64.b64encode(f"{CFG['YK_SHOP_ID']}:{CFG['YK_SECRET']}".encode()).decode()
    h = {"Authorization": "Basic " + auth, "Content-Type": "application/json"}
    if idem: h["Idempotence-Key"] = idem
    req = urllib.request.Request(YK_API + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
    with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as r:
        return json.loads(r.read())


def create_payment(bid, amount=None, who="сайт"):
    b = booking_full(bid)
    due = b["prepay"] - b["paid"] if b["paid"] < b["prepay"] else b["total"] - b["paid"]
    amount = int(amount or due)
    if amount <= 0: raise ValueError("Бронь уже оплачена")
    pid = x("insert into payments(booking_id,amount,method,status,created) values(?,?,?,?,?)", (bid, amount, "ЮKassa", "pending", fmt(now())))
    nxt = f"/crm/book/?done={b['code']}&t={btoken(bid)}"; ret = CFG["PUBLIC_URL"].rstrip("/") + nxt
    if yk_on():
        body = {"amount": {"value": f"{amount}.00", "currency": "RUB"}, "capture": True,
                "confirmation": {"type": "redirect", "return_url": ret},
                "description": f"Предоплата брони {b['code']}: {b['rname']}, {b['start']}"[:128],
                "metadata": {"booking_id": str(bid), "payment_id": str(pid), "code": b["code"]}}
        if CFG.get("YK_RECEIPT") == "1":   # чек 54-ФЗ через «Чеки от ЮKassa» или подключённую кассу
            ph = re.sub(r"\D", "", b["gphone"] or "")
            body["receipt"] = {"customer": {"phone": "7" + ph[-10:]} if len(ph) >= 10 else {"email": "nosbani@bk.ru"},
                               "items": [{"description": f"Предоплата: {b['rname']} {b['start'][:10]}"[:128], "quantity": "1.00",
                                          "amount": {"value": f"{amount}.00", "currency": "RUB"}, "vat_code": int(CFG.get("YK_VAT", "1")),
                                          "payment_mode": "partial_prepayment" if amount < b["total"] else "full_prepayment", "payment_subject": "service"}]}
        res = yk_req("POST", "/payments", body, idem=f"nb-{pid}-{uuid.uuid4().hex[:8]}")
        url = res["confirmation"]["confirmation_url"]
        x("update payments set ext_id=?,url=? where id=?", (res["id"], url, pid))
    else:
        from urllib.parse import quote as uq
        url = f"/crm/pay-demo/?p={pid}&next={uq(nxt, safe='')}"
        x("update payments set ext_id=?,url=? where id=?", (f"demo-{pid}", url, pid))
    logw(who, f"Ссылка на оплату {amount} ₽ по брони {b['code']}")
    return {"payment_id": pid, "url": url, "amount": amount, "mode": "yookassa" if yk_on() else "demo"}


def create_cert_payment(cid):
    c = q("select * from certs where id=?", (cid,), one=True)
    pid = x("insert into payments(booking_id,amount,method,status,created,cert_id) values(?,?,?,?,?,?)", (None, c["nominal"], "ЮKassa", "pending", fmt(now()), cid))
    ret = site_url() + f"/crm/cert/?c={c['code']}&k={c['token']}"
    if yk_on():
        body = {"amount": {"value": f"{c['nominal']}.00", "currency": "RUB"}, "capture": True, "confirmation": {"type": "redirect", "return_url": ret},
                "description": f"Подарочный сертификат {c['code']} на {c['nominal']} ₽", "metadata": {"payment_id": str(pid), "cert": c["code"]}}
        if CFG.get("YK_RECEIPT") == "1":
            ph = re.sub(r"\D", "", c["phone"] or "")
            body["receipt"] = {"customer": {"phone": "7" + ph[-10:]}, "items": [{"description": f"Подарочный сертификат на {c['nominal']} ₽", "quantity": "1.00",
                               "amount": {"value": f"{c['nominal']}.00", "currency": "RUB"}, "vat_code": int(CFG.get("YK_VAT", "1")), "payment_mode": "full_prepayment", "payment_subject": "service"}]}
        res = yk_req("POST", "/payments", body, idem=f"cert-{pid}"); url = res["confirmation"]["confirmation_url"]
        x("update payments set ext_id=?,url=? where id=?", (res["id"], url, pid))
    else:
        from urllib.parse import quote as uq
        url = f"/crm/pay-demo/?p={pid}&next={uq(ret[len(site_url()):], safe='')}"; x("update payments set ext_id=?,url=? where id=?", (f"demo-{pid}", url, pid))
    return {"payment_id": pid, "url": url}


def mark_paid(pid, ext_status="succeeded"):
    p = q("select * from payments where id=?", (pid,), one=True)
    if not p or p["status"] == "succeeded": return
    if ext_status == "succeeded":
        x("update payments set status='succeeded',paid_at=? where id=?", (fmt(now()), pid))
        if p["cert_id"]:
            c = q("select * from certs where id=?", (p["cert_id"],), one=True)
            x("update certs set status='active' where id=?", (c["id"],)); logw("ЮKassa", f"Продан сертификат {c['code']} на {c['nominal']} ₽")
            send_admin(f"🎁 Онлайн-продажа сертификата {c['code']} на {c['nominal']} ₽ — {c['buyer']} {c['phone'] or ''}")
            return
        recalc(p["booking_id"])
        b = q("select code from bookings where id=?", (p["booking_id"],), one=True); logw("ЮKassa", f"Оплата {p['amount']} ₽ по брони {b['code']}")
        send_admin(f"💳 Оплата {p['amount']} ₽ по брони {b['code']}")
    elif ext_status == "canceled":
        x("update payments set status='canceled' where id=?", (pid,))


def check_payment(pid):
    """Статус берём только из API ЮKassa (тело вебхука не доверяем)."""
    p = q("select * from payments where id=?", (pid,), one=True)
    if p and yk_on() and p["ext_id"] and not p["ext_id"].startswith("demo") and p["status"] == "pending":
        try: mark_paid(pid, yk_req("GET", "/payments/" + p["ext_id"])["status"])
        except Exception as e: print("yk check", e, flush=True)


# ------------------------------------------------------------------ аналитика
def analytics(frm, to):
    A = {}
    bk = q(f"select b.*, r.name rname, r.kind from bookings b join resources r on r.id=b.resource_id where substr(start,1,10) between ? and ?", (frm, to))
    ok = [b for b in bk if b["status"] in ("done", "arrived", "paid", "confirmed")]
    days = [d["date"] for d in q("select date from daily where date between ? and ? order by date", (frm, to))]
    dly = {d["date"]: d for d in q("select * from daily where date between ? and ?", (frm, to))}
    rev_book = {}
    for b in ok: rev_book[b["start"][:10]] = rev_book.get(b["start"][:10], 0) + b["total"]
    alld = sorted(set(days) | set(rev_book))
    A["series"] = [{"date": d, "bookings": rev_book.get(d, 0), "hall": dly.get(d, {}).get("hall_rev", 0), "rest": dly.get(d, {}).get("rest_rev", 0)} for d in alld]
    A["rev_book"] = sum(b["total"] for b in ok); A["rev_hall"] = sum(d["hall_rev"] for d in dly.values()); A["rev_rest"] = sum(d["rest_rev"] for d in dly.values())
    A["revenue"] = A["rev_book"] + A["rev_hall"] + A["rev_rest"]
    A["visits"] = sum(d["hall_visits"] for d in dly.values())
    A["bookings"] = len(ok); A["avg_check"] = int(A["rev_book"] / len(ok)) if ok else 0
    A["cancel_rate"] = round(100 * len([b for b in bk if b["status"] in ("cancelled", "no_show")]) / len(bk), 1) if bk else 0
    nd = max(1, (dt.date.fromisoformat(to) - dt.date.fromisoformat(frm)).days + 1)
    load = []
    for r in q("select * from resources order by sort"):
        hrs = sum((parse(b["end"]) - parse(b["start"])).seconds / 3600 for b in ok if b["resource_id"] == r["id"])
        load.append({"name": r["name"], "color": r["color"], "hours": round(hrs), "pct": round(100 * hrs / (13.5 * nd)), "revenue": sum(b["total"] for b in ok if b["resource_id"] == r["id"])})
    A["load"] = load
    src = {}
    for b in ok: src[b["source"]] = src.get(b["source"], 0) + b["total"]
    A["sources"] = sorted([{"name": k, "revenue": v} for k, v in src.items()], key=lambda s: -s["revenue"])
    hm = [[0] * 14 for _ in range(7)]
    for b in ok:
        s = parse(b["start"]); e = parse(b["end"]); t = s
        while t < e:
            if 9 <= t.hour < 23: hm[t.weekday()][t.hour - 9] += 1
            t += dt.timedelta(hours=1)
    A["heat"] = hm
    svc = q(f"select i.name, count(*) n, sum(i.price*i.qty) rev from items i join bookings b on b.id=i.booking_id where b.status in ('done','arrived','paid','confirmed') and substr(b.start,1,10) between ? and ? group by i.name order by rev desc limit 8", (frm, to))
    A["services"] = svc
    gids = [b["guest_id"] for b in ok]
    A["guests"] = len(set(gids)); A["repeat"] = round(100 * len([g for g in set(gids) if gids.count(g) > 1]) / max(1, len(set(gids))))
    return A


def insights():
    out = []; t = now(); today = t.strftime("%Y-%m-%d"); tom = (t + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    np = q("select b.code, g.name, g.phone, r.name rname, b.start, b.prepay from bookings b join guests g on g.id=b.guest_id join resources r on r.id=b.resource_id where substr(start,1,10) in (?,?) and status in ('new','confirmed') order by start", (today, tom))
    if np: out.append({"level": "warn", "title": f"{len(np)} брон. на сегодня-завтра без предоплаты", "text": "Отправьте ссылку на оплату — так снижается доля неявок.", "action": "bookings?status=nopay", "list": [f"{b['code']} · {b['rname']} · {b['start'][5:]} · {b['name']}" for b in np[:5]]})
    lost = q("select g.id, g.name, max(b.start) last, count(*) n from guests g join bookings b on b.guest_id=g.id where b.status='done' group by g.id having n>=2 and last < ? order by n desc", (fmt(t - dt.timedelta(days=45)),))
    if lost: out.append({"level": "idea", "title": f"{len(lost)} постоянных гостей не были 45+ дней", "text": "Пригласите их: сообщение с бонусом за возвращение обычно возвращает каждого пятого.", "action": "guests?seg=lost", "list": [f"{g['name']} · {g['n']} визитов · был {g['last'][:10]}" for g in lost[:5]]})
    A = analytics((t - dt.timedelta(days=28)).strftime("%Y-%m-%d"), today)
    low = [l for l in A["load"] if l["pct"] < 30]
    if low: out.append({"level": "idea", "title": "Низкая загрузка: " + ", ".join(l["name"] for l in low), "text": f"За 4 недели загрузка {', '.join(str(l['pct']) + '%' for l in low)}. Дневная акция в будни 10:00–15:00 заполнит пустые часы.", "action": "analytics"})
    hm = A["heat"]; wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    peak = max(((d, h) for d in range(7) for h in range(14)), key=lambda p: hm[p[0]][p[1]])
    out.append({"level": "info", "title": f"Пик спроса — {wd[peak[0]]} {peak[1] + 9}:00", "text": "В пиковые часы держите на смене двух банщиков и продавайте парения при бронировании.", "action": "staff"})
    bd = q("select name, phone, birthday from guests where birthday is not null and substr(birthday,6,5) between ? and ?", (t.strftime("%m-%d"), (t + dt.timedelta(days=7)).strftime("%m-%d")))
    if bd: out.append({"level": "idea", "title": f"У {len(bd)} гостей день рождения на этой неделе", "text": "Поздравьте и предложите сертификат или парение в подарок.", "action": "guests?seg=bday", "list": [f"{g['name']} · {g['birthday'][5:]}" for g in bd[:5]]})
    low = [i for i in stock_report() if i["low"]]
    if low: out.insert(0, {"level": "warn", "title": f"Склад: заканчивается {len(low)} позиц.", "text": "Закажите заранее, чтобы не сорвать парения.", "action": "stock", "list": [f"{i['name']} — {i['qty']:g} {i['unit']} (минимум {i['min_qty']:g})" + (f", хватит на {i['days_left']} дн." if i['days_left'] is not None else "") for i in low[:5]]})
    bad = q("select rv.rating, rv.text, g.name from reviews rv join bookings b on b.id=rv.booking_id join guests g on g.id=b.guest_id where rv.rating<=3 and rv.at>=? order by rv.at desc", (fmt(t - dt.timedelta(days=14)),))
    if bad: out.append({"level": "warn", "title": f"{len(bad)} низких оценок за 2 недели", "text": "Позвоните гостям до того, как они напишут отзыв на картах.", "action": "messages", "list": [f"{b_['rating']}★ {b_['name']}: {b_['text'][:60]}" for b_ in bad[:4]]})
    wl = q("select count(*) n from waitlist where status='wait' and date>=?", (t.strftime("%Y-%m-%d"),), one=True)["n"]
    if wl: out.append({"level": "info", "title": f"{wl} гостей в листе ожидания", "text": "При отмене брони система сама предложит им освободившееся время.", "action": "bookings?status=waitlist"})
    certs = q("select count(*) n, sum(balance) s from certs where status='active' and expires < ?", ((t + dt.timedelta(days=30)).strftime("%Y-%m-%d"),), one=True)
    if certs and certs["n"]: out.append({"level": "info", "title": f"{certs['n']} сертификатов сгорают в течение месяца", "text": f"Остаток {certs['s']:,} ₽. Напомните владельцам — они придут и потратят больше номинала.".replace(",", " "), "action": "certs"})
    return out


def staff_report(frm, to):
    out = []
    for s in q("select * from staff where active=1 order by role, name"):
        it = q("select i.price*i.qty v from items i join bookings b on b.id=i.booking_id where i.staff_id=? and b.status in ('done','arrived') and substr(b.start,1,10) between ? and ?", (s["id"], frm, to))
        sh = q("select count(*) n from shifts where staff_id=? and date between ? and ?", (s["id"], frm, to), one=True)["n"]
        sales = sum(i["v"] for i in it)
        out.append({**s, "procedures": len(it), "sales": sales, "shifts": sh, "pay": sh * (s["salary_shift"] or 0) + sales * (s["pct"] or 0) // 100})
    return out


# ------------------------------------------------------------------ v2: цены, отмены, сообщения, склад, финансы
YA_REVIEW = "https://yandex.ru/maps/org/nosovihinskie_bani/26400482508/reviews/?add-review=true"
DEFAULT_RULES = [{"name": "Дневной пар в будни", "days": [0, 1, 2, 3, 4], "from": 10, "to": 15, "pct": -15, "kinds": ["bath", "cabinet"], "on": True}]
DEFAULT_PASSES = [{"name": "10 посещений общего зала (будни)", "visits": 10, "price": 27000, "days": 180},
                  {"name": "5 классических парений", "visits": 5, "price": 15750, "days": 180}]


def rules(): return [r for r in setting("price_rules", DEFAULT_RULES) if r.get("on")]


def base_price(r, st, hours):
    """Цена аренды с учётом правил динамической цены (по получасам). Возвращает (цена, цена без скидок)."""
    if r["kind"] == "chan":
        full = r["price"] + int(max(0, hours - (r["min_hours"] or 4)) * 2000)
        return full, full
    full = int(r["price"] * hours); amt = 0.0; t = st
    for _ in range(int(round(hours * 2))):
        pct = sum(x["pct"] for x in rules() if t.weekday() in x["days"] and x["from"] <= t.hour < x["to"] and r["kind"] in x.get("kinds", ["bath", "cabinet"]))
        amt += r["price"] / 2 * (1 + pct / 100); t += dt.timedelta(minutes=30)
    return int(round(amt / 10) * 10), full


def promo_get(code):
    if not code: return None
    p = q("select * from promos where upper(code)=upper(?) and active=1", (code.strip(),), one=True)
    if p and p["max_uses"] and p["uses"] >= p["max_uses"]: return None
    return p


def quote(rid, start, hours, svc_ids=(), promo=""):
    r = q("select * from resources where id=?", (int(rid),), one=True); st = parse(start)
    hours = max(float(hours or 0), r["min_hours"] or 1)
    base, full = base_price(r, st, hours)
    extras = sum((q("select price from services where id=?", (int(s),), one=True) or {"price": 0})["price"] for s in svc_ids)
    p = promo_get(promo); off = int((base + extras) * p["pct"] / 100) if p else 0
    total = base + extras - off
    return {"base": base, "full": full, "rule_off": full - base, "extras": extras, "promo": p["code"] if p else "", "promo_off": off,
            "total": total, "prepay": round(total * int(CFG["PREPAY_PCT"]) / 100 / 100) * 100, "hours": hours}


# --- сообщения гостям и администратору
def lead_env():
    cfg = {}
    try:
        for line in open("/etc/nosbani/lead.env", encoding="utf-8"):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1); cfg[k] = v.strip('"')
    except FileNotFoundError: pass
    return cfg


def send_admin(text):
    """Администратору в MAX (бот из сервиса заявок). В демо — только в журнал сообщений."""
    status = "демо"
    if CFG.get("DEMO") != "1":
        cfg = lead_env(); status = "не настроено"
        if cfg.get("MAX_TOKEN"):
            ok = 0
            for k, ids_ in (("user_id", cfg.get("MAX_USERS", "")), ("chat_id", cfg.get("MAX_CHATS", ""))):
                for i in re.findall(r"-?\d+", ids_):
                    for host in ("https://platform-api2.max.ru", "https://platform-api.max.ru"):
                        try:
                            urllib.request.urlopen(urllib.request.Request(f"{host}/messages?{k}={i}", data=json.dumps({"text": text[:3900]}).encode(),
                                                   headers={"Authorization": cfg["MAX_TOKEN"], "Content-Type": "application/json"}), timeout=15).read(); ok += 1; break
                        except Exception: pass
            status = "отправлено" if ok else "ошибка"
    x("insert into messages(at,guest_id,phone,channel,kind,text,status) values(?,?,?,?,?,?,?)", (fmt(now()), None, "", "MAX админу", "admin", text[:1000], status))


def send_guest(guest_id, kind, text, booking_id=None):
    """Гостю по SMS (sms.ru, если задан SMS_RU_KEY). Без ключа — запись в журнал «к отправке»."""
    g = q("select * from guests where id=?", (guest_id,), one=True) or {}
    phone = re.sub(r"\D", "", g.get("phone", ""))[-10:]
    status = "демо" if CFG.get("DEMO") == "1" else "нет SMS-шлюза"
    if CFG.get("SMS_RU_KEY") and CFG.get("DEMO") != "1" and len(phone) == 10:
        try:
            from urllib.parse import urlencode
            r = json.loads(urllib.request.urlopen("https://sms.ru/sms/send?" + urlencode({"api_id": CFG["SMS_RU_KEY"], "to": "7" + phone, "msg": text, "json": 1}), timeout=15).read())
            status = "отправлено" if r.get("status") == "OK" else "ошибка"
        except Exception: status = "ошибка"
    x("insert into messages(at,guest_id,phone,channel,kind,text,status,booking_id) values(?,?,?,?,?,?,?,?)", (fmt(now()), guest_id, g.get("phone", ""), "SMS", kind, text, status, booking_id))


def site_url(): return CFG.get("PUBLIC_URL", "").rstrip("/")


def btoken(bid):
    b = q("select token from bookings where id=?", (bid,), one=True)
    if b and b["token"]: return b["token"]
    t = secrets.token_urlsafe(8); x("update bookings set token=? where id=?", (t, bid)); return t


# --- отмена, возврат, лист ожидания
def cancel_booking(bid, who, by_guest=False, force_refund=None):
    b = booking_full(bid)
    if b["status"] in ("cancelled", "done", "no_show"): raise ValueError("Бронь уже закрыта")
    left = (parse(b["start"]) - now()).total_seconds() / 3600; ch = int(setting("cancel_hours", 24))
    refund = (left >= ch) if force_refund is None else force_refund
    back = 0
    if refund:
        for p in q("select * from payments where booking_id=? and status='succeeded' and amount>0 and refund_of is null", (bid,)):
            if q("select 1 from payments where refund_of=?", (p["id"],), one=True): continue
            if yk_on() and p["ext_id"] and not p["ext_id"].startswith("demo"):
                yk_req("POST", "/refunds", {"payment_id": p["ext_id"], "amount": {"value": f"{p['amount']}.00", "currency": "RUB"}}, idem=f"rf-{p['id']}")
            x("insert into payments(booking_id,amount,method,status,created,paid_at,refund_of) values(?,?,?,?,?,?,?)", (bid, -p["amount"], "Возврат · " + p["method"], "succeeded", fmt(now()), fmt(now()), p["id"]))
            back += p["amount"]
    x("update bookings set status='cancelled', updated=? where id=?", (fmt(now()), bid))
    x("update bookings set paid=(select coalesce(sum(amount),0) from payments where booking_id=? and status='succeeded') where id=?", (bid, bid))
    logw(who, f"{b['code']}: отмена{' гостем' if by_guest else ''}, возврат {back} ₽")
    send_admin(f"❌ Отмена {b['code']}: {b['rname']}, {b['start']} — {b['gname']}. Возврат {back} ₽." + (" Отменил сам гость." if by_guest else ""))
    offer_waitlist(b["resource_id"], b["start"], b["end"])
    return back


def offer_waitlist(rid, start, end):
    for w in q("select * from waitlist where status='wait' and resource_id=? and date=? and from_t<? and to_t>?", (rid, start[:10], end[11:], start[11:])):
        r = q("select name from resources where id=?", (rid,), one=True)
        send_guest(w["guest_id"], "waitlist", f"Носовихинские бани: освободилось время {start[8:10]}.{start[5:7]} с {start[11:]} — баня «{r['name']}». Забронировать: {site_url()}/crm/book/?r={rid}&d={start[:10]}")
        x("update waitlist set status='offered' where id=?", (w["id"],))
        send_admin(f"🔔 Лист ожидания: {r['name']} {start[:16]} освободилось — гостю отправлено предложение.")


# --- склад
def consume(bid):
    b = q("select * from bookings where id=?", (bid,), one=True)
    if not b or b["consumed"]: return
    r = q("select kind from resources where id=?", (b["resource_id"],), one=True)
    need = {}
    for rc in q("select * from recipes where target=?", ("res:" + r["kind"],)):
        need[rc["item_id"]] = need.get(rc["item_id"], 0) + rc["qty"] * (b["guests"] if rc["per_guest"] else 1)
    for it in q("select service_id from items where booking_id=?", (bid,)):
        for rc in q("select * from recipes where target=?", (f"svc:{it['service_id']}",)):
            need[rc["item_id"]] = need.get(rc["item_id"], 0) + rc["qty"]
    for iid, n in need.items():
        x("insert into stock_moves(item_id,qty,kind,cost,note,booking_id,at,who) values(?,?,?,?,?,?,?,?)", (iid, -n, "out", 0, b["code"], bid, b["end"], "авто"))
        x("update stock_items set qty=qty-? where id=?", (n, iid))
    x("update bookings set consumed=1 where id=?", (bid,))


def stock_report():
    since = fmt(now() - dt.timedelta(days=30))
    items = q("select * from stock_items order by cat, name")
    for i in items:
        used = -(q("select coalesce(sum(qty),0) s from stock_moves where item_id=? and kind in ('out','writeoff') and at>=?", (i["id"], since), one=True)["s"])
        i["per_day"] = round(used / 30, 2); i["days_left"] = int(i["qty"] / i["per_day"]) if i["per_day"] > 0 else None
        i["value"] = int(i["qty"] * i["cost"]); i["low"] = i["qty"] <= i["min_qty"]
        i["used30"] = round(used, 1); i["spent30"] = int(used * i["cost"])
    return items


# --- финансы
EXP_CATS = ["Зарплата (из CRM)", "Закупки склада", "Дрова", "Электричество", "Вода", "Газ", "Стирка белья", "Реклама", "Ремонт и обслуживание", "Аренда", "Налоги", "Прочее"]


def finance(month):
    y, m = map(int, month.split("-")); frm = f"{month}-01"
    to = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)).isoformat()
    today = now().strftime("%Y-%m-%d"); upto = min(today, to)
    A = analytics(frm, upto)
    other = q("select coalesce(sum(case when cert_id is not null then amount end),0) cert, coalesce(sum(case when pass_id is not null then amount end),0) pass from payments where status='succeeded' and substr(paid_at,1,10) between ? and ?", (frm, upto), one=True)
    rev = {"Брони бань и услуги": A["rev_book"], "Общий зал": A["rev_hall"], "Ресторан": A["rev_rest"], "Сертификаты": other["cert"], "Абонементы": other["pass"]}
    exp = {}
    for e in q("select cat, sum(amount) s from expenses where date between ? and ? group by cat", (frm, upto)): exp[e["cat"]] = e["s"]
    pay = sum(s["pay"] for s in staff_report(frm, upto)); exp["Зарплата (из CRM)"] = pay
    R, E = sum(rev.values()), sum(exp.values())
    plan = setting("plan_" + month, 0)
    days = (dt.date.fromisoformat(to) - dt.date.fromisoformat(frm)).days + 1
    passed = max(1, (dt.date.fromisoformat(upto) - dt.date.fromisoformat(frm)).days + 1)
    future = q(f"select coalesce(sum(total),0) s from bookings where substr(start,1,10) > ? and substr(start,1,10) <= ? and status in ('new','confirmed','paid')", (upto, to), one=True)["s"]
    daily = (A["rev_hall"] + A["rev_rest"]) / passed
    forecast = int(R + future + daily * (days - passed) + (A["rev_book"] / passed) * (days - passed) * .35)
    return {"month": month, "from": frm, "to": to, "upto": upto, "revenue": rev, "R": R, "expenses": exp, "E": E, "profit": R - E,
            "margin": round(100 * (R - E) / R) if R else 0, "plan": plan, "forecast": forecast, "booked_future": future, "days": days, "passed": passed,
            "list": q("select * from expenses where date between ? and ? order by date desc, id desc", (frm, to)), "cats": EXP_CATS}


# --- фоновые задачи: напоминания, отзывы, утренний отчёт
def jobs():
    t = now()
    for b in q(f"""select b.id,b.code,b.start,b.guest_id,r.name rname from bookings b join resources r on r.id=b.resource_id
                  where b.status in ('new','confirmed','paid') and b.reminded=0 and b.start between ? and ?""", (fmt(t + dt.timedelta(hours=20)), fmt(t + dt.timedelta(hours=26)))):
        send_guest(b["guest_id"], "reminder", f"Носовихинские бани: ждём вас {b['start'][8:10]}.{b['start'][5:7]} в {b['start'][11:]}, баня «{b['rname']}». Балашиха, Центральная ул., 98, подъезд 1. Изменить или отменить: {site_url()}/crm/book/?done={b['code']}&t={btoken(b['id'])}", b["id"])
        x("update bookings set reminded=1 where id=?", (b["id"],))
    for b in q("select id,code,guest_id from bookings where status='done' and reviewed=0 and end between ? and ?", (fmt(t - dt.timedelta(hours=48)), fmt(t - dt.timedelta(hours=2)))):
        send_guest(b["guest_id"], "review", f"Спасибо, что были в Носовихинских банях! Как вам пар? Оцените визит — это 10 секунд: {site_url()}/crm/r/?c={b['code']}&t={btoken(b['id'])}", b["id"])
        x("update bookings set reviewed=1 where id=?", (b["id"],))
    for b in q("select id from bookings where status='done' and consumed=0 and end > ?", (fmt(t - dt.timedelta(days=3)),)): consume(b["id"])
    if t.hour == 9 and setting("report_day") != t.strftime("%Y-%m-%d"):
        x("insert or replace into settings values('report_day',?)", (json.dumps(t.strftime("%Y-%m-%d")),))
        y = (t - dt.timedelta(days=1)).strftime("%Y-%m-%d"); A = analytics(y, y)
        today = q(f"select count(*) n, coalesce(sum(total),0) s, sum(case when status in ('new','confirmed') then 1 else 0 end) np from bookings where substr(start,1,10)=? and status in {ACTIVE}", (t.strftime("%Y-%m-%d"),), one=True)
        low = [i for i in stock_report() if i["low"]]
        rv = q("select count(*) n, avg(rating) a, sum(case when rating<=3 then 1 else 0 end) bad from reviews where substr(at,1,10)=?", (y,), one=True)
        send_admin("☀️ Утро в Носовихинских банях\n" + f"Вчера: выручка {A['revenue']:,} ₽, броней {A['bookings']}, гостей в зале {A['visits']}.\n".replace(",", " ")
                   + f"Сегодня: {today['n']} броней на {today['s']:,} ₽, без предоплаты — {today['np'] or 0}.\n".replace(",", " ")
                   + (f"Отзывы вчера: {rv['n']}, средняя {rv['a']:.1f}" + (f", плохих — {rv['bad']}" if rv["bad"] else "") + ".\n" if rv["n"] else "")
                   + ("Склад, пора докупить: " + ", ".join(f"{i['name']} ({i['qty']:g} {i['unit']})" for i in low[:6]) if low else "Склад в порядке."))


# --- пароли сотрудников
def pw_hash(pw, salt): return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()
def set_password(uid, pw):
    if len(pw) < 8: raise ValueError("Пароль — минимум 8 символов")
    salt = secrets.token_hex(16); x("update users set salt=?, pw=? where id=?", (salt, pw_hash(pw, salt), uid))
FAILS = {}


def demo_extras(rnd, gids, by_role, t0):
    """Склад, расходы, отзывы, сообщения, лист ожидания, промокоды, абонементы — для демо."""
    for t in ("stock_items", "stock_moves", "recipes", "expenses", "reviews", "messages", "waitlist", "promos", "passes", "users"):
        x(f"delete from {t}")
    ITEMS = [("Веники", "Веник дубовый", "шт", 40, 350), ("Веники", "Веник берёзовый", "шт", 30, 300), ("Веники", "Веник пихтовый", "шт", 15, 450),
             ("Веники", "Веник можжевеловый", "шт", 8, 550), ("Травы и уход", "Травяной сбор для запарки", "уп", 10, 280), ("Травы и уход", "Мёд для парения", "кг", 2, 900),
             ("Травы и уход", "Соль морская", "кг", 3, 150), ("Травы и уход", "Скраб кофейный", "кг", 2, 1200), ("Травы и уход", "Масло для массажа", "л", 2, 1800),
             ("Травы и уход", "Мыло натуральное", "шт", 20, 120), ("Травы и уход", "Мочалка лыковая", "шт", 15, 180), ("Травы и уход", "Цитрусы (апельсин, лимон)", "кг", 5, 220),
             ("Расходники", "Лёд", "кг", 20, 40), ("Расходники", "Тапочки одноразовые", "пара", 100, 35), ("Расходники", "Шапка банная войлочная", "шт", 10, 450),
             ("Расходники", "Комплект: простынь + полотенце (стирка)", "компл", 60, 90), ("Расходники", "Чай травяной", "уп", 10, 320)]
    iid = {}
    for cat, n, u, mn, c in ITEMS: iid[n] = x("insert into stock_items(cat,name,unit,qty,min_qty,cost) values(?,?,?,?,?,?)", (cat, n, u, 0, mn, c))
    sv = {s["name"]: s["id"] for s in q("select id,name from services")}
    R = {"Классическое парение": [("Веник дубовый", 1), ("Веник берёзовый", 1)], "Классическое со льдом": [("Веник дубовый", 1), ("Веник берёзовый", 1), ("Лёд", 2)],
         "Таёжное парение": [("Веник пихтовый", 2)], "Цитрусовый бриз": [("Веник дубовый", 1), ("Цитрусы (апельсин, лимон)", 1)],
         "Северное сияние": [("Веник пихтовый", 2), ("Лёд", 2)], "Царское парение": [("Веник дубовый", 1), ("Травяной сбор для запарки", 1), ("Мёд для парения", .1)],
         "Авторское парение": [("Веник пихтовый", 2), ("Веник можжевеловый", 1), ("Масло для массажа", .01)], "Холодное парение": [("Лёд", 3)],
         "Классическое в 4 руки": [("Веник дубовый", 2), ("Веник берёзовый", 2)], "Таёжное в 4 руки": [("Веник пихтовый", 4)],
         "Мойка берёзовым веником": [("Веник берёзовый", 1), ("Мыло натуральное", 1)], "Мыльная классика": [("Мыло натуральное", 1)], "Лыковая мойка": [("Мочалка лыковая", 1), ("Мыло натуральное", 1)],
         "Пилинг": [("Скраб кофейный", .15), ("Соль морская", .15)], "Мыльный массаж": [("Мыло натуральное", 1)]}
    for n, rc in R.items():
        if n in sv:
            for it, qn in rc: x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,0)", (f"svc:{sv[n]}", iid[it], qn))
    for n, s in sv.items():
        if "ассаж" in n and n not in R: x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,0)", (f"svc:{s}", iid["Масло для массажа"], .03))
    for kind in ("bath", "cabinet"):
        for it, qn in [("Тапочки одноразовые", 1), ("Комплект: простынь + полотенце (стирка)", 1)]: x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,1)", (f"res:{kind}", iid[it], qn))
        x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,0)", (f"res:{kind}", iid["Чай травяной"], .3))
    for it, qn in [("Травяной сбор для запарки", 2), ("Цитрусы (апельсин, лимон)", 3)]: x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,0)", ("res:chan", iid[it], qn))
    x("update bookings set reminded=1, reviewed=1")
    for b in q("select id from bookings where status='done'"): consume(b["id"])
    # закупки раз в неделю под расход + текущий остаток
    for i in q("select * from stock_items"):
        used = -(q("select coalesce(sum(qty),0) s from stock_moves where item_id=?", (i["id"],), one=True)["s"])
        weeks = 17; per = used / weeks
        for w in range(weeks, 0, -1):
            d = t0 - dt.timedelta(days=w * 7 - 1)
            n = round(per * rnd.uniform(.95, 1.25) + (i["min_qty"] * 1.6 if w == weeks else 0), 1)
            if n <= 0: continue
            x("insert into stock_moves(item_id,qty,kind,cost,note,at,who) values(?,?,?,?,?,?,?)", (i["id"], n, "in", i["cost"], "поставка", fmt(d.replace(hour=11)), "Ольга Лаптева"))
            x("insert into expenses(date,cat,amount,note,who) values(?,?,?,?,?)", (d.strftime("%Y-%m-%d"), "Закупки склада", int(n * i["cost"]), i["name"], "склад"))
        bal = q("select coalesce(sum(qty),0) s from stock_moves where item_id=?", (i["id"],), one=True)["s"]
        pd_ = used / (weeks * 7)
        if pd_ > 0: x("update stock_items set min_qty=? where id=?", (max(1, round(pd_ * 5)), i["id"])); i["min_qty"] = max(1, round(pd_ * 5))
        target = round(max(pd_ * rnd.choice([2.5, 4, 9, 12, 15, 18, 22, 26]), i["min_qty"] * (.5 if pd_ == 0 else 0)), 1) if pd_ > 0 else float(rnd.randint(8, 30))
        if abs(target - bal) > .01: x("insert into stock_moves(item_id,qty,kind,cost,note,at,who) values(?,?,?,?,?,?,?)", (i["id"], target - bal, "inventory", 0, "инвентаризация", fmt(t0 - dt.timedelta(days=1, hours=-20)), "Ольга Лаптева"))
        x("update stock_items set qty=? where id=?", (target, i["id"]))
    for k in range(5):
        x("insert into stock_moves(item_id,qty,kind,cost,note,at,who) values(?,?,?,?,?,?,?)", (iid[rnd.choice(["Веник дубовый", "Веник берёзовый", "Мыло натуральное"])], -rnd.randint(1, 3), "writeoff", 0, rnd.choice(["брак поставки", "рассыпался", "испорчено"]), fmt(t0 - dt.timedelta(days=rnd.randint(1, 40))), "Ольга Лаптева"))
    # расходы по месяцам
    for mb in range(4, -1, -1):
        d = (t0.replace(day=1) - dt.timedelta(days=31 * mb)).replace(day=1)
        for cat, lo, hi, days in [("Дрова", 45000, 60000, (1, 8, 15, 22)), ("Электричество", 150000, 210000, (3,)), ("Вода", 60000, 90000, (3,)), ("Газ", 40000, 70000, (4,)),
                                  ("Стирка белья", 22000, 32000, (2, 9, 16, 23)), ("Реклама", 60000, 60000, (1,)), ("Ремонт и обслуживание", 20000, 80000, (12,)), ("Налоги", 250000, 380000, (25,))]:
            for day in days:
                dd = d.replace(day=day)
                if dd.date() <= t0.date(): x("insert into expenses(date,cat,amount,note,who) values(?,?,?,?,?)", (dd.strftime("%Y-%m-%d"), cat, rnd.randrange(lo, hi + 1, 1000), {"Дрова": "берёза, 1 машина", "Стирка белья": "прачечная, неделя"}.get(cat, ""), "Владелец"))
    m = t0.strftime("%Y-%m"); pm = (t0.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    last = analytics(pm + "-01", (t0.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m-%d"))
    x("insert or replace into settings values(?,?)", ("plan_" + m, json.dumps(int(round(last["revenue"] * 1.05 / 100000) * 100000))))
    x("insert or replace into settings values(?,?)", ("plan_" + pm, json.dumps(int(round(last["revenue"] * .97 / 100000) * 100000))))
    # отзывы, сообщения
    done = q("select id,guest_id,end,code from bookings where status='done' order by end desc limit 260")
    bad = ["Долго ждали банщика, хотя записывались заранее.", "В раздевалке было прохладно.", "Не хватило полотенец, пришлось просить."]
    good = ["Отличный пар, банщик Виктор — мастер!", "Чан под снегом — сказка. Вернёмся.", "Всё чисто, вкусный чай, спасибо!", "Парение в 4 руки — лучшее, что было.", ""]
    for b in done[:90]:
        r_ = rnd.choices([5, 4, 3, 2], [78, 15, 5, 2])[0]
        x("insert into reviews(booking_id,rating,text,at) values(?,?,?,?)", (b["id"], r_, rnd.choice(bad) if r_ <= 3 else rnd.choice(good), fmt(parse(b["end"]) + dt.timedelta(hours=3))))
    for b in done[:40]:
        x("insert into messages(at,guest_id,phone,channel,kind,text,status,booking_id) values(?,?,?,?,?,?,?,?)", (fmt(parse(b["end"]) + dt.timedelta(hours=2)), b["guest_id"], "", "SMS", "review", "Спасибо, что были в Носовихинских банях! Как вам пар? Оцените визит — это 10 секунд: …/crm/r/", "демо", b["id"]))
    for b in q("select id,guest_id,start from bookings where start between ? and ? and status!='cancelled' order by start limit 40", (fmt(t0 - dt.timedelta(days=5)), fmt(now() + dt.timedelta(hours=26)))):
        x("insert into messages(at,guest_id,phone,channel,kind,text,status,booking_id) values(?,?,?,?,?,?,?,?)", (fmt(parse(b["start"]) - dt.timedelta(hours=24)), b["guest_id"], "", "SMS", "reminder", f"Носовихинские бани: ждём вас {b['start'][8:10]}.{b['start'][5:7]} в {b['start'][11:]}. Изменить или отменить: …", "демо", b["id"]))
    # лист ожидания, промокоды, абонементы
    res = q("select id from resources where kind in ('bath','cabinet')")
    sat = t0 + dt.timedelta(days=(5 - t0.weekday()) % 7 or 7)
    for k in range(5):
        g = rnd.choice(gids); fh = rnd.choice([12, 15, 17, 18])
        x("insert into waitlist(guest_id,resource_id,date,from_t,to_t,guests,status,created) values(?,?,?,?,?,?,?,?)", (g, rnd.choice(res)["id"], (sat + dt.timedelta(days=k % 2)).strftime("%Y-%m-%d"), f"{fh:02d}:00", f"{fh + 4:02d}:00", rnd.randint(3, 8), "wait", fmt(now() - dt.timedelta(hours=rnd.randint(2, 70)))))
    x("insert into promos(code,pct,active,uses,max_uses,note) values('WELCOME10',10,1,23,0,'Первый визит с сайта')")
    x("insert into promos(code,pct,active,uses,max_uses,note) values('ZIMA15',15,1,8,100,'Зимняя акция в будни')")
    for g in rnd.sample(gids[:90], 6):
        gg = q("select name from guests where id=?", (g,), one=True)
        x("insert into promos(code,pct,active,uses,max_uses,note,ref_guest_id) values(?,?,?,?,?,?,?)", (f"DRUG{rnd.randint(1000, 9999)}", 10, 1, rnd.randint(0, 4), 0, "Приведи друга: " + gg["name"], g))
    for k in range(14):
        pt = rnd.choice(DEFAULT_PASSES); g = rnd.choice(gids[:120]); d = t0 - dt.timedelta(days=rnd.randint(0, 100))
        pid = x("insert into passes(guest_id,name,total,used,price,expires,created) values(?,?,?,?,?,?,?)", (g, pt["name"], pt["visits"], rnd.randint(0, pt["visits"]), pt["price"], (d + dt.timedelta(days=pt["days"])).strftime("%Y-%m-%d"), fmt(d)))
        x("insert into payments(booking_id,amount,method,status,created,paid_at,pass_id) values(?,?,?,?,?,?,?)", (None, pt["price"], "Карта", "succeeded", fmt(d), fmt(d), pid))
    for c in q("select id,nominal,created from certs"):
        x("insert into payments(booking_id,amount,method,status,created,paid_at,cert_id) values(?,?,?,?,?,?,?)", (None, c["nominal"], rnd.choice(["ЮKassa", "Карта"]), "succeeded", c["created"] + " 12:00", c["created"] + " 12:00", c["id"]))
    x("insert or replace into settings values('price_rules',?)", (json.dumps(DEFAULT_RULES, ensure_ascii=False),))
    x("insert or replace into settings values('pass_types',?)", (json.dumps(DEFAULT_PASSES, ensure_ascii=False),))


# ------------------------------------------------------------------ HTTP
SESS = {}
ROLES = {"owner": "Владелец", "admin": "Администратор", "banshchik": "Банщик"}


class H(BaseHTTPRequestHandler):
    server_version = "nosbani-crm"
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json; charset=utf-8", extra=()):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Robots-Tag", "noindex, nofollow")
        for k, v in extra: self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    def js(self, obj, code=200, extra=()): self.send(code, json.dumps(obj, ensure_ascii=False, default=str), extra=extra)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000: raise ValueError("too big")
        raw = self.rfile.read(n) if n else b"{}"
        try: return json.loads(raw or b"{}")
        except Exception: return {}
    def me(self):
        c = self.headers.get("Cookie", ""); m = re.search(r"nbcrm=([\w-]+)", c)
        return SESS.get(m.group(1)) if m else None
    def qs(self):
        from urllib.parse import parse_qs, urlparse
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
    def page(self, name):
        try: self.send(200, open(os.path.join(HERE, name), encoding="utf-8").read(), "text/html; charset=utf-8")
        except FileNotFoundError: self.send(404, "not found", "text/plain")

    def do_GET(self):
        p = self.path.split("?")[0]; a = self.qs()
        try:
            if p in ("/crm", "/crm/"): return self.page("crm.html")
            if p.startswith("/crm/book"): return self.page("book.html")
            if p.startswith("/crm/pay-demo"): return self.page("paydemo.html")
            if p.startswith("/crm/cert"): return self.page("cert.html")
            if p.startswith("/crm/r"): return self.page("review.html")
            if p == "/api/crm/public/quote":
                return self.js(quote(a["resource"], a["start"], a.get("hours"), [i for i in a.get("items", "").split(",") if i], a.get("promo", "")))
            if p == "/api/crm/public/catalog":
                return self.js({"resources": q("select id,kind,name,price,unit,cap,min_hours from resources order by sort"), "services": q("select id,cat,name,price,dur from services where role!='' order by cat,price"),
                                "prepay_pct": int(CFG["PREPAY_PCT"]), "pay_mode": "yookassa" if yk_on() else "demo"})
            if p == "/api/crm/public/slots":
                date = a["date"]; rid = int(a["resource"]); o, c = day_hours(date)
                busy = q(f"select start,end from bookings where resource_id=? and status in {ACTIVE} and substr(start,1,10)=?", (rid, date))
                r = q("select kind from resources where id=?", (rid,), one=True); wd = dt.date.fromisoformat(date).weekday()
                deals = [{"from": x_["from"], "to": x_["to"], "pct": x_["pct"], "name": x_["name"]} for x_ in rules() if wd in x_["days"] and r["kind"] in x_.get("kinds", ["bath", "cabinet"])]
                return self.js({"open": o, "close": c, "busy": [[b["start"][11:], b["end"][11:]] for b in busy], "deals": deals})
            if p == "/api/crm/public/payment":
                pid = int(a["p"]); check_payment(pid)
                pp = q("""select p.id,p.amount,p.status,p.method,coalesce(b.code,c.code) code,coalesce(b.start,'') start,coalesce(r.name,'Подарочный сертификат') rname from payments p
                          left join bookings b on b.id=p.booking_id left join resources r on r.id=b.resource_id left join certs c on c.id=p.cert_id where p.id=?""", (pid,), one=True)
                return self.js(pp or {})
            if p == "/api/crm/public/booking":
                b = q("select b.code,b.start,b.end,b.status,b.total,b.prepay,b.paid,r.name rname from bookings b join resources r on r.id=b.resource_id where b.code=?", (a.get("code", ""),), one=True)
                if b:
                    for pp in q("select id from payments where booking_id=(select id from bookings where code=?) and status='pending'", (a["code"],)): check_payment(pp["id"])
                    b = q("select b.code,b.start,b.end,b.status,b.total,b.prepay,b.paid,r.name rname from bookings b join resources r on r.id=b.resource_id where b.code=?", (a["code"],), one=True)
                if b:
                    full = q("select id,token from bookings where code=?", (a["code"],), one=True)
                    b["manage"] = bool(a.get("t") and full["token"] and hmac.compare_digest(a["t"], full["token"]))
                    b["cancel_hours"] = int(setting("cancel_hours", 24))
                    b["refundable"] = (parse(b["start"]) - now()).total_seconds() / 3600 >= b["cancel_hours"]
                return self.js(b or {})
            if p == "/api/crm/public/cert":
                if not a.get("c"): return self.js({"nominals": [5000, 10000, 35000], "pay_mode": "yookassa" if yk_on() else "demo"})
                c = q("select code,nominal,balance,buyer,to_name,message,status,created,expires,token from certs where code=?", (a["c"],), one=True)
                if not c or not hmac.compare_digest(a.get("k", ""), c["token"] or "-"): return self.js({"error": "Сертификат не найден"}, 404)
                c.pop("token"); return self.js(c)
            if p == "/api/crm/public/review":
                b = q("select b.id,b.code,b.start,b.token,r.name rname,g.name gname from bookings b join resources r on r.id=b.resource_id join guests g on g.id=b.guest_id where b.code=?", (a.get("c", ""),), one=True)
                if not b or not hmac.compare_digest(a.get("t", ""), b["token"] or "-"): return self.js({"error": "Ссылка устарела"}, 404)
                rv = q("select rating from reviews where booking_id=?", (b["id"],), one=True)
                return self.js({"code": b["code"], "date": b["start"][:10], "rname": b["rname"], "name": b["gname"].split()[0], "done": bool(rv)})
            if not p.startswith("/api/crm/"): return self.send(404, "{}")
            u = self.me()
            if p == "/api/crm/me": return self.js({"user": u, "demo": CFG.get("DEMO") == "1", "yk": yk_on(), "receipt": CFG.get("YK_RECEIPT") == "1"})
            if not u: return self.js({"error": "auth"}, 401)
            t = now(); today = t.strftime("%Y-%m-%d")
            if p == "/api/crm/meta":
                return self.js({"resources": q("select * from resources order by sort"), "services": q("select * from services order by cat,price"),
                                "staff": q("select * from staff where active=1 order by role,name"), "status": STATUS, "prepay_pct": int(CFG["PREPAY_PCT"]), "hall": setting("hall", {}), "now": fmt(t)})
            if p == "/api/crm/board":
                date = a.get("date", today); o, c = day_hours(date)
                bk = q(f"""select b.id,b.code,b.resource_id,b.start,b.end,b.status,b.guests,b.total,b.prepay,b.paid,b.source,g.name gname,g.phone gphone,
                         (select group_concat(name,', ') from items where booking_id=b.id) svc from bookings b left join guests g on g.id=b.guest_id
                         where substr(start,1,10)=? and status not in ('cancelled') order by start""", (date,))
                its = q("select i.*, b.code, b.resource_id from items i join bookings b on b.id=i.booking_id where substr(i.start,1,10)=? and b.status not in ('cancelled','no_show') and i.staff_id is not null", (date,))
                sh = q("select s.staff_id, st.name, st.role from shifts s join staff st on st.id=s.staff_id where date=?", (date,))
                if u["role"] == "banshchik": bk = [b for b in bk if any(i["booking_id"] == b["id"] and i["staff_id"] == u.get("staff_id") for i in its)]
                return self.js({"date": date, "open": o, "close": c, "bookings": bk, "items": its, "shifts": sh})
            if p == "/api/crm/today":
                k = q(f"select count(*) n, coalesce(sum(total),0) s, coalesce(sum(paid),0) pd from bookings where substr(start,1,10)=? and status in {ACTIVE}", (today,), one=True)
                nxt = q(f"""select b.id,b.code,b.start,b.end,b.status,b.guests,b.total,b.paid,b.prepay,g.name gname,g.phone gphone,r.name rname,r.color from bookings b join guests g on g.id=b.guest_id join resources r on r.id=b.resource_id
                          where b.start>=? and b.start<? and status in {ACTIVE} order by start limit 12""", (fmt(t - dt.timedelta(hours=3)), (t + dt.timedelta(days=1)).strftime("%Y-%m-%d 23:59")))
                yd = (t - dt.timedelta(days=1)).strftime("%Y-%m-%d"); wk = (t - dt.timedelta(days=7)).strftime("%Y-%m-%d")
                A7 = analytics((t - dt.timedelta(days=6)).strftime("%Y-%m-%d"), today); P7 = analytics((t - dt.timedelta(days=13)).strftime("%Y-%m-%d"), wk)
                leads = q("select at,what from log where who in ('сайт','ЮKassa') order by id desc limit 6")
                return self.js({"today": k, "next": nxt, "week": {k2: A7[k2] for k2 in ("revenue", "rev_book", "rev_hall", "rev_rest", "visits", "bookings", "avg_check")},
                                "prev": {k2: P7[k2] for k2 in ("revenue", "bookings", "avg_check", "visits")}, "spark": A7["series"], "insights": insights(), "feed": leads,
                                "tasks": q("select t.*, s.name sname from tasks t left join staff s on s.id=t.staff_id where done=0 order by due limit 8"),
                                "low": [i for i in stock_report() if i["low"]], "waitlist": q("select count(*) n from waitlist where status='wait' and date>=?", (today,), one=True)["n"],
                                "rating": q("select round(avg(rating),2) a, count(*) n from reviews where at>=?", (fmt(t - dt.timedelta(days=30)),), one=True)})
            if p == "/api/crm/bookings":
                frm = a.get("from", today); to = a.get("to", (t + dt.timedelta(days=14)).strftime("%Y-%m-%d")); st = a.get("status", ""); s = "%" + a.get("q", "") + "%"
                where = "substr(b.start,1,10) between ? and ? and (g.name like ? or g.phone like ? or b.code like ?)"; args = [frm, to, s, s, s]
                if st == "nopay": where += " and b.status in ('new','confirmed')"
                elif st: where += " and b.status=?"; args.append(st)
                return self.js(q(f"""select b.*, g.name gname, g.phone gphone, r.name rname, r.color from bookings b left join guests g on g.id=b.guest_id left join resources r on r.id=b.resource_id
                                   where {where} order by b.start limit 400""", args))
            m = re.match(r"/api/crm/bookings/(\d+)$", p)
            if m: return self.js(booking_full(int(m.group(1))))
            if p == "/api/crm/guests":
                s = "%" + a.get("q", "") + "%"; seg = a.get("seg", "")
                having = {"lost": f"having last < '{fmt(t - dt.timedelta(days=45))}' and visits>=2", "vip": "having spent>=50000", "new": "having visits<=1",
                          "bday": ""}.get(seg, "")
                where = "where (g.name like ? or g.phone like ?)"
                if seg == "bday": where += f" and substr(g.birthday,6,5) between '{t.strftime('%m-%d')}' and '{(t + dt.timedelta(days=7)).strftime('%m-%d')}'"
                return self.js(q(f"""select g.*, count(b.id) visits, coalesce(sum(case when b.status='done' then b.paid end),0) spent, max(b.start) last from guests g
                                   left join bookings b on b.guest_id=g.id and b.status in ('done','arrived','paid','confirmed') {where} group by g.id {having} order by spent desc limit 300""", (s, s)))
            m = re.match(r"/api/crm/guests/(\d+)$", p)
            if m:
                g = q("select * from guests where id=?", (int(m.group(1)),), one=True)
                g["history"] = q("select b.id,b.code,b.start,b.status,b.total,r.name rname,(select group_concat(name,', ') from items where booking_id=b.id) svc,(select rating from reviews where booking_id=b.id) rating from bookings b join resources r on r.id=b.resource_id where guest_id=? order by start desc", (g["id"],))
                g["passes"] = q("select * from passes where guest_id=? order by created desc", (g["id"],))
                g["promo"] = q("select code, uses from promos where ref_guest_id=? and active=1", (g["id"],), one=True)
                g["waitlist"] = q("select w.*, r.name rname from waitlist w join resources r on r.id=w.resource_id where guest_id=? and status='wait'", (g["id"],))
                return self.js(g)
            if p == "/api/crm/staff":
                if u["role"] == "banshchik": return self.js({"error": "Нет доступа"}, 403)
                frm = a.get("from", t.replace(day=1).strftime("%Y-%m-%d")); to = a.get("to", today)
                week = [(t + dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
                return self.js({"report": staff_report(frm, to), "week": week, "shifts": q("select * from shifts where date between ? and ?", (week[0], week[-1])),
                                "tasks": q("select t.*, s.name sname from tasks t left join staff s on s.id=t.staff_id order by done, due")})
            if p == "/api/crm/analytics":
                if u["role"] != "owner": return self.js({"error": "Аналитика доступна владельцу"}, 403)
                return self.js(analytics(a.get("from", (t - dt.timedelta(days=29)).strftime("%Y-%m-%d")), a.get("to", today)))
            if p == "/api/crm/certs": return self.js(q("select * from certs where status!='pending' order by created desc"))
            if p == "/api/crm/myday":
                sid = int(a.get("staff") or u.get("staff_id") or 0); date = a.get("date", today)
                its = q("""select i.*, b.code, b.guests, b.status bstatus, r.name rname, g.name gname from items i join bookings b on b.id=i.booking_id join resources r on r.id=b.resource_id
                           join guests g on g.id=b.guest_id where i.staff_id=? and substr(i.start,1,10)=? and b.status not in ('cancelled','no_show') order by i.start""", (sid, date))
                st_ = q("select * from staff where id=?", (sid,), one=True) or {}
                mon = [r_ for r_ in staff_report(t.replace(day=1).strftime("%Y-%m-%d"), today) if r_["id"] == sid]
                return self.js({"staff": st_, "items": its, "month": mon[0] if mon else {}, "shifts": q("select date,start,end from shifts where staff_id=? and date between ? and ? order by date", (sid, today, (t + dt.timedelta(days=13)).strftime("%Y-%m-%d")))})
            if u["role"] == "banshchik": return self.js({"error": "Нет доступа"}, 403)
            if p == "/api/crm/stock":
                moves = q("select m.*, i.name, i.unit from stock_moves m join stock_items i on i.id=m.item_id where m.kind!='out' or m.at>=? order by m.at desc limit 150", (fmt(t - dt.timedelta(days=3)),))
                rec = q("select r.*, i.name iname, i.unit from recipes r join stock_items i on i.id=r.item_id")
                return self.js({"items": stock_report(), "moves": moves, "recipes": rec, "services": q("select id,name from services where role!='' order by cat,price")})
            if p == "/api/crm/finance":
                if u["role"] != "owner": return self.js({"error": "Финансы доступны владельцу"}, 403)
                return self.js(finance(a.get("month", t.strftime("%Y-%m"))))
            if p == "/api/crm/messages":
                return self.js({"list": q("select m.*, g.name gname from messages m left join guests g on g.id=m.guest_id order by m.at desc, m.id desc limit 200"),
                                "stats": q("select kind, count(*) n from messages where at>=? group by kind", (fmt(t - dt.timedelta(days=30)),)),
                                "reviews": q("select rv.*, g.name gname, r.name rname from reviews rv join bookings b on b.id=rv.booking_id join guests g on g.id=b.guest_id join resources r on r.id=b.resource_id order by rv.at desc limit 60"),
                                "avg": q("select round(avg(rating),2) a, count(*) n, sum(case when rating<=3 then 1 else 0 end) bad from reviews where at>=?", (fmt(t - dt.timedelta(days=30)),), one=True),
                                "sms": bool(CFG.get("SMS_RU_KEY"))})
            if p == "/api/crm/waitlist":
                return self.js(q("select w.*, g.name gname, g.phone gphone, r.name rname from waitlist w join guests g on g.id=w.guest_id join resources r on r.id=w.resource_id where w.date>=? order by w.date, w.from_t", (today,)))
            if p == "/api/crm/settings":
                return self.js({"rules": setting("price_rules", DEFAULT_RULES), "cancel_hours": int(setting("cancel_hours", 24)), "pass_types": setting("pass_types", DEFAULT_PASSES),
                                "promos": q("select p.*, g.name rname from promos p left join guests g on g.id=p.ref_guest_id order by p.active desc, p.uses desc"),
                                "users": q("select id,login,name,role,staff_id,active from users order by role"), "staff": q("select id,name,role from staff where active=1")})
            if p == "/api/crm/passes":
                return self.js(q("select ps.*, g.name gname, g.phone gphone from passes ps join guests g on g.id=ps.guest_id order by ps.created desc"))
            if p == "/api/crm/log": return self.js(q("select * from log order by id desc limit 100"))
            return self.js({"error": "not found"}, 404)
        except Exception as e:
            print("GET", p, repr(e), flush=True); return self.js({"error": str(e)}, 400)

    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            d = self.body()
            if p == "/api/pay/yookassa":           # вебхук: статус перепроверяем в API ЮKassa
                obj = d.get("object", {}); pid = int(obj.get("metadata", {}).get("payment_id") or 0)
                if pid: check_payment(pid)
                return self.js({"ok": True})
            if p == "/api/crm/public/book":
                if not re.sub(r"\D", "", d.get("phone", "")) or len(re.sub(r"\D", "", d.get("phone", ""))) < 10: raise ValueError("Укажите телефон")
                d["source"] = "Сайт"
                bid = create_booking(d, "сайт")
                pay = create_payment(bid, who="сайт")
                b = q("select code,total,prepay from bookings where id=?", (bid,), one=True)
                return self.js({"ok": True, **b, "pay": pay})
            if p == "/api/crm/public/waitlist":
                if len(re.sub(r"\D", "", d.get("phone", ""))) < 10: raise ValueError("Укажите телефон")
                gid = find_guest(d.get("name"), d.get("phone"), "Сайт")
                x("insert into waitlist(guest_id,resource_id,date,from_t,to_t,guests,status,created) values(?,?,?,?,?,?,?,?)", (gid, int(d["resource_id"]), d["date"], d.get("from", "10:00"), d.get("to", "23:00"), int(d.get("guests") or 2), "wait", fmt(now())))
                r = q("select name from resources where id=?", (int(d["resource_id"]),), one=True)
                send_admin(f"📝 Лист ожидания: {r['name']} {d['date']} {d.get('from')}–{d.get('to')} — {d.get('name') or ''} {d.get('phone')}")
                return self.js({"ok": True})
            if p == "/api/crm/public/cancel":
                b = q("select id,token from bookings where code=?", (d.get("code", ""),), one=True)
                if not b or not hmac.compare_digest(d.get("t", ""), b["token"] or "-"): raise ValueError("Ссылка недействительна")
                back = cancel_booking(b["id"], "гость", by_guest=True); return self.js({"ok": True, "refund": back})
            if p == "/api/crm/public/cert":
                n = int(d.get("nominal") or 0)
                if n not in (5000, 10000, 35000): raise ValueError("Выберите номинал")
                if len(re.sub(r"\D", "", d.get("phone", ""))) < 10: raise ValueError("Укажите телефон")
                code = "S-" + str(random.randint(10000, 99999)); tok = secrets.token_urlsafe(10)
                cid = x("insert into certs(code,nominal,balance,buyer,status,created,expires,token,phone,to_name,message) values(?,?,?,?,?,?,?,?,?,?,?)",
                        (code, n, n, (d.get("buyer") or "")[:80], "pending", now().strftime("%Y-%m-%d"), (now() + dt.timedelta(days=365)).strftime("%Y-%m-%d"), tok, d.get("phone", "")[:30], (d.get("to_name") or "")[:60], (d.get("message") or "")[:200]))
                return self.js({"ok": True, "code": code, "pay": create_cert_payment(cid)})
            if p == "/api/crm/public/review":
                b = q("select id,token,guest_id,code from bookings where code=?", (d.get("c", ""),), one=True)
                if not b or not hmac.compare_digest(d.get("t", ""), b["token"] or "-"): raise ValueError("Ссылка устарела")
                if q("select 1 from reviews where booking_id=?", (b["id"],), one=True): return self.js({"ok": True, "yandex": YA_REVIEW})
                r_ = max(1, min(5, int(d.get("rating") or 5))); txt = (d.get("text") or "")[:1000]
                x("insert into reviews(booking_id,rating,text,at) values(?,?,?,?)", (b["id"], r_, txt, fmt(now())))
                if r_ <= 3:
                    g = q("select name,phone from guests where id=?", (b["guest_id"],), one=True)
                    x("insert into tasks(title,staff_id,due,created) values(?,?,?,?)", (f"Оценка {r_}★ по брони {b['code']}: перезвонить {g['name']} {g['phone']}"[:200], None, now().strftime("%Y-%m-%d"), fmt(now())))
                    send_admin(f"⚠️ Оценка {r_}★ по брони {b['code']} — {g['name']} {g['phone']}. {txt}")
                return self.js({"ok": True, "yandex": YA_REVIEW if r_ >= 4 else None})
            if p.startswith("/api/crm/public/demo-pay"):
                if yk_on(): return self.js({"error": "demo off"}, 400)
                mark_paid(int(d["p"]), "succeeded" if d.get("ok", True) else "canceled"); return self.js({"ok": True})
            if p == "/internal/lead" and self.client_address[0] == "127.0.0.1":
                gid = find_guest(d.get("name"), d.get("phone"), "Сайт")
                logw("сайт", f"Заявка {d.get('code', '')}: {d.get('service', '')} · {d.get('when', '')} · {d.get('name', '')}")
                x("insert into tasks(title,staff_id,due,created) values(?,?,?,?)", (f"Заявка с сайта {d.get('code', '')}: {d.get('service', '')} — {d.get('name', '')} {d.get('phone', '')}"[:200], None, now().strftime("%Y-%m-%d"), fmt(now())))
                return self.js({"ok": True, "guest": gid})
            if p == "/api/crm/login" and d.get("login"):
                ip = self.headers.get("X-Real-IP") or self.client_address[0]
                FAILS[ip] = [t_ for t_ in FAILS.get(ip, []) if t_ > time.time() - 900]
                if len(FAILS[ip]) >= 8: raise ValueError("Слишком много попыток, подождите 15 минут")
                usr = q("select * from users where login=? and active=1", (d["login"].strip().lower(),), one=True)
                if not usr or not usr["pw"] or not hmac.compare_digest(pw_hash(d.get("password", ""), usr["salt"]), usr["pw"]):
                    FAILS[ip].append(time.time()); raise ValueError("Неверный логин или пароль")
                tok = secrets.token_urlsafe(24)
                SESS[tok] = {"role": usr["role"], "role_ru": ROLES[usr["role"]], "name": usr["name"], "staff_id": usr["staff_id"], "uid": usr["id"]}
                logw(usr["name"], "Вход в CRM")
                return self.js({"ok": True, "user": SESS[tok]}, extra=[("Set-Cookie", f"nbcrm={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200")])
            if p == "/api/crm/login":
                if CFG.get("DEMO") != "1": return self.js({"error": "Введите логин и пароль"}, 403)
                role = d.get("role") if d.get("role") in ROLES else "admin"
                st = q("select id,name from staff where role=? limit 1", ("banshchik" if role == "banshchik" else "admin",), one=True) or {"id": None, "name": "Демо"}
                tok = secrets.token_urlsafe(24)
                SESS[tok] = {"role": role, "role_ru": ROLES[role], "name": "Владелец" if role == "owner" else st["name"], "staff_id": st["id"]}
                return self.js({"ok": True, "user": SESS[tok]}, extra=[("Set-Cookie", f"nbcrm={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200")])
            u = self.me()
            if not u: return self.js({"error": "auth"}, 401)
            who = u["name"]
            if p == "/api/crm/logout": return self.js({"ok": True}, extra=[("Set-Cookie", "nbcrm=; Path=/; Max-Age=0")])
            if p == "/api/crm/bookings":
                bid = create_booking(d, who); return self.js(booking_full(bid))
            m = re.match(r"/api/crm/bookings/(\d+)/(status|pay|cash|move)$", p)
            if m:
                bid, act = int(m.group(1)), m.group(2)
                b = q("select * from bookings where id=?", (bid,), one=True)
                if act == "status" and d.get("status") == "cancelled":
                    cancel_booking(bid, who, force_refund=d.get("refund"))
                elif act == "status":
                    st = d["status"]; assert st in STATUS
                    x("update bookings set status=?, updated=? where id=?", (st, fmt(now()), bid)); logw(who, f"{b['code']}: {STATUS[st]}")
                    if st == "done":
                        x("update guests set bonus=bonus+? where id=?", (b["total"] * 5 // 100, b["guest_id"])); consume(bid)
                        if b["promo"]:
                            pr = q("select ref_guest_id from promos where code=?", (b["promo"],), one=True)
                            if pr and pr["ref_guest_id"]: x("update guests set bonus=bonus+? where id=?", (b["total"] * 5 // 100, pr["ref_guest_id"]))
                elif act == "pay": return self.js(create_payment(bid, d.get("amount"), who))
                elif act == "cash":
                    x("insert into payments(booking_id,amount,method,status,created,paid_at) values(?,?,?,?,?,?)", (bid, int(d["amount"]), d.get("method", "Карта"), "succeeded", fmt(now()), fmt(now())))
                    recalc(bid); logw(who, f"{b['code']}: оплата {d['amount']} ₽ ({d.get('method', 'Карта')})")
                elif act == "move":
                    st = parse(d["start"]); en = st + (parse(b["end"]) - parse(b["start"])); rid = int(d.get("resource_id") or b["resource_id"])
                    if overlaps(rid, fmt(st), fmt(en), bid): raise ValueError("Это время уже занято")
                    x("update bookings set start=?,end=?,resource_id=? where id=?", (fmt(st), fmt(en), rid, bid)); recalc(bid); logw(who, f"{b['code']}: перенос на {fmt(st)}")
                return self.js(booking_full(bid))
            if p == "/api/crm/guests":
                if d.get("id"): x("update guests set name=?,phone=?,birthday=?,note=?,tags=? where id=?", (d["name"], d["phone"], d.get("birthday"), d.get("note", ""), d.get("tags", ""), int(d["id"])))
                else: d["id"] = x("insert into guests(name,phone,birthday,source,note,created) values(?,?,?,?,?,?)", (d["name"], d["phone"], d.get("birthday"), d.get("source", "Телефон"), d.get("note", ""), fmt(now())))
                return self.js({"ok": True, "id": d["id"]})
            if p == "/api/crm/certs":
                code = "S-" + str(random.randint(10000, 99999)); n = int(d["nominal"])
                x("insert into certs(code,nominal,balance,buyer,status,created,expires) values(?,?,?,?,?,?,?)", (code, n, n, d.get("buyer", ""), "active", now().strftime("%Y-%m-%d"), (now() + dt.timedelta(days=365)).strftime("%Y-%m-%d")))
                logw(who, f"Сертификат {code} на {n} ₽"); return self.js({"ok": True, "code": code})
            if p == "/api/crm/tasks":
                if d.get("id"): x("update tasks set done=? where id=?", (1 if d.get("done") else 0, int(d["id"])))
                else: x("insert into tasks(title,staff_id,due,created) values(?,?,?,?)", (d["title"][:200], d.get("staff_id"), d.get("due") or now().strftime("%Y-%m-%d"), fmt(now())))
                return self.js({"ok": True})
            m = re.match(r"/api/crm/items/(\d+)/done$", p)
            if m:
                x("update items set done_at=? where id=?", (fmt(now()) if d.get("done", True) else None, int(m.group(1)))); return self.js({"ok": True})
            if u["role"] == "banshchik": return self.js({"error": "Нет доступа"}, 403)
            if p == "/api/crm/stock/move":
                iid = int(d["item_id"]); n = float(d["qty"]); kind = d.get("kind", "in"); it = q("select * from stock_items where id=?", (iid,), one=True)
                if kind == "inventory": n = n - it["qty"]
                elif kind == "writeoff": n = -abs(n)
                cost = int(d.get("cost") or it["cost"])
                x("insert into stock_moves(item_id,qty,kind,cost,note,at,who) values(?,?,?,?,?,?,?)", (iid, n, kind, cost if kind == "in" else 0, d.get("note", "")[:200], fmt(now()), who))
                x("update stock_items set qty=qty+?, cost=? where id=?", (n, cost if kind == "in" else it["cost"], iid))
                if kind == "in": x("insert into expenses(date,cat,amount,note,who) values(?,?,?,?,?)", (now().strftime("%Y-%m-%d"), "Закупки склада", int(n * cost), it["name"], who))
                logw(who, f"Склад: {it['name']} {n:+g} {it['unit']} ({ {'in': 'приход', 'writeoff': 'списание', 'inventory': 'инвентаризация'}.get(kind, kind) })")
                return self.js({"ok": True})
            if p == "/api/crm/stock/item":
                if d.get("id"): x("update stock_items set cat=?,name=?,unit=?,min_qty=?,cost=? where id=?", (d["cat"], d["name"], d["unit"], float(d["min_qty"]), int(d["cost"]), int(d["id"])))
                else: x("insert into stock_items(cat,name,unit,qty,min_qty,cost) values(?,?,?,?,?,?)", (d["cat"], d["name"], d["unit"], float(d.get("qty") or 0), float(d["min_qty"]), int(d["cost"])))
                return self.js({"ok": True})
            if p == "/api/crm/stock/recipe":
                if d.get("delete"): x("delete from recipes where id=?", (int(d["delete"]),))
                else: x("insert into recipes(target,item_id,qty,per_guest) values(?,?,?,?)", (d["target"], int(d["item_id"]), float(d["qty"]), 1 if d.get("per_guest") else 0))
                return self.js({"ok": True})
            if p == "/api/crm/expenses":
                if u["role"] != "owner": return self.js({"error": "Нет доступа"}, 403)
                if d.get("delete"): x("delete from expenses where id=?", (int(d["delete"]),))
                else: x("insert into expenses(date,cat,amount,note,who) values(?,?,?,?,?)", (d["date"], d["cat"], int(d["amount"]), d.get("note", "")[:200], who))
                return self.js({"ok": True})
            if p == "/api/crm/plan":
                if u["role"] != "owner": return self.js({"error": "Нет доступа"}, 403)
                x("insert or replace into settings values(?,?)", ("plan_" + d["month"], json.dumps(int(d["amount"])))); return self.js({"ok": True})
            if p == "/api/crm/campaign":
                ids_ = [int(i) for i in d.get("guests", [])][:2000]; txt = d["text"][:600]
                for gid in ids_:
                    g = q("select name from guests where id=?", (gid,), one=True)
                    if g: send_guest(gid, "campaign", txt.replace("{имя}", g["name"].split()[0]))
                logw(who, f"Рассылка: {len(ids_)} гостям"); return self.js({"ok": True, "sent": len(ids_)})
            if p == "/api/crm/promos":
                if d.get("for_guest"):
                    code = f"DRUG{random.randint(1000, 9999)}"; g = q("select name from guests where id=?", (int(d["for_guest"]),), one=True)
                    x("insert into promos(code,pct,active,uses,max_uses,note,ref_guest_id) values(?,?,?,?,?,?,?)", (code, 10, 1, 0, 0, "Приведи друга: " + g["name"], int(d["for_guest"])))
                    return self.js({"ok": True, "code": code})
                if d.get("toggle"): x("update promos set active=1-active where code=?", (d["toggle"],)); return self.js({"ok": True})
                code = re.sub(r"[^A-Z0-9]", "", d["code"].upper())[:20]
                if not code: raise ValueError("Код: латинские буквы и цифры")
                x("insert or replace into promos(code,pct,active,uses,max_uses,note) values(?,?,1,0,?,?)", (code, int(d["pct"]), int(d.get("max_uses") or 0), d.get("note", "")[:100]))
                return self.js({"ok": True})
            if p == "/api/crm/passes":
                gid = int(d["guest_id"]) if d.get("guest_id") else find_guest(d.get("name"), d.get("phone"), "Телефон")
                pt = setting("pass_types", DEFAULT_PASSES)[int(d["type"])]
                pid = x("insert into passes(guest_id,name,total,used,price,expires,created) values(?,?,?,?,?,?,?)", (gid, pt["name"], pt["visits"], 0, pt["price"], (now() + dt.timedelta(days=pt["days"])).strftime("%Y-%m-%d"), fmt(now())))
                x("insert into payments(booking_id,amount,method,status,created,paid_at,pass_id) values(?,?,?,?,?,?,?)", (None, pt["price"], d.get("method", "Карта"), "succeeded", fmt(now()), fmt(now()), pid))
                logw(who, f"Абонемент «{pt['name']}» продан"); return self.js({"ok": True})
            m = re.match(r"/api/crm/passes/(\d+)/use$", p)
            if m:
                ps = q("select * from passes where id=?", (int(m.group(1)),), one=True)
                if ps["used"] >= ps["total"]: raise ValueError("Посещения закончились")
                x("update passes set used=used+1 where id=?", (ps["id"],)); logw(who, f"Абонемент #{ps['id']}: посещение {ps['used'] + 1}/{ps['total']}"); return self.js({"ok": True})
            if p == "/api/crm/waitlist":
                x("update waitlist set status=? where id=?", (d["status"], int(d["id"]))); return self.js({"ok": True})
            if p == "/api/crm/settings":
                if u["role"] != "owner": return self.js({"error": "Нет доступа"}, 403)
                if "rules" in d: x("insert or replace into settings values('price_rules',?)", (json.dumps(d["rules"], ensure_ascii=False),))
                if "cancel_hours" in d: x("insert or replace into settings values('cancel_hours',?)", (json.dumps(int(d["cancel_hours"])),))
                logw(who, "Изменены настройки"); return self.js({"ok": True})
            if p == "/api/crm/users":
                if u["role"] != "owner": return self.js({"error": "Нет доступа"}, 403)
                login = re.sub(r"[^a-z0-9._-]", "", d["login"].strip().lower())
                if not login: raise ValueError("Логин: латиница и цифры")
                if d.get("id"): uid = int(d["id"]); x("update users set name=?,role=?,staff_id=?,active=? where id=?", (d["name"], d["role"], d.get("staff_id"), 1 if d.get("active", True) else 0, uid))
                else: uid = x("insert into users(login,name,role,staff_id) values(?,?,?,?)", (login, d["name"], d["role"], d.get("staff_id")))
                if d.get("password"): set_password(uid, d["password"])
                logw(who, f"Доступ сотрудника {login}"); return self.js({"ok": True})
            if p == "/api/crm/demo-reset":
                if u["role"] != "owner" or CFG.get("DEMO") != "1": return self.js({"error": "Нет доступа"}, 403)
                sync_catalog(); make_demo(); return self.js({"ok": True})
            return self.js({"error": "not found"}, 404)
        except (ValueError, KeyError, AssertionError) as e:
            return self.js({"error": str(e) or "Ошибка данных"}, 400)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="ignore")[:300]; print("YK", e.code, msg, flush=True); return self.js({"error": "ЮKassa: " + msg}, 502)
        except Exception as e:
            print("POST", p, repr(e), flush=True); return self.js({"error": "Ошибка сервера"}, 500)


def init():
    global CONN
    CONN = db(); CONN.executescript(SCHEMA)
    for t, col in [("bookings", "promo text"), ("bookings", "discount integer default 0"), ("bookings", "reminded integer default 0"), ("bookings", "reviewed integer default 0"),
                   ("bookings", "token text"), ("bookings", "consumed integer default 0"), ("items", "done_at text"), ("payments", "cert_id integer"), ("payments", "pass_id integer"),
                   ("payments", "refund_of integer"), ("certs", "token text"), ("certs", "phone text"), ("certs", "to_name text"), ("certs", "message text")]:
        try: CONN.execute(f"alter table {t} add column {col}")
        except sqlite3.OperationalError: pass
    CONN.commit(); sync_catalog()
    if CFG.get("DEMO") == "1" and (not q("select 1 from bookings limit 1") or not q("select 1 from stock_items limit 1")): make_demo()   # демо v2: склад, финансы


def poller():
    while True:          # страховка на случай пропущенного вебхука
        time.sleep(60)
        try:
            for p in q("select id from payments where status='pending' and created > ?", (fmt(now() - dt.timedelta(hours=2)),)): check_payment(p["id"])
            sync_catalog(); jobs()
        except Exception as e: print("poll", e, flush=True)


def setup_pay():
    cfg = load_env()
    print("Ключи ЮKassa: личный кабинет ЮKassa → Интеграция → Ключи API. Тестовый магазин подходит для проверки.")
    cfg["YK_SHOP_ID"] = input(f"shopId [{cfg.get('YK_SHOP_ID', '')}]: ").strip() or cfg.get("YK_SHOP_ID", "")
    import getpass
    sec = getpass.getpass("Секретный ключ (не отображается): ").strip()
    if sec: cfg["YK_SECRET"] = sec
    cfg["YK_RECEIPT"] = (input("Отправлять чеки 54-ФЗ через ЮKassa? (y/N): ").strip().lower() == "y") and "1" or "0"
    os.makedirs(os.path.dirname(ENV), exist_ok=True); old = os.umask(0o077)
    with open(ENV, "w", encoding="utf-8") as f:
        for k, v in cfg.items(): f.write(f'{k}="{v}"\n')
    os.umask(old); os.chmod(ENV, 0o600)
    print("Сохранено. Перезапуск: systemctl restart nosbani-crm\nURL для уведомлений в ЮKassa: https://<домен>/api/pay/yookassa (события payment.succeeded, payment.canceled)")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "setup-pay": setup_pay(); sys.exit()
    init()
    if cmd == "demo": make_demo(); print("демо-данные созданы"); sys.exit()
    if cmd == "adduser":           # nosbani-crm adduser <логин> <owner|admin|banshchik> [Имя]
        import getpass
        login, role = sys.argv[2].lower(), sys.argv[3]; assert role in ROLES
        uid = (q("select id from users where login=?", (login,), one=True) or {}).get("id") or x("insert into users(login,name,role) values(?,?,?)", (login, " ".join(sys.argv[4:]) or login, role))
        set_password(uid, getpass.getpass("Пароль (не отображается): ")); print("готово:", login, role); sys.exit()
    threading.Thread(target=poller, daemon=True).start()
    print(f"CRM на 127.0.0.1:{PORT}, оплата: {'ЮKassa' if yk_on() else 'демо'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
