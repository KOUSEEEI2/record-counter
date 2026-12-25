#!/usr/bin/env python3
"""レコード再生カウンター（Raspberry Pi 用）

音を待つ → 曲を判定（まずPi内の音声フィンガープリント、だめなら AudD）
→ 判明したらその面を聴きながら指紋を自動登録 → 無音で区切って面ごとに +1
→ Pi内の SQLite に記録し、設定があれば Supabase に同期。

使い方:
  python3 counter.py level    音の大きさを表示（しきい値を決める）
  python3 counter.py run      カウンターを動かす（普段は systemd が起動）
  python3 counter.py status   登録レコードと回数を表示
  python3 counter.py sync     いますぐクラウドへ同期
  python3 counter.py cloud URL  クラウドにつなぐ（secret キーを聞いて保存し、前の記録を Pi に戻す）
  python3 counter.py merge    1つの面なのに分かれてしまった記録を1つにまとめる
  python3 counter.py delete   いらない盤を選んで消す（Pi とクラウドの両方）
  python3 counter.py test-audd  12秒録音して AudD で曲名が分かるか試す

液晶（[display] enabled = yes）があれば、かけている盤のジャケットを回して映す（display.py）。
"""
import configparser
import getpass
import io
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from datetime import datetime, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SR = 11025          # 判定用のサンプリング周波数（モノラル）
N_FFT = 1024
HOP = 256           # 1フレーム ≒ 23ms
PEAK_F, PEAK_T = 21, 21     # ピーク探しの範囲（周波数ビン, フレーム）
PEAKS_PER_SEC = 18
FANOUT = 5
DT_MAX = 64
OFFSET_BIN = 4      # 回転速度の小さなズレを許す（約0.1秒単位でそろえる）
MATCH_MIN = 25      # この数以上そろって一致したら「同じ面」
MATCH_STRONG = 60   # これ以上なら学習済みの部分なので追加登録しない


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(x):
    """名前をくらべるときに、大文字小文字・全角半角・空白・記号の違いを無視する"""
    x = unicodedata.normalize("NFKC", x or "").lower()
    return "".join(c for c in x if c.isalnum()) or "".join(x.split())     # 記号だけの名前はそのまま


# ---------------------------------------------------------------- 設定
def load_config():
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "audio": {"device": "auto", "threshold_db": "-50",
                  "start_seconds": "10", "silence_end_seconds": "15",
                  "min_play_seconds": "60", "window_seconds": "15"},
        "audd": {"token": "", "max_tries": "3", "retry_seconds": "45", "speed_percent": "0",
                 "max_fails_per_record": "6"},
        "supabase": {"url": "", "key": "", "interval_seconds": "60"},
        "storage": {"db": os.path.join(HERE, "counter.db")},
        "musicbrainz": {"contact": ""},
    })
    cfg.read(os.path.join(HERE, "config.ini"), encoding="utf-8")
    return cfg


# ---------------------------------------------------------------- 指紋
def _maxfilter(a, size, axis):
    pad = size // 2
    p = np.pad(a, [(pad, pad) if i == axis else (0, 0) for i in range(a.ndim)],
               mode="constant", constant_values=-np.inf)
    w = np.lib.stride_tricks.sliding_window_view(p, size, axis=axis)
    return w.max(axis=-1)


