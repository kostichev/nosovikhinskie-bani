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
create index if not exists b_start on bookings(start);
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
        for t in ("guests", "bookings", "items", "payments", "certs", "shifts", "daily", "tasks", "log", "staff"):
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
    x("insert or replace into settings values('demo','true')")
    logw("система", "Созданы демо-данные")


# ------------------------------------------------------------------ брони
ACTIVE = ("new", "confirmed", "paid", "arrived", "done")
STATUS = {"new": "Новая", "confirmed": "Подтверждена", "paid": "Предоплата", "arrived": "Гости в бане", "done": "Завершена", "cancelled": "Отменена", "no_show": "Не пришли"}


def overlaps(resource_id, start, end, skip=0):
    return q(f"select id,code,start,end from bookings where resource_id=? and status in {ACTIVE} and id!=? and start<? and end>?", (resource_id, skip, end, start))


def day_hours(date):
    wk = dt.datetime.strptime(date, "%Y-%m-%d").weekday() >= 5
    return (9 if wk else 10), 23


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
    base = r["price"] if r["kind"] == "chan" else int(r["price"] * hours)
    if r["kind"] == "chan" and hours > (r["min_hours"] or 4): base += int((hours - r["min_hours"]) * 2000)
    extra = sum(i["price"] * i["qty"] for i in q("select * from items where booking_id=?", (bid,)))
    total = base + extra
    pre = round(total * int(CFG["PREPAY_PCT"]) / 100 / 100) * 100
    paid = sum(p["amount"] for p in q("select amount from payments where booking_id=? and status='succeeded'", (bid,)))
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
    for it in d.get("items", []):
        s = q("select * from services where id=?", (int(it["service_id"]),), one=True)
        if s: x("insert into items(booking_id,service_id,staff_id,name,price,qty,start) values(?,?,?,?,?,?,?)", (bid, s["id"], it.get("staff_id"), s["name"], s["price"], int(it.get("qty") or 1), it.get("start") or fmt(st)))
    recalc(bid)
    b = q("select code from bookings where id=?", (bid,), one=True)
    logw(who, f"Бронь {b['code']}: {r['name']} {fmt(st)} на {hours:g} ч")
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
    ret = CFG["PUBLIC_URL"].rstrip("/") + f"/crm/book/?done={b['code']}"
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
        url = f"/crm/pay-demo/?p={pid}"
        x("update payments set ext_id=?,url=? where id=?", (f"demo-{pid}", url, pid))
    logw(who, f"Ссылка на оплату {amount} ₽ по брони {b['code']}")
    return {"payment_id": pid, "url": url, "amount": amount, "mode": "yookassa" if yk_on() else "demo"}


def mark_paid(pid, ext_status="succeeded"):
    p = q("select * from payments where id=?", (pid,), one=True)
    if not p or p["status"] == "succeeded": return
    if ext_status == "succeeded":
        x("update payments set status='succeeded',paid_at=? where id=?", (fmt(now()), pid)); recalc(p["booking_id"])
        b = q("select code from bookings where id=?", (p["booking_id"],), one=True); logw("ЮKassa", f"Оплата {p['amount']} ₽ по брони {b['code']}")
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
            if p == "/api/crm/public/catalog":
                return self.js({"resources": q("select id,kind,name,price,unit,cap,min_hours from resources order by sort"), "services": q("select id,cat,name,price,dur from services where role!='' order by cat,price"),
                                "prepay_pct": int(CFG["PREPAY_PCT"]), "pay_mode": "yookassa" if yk_on() else "demo"})
            if p == "/api/crm/public/slots":
                date = a["date"]; rid = int(a["resource"]); o, c = day_hours(date)
                busy = q(f"select start,end from bookings where resource_id=? and status in {ACTIVE} and substr(start,1,10)=?", (rid, date))
                return self.js({"open": o, "close": c, "busy": [[b["start"][11:], b["end"][11:]] for b in busy]})
            if p == "/api/crm/public/payment":
                pid = int(a["p"]); check_payment(pid)
                pp = q("select p.id,p.amount,p.status,p.method,b.code,b.start,r.name rname from payments p join bookings b on b.id=p.booking_id join resources r on r.id=b.resource_id where p.id=?", (pid,), one=True)
                return self.js(pp or {})
            if p == "/api/crm/public/booking":
                b = q("select b.code,b.start,b.end,b.status,b.total,b.prepay,b.paid,r.name rname from bookings b join resources r on r.id=b.resource_id where b.code=?", (a.get("code", ""),), one=True)
                if b:
                    for pp in q("select id from payments where booking_id=(select id from bookings where code=?) and status='pending'", (a["code"],)): check_payment(pp["id"])
                    b = q("select b.code,b.start,b.end,b.status,b.total,b.prepay,b.paid,r.name rname from bookings b join resources r on r.id=b.resource_id where b.code=?", (a["code"],), one=True)
                return self.js(b or {})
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
                                "tasks": q("select t.*, s.name sname from tasks t left join staff s on s.id=t.staff_id where done=0 order by due limit 8")})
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
                g["history"] = q("select b.id,b.code,b.start,b.status,b.total,r.name rname,(select group_concat(name,', ') from items where booking_id=b.id) svc from bookings b join resources r on r.id=b.resource_id where guest_id=? order by start desc", (g["id"],))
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
            if p == "/api/crm/certs": return self.js(q("select * from certs order by created desc"))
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
            if p.startswith("/api/crm/public/demo-pay"):
                if yk_on(): return self.js({"error": "demo off"}, 400)
                mark_paid(int(d["p"]), "succeeded" if d.get("ok", True) else "canceled"); return self.js({"ok": True})
            if p == "/internal/lead" and self.client_address[0] == "127.0.0.1":
                gid = find_guest(d.get("name"), d.get("phone"), "Сайт")
                logw("сайт", f"Заявка {d.get('code', '')}: {d.get('service', '')} · {d.get('when', '')} · {d.get('name', '')}")
                x("insert into tasks(title,staff_id,due,created) values(?,?,?,?)", (f"Заявка с сайта {d.get('code', '')}: {d.get('service', '')} — {d.get('name', '')} {d.get('phone', '')}"[:200], None, now().strftime("%Y-%m-%d"), fmt(now())))
                return self.js({"ok": True, "guest": gid})
            if p == "/api/crm/login":
                if CFG.get("DEMO") != "1": return self.js({"error": "Вход по паролю — в боевой версии"}, 403)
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
                if act == "status":
                    st = d["status"]; assert st in STATUS
                    x("update bookings set status=?, updated=? where id=?", (st, fmt(now()), bid)); logw(who, f"{b['code']}: {STATUS[st]}")
                    if st == "done": x("update guests set bonus=bonus+? where id=?", (b["total"] * 5 // 100, b["guest_id"]))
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
    CONN = db(); CONN.executescript(SCHEMA); sync_catalog()
    if not q("select 1 from bookings limit 1") and CFG.get("DEMO") == "1": make_demo()


def poller():
    while True:          # страховка на случай пропущенного вебхука
        time.sleep(60)
        try:
            for p in q("select id from payments where status='pending' and created > ?", (fmt(now() - dt.timedelta(hours=2)),)): check_payment(p["id"])
            sync_catalog()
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
    threading.Thread(target=poller, daemon=True).start()
    print(f"CRM на 127.0.0.1:{PORT}, оплата: {'ЮKassa' if yk_on() else 'демо'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
