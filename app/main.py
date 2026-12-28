import csv, io, json, os, sqlite3, threading, time
import urllib.error, urllib.parse, urllib.request
from contextlib import contextmanager
from fastapi import FastAPI, UploadFile, HTTPException, Header
from fastapi.responses import FileResponse

DB = os.getenv("DB_PATH", "/data/binderkeep.db")
HERE = os.path.dirname(__file__)
app = FastAPI()
lock = threading.Lock()

@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()

with db() as c:
    c.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, sid TEXT, binder TEXT,
      finish TEXT, condition TEXT, qty INTEGER, paid REAL);
    CREATE TABLE IF NOT EXISTS cards(sid TEXT PRIMARY KEY, name TEXT, set_code TEXT,
      num TEXT, image TEXT, usd REAL, usd_foil REAL, usd_etched REAL);
    CREATE TABLE IF NOT EXISTS history(day TEXT PRIMARY KEY, value REAL);
    """)

with db() as c:  # upgrade existing databases
    have = [r[1] for r in c.execute("PRAGMA table_info(cards)")]
    for col in ("type_line", "colors", "rarity", "set_name", "cmc", "oracle", "artist", "legal", "mana_cost"):
        if col not in have:
            c.execute(f"ALTER TABLE cards ADD COLUMN {col} TEXT")

with db() as c:
    c.execute("CREATE TABLE IF NOT EXISTS binders(name TEXT PRIMARY KEY, color TEXT, icon TEXT)")

with db() as c:
    if "added_price" not in [r[1] for r in c.execute("PRAGMA table_info(items)")]:
        c.execute("ALTER TABLE items ADD COLUMN added_price REAL")

def scryfall(path, body=None):
    req = urllib.request.Request("https://api.scryfall.com" + path,
        data=json.dumps(body).encode() if body else None,
        headers={"User-Agent": "Binderkeep/0.1", "Accept": "application/json",
                 "Content-Type": "application/json"})
    time.sleep(0.6)  # stay under Scryfall's rate limits
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

def save(c, d):
    img = d.get("image_uris") or d.get("card_faces", [{}])[0].get("image_uris", {})
    p = d.get("prices", {})
    c.execute("INSERT OR REPLACE INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["id"], d["name"], d["set"], d["collector_number"], img.get("small"),
         p.get("usd"), p.get("usd_foil"), p.get("usd_etched"), d.get("type_line") or d.get("card_faces", [{}])[0].get("type_line", ""),
         "".join(d.get("colors", d.get("card_faces", [{}])[0].get("colors", []))),
         d.get("rarity"), d.get("set_name"), d.get("cmc", 0),
         "\n".join(f.get("oracle_text", "") for f in d.get("card_faces", [d])), d.get("artist"),
         " ".join(k for k, v in d.get("legalities", {}).items() if v in ("legal", "restricted")),
         d.get("mana_cost") or d.get("card_faces", [{}])[0].get("mana_cost", "")))

PRICE = "CASE i.finish WHEN 'foil' THEN c.usd_foil WHEN 'etched' THEN c.usd_etched ELSE c.usd END"

def stamp(c):  # remember the price when each card was first tracked
    c.execute(f"UPDATE items AS i SET added_price=(SELECT {PRICE} FROM cards c WHERE c.sid=i.sid) WHERE added_price IS NULL")

def refresh(only_new=False):
    with lock:
        with db() as c:
            q = "SELECT DISTINCT sid FROM items"
            if only_new:
                q += " WHERE sid NOT IN (SELECT sid FROM cards)"
            ids = [r[0] for r in c.execute(q)]
        for n in range(0, len(ids), 75):
            data = scryfall("/cards/collection",
                            {"identifiers": [{"id": i} for i in ids[n:n+75]]})
            with db() as c:
                for d in data["data"]:
                    save(c, d)
        with db() as c:
            stamp(c)
            c.execute(f"""INSERT OR REPLACE INTO history SELECT date('now'),
              COALESCE(SUM(i.qty*{PRICE}),0) FROM items i JOIN cards c USING(sid)""")

def daily():
    while True:
        try:
            refresh()
        except Exception as e:
            print("price refresh failed:", e)
        time.sleep(86400)

threading.Thread(target=daily, daemon=True).start()

def guard(x_app):
    if x_app != "binderkeep":  # blocks cross-site form posts
        raise HTTPException(403)

@app.get("/")
def index():
    return FileResponse(os.path.join(HERE, "index.html"))

@app.get("/api/collection")
def collection():
    with db() as c:
        items = [dict(r) for r in c.execute(f"""SELECT i.*, c.name, c.set_code, c.num,
          c.image, c.type_line, c.colors, c.rarity, c.set_name, c.cmc, c.oracle, c.artist, c.legal, c.mana_cost, {PRICE} price FROM items i LEFT JOIN cards c USING(sid) ORDER BY c.name""")]
        history = [dict(r) for r in c.execute("SELECT * FROM history ORDER BY day")]
        c.execute("INSERT OR IGNORE INTO binders SELECT DISTINCT binder,'#a855f7','📘' FROM items")
        binders = [dict(r) for r in c.execute("SELECT * FROM binders ORDER BY name")]
    return {"items": items, "history": history, "binders": binders}

ALIASES = {"qty": ("quantity", "count", "qty", "amount"), "name": ("name", "card name", "card"),
    "set": ("set code", "edition code", "set_code", "edition", "set"),
    "num": ("collector number", "card number", "collector_number"),
    "finish": ("foil", "finish", "printing"), "sid": ("scryfall id", "scryfall_id"),
    "binder": ("binder name", "binder", "folder name"), "condition": ("condition",),
    "paid": ("purchase price", "price bought", "my price", "price paid"), "type": ("binder type",)}

def parse(text):
    if text.lower().lstrip('"').startswith("sep="):
        text = text.split("\n", 1)[1]
    head = text.split("\n", 1)[0]
    reader = csv.DictReader(io.StringIO(text), delimiter=max(",;\t", key=head.count))
    for line, raw in enumerate(reader, 2):
        low = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        r = {key: next((low[n] for n in names if low.get(n)), "") for key, names in ALIASES.items()}
        r["line"] = line
        yield r

def keys(name, code, num):
    name = name.split(" //")[0].lower()
    return [k for k in ((code, num) if code and num else None, (name, code) if name and code else None,
                        name or None) if k]

@app.post("/api/import")
def import_csv(file: UploadFile, replace: bool = False, x_app: str = Header("")):
    guard(x_app)
    try:
        rows = [r for r in parse(file.file.read().decode("utf-8-sig")) if r["type"].lower() != "list"]
    except (UnicodeDecodeError, csv.Error, IndexError):
        raise HTTPException(400, "That file isn't a readable UTF-8 CSV")
    if not any(r["name"] or r["sid"] for r in rows):
        raise HTTPException(400, "No card names found. The first line needs a Name column. Try the template.")
    wanted = {}
    for r in rows:
        if r["sid"]:
            continue
        code = r["set"].lower() if 2 <= len(r["set"]) <= 6 and " " not in r["set"] else ""
        name = r["name"].split(" //")[0]
        if code and r["num"]:
            ident = {"set": code, "collector_number": r["num"]}
        elif name:
            ident = {"name": name, "set": code} if code else {"name": name}
        else:
            continue
        r["keys"] = keys(name, code, r["num"])[:1]
        wanted[r["keys"][0]] = ident
    found, idents = {}, list(wanted.values())
    try:
        for n in range(0, len(idents), 75):
            for d in scryfall("/cards/collection", {"identifiers": idents[n:n+75]})["data"]:
                for k in keys(d["name"], d["set"], d["collector_number"]):
                    found.setdefault(k, d["id"])
    except urllib.error.URLError:
        raise HTTPException(502, "Couldn't reach the card database. Nothing was changed.")
    good, missed = [], []
    for r in rows:
        sid = r["sid"] or next((found[k] for k in r.get("keys", []) if k in found), None)
        try:
            qty = int(r["qty"] or 1)
            paid = float(r["paid"].replace("$", "").replace(",", "") or 0)
        except ValueError:
            sid = None
        if not sid or qty < 1:
            missed.append(f"line {r['line']}: {r['name'] or 'no name'}")
            continue
        finish = r["finish"].lower()
        finish = "etched" if "etched" in finish else "foil" if finish in ("foil", "true", "yes") else "normal"
        good.append((sid, r["binder"] or "My cards", finish, r["condition"] or "near_mint", qty, paid))
    if not good:
        raise HTTPException(400, "None of the rows matched a card. Nothing was changed.")
    with db() as c:
        if replace:
            c.execute("DELETE FROM items")
        c.executemany("INSERT INTO items(sid,binder,finish,condition,qty,paid) VALUES(?,?,?,?,?,?)", good)
        stamp(c)
    threading.Thread(target=refresh, args=(True,), daemon=True).start()
    return {"imported": len(good), "missed": missed}

@app.delete("/api/collection")
def clear(x_app: str = Header("")):
    guard(x_app)
    with db() as c:
        c.execute("DELETE FROM items")
        c.execute("DELETE FROM history")
        c.execute("DELETE FROM binders")

@app.post("/api/add")
def add(sid: str, binder: str = "My cards", finish: str = "normal", qty: int = 1, condition: str = "near_mint", x_app: str = Header("")):
    guard(x_app)
    binder = binder.strip() or "My cards"
    try:
        d = scryfall("/cards/" + urllib.parse.quote(sid, safe=""))
    except urllib.error.HTTPError:
        raise HTTPException(404, "Card not found")
    with db() as c:
        save(c, d)
        row = c.execute("SELECT id FROM items WHERE sid=? AND binder=? AND finish=? AND condition=?",
                        (d["id"], binder, finish, condition)).fetchone()
        if row:
            c.execute("UPDATE items SET qty=qty+? WHERE id=?", (max(qty, 1), row["id"]))
        else:
            c.execute("INSERT INTO items(sid,binder,finish,condition,qty,paid) VALUES(?,?,?,?,?,0)",
                      (d["id"], binder, finish, condition, max(qty, 1)))
        stamp(c)
    return {"name": d["name"]}

@app.post("/api/items/{item_id}/qty")
def set_qty(item_id: int, qty: int, x_app: str = Header("")):
    guard(x_app)
    with db() as c:
        c.execute("UPDATE items SET qty=? WHERE id=?", (max(qty, 1), item_id))

@app.delete("/api/items/{item_id}")
def remove(item_id: int, x_app: str = Header("")):
    guard(x_app)
    with db() as c:
        c.execute("DELETE FROM items WHERE id=?", (item_id,))

@app.post("/api/binders")
def save_binder(name: str, old: str = "", color: str = "#a855f7", icon: str = "📘", x_app: str = Header("")):
    guard(x_app)
    name = name.strip()
    if not name:
        raise HTTPException(400, "Give the binder a name")
    with db() as c:
        if name != old and c.execute("SELECT 1 FROM binders WHERE name=?", (name,)).fetchone():
            raise HTTPException(400, "You already have a binder with that name")
        if old:
            c.execute("DELETE FROM binders WHERE name=?", (old,))
            c.execute("UPDATE items SET binder=? WHERE binder=?", (name, old))
        c.execute("INSERT INTO binders VALUES(?,?,?)", (name, color, icon))

@app.delete("/api/binders")
def delete_binder(name: str, move_to: str = "", x_app: str = Header("")):
    guard(x_app)
    with db() as c:
        if move_to and move_to != name:
            c.execute("UPDATE items SET binder=? WHERE binder=?", (move_to, name))
        else:
            c.execute("DELETE FROM items WHERE binder=?", (name,))
        c.execute("DELETE FROM binders WHERE name=?", (name,))

@app.post("/api/move")
def move(ids: str, binder: str, x_app: str = Header("")):
    guard(x_app)
    with db() as c:
        c.executemany("UPDATE items SET binder=? WHERE id=?", [(binder, int(i)) for i in ids.split(",")])

rates_cache = {"at": 0, "rates": {}}

@app.get("/api/rates")
def rates():
    if time.time() - rates_cache["at"] > 43200:
        req = urllib.request.Request("https://api.frankfurter.dev/v1/latest?base=USD",
                                     headers={"User-Agent": "Binderkeep/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.load(r)
            rates_cache.update(at=time.time(), rates={**d["rates"], "USD": 1}, date=d["date"])
        except Exception:
            if not rates_cache["rates"]:
                raise HTTPException(502, "Exchange rates are unavailable")
    return rates_cache
