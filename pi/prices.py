#!/usr/bin/env python3
"""欲しいレコードの最安値を、公式 API で調べて Supabase に保存する。

使い方:
  python3 prices.py run      調べる時期が来たものだけ調べる（タイマーが15分ごとに実行）
  python3 prices.py all      全部いますぐ調べる
  python3 prices.py test "アーティスト" "タイトル"   保存せずに結果だけ表示

調べる先（どちらも公式 API。キーが空ならその店は飛ばす）:
  - Yahoo!ショッピング 商品検索 API v3（Client ID）
  - Discogs マーケットプレイス（個人用トークン）
メルカリ・ヤフオク・ラクマなどは公開 API が無い/規約で自動取得が禁止なので、
画面のボタンから「安い順」の検索ページを開く方式にしている。
"""
import configparser
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "RecordWishlist/1.0 (+https://github.com/KOUSEEEI2/record-counter)"

VINYL_WORDS = ["lp", "レコード", "アナログ", "vinyl", "12inch", "12インチ", "7inch", "7インチ",
               "ep盤", "lp盤", "180g", "重量盤", "analog"]
JUNK_WORDS = ["額", "フレーム", "スリーブ", "収納", "tシャツ", "ポスター", "ステッカー", "ジャケットのみ",
              "帯のみ", "ケース", "クリーナー", "針", "ラック", "ボックスのみ", "カセット", "dvd", "blu-ray"]


def load_config():
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "supabase": {"url": "", "key": ""},
        "prices": {"yahoo_appid": "", "discogs_token": "", "every_hours": "6"},
    })
    cfg.read(os.path.join(HERE, "config.ini"), encoding="utf-8")
    return cfg


def norm(s):
    return unicodedata.normalize("NFKC", s or "").lower()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def http_json(url, headers=None, tries=3):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=25) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and i < tries - 1:
                time.sleep(5 * (i + 1))
                continue
            raise


# ---------------------------------------------------------------- Supabase
def supa(cfg, method, path, body=None, prefer="return=minimal"):
    url, key = cfg["supabase"]["url"].strip(), cfg["supabase"]["key"].strip()
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": prefer, "User-Agent": UA}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


# ---------------------------------------------------------------- Yahoo!ショッピング
def query_of(w):
    return (w.get("keywords") or f"{w.get('artist') or ''} {w.get('title') or ''}").strip()


def title_tokens(w):
    base = w.get("keywords") or w.get("title") or ""
    return [t for t in re.split(r"[\s\-‐–—:：/・,，.。'’\"()（）\[\]?？!！&＆]+", norm(base)) if len(t) >= 2]


def yahoo_cheapest(appid, w):
    q = query_of(w)
    params = {"appid": appid, "query": q, "sort": "+price", "results": "50", "in_stock": "true"}
    j = http_json("https://shopping.yahooapis.jp/ShoppingWebService/V3/itemSearch?" + urllib.parse.urlencode(params))
    toks = title_tokens(w)
    for h in j.get("hits", []):
        name = norm(h.get("name"))
        if not any(v in name for v in VINYL_WORDS):
            continue
        if any(b in name for b in JUNK_WORDS):
            continue
        if toks and not all(t in name for t in toks):
            continue
        ship = (h.get("shipping") or {}).get("name") or ""
        return {
            "price": int(h["price"]),
            "item_title": h.get("name", "")[:200],
            "url": h.get("url"),
            "condition": "中古" if h.get("condition") == "used" else "新品",
            "shop": ((h.get("seller") or {}).get("name") or "")[:80],
            "extra": ship[:40],
        }
    return None