def fingerprint(samples):
    """int16 or float の音 → [(hash, frame)]"""
    x = samples.astype(np.float32)
    if len(x) < N_FFT * 4:
        return []
    x = x - x.mean()
    win = np.hanning(N_FFT).astype(np.float32)
    n = 1 + (len(x) - N_FFT) // HOP
    frames = np.lib.stride_tricks.as_strided(
        x, shape=(n, N_FFT), strides=(x.strides[0] * HOP, x.strides[0]))
    spec = np.abs(np.fft.rfft(frames * win, axis=1))[:, 1:N_FFT // 2 + 1]  # (t, f) 512ビン
    S = np.log(spec + 1e-6)
    S = S - np.median(S, axis=0, keepdims=True)          # 機材の音色の差をならす
    mx = _maxfilter(_maxfilter(S, PEAK_F, 1), PEAK_T, 0)
    cand = (S == mx) & (S > 1.0)
    cand[:, :4] = False                                   # 超低音（ゴロ）を無視
    t_idx, f_idx = np.nonzero(cand)
    if len(t_idx) == 0:
        return []
    vals = S[t_idx, f_idx]
    keep = int(PEAKS_PER_SEC * n * HOP / SR) + 1
    if len(vals) > keep:
        sel = np.argpartition(-vals, keep)[:keep]
        t_idx, f_idx = t_idx[sel], f_idx[sel]
    order = np.lexsort((f_idx, t_idx))
    t_idx, f_idx = t_idx[order], f_idx[order]
    out = []
    L = len(t_idx)
    for i in range(L):
        t1, f1 = int(t_idx[i]), int(f_idx[i])
        c = 0
        j = i + 1
        while j < L and c < FANOUT:
            dt = int(t_idx[j]) - t1
            if dt >= DT_MAX:
                break
            if dt > 0:
                out.append(((f1 << 15) | (int(f_idx[j]) << 6) | dt, t1))
                c += 1
            j += 1
    return out


# ---------------------------------------------------------------- DB
class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()
        self.c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS records(
          id TEXT PRIMARY KEY, title TEXT, artist TEXT, source TEXT,
          created_at TEXT, synced INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sides(
          num INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, record_id TEXT,
          label TEXT, created_at TEXT, synced INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS plays(
          id TEXT PRIMARY KEY, side_id TEXT, started_at TEXT, ended_at TEXT,
          seconds INTEGER, track TEXT, synced INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS fp(hash INTEGER, side INTEGER, t INTEGER);
        CREATE INDEX IF NOT EXISTS fp_hash ON fp(hash);
        CREATE TABLE IF NOT EXISTS mb_pending(
          record_id TEXT PRIMARY KEY, title TEXT, artist TEXT, isrc TEXT, auto_title TEXT);
        CREATE TABLE IF NOT EXISTS audd_fail(record_id TEXT PRIMARY KEY, n INTEGER);
        CREATE TABLE IF NOT EXISTS ops(
          n INTEGER PRIMARY KEY AUTOINCREMENT, method TEXT, path TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS restored(record_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS aliases(
          title TEXT, artist TEXT, record_id TEXT, PRIMARY KEY(title, artist));
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE INDEX IF NOT EXISTS fp_side ON fp(side);
        """)

    def match(self, hashes):
        """→ (side_num, score) 一番よく一致した面"""
        if not hashes:
            return None, 0
        with self.lock:
            cur = self.c.cursor()
            cur.execute("CREATE TEMP TABLE IF NOT EXISTS q(hash INTEGER, t INTEGER)")
            cur.execute("DELETE FROM q")
            cur.executemany("INSERT INTO q VALUES(?,?)", hashes)
            row = cur.execute("""
              SELECT fp.side, (fp.t - q.t + 1000000) / ? AS d, COUNT(*) AS n
              FROM q JOIN fp ON fp.hash = q.hash
              GROUP BY fp.side, d ORDER BY n DESC LIMIT 1""", (OFFSET_BIN,)).fetchone()
        return (row[0], row[2]) if row else (None, 0)

    def add_fp(self, side_num, hashes, t0):
        with self.lock:
            self.c.executemany("INSERT INTO fp VALUES(?,?,?)",
                               [(h, side_num, t + t0) for h, t in hashes])
            self.c.commit()

    def side(self, num):
        with self.lock:
            return self.c.execute(
                "SELECT s.num, s.id, s.label, r.id, r.title, r.artist FROM sides s "
                "JOIN records r ON r.id = s.record_id WHERE s.num=?", (num,)).fetchone()

    def find_record(self, title, artist, exclude=None):
        """同じ名前の盤。いくつもあれば再生の多い方"""
        with self.lock:
            for rid, t, a in self.c.execute(
                    "SELECT r.id, r.title, r.artist FROM records r LEFT JOIN sides s ON s.record_id=r.id "
                    "LEFT JOIN plays p ON p.side_id=s.id GROUP BY r.id ORDER BY COUNT(p.id) DESC, r.created_at"):
                if rid != exclude and norm(t) == norm(title) and norm(a) == norm(artist):
                    return (rid,)
        return None

    # --- アプリで名前を変えた盤は、AudD が返す名前と合わなくなるので、元の名前も覚えておく
    def add_alias(self, title, artist, rid):
        with self.lock:
            self.c.execute("INSERT OR REPLACE INTO aliases VALUES(?,?,?)", (norm(title), norm(artist), rid))
            self.c.commit()

    def find_alias(self, title, artist, label):
        """元の名前から盤を探す → (id,) か None"""
        with self.lock:
            row = self.c.execute("SELECT record_id FROM aliases WHERE title=? AND artist=?",
                                 (norm(title), norm(artist))).fetchone()
            if not row:
                return None
            labels = {lab for _, lab, _ in self.sides_of(row[0])}
            free = {lab for _, lab in self.unlearned_sides(row[0])}
        # 音を覚えた面なら指紋で当たるはず。当たらなかったのだから、別の盤とみなす
        ok = (label not in labels or label in free) if label else bool(free)
        return (row[0],) if labels and ok else None

    # --- クラウドから戻した面は、回数はあるが指紋がない（まだ音を覚えていない）
    def unlearned_sides(self, record_id):
        """→ まだ音を覚えていない面 [(num, label)]。しばらく聴いていない順"""
        with self.lock:
            return self.c.execute(
                "SELECT s.num, s.label FROM sides s WHERE s.record_id=? "
                "AND NOT EXISTS (SELECT 1 FROM fp WHERE fp.side=s.num) "
                "ORDER BY COALESCE((SELECT MAX(started_at) FROM plays p WHERE p.side_id=s.id), ''), s.label",
                (record_id,)).fetchall()

    def unlearned_by_track(self, track, artist, record_id=None):
        """前に同じ曲で判定した、まだ音を覚えていない面 → (num, record_id) か None。
        アプリでアルバム名を変えた盤も、曲名から見つけられる"""
        if not norm(track):
            return None
        with self.lock:
            hits = {(num, rid) for num, rid, a, t in self.c.execute(
                "SELECT s.num, r.id, r.artist, p.track FROM plays p JOIN sides s ON s.id=p.side_id "
                "JOIN records r ON r.id=s.record_id WHERE p.track<>'' "
                "AND NOT EXISTS (SELECT 1 FROM fp WHERE fp.side=s.num)")
                if norm(t) == norm(track) and norm(a) == norm(artist) and record_id in (None, rid)}
        return hits.pop() if len(hits) == 1 else None      # 候補がいくつもあるなら決めつけない

    def create_record(self, title, artist, source):
        rid = str(uuid.uuid4())
        with self.lock:
            self.c.execute("INSERT INTO records(id,title,artist,source,created_at) VALUES(?,?,?,?,?)",
                           (rid, title, artist, source, now_iso()))
            self.c.commit()
        return rid

    def sides_of(self, record_id):
        with self.lock:
            return self.c.execute(
                "SELECT s.num, s.label, (SELECT MAX(started_at) FROM plays p WHERE p.side_id=s.id) "
                "FROM sides s WHERE record_id=? ORDER BY label", (record_id,)).fetchall()

    def create_side(self, record_id, label):
        sid = str(uuid.uuid4())
        with self.lock:
            cur = self.c.execute("INSERT INTO sides(id,record_id,label,created_at) VALUES(?,?,?,?)",
                                 (sid, record_id, label, now_iso()))
            self.c.commit()
            return cur.lastrowid

    def add_play(self, side_num, started, ended, seconds, track):
        with self.lock:
            sid = self.c.execute("SELECT id FROM sides WHERE num=?", (side_num,)).fetchone()[0]
            self.c.execute("INSERT INTO plays(id,side_id,started_at,ended_at,seconds,track) "
                           "VALUES(?,?,?,?,?,?)",
                           (str(uuid.uuid4()), sid, started, ended, seconds, track))
            self.c.commit()
            return self.c.execute("SELECT COUNT(*) FROM plays WHERE side_id=?", (sid,)).fetchone()[0]

    def play_count(self, side_num):
        with self.lock:
            return self.c.execute("SELECT COUNT(*) FROM plays p JOIN sides s ON s.id=p.side_id "
                                  "WHERE s.num=?", (side_num,)).fetchone()[0]

    # --- あとから名前が分かったときの修正（クラウドにも順番に反映する）
    def _op(self, method, path, body=None):
        self.c.execute("INSERT INTO ops(method,path,body) VALUES(?,?,?)",
                       (method, path, json.dumps(body) if body is not None else None))

    def rename_record(self, rid, title, artist):
        with self.lock:
            self.c.execute("UPDATE records SET title=?, artist=?, source='audd' WHERE id=?",
                           (title, artist, rid))
            # アプリで自分で名前を付けていたら上書きしない（未登録のままのときだけ）
            self._op("PATCH", f"records?id=eq.{rid}&title=like.{urllib.parse.quote('未登録*')}",
                     {"title": title, "artist": artist, "source": "audd"})
            self.c.commit()

    def move_side(self, num, rid, label):
        with self.lock:
            sid = self.c.execute("SELECT id FROM sides WHERE num=?", (num,)).fetchone()[0]
            self.c.execute("UPDATE sides SET record_id=?, label=? WHERE num=?", (rid, label, num))
            self._op("PATCH", f"sides?id=eq.{sid}", {"record_id": rid, "label": label})
            self.c.commit()

    def join_side(self, num, rid, want, track="", artist=""):
        """面 num を盤 rid に入れる → 付いた面の名前。
        rid 側の同じ面がまだ音を覚えていなければ（クラウドから戻した面）、新しい面を作らず回数を足す"""
        with self.lock:
            old_id, old_rid = self.c.execute("SELECT id, record_id FROM sides WHERE num=?", (num,)).fetchone()
            target = None
            if not self.is_restored(old_rid):
                hit = self.unlearned_by_track(track, artist, rid)
                free = self.unlearned_sides(rid)
                if hit:
                    target = hit[0]
                elif want:
                    target = next((n for n, lab in free if lab == want), None)
                elif free:
                    target = free[0][0]
            if target is None:
                used = {lab for _, lab, _ in self.sides_of(rid)}
                new = want if want and want not in used else next(
                    (x for x in "ABCDEFGH" if x not in used), want or "A")
                self.move_side(num, rid, new)
                return new
            new_id, label, created, synced = self.c.execute(
                "SELECT id, label, created_at, synced FROM sides WHERE num=?", (target,)).fetchone()
            # 番号 num は残す（指紋と、いま再生中の面がこの番号を指しているため）
            self.c.execute("DELETE FROM sides WHERE num=?", (target,))
            self.c.execute("UPDATE sides SET id=?, record_id=?, label=?, created_at=?, synced=? WHERE num=?",
                           (new_id, rid, label, created, synced, num))
            self.c.execute("UPDATE plays SET side_id=? WHERE side_id=?", (new_id, old_id))
            # クラウドでは面を消すと再生も消えるので、必ず再生を移してから消す
            self._op("PATCH", f"plays?side_id=eq.{old_id}", {"side_id": new_id})
            self._op("DELETE", f"sides?id=eq.{old_id}")
            self.c.commit()
            return label

    def is_restored(self, rid):
        with self.lock:
            return bool(self.c.execute("SELECT 1 FROM restored WHERE record_id=?", (rid,)).fetchone())

    def join_record(self, rid, other, track="", artist=""):
        """盤 rid の面を全部、盤 other に入れて、空になった rid を消す"""
        with self.lock:
            for num, label, _ in self.sides_of(rid):
                self.join_side(num, other, label, track, artist)
            self.c.execute("UPDATE aliases SET record_id=? WHERE record_id=?", (other, rid))
            self.delete_record_if_empty(rid)

    def needs_restore(self):
        return not self.rows("SELECT 1 FROM meta WHERE k='restored_at'")

    def restore(self, records, sides, plays):
        """クラウドの記録を Pi に入れ、先に Pi で数えていた分を同じ盤・同じ面にまとめる"""
        with self.lock:
            local = [r[0] for r in self.c.execute("SELECT id FROM records")]
            path = self.c.execute("PRAGMA database_list").fetchone()[2] + ".before-restore"
            if local and not os.path.exists(path):      # 念のため、まとめる前の控えを残す
                bak = sqlite3.connect(path)
                self.c.backup(bak)
                bak.close()
            have = set(local)
            self.c.executemany(
                "INSERT OR IGNORE INTO records(id,title,artist,source,created_at,synced) VALUES(?,?,?,?,?,1)",
                [(r["id"], r["title"] or "", r["artist"] or "", r["source"], r["created_at"]) for r in records])
            self.c.executemany("INSERT OR IGNORE INTO restored VALUES(?)",
                               [(r["id"],) for r in records if r["id"] not in have])
            self.c.executemany(
                "INSERT OR IGNORE INTO sides(id,record_id,label,created_at,synced) VALUES(?,?,?,?,1)",
                [(s["id"], s["record_id"], s["label"] or "A", s["created_at"]) for s in sides])
            self.c.executemany(
                "INSERT OR IGNORE INTO plays(id,side_id,started_at,ended_at,seconds,track,synced) "
                "VALUES(?,?,?,?,?,?,1)",
                [(p["id"], p["side_id"], p["started_at"], p["ended_at"], p["seconds"], p["track"] or "")
                 for p in plays])
            self.c.commit()
            joined = sum(self.join_restored(rid) for rid in local)
            # 「済み」は最後に付ける（途中で電源が切れたら、次にもう一度やり直す）
            self.c.execute("INSERT INTO meta VALUES('restored_at',?)", (now_iso(),))
            self.c.commit()
        return len(records) - len(have & {r["id"] for r in records}), joined

    def join_same_names(self):
        """Pi で作った盤のうち、クラウドから戻した盤と同じ名前になったものをまとめる → その名前"""
        out = []
        for rid, title in self.rows("SELECT id, title FROM records WHERE id NOT IN (SELECT record_id FROM restored)"):
            if self.join_restored(rid, by_track=False):
                out.append(title)
        return out

    def join_restored(self, rid, by_track=True):
        """Pi で作った盤 rid が、クラウドから戻した盤と同じならまとめる"""
        with self.lock:
            row = self.c.execute("SELECT title, artist FROM records WHERE id=?", (rid,)).fetchone()
            if not row or row[0].startswith("未登録") or self.is_restored(rid):
                return False
            tracks = [t[0] for t in self.c.execute(
                "SELECT DISTINCT p.track FROM plays p JOIN sides s ON s.id=p.side_id "
                "WHERE s.record_id=? AND p.track<>''", (rid,))]
            other = self.find_record(row[0], row[1], exclude=rid)
            if other and not self.is_restored(other[0]):
                other = None
            if not other and by_track:
                hits = {h[1] for h in (self.unlearned_by_track(t, row[1]) for t in tracks) if h}
                hits = {h for h in hits if self.is_restored(h)}
                other = (hits.pop(),) if len(hits) == 1 else None
            if not other:
                return False
            for num, label, _ in self.sides_of(rid):
                t = self.c.execute("SELECT p.track FROM plays p JOIN sides s ON s.id=p.side_id "
                                   "WHERE s.num=? AND p.track<>'' LIMIT 1", (num,)).fetchone()
                self.join_side(num, other[0], label, t[0] if t else "", row[1])
            self.c.execute("UPDATE aliases SET record_id=? WHERE record_id=?", (other[0], rid))
            self.delete_record_if_empty(rid)
            return True

    def merge_sides(self, dest, nums, label, max_gap=120):
        """分かれてしまった面 nums を、面 dest（番号）にまとめる → まとめたあとの再生回数。
        途中で切れて数えられた再生（間が max_gap 秒以内）は、つないで1回にする"""
        with self.lock:
            dest_id, dest_rid = self.c.execute("SELECT id, record_id FROM sides WHERE num=?", (dest,)).fetchone()
            ids, emptied = [dest_id], set()
            for num in nums:
                if num == dest:
                    continue
                sid, rid, title, artist = self.c.execute(
                    "SELECT s.id, r.id, r.title, r.artist FROM sides s JOIN records r ON r.id=s.record_id "
                    "WHERE s.num=?", (num,)).fetchone()
                ids.append(sid)
                emptied.add(rid)
                self.c.execute("UPDATE fp SET side=? WHERE side=?", (dest, num))
                self.c.execute("DELETE FROM sides WHERE num=?", (num,))
                if rid != dest_rid and not title.startswith("未登録"):
                    self.add_alias(title, artist, dest_rid)
            marks = ",".join("?" * len(ids))
            plays = self.c.execute(f"SELECT id, started_at, ended_at, seconds FROM plays WHERE side_id IN ({marks}) "
                                   "ORDER BY started_at", ids).fetchall()
            self.c.execute(f"UPDATE plays SET side_id=? WHERE side_id IN ({marks})", [dest_id] + ids)
            for sid in ids[1:]:             # クラウドでは面を消すと再生も消えるので、先に移す
                self._op("PATCH", f"plays?side_id=eq.{sid}", {"side_id": dest_id})
                self._op("DELETE", f"sides?id=eq.{sid}")
            t = datetime.fromisoformat
            last = None
            for pid, start, end, sec in plays:
                if last and (t(start) - t(last[1])).total_seconds() <= max_gap:
                    last[1], last[2] = max(last[1], end), last[2] + (sec or 0)
                    self.c.execute("UPDATE plays SET ended_at=?, seconds=? WHERE id=?", (last[1], last[2], last[0]))
                    self.c.execute("DELETE FROM plays WHERE id=?", (pid,))
                    self._op("PATCH", f"plays?id=eq.{last[0]}", {"ended_at": last[1], "seconds": last[2]})
                    self._op("DELETE", f"plays?id=eq.{pid}")
                else:
                    last = [pid, end, sec or 0]
            self.c.execute("UPDATE sides SET label=? WHERE num=?", (label, dest))
            self._op("PATCH", f"sides?id=eq.{dest_id}", {"label": label})
            self.c.execute("DELETE FROM mb_pending WHERE record_id=?", (dest_rid,))   # 選んだ名前を変えない
            self.c.commit()
            for rid in emptied - {dest_rid}:
                self.delete_record_if_empty(rid)
            return self.play_count(dest)

    def delete_record(self, rid, request_id=None):
        """盤を面・再生・指紋ごと消す → 消した盤の名前（Pi になければ None）。クラウドは次の同期で消える"""
        with self.lock:
            row = self.c.execute("SELECT title FROM records WHERE id=?", (rid,)).fetchone()
            for num, sid in self.c.execute("SELECT num, id FROM sides WHERE record_id=?", (rid,)).fetchall():
                self.c.execute("DELETE FROM fp WHERE side=?", (num,))
                self.c.execute("DELETE FROM plays WHERE side_id=?", (sid,))
            self.c.execute("DELETE FROM sides WHERE record_id=?", (rid,))
            for table in ("mb_pending", "audd_fail", "restored", "aliases"):
                self.c.execute(f"DELETE FROM {table} WHERE record_id=?", (rid,))
            self.c.execute("DELETE FROM records WHERE id=?", (rid,))
            self._op("DELETE", f"records?id=eq.{rid}")           # 面と再生もいっしょに消える
            if request_id:
                self._op("PATCH", f"deletions?id=eq.{request_id}", {"done_at": now_iso()})
            self.c.commit()
        return row[0] if row else None

    def delete_record_if_empty(self, rid):
        with self.lock:
            if self.c.execute("SELECT COUNT(*) FROM sides WHERE record_id=?", (rid,)).fetchone()[0]:
                return
            self.c.execute("DELETE FROM records WHERE id=?", (rid,))
            self._op("DELETE", f"records?id=eq.{rid}")
            self.c.commit()

    def add_mb_pending(self, rid, track, artist, isrc):
        with self.lock:
            t = self.c.execute("SELECT title FROM records WHERE id=?", (rid,)).fetchone()[0]
            self.c.execute("INSERT OR REPLACE INTO mb_pending VALUES(?,?,?,?,?)",
                           (rid, track, artist, isrc, t))
            self.c.commit()

    def apply_album(self, rid, album, artist, auto_title):
        """仮の名前（AudD のアルバム名）を、元のアルバム名に直す。同じアルバムがあればまとめる"""
        other = self.find_record(album, artist)
        if other and other[0] != rid:
            self.join_record(rid, other[0])
            return "merged"
        with self.lock:
            cur = self.c.execute("SELECT title FROM records WHERE id=?", (rid,)).fetchone()
            if not cur or cur[0] != auto_title:
                return "skipped"            # もうアプリで名前を直していたら触らない
            self.c.execute("UPDATE records SET title=? WHERE id=?", (album, rid))
            self._op("PATCH", f"records?id=eq.{rid}&title=eq.{urllib.parse.quote(auto_title)}",
                     {"title": album})
            self.c.commit()
        return "renamed"

    def fail_count(self, rid):
        with self.lock:
            row = self.c.execute("SELECT n FROM audd_fail WHERE record_id=?", (rid,)).fetchone()
            return row[0] if row else 0

    def add_fail(self, rid):
        with self.lock:
            self.c.execute("INSERT INTO audd_fail VALUES(?,1) ON CONFLICT(record_id) DO UPDATE SET n=n+1", (rid,))
            self.c.commit()

    def pop_ops(self):
        with self.lock:
            return self.c.execute("SELECT n, method, path, body FROM ops ORDER BY n").fetchall()

    def done_op(self, n):
        with self.lock:
            self.c.execute("DELETE FROM ops WHERE n=?", (n,))
            self.c.commit()

    def rows(self, sql, args=()):
        with self.lock:
            return self.c.execute(sql, args).fetchall()

    def mark_synced(self, table, ids):
        with self.lock:
            self.c.executemany(f"UPDATE {table} SET synced=1 WHERE id=?", [(i,) for i in ids])
            self.c.commit()


# ---------------------------------------------------------------- 外部判定 (AudD)
def to_wav(samples, rate=SR):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def speed_fix(samples, pct):
    """pct% 速く回っている音を、本来の速さ・音程に戻す（サンプリング周波数はそのまま）"""
    if not pct:
        return samples
    f = 1 + pct / 100
    x = samples.astype(np.float32)
    pos = np.arange(0, len(x) - 1, 1 / f)
    return np.interp(pos, np.arange(len(x)), x).astype(np.int16)


def audd_recognize(token, samples, rate=SR):
    """→ dict(title, artist, album, track_number, total_tracks) か None"""
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("api_token", token), ("return", "spotify,musicbrainz")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                 f'Content-Type: audio/wav\r\n\r\n'.encode() + to_wav(samples, rate) + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request("https://api.audd.io/", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
    except Exception as e:
        log("AudD に接続できません:", e)
        return None
    if os.environ.get("AUDD_DEBUG"):
        print("AudD の返事:", json.dumps(data, ensure_ascii=False)[:300])
        with open(os.path.join(HERE, "audd_last.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    if data.get("status") != "success":
        log("AudD エラー:", data.get("error"))
        return None
    res = data.get("result")
    if not res:
        return None
    sp = res.get("spotify") or {}
    album = (sp.get("album") or {})
    out = {"title": res.get("title") or "", "artist": res.get("artist") or "",
           "album": res.get("album") or album.get("name") or res.get("title") or "",
           "track_number": sp.get("track_number"), "total_tracks": album.get("total_tracks"),
           "side": None}
    orig = None
    try:
        orig = original_album(res.get("musicbrainz") or [])
    except Exception as e:
        log("AudD の MusicBrainz 情報を読めませんでした:", e)
    if not orig:
        isrc = ((sp.get("external_ids") or {}).get("isrc")
                or (res.get("apple_music") or {}).get("isrc"))
        orig = musicbrainz_lookup(out["title"], out["artist"], isrc)
        if orig == MB_ERROR:
            out["mb_pending"] = isrc or ""
            orig = None
    if orig:
        if orig["album"] != out["album"]:
            log(f"ベスト盤などではなく元のアルバムを使います: {out['album']} → {orig['album']}")
        out.update({k: v for k, v in orig.items() if v})
    return out


MB_ERROR = "error"
MB_CONTACT = ""   # config.ini の [musicbrainz] contact（MusicBrainz が求める連絡先）


def musicbrainz_lookup(title, artist, isrc=None):
    """MusicBrainz（無料・登録不要）で、その曲が入っている元のアルバムを探す"""
    ua = "RecordPlayCounter/1.1" + (f" ( {MB_CONTACT} )" if MB_CONTACT else "")

    def q(query, offset=0):
        url = (f"https://musicbrainz.org/ws/2/recording?fmt=json&limit=100&offset={offset}&query="
               + urllib.parse.quote(query))
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
        for wait in (2, 5, 10, None):          # 混んでいる(503)ときは少し待ってやり直す
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    data = json.load(r)
                if os.environ.get("MB_DEBUG"):
                    with open(os.path.join(HERE, "mb_last.json"), "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=1)
                    recs = data.get("recordings") or []
                    rels = [rel for rc in recs for rel in rc.get("releases") or []]
                    albums = [rel for rel in rels if (rel.get("release-group") or {}).get("primary-type") == "Album"]
                    print(f"検索: {query}（{offset}件目から）\n  曲 {len(recs)}件 / 収録盤 {len(rels)}件 / うちアルバム {len(albums)}件")
                    for rel in rels[:8]:
                        rg = rel.get("release-group") or {}
                        print("   -", rel.get("title"), rel.get("date"), rel.get("status"),
                              rg.get("primary-type"), rg.get("secondary-types"))
                return data.get("recordings") or []
            except urllib.error.HTTPError as e:
                if e.code != 503 or wait is None:
                    raise
                time.sleep(wait)
    try:
        if isrc:
            found = original_album(q(f"isrc:{isrc}"))
            if found:
                return found
            time.sleep(1.1)                      # MusicBrainz は1秒に1回まで
        t = title.replace('"', "")
        a = artist.replace('"', "")
        # 有名な曲はライブ盤などが大量にあるので、条件を変えながら数ページ分を見て、
        # こちら側でライブ盤・ベスト盤を除いたオリジナルアルバムを選ぶ
        base = f'recording:"{t}" AND artist:"{a}"'
        for query in (base + " AND primarytype:album AND status:official",
                      base + " AND primarytype:album", base):
            recs = []
            for offset in (0, 100, 200):
                time.sleep(1.1)                  # MusicBrainz は1秒に1回まで
                page = q(query, offset)
                recs += page
                if len(page) < 100:
                    break
            found = original_album(recs)
            if found:
                return found
        return None
    except Exception as e:
        log("MusicBrainz に接続できません（あとで自動でやり直します）:", e)
        return MB_ERROR


def original_album(recordings):
    """MusicBrainz の情報から、ベスト盤やライブ盤ではない一番古いオリジナルアルバムを選ぶ。
    レコード盤（Vinyl）の情報があれば、曲番号（A1, B2 など）から面も分かる。"""
    cands = []
    for rec in recordings if isinstance(recordings, list) else [recordings]:
        for rel in rec.get("releases") or []:
            rg = rel.get("release-group") or {}
            if rg.get("primary-type") != "Album" or rg.get("secondary-types"):
                continue
            if rel.get("status") not in (None, "Official"):
                continue
            date = rel.get("date") or rg.get("first-release-date") or "9999"
            side, pos, count = None, None, None
            vinyl = False
            for m in rel.get("media") or []:
                tracks = m.get("track") or m.get("tracks") or []
                if tracks:
                    t = tracks[0]
                    num = str(t.get("number") or "")
                    pos, count = t.get("position"), m.get("track-count")
                    if pos is None and m.get("track-offset") is not None:
                        pos = int(m["track-offset"]) + 1
                    if "vinyl" in (m.get("format") or "").lower():
                        vinyl = True
                        if num[:1].isalpha():
                            side = num[:1].upper()
                    break
            cands.append((rg.get("id") or rel.get("title"), date, not vinyl, rel.get("title"), side, pos, count))
    if not cands:
        return None
    first = min(cands, key=lambda c: c[1])        # 一番古いリリースのアルバム
    same = sorted([c for c in cands if c[0] == first[0]], key=lambda c: (c[4] is None, c[2], c[1]))
    best = same[0]                     # そのアルバムの中で、面(A1など)が分かるレコード盤の情報を優先
    return {"album": best[3], "side": best[4], "track_number": best[5], "total_tracks": best[6]}


# ---------------------------------------------------------------- クラウド同期 (Supabase)
def supabase_req(url, key, method, path, body=None, prefer="return=minimal"):
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": prefer}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    data = body.encode() if isinstance(body, str) else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/{path}", data=data,
                                 headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def supabase_get(url, key, path):
    headers = {"apikey": key}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def supabase_all(url, key, table, columns):
    """表の全部の行（1回に返る行数に上限があるので、空になるまで続きを取る）"""
    rows = []
    while True:
        page = supabase_get(url, key, f"{table}?select={columns}&order=id&limit=1000&offset={len(rows)}")
        if not page:
            return rows
        rows += page


def restore_from_cloud(db, url, key):
    """SDカードを書き直したあとなど、クラウドにある前の記録を Pi に戻す（クラウドは読むだけ）"""
    plays = supabase_all(url, key, "plays", "id,side_id,started_at,ended_at,seconds,track")
    sides = supabase_all(url, key, "sides", "id,record_id,label,created_at")
    records = supabase_all(url, key, "records", "id,title,artist,source,created_at")
    n, joined = db.restore(records, sides, plays)
    if n:
        log(f"クラウドの記録を Pi に戻しました（レコード{n}枚）")
    if joined:
        log(f"Pi で先に数えていた{joined}枚を、前の記録の同じ盤にまとめました")


def supabase_post(url, key, table, rows):
    supabase_req(url, key, "POST", f"{table}?on_conflict=id", rows,
                 prefer="resolution=ignore-duplicates,return=minimal")


def apply_deletions(db, url, key):
    """アプリで「消す」を押した盤を Pi からも消す"""
    try:
        asked = supabase_get(url, key, "deletions?select=id,record_id&done_at=is.null&order=created_at")
    except urllib.error.HTTPError as e:
        if e.code == 404:            # delete.sql をまだ実行していない
            return
        raise
    for d in asked:
        title = db.delete_record(d["record_id"], d["id"])
        log(f"アプリで消した盤を消しました: {title or '（Pi にはない盤）'}")


SYNC_LOCK = threading.Lock()


def sync_once(db, cfg):
    with SYNC_LOCK:
        return _sync_once(db, cfg)


def _sync_once(db, cfg):
    url, key = cfg["supabase"]["url"].strip(), cfg["supabase"]["key"].strip()
    if not url or not key:
        return False
    try:
        if db.needs_restore():       # 送る前に戻す（先に送ると、同じ盤がクラウドで二重になる）
            restore_from_cloud(db, url, key)
        apply_deletions(db, url, key)
        recs = db.rows("SELECT id,title,artist,source,created_at FROM records WHERE synced=0")
        if recs:
            supabase_post(url, key, "records", [dict(zip(
                ("id", "title", "artist", "source", "created_at"), r)) for r in recs])
            db.mark_synced("records", [r[0] for r in recs])
        sides = db.rows("SELECT id,record_id,label,created_at FROM sides WHERE synced=0")
        if sides:
            supabase_post(url, key, "sides", [dict(zip(
                ("id", "record_id", "label", "created_at"), r)) for r in sides])
            db.mark_synced("sides", [r[0] for r in sides])
        plays = db.rows("SELECT id,side_id,started_at,ended_at,seconds,track FROM plays WHERE synced=0")
        if plays:
            supabase_post(url, key, "plays", [dict(zip(
                ("id", "side_id", "started_at", "ended_at", "seconds", "track"), r)) for r in plays])
            db.mark_synced("plays", [r[0] for r in plays])
        ops = db.pop_ops()
        for n, method, path, body in ops:
            supabase_req(url, key, method, path, body)
            db.done_op(n)
        # アプリで付けた名前・面の名前を Pi 側にも合わせる（クラウドの名前が正）
        names = {r[0]: (r[1], r[2]) for r in db.rows("SELECT id, title, artist FROM records")}
        for r in supabase_get(url, key, "records?select=id,title,artist"):
            cur = names.get(r["id"])
            new = (r.get("title") or "", r.get("artist") or "")
            if cur and new[0] and cur != new:
                with db.lock:
                    db.c.execute("UPDATE records SET title=?, artist=?, source=CASE WHEN title LIKE '未登録%' "
                                 "THEN 'manual' ELSE source END WHERE id=?", (new[0], new[1], r["id"]))
                    db.c.commit()
                log(f"アプリで付けた名前を反映: {cur[0]} → {new[0]}")
                if not cur[0].startswith("未登録"):
                    db.add_alias(cur[0], cur[1], r["id"])
        labels = {r[0]: r[1] for r in db.rows("SELECT id, label FROM sides")}
        for r in supabase_get(url, key, "sides?select=id,label"):
            if r["id"] in labels and r.get("label") and labels[r["id"]] != r["label"]:
                with db.lock:
                    db.c.execute("UPDATE sides SET label=? WHERE id=?", (r["label"], r["id"]))
                    db.c.commit()
        for title in db.join_same_names():     # アプリで同じ名前にした盤は1枚にまとめる
            log(f"前の記録の同じ盤にまとめました: {title}")
        if recs or sides or plays or ops:
            log(f"クラウドに同期しました（レコード{len(recs)} 面{len(sides)} 再生{len(plays)}）")
        return True
    except urllib.error.HTTPError as e:
        log("同期エラー:", e.code, e.read()[:300].decode(errors="replace"))
    except Exception as e:
        log("同期できません（あとで再試行）:", e)
    return False


def retry_musicbrainz(db):
    """MusicBrainz が混んでいて調べられなかった盤を、あとから調べ直す"""
    for rid, track, artist, isrc, auto_title in db.rows("SELECT * FROM mb_pending"):
        found = musicbrainz_lookup(track, artist, isrc or None)
        if found == MB_ERROR:
            return                                   # まだ混んでいる。次の機会に
        with db.lock:
            db.c.execute("DELETE FROM mb_pending WHERE record_id=?", (rid,))
            db.c.commit()
        if found and found["album"]:
            r = db.apply_album(rid, found["album"], artist, auto_title)
            if r != "skipped":
                log(f"MusicBrainz で調べ直しました: {auto_title} → {found['album']}"
                    + ("（同じアルバムにまとめました）" if r == "merged" else ""))
        time.sleep(1.1)


def control_loop(db, cfg):
    """アプリからの「停止」「再起動」の合図を15秒ごとに見る。Piの状態も1分ごとに知らせる"""
    url, key = cfg["supabase"]["url"].strip(), cfg["supabase"]["key"].strip()
    if not url or not key:
        return
    n = 0
    while True:
        try:
            if n % 4 == 0:
                supabase_req(url, key, "POST", "device_status?on_conflict=id",
                             [{"id": "pi", "last_seen": now_iso(), "info": "running"}],
                             prefer="resolution=merge-duplicates,return=minimal")
            cmds = supabase_get(url, key, "commands?select=id,cmd,created_at&done_at=is.null&order=created_at.asc")
            for c in cmds:
                supabase_req(url, key, "PATCH", f"commands?id=eq.{c['id']}", {"done_at": now_iso()})
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(c["created_at"])).total_seconds()
                if age > 600:
                    log("古い合図なので無視しました:", c["cmd"])     # 電源が切れている間に押されたもの
                    continue
                log("アプリから合図:", "停止" if c["cmd"] == "shutdown" else "再起動")
                sync_once(db, cfg)                                    # 記録を送ってから
                supabase_req(url, key, "POST", "device_status?on_conflict=id",
                             [{"id": "pi", "last_seen": now_iso(),
                               "info": "shutdown" if c["cmd"] == "shutdown" else "rebooting"}],
                             prefer="resolution=merge-duplicates,return=minimal")
                flag = "-h" if c["cmd"] == "shutdown" else "-r"
                r = subprocess.run(["sudo", "-n", "/usr/sbin/shutdown", flag, "now"],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    log("停止できませんでした:", r.stderr.strip())
                return
        except urllib.error.HTTPError as e:
            if e.code == 404:
                log("アプリからの停止用の表がまだありません（control.sql を実行してください）")
                time.sleep(300)
            else:
                log("合図の確認に失敗（あとで再試行）:", e)
        except Exception as e:
            log("合図の確認に失敗（あとで再試行）:", e)
        n += 1
        time.sleep(15)


def sync_loop(db, cfg):
    interval = cfg.getint("supabase", "interval_seconds")
    n = 0
    while True:
        if n % 10 == 0:                              # 10分ごと
            try:
                retry_musicbrainz(db)
            except Exception as e:
                log("MusicBrainz の調べ直しに失敗:", e)
        sync_once(db, cfg)
        n += 1
        time.sleep(interval)


# ---------------------------------------------------------------- 録音
def find_capture_device():
    """arecord -l の最初の録音機器（Pi 4 本体には録音機器がないので USB の機器）"""
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    for line in out.splitlines():
        # 例: "card 3: Speaker [USB Speaker], device 0: USB Audio [USB Audio]"  (日本語表示は「カード 3: ...」)
        parts = line.split(":")
        if len(parts) >= 2 and ("card " in parts[0] or "カード" in parts[0]):
            card_id = parts[1].strip().split(" ")[0]
            dev = line.split("device")[-1].split(":")[0].strip() if "device" in line else "0"
            if not dev.isdigit():
                dev = "0"
            return f"plughw:CARD={card_id},DEV={dev}"
    return None


def recorder(device, out_q):
    """arecord で 1秒ずつ読み、キューに入れる（止まったら機器を探し直して再起動）"""
    fails = 0
    while True:
        dev = device
        if device == "auto" or fails >= 2:
            dev = find_capture_device() or device
        cmd = ["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", str(SR), "-c", "1", "-t", "raw"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        got = False
        while True:
            b = p.stdout.read(SR * 2)
            if not b or len(b) < SR * 2:
                break
            if not got:
                got = True
                fails = 0
                if dev != device:
                    log("録音機器:", dev)
            out_q.put(np.frombuffer(b, dtype=np.int16))
        p.kill()
        err = (p.stderr.read() or b"").decode(errors="replace").strip().splitlines()
        fails += 1
        reason = err[-1] if err else ""
        if "busy" in reason.lower():
            reason += "（ほかのプログラムが録音中です。sudo systemctl stop record-counter で止めてから試してください）"
        log(f"録音できません（{dev}）。5秒後に再試行します:", reason)
        time.sleep(5)


def level_db(block):
    rms = np.sqrt(np.mean(block.astype(np.float32) ** 2)) + 1e-9
    return 20 * np.log10(rms / 32768.0)


# ---------------------------------------------------------------- 本体
class Session:
    def __init__(self, started):
        self.started = started
        self.audio = []          # 1秒ブロック
        self.analyzed = 0        # 解析済みの秒数
        self.side = None         # sides.num
        self.track = ""
        self.pending = []        # 面が決まる前の指紋 (hashes, t0)
        self.api_tries = 0
        self.api_last = -1e9
        self.resolve = False     # 未登録の盤に AudD で名前を付け直す
        self.gone = False        # 聴いている途中でこの盤が消された


class Counter:
    def __init__(self, cfg):
        self.cfg = cfg
        a = cfg["audio"]
        self.thr = a.getfloat("threshold_db")
        self.start_s = a.getint("start_seconds")
        self.silence_s = a.getint("silence_end_seconds")
        self.min_play = a.getint("min_play_seconds")
        self.win = a.getint("window_seconds")
        self.token = cfg["audd"]["token"].strip()
        self.max_tries = cfg.getint("audd", "max_tries")
        self.retry_s = cfg.getint("audd", "retry_seconds")
        # レコードの回転が速い/遅いときの補正（+4 なら4%速いので、AudDには遅くして送る）
        self.speed_pct = cfg.getfloat("audd", "speed_percent")
        self.max_fails = cfg.getint("audd", "max_fails_per_record")
        self.db = DB(cfg["storage"]["db"])
        self.sess = None
        self.recent = []
        self.loud_run = 0
        self.silent_run = 0
        self.disp = start_display(cfg)

    def show_side(self):
        """液晶に今の盤を出す（回しながら、この再生が何回目になるか）"""
        if self.sess and self.sess.side is not None:
            _, _, label, rid, title, artist = self.db.side(self.sess.side)
            self.disp.playing(rid, title, artist, label, self.db.play_count(self.sess.side) + 1)

    # 1秒ごとに呼ばれる
    def feed(self, block):
        loud = level_db(block) > self.thr
        if self.sess is None:
            self.recent = (self.recent + [block])[-self.start_s:]
            self.loud_run = self.loud_run + 1 if loud else 0
            if self.loud_run >= self.start_s:
                self.sess = Session(now_iso())
                self.sess.audio = list(self.recent)
                self.silent_run = 0
                log("♪ 再生を検出しました")
                self.disp.listening()
            return
        s = self.sess
        s.audio.append(block)
        self.silent_run = 0 if loud else self.silent_run + 1
        if self.silent_run >= self.silence_s:
            self.end_session()
            return
        if len(s.audio) - s.analyzed >= self.win:
            self.analyze()

    def is_gone(self):
        """聴いている途中で盤が消されたら、針を上げるまで何もしない（また未登録として覚え直さない）"""
        s = self.sess
        if not s.gone and s.side is not None and self.db.side(s.side) is None:
            s.gone = True
            log("この盤は消されたので、この再生は数えません")
            self.disp.idle()
        return s.gone

    def analyze(self):
        s = self.sess
        if self.is_gone():
            s.analyzed = len(s.audio)
            return
        t0_sec = s.analyzed
        chunk = np.concatenate(s.audio[t0_sec:t0_sec + self.win])
        s.analyzed += self.win
        hashes = fingerprint(chunk)
        t0 = int(t0_sec * SR / HOP)
        side, score = self.db.match(hashes)
        if s.side is None:
            if side is not None and score >= MATCH_MIN:
                self.set_side(side, f"指紋で一致（{score}点）")
                if score < MATCH_STRONG:
                    self.db.add_fp(side, hashes, t0)
                self.flush_pending()
                info = self.db.side(side)
                s.resolve = bool(self.token) and info[4].startswith("未登録")
                if s.resolve and self.db.fail_count(info[3]) >= self.max_fails:
                    s.resolve = False      # 何度調べても分からない盤はもう問い合わせない
                if s.resolve:
                    self.try_resolve(chunk)
                return
            s.pending.append((hashes, t0))
            elapsed = len(s.audio)
            if self.token and s.api_tries < self.max_tries and elapsed - s.api_last >= self.retry_s:
                s.api_tries += 1
                s.api_last = elapsed
                log(f"Pi内に一致なし → AudD に問い合わせ（{s.api_tries}回目）")
                res = audd_recognize(self.token, speed_fix(chunk[-SR * 12:], self.speed_pct))
                if res:
                    self.side_from_api(res)
        else:
            if s.resolve:
                self.try_resolve(chunk)
                if s.gone:
                    return
            if side == s.side and score >= MATCH_STRONG:
                return                                    # 学習済みの部分
            self.db.add_fp(s.side, hashes, t0)            # まだ知らない部分を覚える

    @staticmethod
    def guess_label(res):
        if res.get("side"):
            return res["side"]
        tn, tt = res.get("track_number"), res.get("total_tracks")
        if tn and tt and tt >= 2:
            return "B" if tn > (tt + 1) // 2 else "A"
        return None

    def try_resolve(self, chunk):
        """未登録として覚えた盤を AudD で調べ、分かったら名前を付ける"""
        s = self.sess
        elapsed = len(s.audio)
        if s.api_tries >= self.max_tries or elapsed - s.api_last < self.retry_s:
            return
        s.api_tries += 1
        s.api_last = elapsed
        log(f"未登録の盤なので AudD で調べます（{s.api_tries}回目）")
        res = audd_recognize(self.token, speed_fix(chunk[-SR * 12:], self.speed_pct))
        if self.is_gone():                 # 問い合わせている間に消された
            return
        rid = self.db.side(s.side)[3]
        if not res:
            self.db.add_fail(rid)
            n = self.db.fail_count(rid)
            if n >= self.max_fails:
                s.resolve = False
                log(f"この盤は AudD で{n}回分からなかったので、今後は問い合わせません（アプリで名前を付けてください）")
            else:
                log(f"分かりませんでした（この盤で通算{n}回 / 上限{self.max_fails}回）")
            return
        s.resolve = False
        s.track = res["title"]
        num, _, label, rid, _, _ = self.db.side(s.side)
        title, artist = res["album"], res["artist"]
        guess = self.guess_label(res)
        other = self.db.find_record(title, artist)
        if not other:
            hit = self.db.unlearned_by_track(res["title"], artist)
            other = (hit[1],) if hit else self.db.find_alias(title, artist, guess)
        joined = bool(other) and other[0] != rid
        if joined:
            new = self.db.join_side(num, other[0], guess, res["title"], artist)
            self.db.delete_record_if_empty(rid)
            _, _, _, _, title, artist = self.db.side(num)
            log(f"未登録だった面は {artist} / {title} の {new}面 でした（まとめました）")
        else:
            self.db.rename_record(rid, title, artist)
            if guess and guess != label:
                self.db.move_side(num, rid, guess)
            log(f"未登録だった盤は {artist} / {title} でした（名前を付けました）")
        self.show_side()
        if "mb_pending" in res and not joined:       # 前からある盤の名前は変えない
            self.db.add_mb_pending(self.db.side(num)[3], res["title"], res["artist"], res["mb_pending"])

    def set_side(self, num, why):
        self.sess.side = num
        _, _, label, _, title, artist = self.db.side(num)
        log(f"判定: {artist} / {title}  {label}面  ({why})")
        self.show_side()

    def flush_pending(self, s=None):
        s = s or self.sess
        for hashes, t0 in s.pending:
            self.db.add_fp(s.side, hashes, t0)
        s.pending = []

    def side_from_api(self, res):
        title, artist = res["album"], res["artist"]
        self.sess.track = res["title"]
        guess = self.guess_label(res)
        row = self.db.find_record(title, artist)
        hit = self.db.unlearned_by_track(res["title"], artist, row[0] if row else None)
        row = row or (None if hit else self.db.find_alias(title, artist, guess))
        if hit:
            num = hit[0]                 # 前にも同じ曲で判定した面
        elif row is None:
            rid = self.db.create_record(title, artist, "audd")
            num = self.db.create_side(rid, guess or "A")
        else:
            rid = row[0]
            sides = self.db.sides_of(rid)
            labels = {lab: n for n, lab, _ in sides}
            if guess and guess in labels:
                num = labels[guess]
            elif guess:
                num = self.db.create_side(rid, guess)
            elif self.db.unlearned_sides(rid):
                num = self.db.unlearned_sides(rid)[0][0]
            elif len(sides) == 1:
                num = self.db.create_side(rid, "B" if sides[0][1] == "A" else "A")
            else:
                # 面が分からないときは、しばらく聴いていない方
                num = sorted(sides, key=lambda x: x[2] or "")[0][0]
        self.set_side(num, f"AudD: {res['title']}")
        self.flush_pending()
        if "mb_pending" in res and not row and not hit:     # 前からある盤の名前は変えない
            self.db.add_mb_pending(self.db.side(num)[3], res["title"], res["artist"], res["mb_pending"])

    def end_session(self):
        s = self.sess
        gone = self.is_gone()
        self.sess = None
        self.loud_run = 0
        self.recent = []
        if gone:
            return
        played = len(s.audio) - self.silence_s
        if played < self.min_play:
            log(f"■ {played}秒で止まったのでカウントしません")
            self.disp.idle()
            return
        if s.side is None:
            title = "未登録 " + datetime.now().strftime("%Y-%m-%d %H:%M")
            rid = self.db.create_record(title, "", "unknown")
            s.side = self.db.create_side(rid, "A")
            log("判定できませんでした → 未登録レコードとして記録（アプリで名前を付けてください）")
            self.flush_pending(s)
        n = self.db.add_play(s.side, s.started, now_iso(), played, s.track)
        _, _, label, rid, title, artist = self.db.side(s.side)
        self.disp.counted(rid, title, artist, label, n)
        log(f"■ +1  {artist} / {title}  {label}面 → {n}回目（{played // 60}分{played % 60}秒）")

    def run(self):
        dev = self.cfg["audio"]["device"]
        q = queue.Queue(maxsize=600)
        threading.Thread(target=recorder, args=(dev, q), daemon=True).start()
        if True:   # 同期（設定があれば）と MusicBrainz の調べ直し
            threading.Thread(target=sync_loop, args=(self.db, self.cfg), daemon=True).start()
            threading.Thread(target=control_loop, args=(self.db, self.cfg), daemon=True).start()
        log(f"待機中（機器 {dev}、しきい値 {self.thr} dB、AudD {'あり' if self.token else 'なし'}）")
        while True:
            self.feed(q.get())


def start_display(cfg):
    try:
        import display
    except Exception as e:           # Pillow などが無くてもカウントは動かす
        if cfg.has_section("display") and cfg["display"].get("enabled", "no").strip().lower() in ("yes", "1", "true", "on"):
            log("液晶を使えません:", e)

        class Off:
            def __getattr__(self, name):
                return lambda *a, **k: None
        return Off()
    return display.start(cfg)


# ---------------------------------------------------------------- コマンド
def cmd_level(cfg):
    dev = cfg["audio"]["device"]
    thr = cfg["audio"].getfloat("threshold_db")
    q = queue.Queue()
    threading.Thread(target=recorder, args=(dev, q), daemon=True).start()
    print(f"音の大きさ（Ctrl+C で終了）。今のしきい値 {thr} dB より大きいと「♪」")
    try:
        while True:
            d = level_db(q.get())
            bar = "#" * max(0, int((d + 90) / 2))
            print(f"{d:6.1f} dB {'♪' if d > thr else ' '} {bar}", flush=True)
    except KeyboardInterrupt:
        pass


def cmd_test_audd(cfg):
    token = cfg["audd"]["token"].strip()
    if not token:
        print("config.ini の [audd] token が空です")
        return
    dev = cfg["audio"]["device"]
    if dev == "auto":
        dev = find_capture_device() or dev
    print(f"録音機器 {dev}。レコードをかけたまま待ってください（曲の途中がおすすめ）。")
    print("12秒録音して AudD に問い合わせます…")
    rate = 44100
    p = subprocess.run(["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", str(rate), "-c", "1",
                        "-t", "raw", "-d", "12"], capture_output=True)
    hi = np.frombuffer(p.stdout, dtype=np.int16)
    if len(hi) < rate * 5:
        print("録音できませんでした:", p.stderr.decode(errors="replace").strip())
        return
    print(f"音の大きさ {level_db(hi):.1f} dB  /  いちばん大きい瞬間 {np.abs(hi.astype(np.int32)).max()} (32767で音割れ)")
    if "--keep" in sys.argv:
        with open(os.path.join(HERE, "test.wav"), "wb") as f:
            f.write(to_wav(hi, rate))
        print("録音した音を test.wav に保存しました（調べ終わったら rm test.wav で消してください）")
        os.environ["AUDD_DEBUG"] = "1"
    args = [a for a in sys.argv[2:] if a != "--keep"]
    if args:
        tries = [float(args[0])]
    else:
        tries = [0, 4, -2, 2, 6, -4]
        print(f"回転の補正を {len(tries)} 通り試します（最大 {len(tries)} 回分使います）")
    for pct in tries:
        res = audd_recognize(token, speed_fix(hi, pct), rate)
        if res:
            print(f"補正 {pct:+g}%: 分かりました → {res['artist']} / {res['title']}（アルバム: {res['album']}、"
                  f"{res['track_number'] or '?'}曲目 / 全{res['total_tracks'] or '?'}曲）")
            print(f"→ config.ini の speed_percent を {pct:g} にしてください")
            return
        print(f"補正 {pct:+g}%: 分かりませんでした")


def save_supabase(url, key):
    """config.ini の [supabase] の url と key だけを書きかえる（ほかの設定と説明は残す）"""
    path = os.path.join(HERE, "config.ini")
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    todo, out, inside = {"url": url, "key": key}, [], False
    for line in lines + ["[]"]:                   # 最後の "[]" は終わりの目印
        if line.strip().startswith("["):
            if inside:
                out += [f"{k} = {v}" for k, v in todo.items()]
                todo = {}
            inside = line.strip() == "[supabase]"
        name = line.split("=")[0].strip()
        if inside and "=" in line and name in todo:
            line = f"{name} = {todo.pop(name)}"
        out.append(line)
    out.pop()
    if todo:
        out += ["", "[supabase]"] + [f"{k} = {v}" for k, v in todo.items()]
    tmp = path + ".new"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)


def cmd_cloud(cfg):
    url = (sys.argv[2] if len(sys.argv) > 2 else cfg["supabase"]["url"]).strip()
    if not url.startswith("https://"):
        sys.exit("使い方: python3 counter.py cloud https://（プロジェクト）.supabase.co")
    print("Supabase の secret キー（sb_secret_ で始まるもの）を貼って Enter を押してください。")
    key = getpass.getpass("secret キー（貼っても画面には出ません）: ").strip()
    if not key.isascii() or not key.startswith(("sb_secret_", "eyJ")):
        sys.exit("sb_secret_ で始まるキーではないようです。もう一度やり直してください（何も変えていません）")
    try:
        supabase_get(url, key, "records?select=id&limit=1")
    except urllib.error.HTTPError as e:
        sys.exit(f"クラウドに断られました（{e.code}）。キーをコピーし直してください（何も変えていません）")
    except Exception as e:
        sys.exit(f"クラウドにつながりません: {e}\n"
                 "Wi-Fi と、Supabase の画面でプロジェクトが一時停止（Paused）になっていないかを見てください（何も変えていません）")
    save_supabase(url, key)
    print("つながりました。キーをこの Pi の config.ini に保存しました")
    cfg = load_config()
    db = DB(cfg["storage"]["db"])
    if not sync_once(db, cfg) or not sync_once(db, cfg):     # 2回目は、まとめた分をクラウドに反映
        sys.exit("途中で止まりました。もう一度同じコマンドを実行してください（二重にはなりません）")
    cmd_status(cfg)
    cloud = len(supabase_all(url, key, "plays", "id"))
    mine = db.rows("SELECT COUNT(*) FROM plays")[0][0]
    print(f"再生の合計: クラウド {cloud} 回 / Pi {mine} 回 "
          + ("→ そろっています" if cloud == mine else "→ 数が違います。この画面を Claude に見せてください"))


def cmd_merge(cfg):
    db = DB(cfg["storage"]["db"])
    rows = db.rows("""
      SELECT s.num, r.artist, r.title, s.label, COUNT(p.id), MAX(p.started_at), r.id
      FROM sides s JOIN records r ON r.id=s.record_id LEFT JOIN plays p ON p.side_id=s.id
      GROUP BY s.num ORDER BY MAX(p.started_at) DESC""")
    if len(rows) < 2:
        sys.exit("まとめる記録がありません")

    def show(i):
        _, artist, title, label, n, last, _ = rows[i]
        last = datetime.fromisoformat(last).astimezone().strftime("%m/%d %H:%M") if last else "-"
        return f"{i + 1:3d}: {artist + ' / ' if artist else ''}{title}  {label}面  {n}回  最後 {last}"

    def pick(text):
        nums = text.replace("、", " ").replace(",", " ").split()
        if not nums or not all(x.isdecimal() and 1 <= int(x) <= len(rows) for x in nums):
            sys.exit("何も変えていません")
        return list(dict.fromkeys(int(x) - 1 for x in nums))
    for i in range(len(rows)):
        print(show(i))
    parts = pick(input("\n同じ面なのに分かれた記録の番号を全部（例: 1 2 3。やめるなら Enter だけ）: "))
    dest = pick(input("どの名前にまとめますか？ 番号を1つ（上で選んでいない盤でもよい）: "))[0]
    if len(set(parts) | {dest}) < 2:
        sys.exit("まとめる相手がありません。何も変えていません")
    label = input(f"何面ですか？ A〜H（Enter だけなら {rows[dest][3]}）: ").strip().upper() or rows[dest][3]
    if label not in list("ABCDEFGH"):
        sys.exit("何も変えていません")
    if any(r[6] == rows[dest][6] and r[3] == label and i != dest and i not in parts for i, r in enumerate(rows)):
        sys.exit(f"その盤にはもう別の {label}面 があります。その番号も選んでやり直してください。何も変えていません")
    print("\nこれらを")
    for i in parts:
        if i != dest:
            print(show(i))
    print(f"ここにまとめて {label}面 にします（続けて数えられた分は1回にします。元に戻せません）")
    print(show(dest))
    if input("よければ y、やめるなら Enter: ").strip().lower() != "y":
        sys.exit("何も変えていません")
    n = db.merge_sides(rows[dest][0], [rows[i][0] for i in parts], label)
    print(f"まとめました → {rows[dest][2]} {label}面 {n}回")
    if cfg["supabase"]["key"].strip():
        print("クラウドにも反映しました" if sync_once(db, cfg)
              else "クラウドにはつながりませんでした。カウンターが動いていれば、あとで自動で反映されます")


def cmd_delete(cfg):
    db = DB(cfg["storage"]["db"])
    rows = db.rows("""
      SELECT r.id, r.artist, r.title, COUNT(p.id), MAX(p.started_at)
      FROM records r LEFT JOIN sides s ON s.record_id=r.id LEFT JOIN plays p ON p.side_id=s.id
      GROUP BY r.id ORDER BY r.title LIKE '未登録%' DESC, MAX(p.started_at) DESC""")
    if not rows:
        sys.exit("まだ記録がありません")
    name = lambda r: f"{r[1]} / {r[2]}" if r[1] else r[2]
    for i, r in enumerate(rows, 1):
        last = datetime.fromisoformat(r[4]).astimezone().strftime("%Y-%m-%d %H:%M") if r[4] else "-"
        print(f"{i:3d}: {name(r)}   {r[3]}回   最後: {last}")
    n = input("消す盤の番号（やめるなら Enter だけ）: ").strip()
    if not n.isdecimal() or not 1 <= int(n) <= len(rows):
        sys.exit("何も消していません")
    r = rows[int(n) - 1]
    print(f"「{name(r)}」と {r[3]}回分の記録を、Pi とクラウドの両方から消します。元に戻せません。")
    if input("消してよければ y、やめるなら Enter: ").strip().lower() != "y":
        sys.exit("何も消していません")
    db.delete_record(r[0])
    print("Pi から消しました")
    if cfg["supabase"]["key"].strip():
        print("クラウドからも消しました" if sync_once(db, cfg)
              else "クラウドにはつながりませんでした。カウンターが動いていれば、あとで自動で消えます")


def cmd_status(cfg):
    db = DB(cfg["storage"]["db"])
    rows = db.rows("""
      SELECT r.artist, r.title, s.label, COUNT(p.id), MAX(p.started_at)
      FROM sides s JOIN records r ON r.id=s.record_id LEFT JOIN plays p ON p.side_id=s.id
      GROUP BY s.id ORDER BY r.title, s.label""")
    if not rows:
        print("まだ記録がありません")
    for artist, title, label, n, last in rows:
        print(f"{n:4d}回  {label}面  {artist} / {title}   最後: {(last or '-')[:16]}")
    nfp = db.rows("SELECT COUNT(*) FROM fp")[0][0]
    size = os.path.getsize(cfg["storage"]["db"]) / 1e6
    print(f"\n指紋 {nfp} 個 / データベース {size:.1f} MB")


def main():
    global MB_CONTACT
    cfg = load_config()
    MB_CONTACT = cfg["musicbrainz"]["contact"].strip()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "level":
        cmd_level(cfg)
    elif cmd == "status":
        cmd_status(cfg)
    elif cmd == "recheck":
        db = DB(cfg["storage"]["db"])
        for rid, title, artist in db.rows("SELECT id, title, artist FROM records WHERE source='audd'"):
            t = db.rows("SELECT p.track FROM plays p JOIN sides s ON s.id=p.side_id "
                        "WHERE s.record_id=? AND p.track<>'' ORDER BY p.started_at DESC LIMIT 1", (rid,))
            if t:
                db.add_mb_pending(rid, t[0][0], artist, "")
        retry_musicbrainz(db)
        sync_once(db, cfg)
        print("調べ直しました（python3 counter.py status で確認できます）")
    elif cmd == "test-mb":
        os.environ["MB_DEBUG"] = "1"
        print(musicbrainz_lookup(sys.argv[2], sys.argv[3]) or "見つかりませんでした")
    elif cmd == "test-audd":
        cmd_test_audd(cfg)
    elif cmd == "cloud":
        cmd_cloud(cfg)
    elif cmd == "merge":
        cmd_merge(cfg)
    elif cmd == "delete":
        cmd_delete(cfg)
    elif cmd == "sync":
        db = DB(cfg["storage"]["db"])
        print("同期しました" if sync_once(db, cfg) else "同期できませんでした（config.ini の supabase を確認）")
    elif cmd == "run":
        Counter(cfg).run()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
