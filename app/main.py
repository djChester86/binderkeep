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
    for col in ("type_line", "colors", "rarity", "set_name"):
        if col not in have:
            c.execute(f"ALTER TABLE cards ADD COLUMN {col} TEXT")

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
    c.execute("INSERT OR REPLACE INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["id"], d["name"], d["set"], d["collector_number"], img.get("small"),
         p.get("usd"), p.get("usd_foil"), p.get("usd_etched"), d.get("type_line") or d.get("card_faces", [{}])[0].get("type_line", ""),
         "".join(d.get("colors", d.get("card_faces", [{}])[0].get("colors", []))),
         d.get("rarity"), d.get("set_name")))

PRICE = "CASE i.finish WHEN 'foil' THEN c.usd_foil WHEN 'etched' THEN c.usd_etched ELSE c.usd END"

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
          c.image, c.type_line, c.colors, c.rarity, c.set_name, {PRICE} price FROM items i LEFT JOIN cards c USING(sid) ORDER BY c.name""")]
        history = [dict(r) for r in c.execute("SELECT * FROM history ORDER BY day")]
    return {"items": items, "history": history}

@app.post("/api/import")
def import_csv(file: UploadFile, replace: bool = False, x_app: str = Header("")):
    guard(x_app)
    rows = []
    try:
        for r in csv.DictReader(io.StringIO(file.file.read().decode("utf-8-sig"))):
            if (r.get("Binder Type") or "").lower() == "list":
                continue  # wishlists aren't owned cards
            rows.append((r["Scryfall ID"], r.get("Binder Name") or "Unsorted",
                (r.get("Foil") or "normal").lower(), r.get("Condition") or "",
                int(r["Quantity"]), float(r.get("Purchase price") or 0)))
    except (KeyError, ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, f"Couldn't read that CSV: {e}")
    with db() as c:
        if replace:
            c.execute("DELETE FROM items")
        c.executemany("INSERT INTO items(sid,binder,finish,condition,qty,paid) VALUES(?,?,?,?,?,?)", rows)
    threading.Thread(target=refresh, args=(True,), daemon=True).start()
    return {"imported": len(rows)}

@app.post("/api/add")
def add(sid: str, binder: str = "My cards", finish: str = "normal", x_app: str = Header("")):
    guard(x_app)
    binder = binder.strip() or "My cards"
    try:
        d = scryfall("/cards/" + urllib.parse.quote(sid, safe=""))
    except urllib.error.HTTPError:
        raise HTTPException(404, "Card not found")
    with db() as c:
        save(c, d)
        row = c.execute("SELECT id FROM items WHERE sid=? AND binder=? AND finish=? AND condition='near_mint'",
                        (d["id"], binder, finish)).fetchone()
        if row:
            c.execute("UPDATE items SET qty=qty+1 WHERE id=?", (row["id"],))
        else:
            c.execute("INSERT INTO items(sid,binder,finish,condition,qty,paid) VALUES(?,?,?,'near_mint',1,0)",
                      (d["id"], binder, finish))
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