# ---------------------------------------------------------------- Discogs
def discogs_cheapest(token, w):
    hdr = {"Authorization": f"Discogs token={token}"}
    api = "https://api.discogs.com"
    did = (w.get("discogs_id") or "").strip()
    master = None
    release_ids = []
    m = re.search(r"(master|release)s?/(\d+)", did) or re.match(r"([mr])(\d+)$", did)
    if m:
        kind, num = m.group(1)[0], int(m.group(2))
        if kind == "r":
            release_ids = [num]
        else:
            master = num
    if master is None and not release_ids:
        p = {"type": "master", "format": "Vinyl", "per_page": "1"}
        if w.get("keywords"):
            p["q"] = w["keywords"]
        else:
            p.update({"artist": w.get("artist") or "", "release_title": w.get("title") or ""})
        res = http_json(f"{api}/database/search?" + urllib.parse.urlencode(p), hdr).get("results", [])
        if res:
            master = res[0]["id"]
        time.sleep(1.1)
    if master is not None and not release_ids:
        v = http_json(f"{api}/masters/{master}/versions?format=Vinyl&per_page=100", hdr).get("versions", [])
        release_ids = [x["id"] for x in v][:15]
        time.sleep(1.1)
    best = None
    for rid in release_ids:
        try:
            s = http_json(f"{api}/marketplace/stats/{rid}?curr_abbr=JPY", hdr)
        except urllib.error.HTTPError:
            continue
        finally:
            time.sleep(1.1)  # Discogs は1分60回まで
        lp = s.get("lowest_price") or {}
        if s.get("num_for_sale") and lp.get("value") is not None:
            yen = int(round(lp["value"]))
            if best is None or yen < best[0]:
                best = (yen, rid, s["num_for_sale"])
    if not best:
        return None
    url = (f"https://www.discogs.com/sell/list?master_id={master}&format=Vinyl&currency=JPY&sort=price%2Casc"
           if master else f"https://www.discogs.com/sell/release/{best[1]}?sort=price%2Casc&currency=JPY")
    return {"price": best[0], "item_title": f"Discogs release {best[1]}", "url": url,
            "condition": "中古/新品", "shop": "Discogs", "extra": f"送料別・海外含む／{best[2]}件出品"}


# ---------------------------------------------------------------- 本体
def check(cfg, w, save=True):
    sources = []
    p = cfg["prices"]
    if p["yahoo_appid"].strip():
        sources.append(("yahoo", lambda: yahoo_cheapest(p["yahoo_appid"].strip(), w)))
    if p["discogs_token"].strip():
        sources.append(("discogs", lambda: discogs_cheapest(p["discogs_token"].strip(), w)))
    if not sources:
        print("config.ini の [prices] に yahoo_appid か discogs_token を入れてください")
        return
    old = {}
    if save:
        for r in supa(cfg, "GET", f"wish_prices?wish_id=eq.{w['id']}&select=source,low_ever", prefer="") or []:
            old[r["source"]] = r.get("low_ever")
    label = f"{w.get('artist') or ''} / {w.get('title') or ''}"
    for name, fn in sources:
        try:
            hit = fn()
        except Exception as e:  # 1つの店が落ちても他は続ける
            print(f"  {name}: 失敗 {e}")
            continue
        time.sleep(1.1)
        if hit:
            print(f"  {name}: ¥{hit['price']:,}  {hit['item_title'][:50]}")
        else:
            print(f"  {name}: 見つからず")
        if not save:
            continue
        row = {"wish_id": w["id"], "source": name, "checked_at": now_iso(),
               "price": None, "item_title": None, "url": None, "condition": None, "shop": None, "extra": None}
        if hit:
            row.update(hit)
            lows = [x for x in (old.get(name), hit["price"]) if x is not None]
            row["low_ever"] = min(lows)
        supa(cfg, "POST", "wish_prices?on_conflict=wish_id,source", [row],
             prefer="resolution=merge-duplicates,return=minimal")
    if save:
        supa(cfg, "PATCH", f"wishes?id=eq.{w['id']}", {"checked_at": now_iso(), "recheck": False})
    print(f"✓ {label}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    cfg = load_config()
    if cmd == "test":
        w = {"id": "test", "artist": sys.argv[2] if len(sys.argv) > 2 else "",
             "title": sys.argv[3] if len(sys.argv) > 3 else ""}
        check(cfg, w, save=False)
        return
    if not cfg["supabase"]["url"].strip():
        print("config.ini の [supabase] が空です")
        return
    wishes = supa(cfg, "GET", "wishes?select=*&order=created_at", prefer="") or []
    due = datetime.now(timezone.utc) - timedelta(hours=float(cfg["prices"]["every_hours"]))
    for w in wishes:
        last = w.get("checked_at")
        if cmd == "all" or w.get("recheck") or not last or datetime.fromisoformat(last.replace("Z", "+00:00")) < due:
            check(cfg, w)


if __name__ == "__main__":
    main()
