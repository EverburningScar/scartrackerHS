#!/usr/bin/env python3
"""
ScarTracker - a free Hearthstone deck tracker for Windows.

Needs only Python 3 (from python.org). No extra installs.

What it does:
  * Load your deck by pasting the deck code (Hearthstone: Copy Deck).
  * Shows the cards still left in your deck during a match.
  * Double-click a card to mark it as a KEY card (gold star). Key cards
    show your chance to draw them on the next draw.
  * Lists the cards your opponent has played.
  * Keeps a win/loss record for each deck.
  * BG Builds: average place / top-4 / 1st by main tribe and by minion,
    from your board at your last fight each game.
  * Battlegrounds: tracks your placement every game and shows average
    place, top-4 rate and 1st-place rate, overall and per hero
    (Solo and Duos kept separate). Duos games where your teammate left
    show as +/-0 and don't count against your stats. After each game a
    small box asks for your new rating (Hearthstone doesn't write rating
    to its logs), and the tracker works out your gains and losses.

It works by reading Hearthstone's own Power.log, the same way
Hearthstone Deck Tracker does. It never touches the game itself.
"""

import base64
import glob
import json
import os
import re
import threading
import time
import urllib.request

APP_NAME = "ScarTracker"
APP_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")
CARDS_PATH = os.path.join(APP_DIR, "cards.json")
CARDS_URL = "https://api.hearthstonejson.com/v1/latest/enUS/cards.json"
DEFAULT_HS_FOLDERS = [
    r"C:\Program Files (x86)\Hearthstone",
    r"C:\Program Files\Hearthstone",
    r"D:\Hearthstone",
    r"D:\Program Files (x86)\Hearthstone",
]
LOG_CONFIG_BLOCK = (
    "\n[Power]\nLogLevel=1\nFilePrinting=true\nConsolePrinting=false\n"
    "ScreenPrinting=false\nVerbose=true\n"
)


# ----------------------------------------------------------------------
# Card database (card names and mana costs from HearthstoneJSON)
# ----------------------------------------------------------------------
class CardDB:
    def __init__(self):
        self.by_dbf = {}
        self.by_id = {}
        self.ready = False
        self.error = ""

    def load(self):
        os.makedirs(APP_DIR, exist_ok=True)
        stale = (not os.path.exists(CARDS_PATH)
                 or time.time() - os.path.getmtime(CARDS_PATH) > 3 * 24 * 3600)
        if stale:
            try:
                req = urllib.request.Request(CARDS_URL, headers={"User-Agent": APP_NAME})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                with open(CARDS_PATH, "wb") as f:
                    f.write(data)
            except Exception as e:  # keep the old copy if the download fails
                self.error = "Could not download card list: %s" % e
        try:
            with open(CARDS_PATH, "r", encoding="utf-8") as f:
                cards = json.load(f)
        except Exception as e:
            self.error = "No card list yet (needs internet once): %s" % e
            return
        for c in cards:
            if "dbfId" in c:
                self.by_dbf[c["dbfId"]] = c
            if "id" in c:
                self.by_id[c["id"]] = c
        self.ready = True
        self.error = ""

    def name(self, card_id):
        c = self.by_id.get(card_id)
        return c.get("name", card_id) if c else (card_id or "Hidden card")

    def normal_id(self, card_id):
        """Golden Battlegrounds minions count as their normal version."""
        c = self.by_id.get(card_id)
        if c and c.get("battlegroundsNormalDbfId") in self.by_dbf:
            return self.by_dbf[c["battlegroundsNormalDbfId"]]["id"]
        return card_id

    def tribes(self, card_id):
        c = self.by_id.get(card_id) or {}
        races = c.get("races") or ([c["race"]] if c.get("race") else [])
        return [r for r in races if r not in ("INVALID", "BLANK")]

    def cost(self, card_id):
        c = self.by_id.get(card_id)
        return c.get("cost", 0) if c else 0


# ----------------------------------------------------------------------
# Deck codes
# ----------------------------------------------------------------------
def _varint(data, i):
    result = shift = 0
    while True:
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def decode_deck(text):
    """Accepts a bare deck code or the full text from Hearthstone's Copy Deck.
    Returns (deck_name, code, {dbfId: count})."""
    name, code = "", ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("###"):
            name = line.lstrip("#").strip()
        elif line and not line.startswith("#") and not code:
            code = line
    if not code:
        raise ValueError("No deck code found")
    data = base64.b64decode(code + "=" * (-len(code) % 4))
    if not data or data[0] != 0:
        raise ValueError("That doesn't look like a Hearthstone deck code")
    i = 1
    _, i = _varint(data, i)          # version
    _, i = _varint(data, i)          # format
    n, i = _varint(data, i)          # heroes
    for _ in range(n):
        _, i = _varint(data, i)
    cards = {}
    for copies in (1, 2):
        n, i = _varint(data, i)
        for _ in range(n):
            dbf, i = _varint(data, i)
            cards[dbf] = copies
    if i < len(data):
        n, i = _varint(data, i)
        for _ in range(n):
            dbf, i = _varint(data, i)
            cnt, i = _varint(data, i)
            cards[dbf] = cnt
    # Anything after this (sideboards) is ignored.
    return name, code, cards


# ----------------------------------------------------------------------
# Power.log parser
# ----------------------------------------------------------------------
P_POWER = "GameState.DebugPrintPower() - "
P_GAME = "GameState.DebugPrintGame() - "
RE_FULL = re.compile(r"FULL_ENTITY - (?:Creating ID=(\d+)|Updating (\[.*\])) CardID=(\S*)")
RE_SHOW = re.compile(r"SHOW_ENTITY - Updating Entity=(.+) CardID=(\S+)")
RE_HIDE = re.compile(r"HIDE_ENTITY - Entity=(.+?) tag=(\w+) value=(\S+)")
RE_TAGCH = re.compile(r"TAG_CHANGE Entity=(.+?) tag=(\w+) value=(\S+)")
RE_TAG = re.compile(r"^tag=(\w+) value=(\S+)")
RE_ID = re.compile(r"\bid=(\d+)")
RE_PLAYER = re.compile(r"\bplayer=(\d+)")
RE_CARDID = re.compile(r"\bcardId=([^\s\]]+)")
RE_ZONE = re.compile(r"\bzone=(\w+)")
RE_NAME = re.compile(r"PlayerID=(\d+), PlayerName=(.+)$")
RE_GTYPE = re.compile(r"GameType=(\w+)")
RE_PLAYERLINE = re.compile(r"^Player EntityID=(\d+) PlayerID=(\d+) GameAccountId=\[hi=(\d+) lo=(\d+)\]")
RE_SKIN = re.compile(r"_SKIN_.*$")


def base_hero(card_id):
    """Battlegrounds hero skins share stats with the base hero."""
    return RE_SKIN.sub("", card_id or "")


class Game:
    def __init__(self):
        self.reset()
        self.active = False

    def reset(self):
        self.ent = {}
        self.me = None
        self.drawn = {}         # card id -> copies that left my deck
        self.opp_played = []    # card ids, oldest first
        self.names = {}         # player id -> battletag
        self.result = None      # "WON" / "LOST" / "TIED"
        self.cur = None
        self.active = True
        self.game_type = ""     # e.g. GT_RANKED, GT_BATTLEGROUNDS, GT_BATTLEGROUNDS_DUO
        self.players = {}       # player id -> {"eid": entity id, "human": bool}
        self.player_eid = {}    # player entity id -> player id
        self.hero_of = {}       # player id -> hero entity id
        self.bg_result = None   # (hero card id, placement, teammate_left) when a BG game ends
        self.abandoned = False  # Duos: your teammate left this game
        self.last_board = []    # BG: your minions (card ids, left to right) at the last combat

    # -- Battlegrounds ------------------------------------------------
    def is_bg(self):
        return self.game_type.startswith("GT_BATTLEGROUNDS")

    def is_duo(self):
        return "DUO" in self.game_type

    def bg_me(self):
        """In Battlegrounds the only human player slot is you (Bob has no account)."""
        humans = [pid for pid, p in self.players.items() if p["human"]]
        return humans[0] if len(humans) == 1 else self.me

    def my_board(self):
        me = self.bg_me()
        mins = [e for e in self.ent.values()
                if e.get("type") == "MINION" and e["zone"] == "PLAY" and e["ctrl"] == me and e["card"]]
        mins.sort(key=lambda e: e.get("pos", 0))
        return [e["card"] for e in mins]

    def bg_hero(self):
        """(hero card id, current placement) for you, or (None, None)."""
        me = self.bg_me()
        heid = self.hero_of.get(me)
        if heid is None:
            return None, None
        e = self._e(heid)
        return e["card"] or None, e.get("place")

    # -- helpers ------------------------------------------------------
    def _e(self, eid):
        e = self.ent.get(eid)
        if e is None:
            e = {"card": "", "zone": None, "ctrl": None, "counted": False, "left": False}
            self.ent[eid] = e
        return e

    def _bracket(self, text):
        """Read id / player / cardId / zone out of an entity description."""
        m = RE_ID.search(text)
        if not m:
            return None
        eid = int(m.group(1))
        e = self._e(eid)
        p = RE_PLAYER.search(text)
        if p:
            e["ctrl"] = int(p.group(1))
        c = RE_CARDID.search(text)
        if c and not e["card"]:
            self._set_card(eid, c.group(1))
        z = RE_ZONE.search(text)
        if z and e["zone"] is None:
            e["zone"] = z.group(1)
        return eid

    def _set_card(self, eid, card):
        e = self._e(eid)
        if not card or e["card"] == card:
            return
        had = e["card"]
        e["card"] = card
        # Card became known after it already left my deck.
        if not had and e["left"] and not e["counted"] and self.me is not None and e["ctrl"] == self.me:
            e["counted"] = True
            self.drawn[card] = self.drawn.get(card, 0) + 1

    def _set_zone(self, eid, new):
        e = self._e(eid)
        old = e["zone"]
        e["zone"] = new
        if old == new or old is None:
            return
        card = e["card"]
        # My draws are revealed to me; the opponent's are not. The first
        # revealed DECK -> HAND move tells us which player we are.
        if self.me is None and old == "DECK" and new == "HAND" and card and e["ctrl"]:
            self.me = e["ctrl"]
        if self.me is None or e["ctrl"] is None:
            return
        if e["ctrl"] == self.me:
            if old == "DECK" and new != "DECK":
                e["left"] = True
                if card and not e["counted"]:
                    e["counted"] = True
                    self.drawn[card] = self.drawn.get(card, 0) + 1
            elif new == "DECK":
                e["left"] = False
                if e["counted"]:
                    e["counted"] = False
                    self.drawn[card] = max(0, self.drawn.get(card, 0) - 1)
        else:
            if old == "HAND" and new in ("PLAY", "SECRET", "GRAVEYARD"):
                self.opp_played.append(card)

    def _tag(self, eid, tag, value):
        if tag == "ZONE":
            self._set_zone(eid, value)
        elif tag == "CONTROLLER":
            try:
                self._e(eid)["ctrl"] = int(value)
            except ValueError:
                pass
        elif tag == "CARDTYPE":
            self._e(eid)["type"] = value
        elif tag == "ZONE_POSITION":
            try:
                self._e(eid)["pos"] = int(value)
            except ValueError:
                pass
        elif tag == "HERO_ENTITY" and eid in self.player_eid:
            try:
                self.hero_of[self.player_eid[eid]] = int(value)
            except ValueError:
                pass
        elif tag == "PLAYER_ABANDONED_BY_TEAMMATE" and eid in self.player_eid:
            if value not in ("0", "") and self.player_eid[eid] == self.bg_me():
                self.abandoned = True
        elif tag == "PLAYER_LEADERBOARD_PLACE":
            try:
                self._e(eid)["place"] = int(value)
            except ValueError:
                pass

    # -- public -------------------------------------------------------
    def deck_size(self):
        if self.me is None:
            return None
        return sum(1 for e in self.ent.values() if e["ctrl"] == self.me and e["zone"] == "DECK")

    def feed(self, line):
        """Feed one log line. Returns 'end' when a game finishes."""
        i = line.find(P_POWER)
        if i < 0:
            j = line.find(P_GAME)
            if j >= 0:
                rest = line[j + len(P_GAME):].strip()
                m = RE_NAME.search(rest)
                if m:
                    self.names[int(m.group(1))] = m.group(2).strip()
                m = RE_GTYPE.search(rest)
                if m:
                    self.game_type = m.group(1)
            return None
        s = line[i + len(P_POWER):].strip()

        if s == "CREATE_GAME":
            self.reset()
            return None

        m = RE_TAG.match(s)
        if m:
            if self.cur is not None:
                self._tag(self.cur, m.group(1), m.group(2))
            return None
        self.cur = None

        m = RE_PLAYERLINE.match(s)
        if m:
            eid, pid = int(m.group(1)), int(m.group(2))
            human = not (m.group(3) == "0" and m.group(4) == "0")
            self.players[pid] = {"eid": eid, "human": human}
            self.player_eid[eid] = pid
            self.cur = eid
            return None

        m = RE_FULL.search(s)
        if m:
            if m.group(1):
                eid = int(m.group(1))
            else:
                eid = self._bracket(m.group(2))
            if eid is not None:
                self._set_card(eid, m.group(3))
                self.cur = eid
            return None

        m = RE_SHOW.search(s)
        if m:
            eid = self._bracket(m.group(1))
            if eid is not None:
                self._set_card(eid, m.group(2))
                self.cur = eid
            return None

        m = RE_HIDE.search(s)
        if m:
            eid = self._bracket(m.group(1))
            if eid is not None:
                self._tag(eid, m.group(2), m.group(3))
            return None

        m = RE_TAGCH.search(s)
        if m:
            ent, tag, value = m.groups()
            if ent.startswith("["):
                eid = self._bracket(ent)
                if eid is not None:
                    self._tag(eid, tag, value)
            elif ent.isdigit():
                self._tag(int(ent), tag, value)
            elif ent == "GameEntity":
                # BOARD_VISUAL_STATE 2 = combat starting: save the board you're fighting with.
                if tag == "BOARD_VISUAL_STATE" and value == "2" and self.is_bg():
                    board = self.my_board()
                    if board:
                        self.last_board = board
                if tag == "STATE" and value == "COMPLETE" and self.active:
                    self.active = False
                    if self.is_bg():
                        hero, place = self.bg_hero()
                        if hero and place:
                            self.bg_result = (hero, place, self.abandoned, list(self.last_board))
                    return "end"
            else:
                pid = next((k for k, v in self.names.items() if v == ent), None)
                if pid is not None and pid in self.players:
                    self._tag(self.players[pid]["eid"], tag, value)
                me = self.bg_me() if self.is_bg() else self.me
                if tag == "PLAYSTATE" and value in ("WON", "LOST", "TIED") \
                        and self.result is None and pid is not None and me is not None:
                    if pid == me:
                        self.result = value
                    else:
                        self.result = {"WON": "LOST", "LOST": "WON"}.get(value, value)
        return None


# ----------------------------------------------------------------------
# Log file finding / tailing
# ----------------------------------------------------------------------
def find_hs_folder():
    for f in DEFAULT_HS_FOLDERS:
        if os.path.isdir(os.path.join(f, "Logs")) or os.path.exists(os.path.join(f, "Hearthstone.exe")):
            return f
    return ""


def find_power_log(folder):
    if not folder:
        return None
    logs = os.path.join(folder, "Logs")
    cands = glob.glob(os.path.join(logs, "Hearthstone_*", "Power.log"))
    flat = os.path.join(logs, "Power.log")
    if os.path.exists(flat):
        cands.append(flat)
    if not cands:
        return None
    return max(cands, key=os.path.getmtime)


def ensure_log_config():
    """Turn on Hearthstone's Power log. Returns True if we had to add it."""
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Blizzard", "Hearthstone")
    if not os.environ.get("LOCALAPPDATA"):
        return False
    path = os.path.join(base, "log.config")
    text = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    if "[Power]" in text:
        return False
    os.makedirs(base, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(LOG_CONFIG_BLOCK)
    return True


def ensure_client_config(folder):
    """Remove Hearthstone's 10 MB log cap (it stops logging mid-game otherwise).
    Returns "ok" (already set), "added", "denied" (needs admin) or "skip"."""
    if not folder or not os.path.isdir(folder):
        return "skip"
    path = os.path.join(folder, "client.config")
    text = ""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return "denied"
    if re.search(r"FileSizeLimit\.Int\s*=\s*-1", text):
        return "ok"
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("FileSizeLimit")]
    stripped = [ln.strip() for ln in lines]
    if "[Log]" in stripped:
        lines.insert(stripped.index("[Log]") + 1, "FileSizeLimit.Int=-1")
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["[Log]", "FileSizeLimit.Int=-1"]
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        return "denied"
    return "added"


def fix_config_as_admin(folder):
    """Re-launch ourselves with admin rights just to write client.config."""
    import sys
    try:
        import ctypes
    except ImportError:
        return False
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, '--fix-config "%s"' % folder
    else:
        exe, params = sys.executable, '"%s" --fix-config "%s"' % (os.path.abspath(__file__), folder)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0)
    except Exception:
        return False
    return rc > 32


class LogTail:
    def __init__(self):
        self.path = None
        self.pos = 0
        self.buf = ""

    def read(self, folder):
        """Returns (new_file: bool, lines: list)."""
        path = find_power_log(folder)
        if not path:
            return False, []
        new_file = False
        if path != self.path:
            self.path, self.pos, self.buf, new_file = path, 0, "", True
        try:
            size = os.path.getsize(path)
            if size < self.pos:
                # Hearthstone trims Power.log at 10 MB mid-game. Keep the game we're
                # tracking and just start reading the file from the top again.
                self.pos, self.buf = 0, ""
            if size == self.pos:
                return new_file, []
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except OSError:
            return new_file, []
        data = self.buf + data
        lines = data.split("\n")
        self.buf = lines.pop()
        return new_file, lines


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
def load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(s):
    os.makedirs(APP_DIR, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def bg_summary(games):
    """games: list of {"hero", "place"}. Returns overall + per-hero stats.
    Games where your Duos teammate left don't count."""
    games = [g for g in games if not g.get("left")]
    def stats(gs):
        n = len(gs)
        if not n:
            return {"n": 0, "avg": 0.0, "top4": 0.0, "first": 0.0}
        places = [g["place"] for g in gs]
        return {
            "n": n,
            "avg": sum(places) / n,
            "top4": 100.0 * sum(1 for p in places if p <= 4) / n,
            "first": 100.0 * sum(1 for p in places if p == 1) / n,
        }
    heroes = {}
    for g in games:
        heroes.setdefault(base_hero(g["hero"]), []).append(g)
    per_hero = sorted(((h, stats(gs)) for h, gs in heroes.items()),
                      key=lambda x: (-x[1]["n"], x[1]["avg"]))
    return stats(games), stats(games[-10:]), per_hero


def bg_build_stats(games, db):
    """Stats by main tribe and by minion, from your board at the last combat."""
    def stats(places):
        n = len(places)
        return {"n": n, "avg": sum(places) / n,
                "top4": 100.0 * sum(1 for p in places if p <= 4) / n,
                "first": 100.0 * sum(1 for p in places if p == 1) / n}
    by_tribe, by_minion = {}, {}
    for g in games:
        if g.get("left") or not g.get("board"):
            continue
        board = [db.normal_id(c) for c in g["board"]]
        counts = {}
        for c in board:
            for t in db.tribes(c):
                if t != "ALL":
                    counts[t] = counts.get(t, 0) + 1
        main = max(counts, key=counts.get) if counts else None
        tribe = main.title() if main and counts[main] >= 3 else "Mixed"
        by_tribe.setdefault(tribe, []).append(g["place"])
        for c in set(board):
            by_minion.setdefault(c, []).append(g["place"])
    order = lambda kv: (-kv[1]["n"], kv[1]["avg"])
    tribes = sorted(((k, stats(v)) for k, v in by_tribe.items()), key=order)
    minions = sorted(((k, stats(v)) for k, v in by_minion.items()), key=order)
    return tribes, minions


# ----------------------------------------------------------------------
# Window
# ----------------------------------------------------------------------
BG, FG, DIM, GOLD, RED, PANEL = "#16131a", "#e8e2d8", "#5d5866", "#f2b84b", "#c94a4a", "#221d28"


def run_app():
    import tkinter as tk
    from tkinter import filedialog, messagebox

    db = CardDB()
    game = Game()
    game.active = False
    tail = LogTail()
    st = load_settings()
    st.setdefault("key_cards", [])
    st.setdefault("records", {})
    st.setdefault("bg_games", [])
    st.setdefault("bg_mode", "solo")
    st.setdefault("bg_rating", {})
    if not st.get("hs_folder"):
        st["hs_folder"] = find_hs_folder()

    deck = {"name": st.get("deck_name", ""), "code": st.get("deck_code", ""), "cards": {}}
    if deck["code"]:
        try:
            _, _, deck["cards"] = decode_deck(deck["code"])
        except Exception:
            deck["code"] = ""

    view = {"tab": st.get("tab", "deck")}

    root = tk.Tk()
    root.title(APP_NAME)
    root.configure(bg=BG)
    root.geometry("320x740+20+80")
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.94)
    except tk.TclError:
        pass

    font = ("Consolas", 10)
    tabs = tk.Frame(root, bg=BG)
    tabs.pack(fill="x", padx=6, pady=(6, 0))
    title = tk.Label(root, text=APP_NAME, bg=BG, fg=GOLD, font=("Segoe UI", 12, "bold"))
    title.pack(fill="x", pady=(4, 0))
    status = tk.Label(root, text="", bg=BG, fg=FG, font=("Segoe UI", 9), wraplength=300)
    status.pack(fill="x")

    btns = tk.Frame(root, bg=BG)
    btns.pack(fill="x", padx=6, pady=4)

    top_label = tk.Label(root, text="", bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w")
    top_label.pack(fill="x", padx=6)
    main_list = tk.Listbox(root, bg=PANEL, fg=FG, font=font, borderwidth=0, highlightthickness=0,
                           selectbackground=PANEL, selectforeground=FG, activestyle="none", height=22)
    main_list.pack(fill="both", expand=True, padx=6)

    bottom_label = tk.Label(root, text="", bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w")
    bottom_label.pack(fill="x", padx=6, pady=(6, 0))
    side_list = tk.Listbox(root, bg=PANEL, fg=FG, font=font, borderwidth=0, highlightthickness=0,
                           selectbackground=PANEL, activestyle="none", height=9)
    side_list.pack(fill="x", padx=6, pady=(0, 6))

    row_ids = []

    def record_text():
        w, l = st["records"].get(deck["code"], [0, 0]) if deck["code"] else (0, 0)
        return "Record %d-%d" % (w, l)

    def hero_name(cid):
        return db.name(base_hero(cid)) if cid else "?"

    # ---------------- deck tab ----------------
    def refresh_deck():
        top_label.config(text="YOUR DECK   (double-click = key card \u2605)")
        bottom_label.config(text="OPPONENT PLAYED (newest first)")
        size = game.deck_size() if (game.active or game.me) and not game.is_bg() else None
        if not db.ready:
            status.config(text=db.error or "Loading card list...")
        elif not deck["cards"]:
            status.config(text="Click Load Deck and paste your deck code")
        else:
            state = "In game" if game.active and not game.is_bg() else "Waiting for a game"
            left = "  |  In deck: %d" % size if size is not None else ""
            status.config(text="%s%s  |  %s" % (state, left, record_text()))
        title.config(text=deck["name"] or APP_NAME)

        rows = []
        for dbf, total in deck["cards"].items():
            c = db.by_dbf.get(dbf)
            cid = c["id"] if c else str(dbf)
            name = c.get("name", cid) if c else "Card %d" % dbf
            cost = c.get("cost", 0) if c else 0
            rem = max(0, total - game.drawn.get(cid, 0))
            rows.append((cost, name, cid, rem, total))
        rows.sort()
        for cost, name, cid, rem, total in rows:
            key = cid in st["key_cards"]
            star = "\u2605" if key else " "
            pct = ""
            if key and rem and size:
                pct = "%3d%%" % round(100.0 * rem / size)
            main_list.insert("end", "%s%2d %-18s %d/%d %s" % (star, cost, name[:18], rem, total, pct))
            row_ids.append(cid)
            main_list.itemconfig("end", fg=DIM if rem == 0 else (GOLD if key else FG))

        for cid in reversed(game.opp_played[-40:]):
            nm = db.name(cid) if cid else "Secret / hidden"
            side_list.insert("end", " %2s %s" % (db.cost(cid) if cid else "?", nm[:28]))

    # ---------------- battlegrounds tab ----------------
    def refresh_bg():
        mode = st["bg_mode"]
        games = [g for g in st["bg_games"] if g.get("mode", "solo") == mode]
        overall, last10, per_hero = bg_summary(games)
        title.config(text="Battlegrounds - %s" % ("Duos" if mode == "duo" else "Solo"))

        rating = st["bg_rating"].get(mode)
        today = time.strftime("%Y-%m-%d")
        net = sum(g.get("delta", 0) or 0 for g in games
                  if time.strftime("%Y-%m-%d", time.localtime(g.get("t", 0))) == today)
        rtext = "Rating %s  (%+d today)" % ("{:,}".format(rating), net) if rating else "Rating: not set"
        if game.active and game.is_bg():
            hero, place = game.bg_hero()
            live = "In game: %s%s%s" % (hero_name(hero) if hero else "picking hero",
                                        "  |  Place %d" % place if place else "",
                                        "  |  Teammate left (±0)" if game.abandoned else "")
        else:
            live = "Waiting for a Battlegrounds game"
        status.config(text="%s\n%s" % (rtext, live))

        top_label.config(text="HERO            GAMES  AVG   TOP4   1ST")
        if overall["n"]:
            for label, s in (("ALL GAMES", overall), ("LAST 10", last10)):
                main_list.insert("end", "%-15s %4d  %4.2f %4d%% %4d%%" % (
                    label, s["n"], s["avg"], round(s["top4"]), round(s["first"])))
                main_list.itemconfig("end", fg=GOLD)
            main_list.insert("end", "")
        else:
            main_list.insert("end", " No %s games tracked yet." % ("Duos" if mode == "duo" else "Solo"))
            main_list.insert("end", " Play one with the tracker open.")
        for h, s in per_hero:
            main_list.insert("end", "%-15s %4d  %4.2f %4d%% %4d%%" % (
                hero_name(h)[:15], s["n"], s["avg"], round(s["top4"]), round(s["first"])))
            main_list.itemconfig("end", fg=FG if s["avg"] <= 4.5 else RED)

        bottom_label.config(text="RECENT GAMES (newest first)")
        for g in reversed(games[-30:]):
            when = time.strftime("%m/%d", time.localtime(g.get("t", 0)))
            if g.get("left"):
                change = "±0 left"
            elif g.get("delta") is not None:
                change = "%+d" % g["delta"]
            else:
                change = ""
            side_list.insert("end", " #%d %-15s %-7s %s" % (g["place"], hero_name(g["hero"])[:15], change, when))
            if g.get("left"):
                color = DIM
            else:
                color = GOLD if g["place"] == 1 else (FG if g["place"] <= 4 else RED)
            side_list.itemconfig("end", fg=color)

    def refresh_builds():
        mode = st["bg_mode"]
        games = [g for g in st["bg_games"] if g.get("mode", "solo") == mode]
        tribes, minions = bg_build_stats(games, db)
        title.config(text="BG Builds - %s" % ("Duos" if mode == "duo" else "Solo"))
        status.config(text="From your board at your last fight each game.\n"
                           "Gets useful after 30-50 games.")
        top_label.config(text="                GAMES  AVG   TOP4   1ST")
        if not tribes:
            main_list.insert("end", " No boards recorded yet.")
            main_list.insert("end", " Play a Battlegrounds game with")
            main_list.insert("end", " the tracker open.")
        else:
            main_list.insert("end", "BY TRIBE")
            main_list.itemconfig("end", fg=GOLD)
            for t, s in tribes:
                main_list.insert("end", "%-15s %4d  %4.2f %4d%% %4d%%" % (
                    t[:15], s["n"], s["avg"], round(s["top4"]), round(s["first"])))
                main_list.itemconfig("end", fg=FG if s["avg"] <= 4.5 else RED)
            main_list.insert("end", "")
            main_list.insert("end", "BY MINION")
            main_list.itemconfig("end", fg=GOLD)
            for c, s in minions[:60]:
                main_list.insert("end", "%-15s %4d  %4.2f %4d%% %4d%%" % (
                    db.name(c)[:15], s["n"], s["avg"], round(s["top4"]), round(s["first"])))
                main_list.itemconfig("end", fg=FG if s["avg"] <= 4.5 else RED)
        last = next((g for g in reversed(games) if g.get("board")), None)
        bottom_label.config(text="LAST BOARD" + (" (#%d, %s)" % (last["place"], hero_name(last["hero"]))
                                                 if last else ""))
        for c in (last or {}).get("board", []):
            side_list.insert("end", " %s" % db.name(c)[:32])

    def refresh():
        main_list.delete(0, "end")
        side_list.delete(0, "end")
        row_ids.clear()
        for name, b in tab_buttons.items():
            b.config(bg=GOLD if name == view["tab"] else PANEL, fg=BG if name == view["tab"] else FG)
        if view["tab"] == "bg":
            refresh_bg()
        elif view["tab"] == "builds":
            refresh_builds()
        else:
            refresh_deck()
        if view["tab"] in ("bg", "builds"):
            act1.config(text="Set Rating", command=lambda: ask_rating(None))
            act2.config(text="Remove Last", command=remove_last)
        else:
            act1.config(text="Load Deck", command=load_deck)
            act2.config(text="Reset W/L", command=reset_record)
        mode_btn.config(text="Show %s" % ("Solo" if st["bg_mode"] == "duo" else "Duos"),
                        state="normal" if view["tab"] in ("bg", "builds") else "disabled")

    def toggle_key(_evt=None):
        if view["tab"] != "deck":
            return
        sel = main_list.curselection()
        if not sel or sel[0] >= len(row_ids):
            return
        cid = row_ids[sel[0]]
        if cid in st["key_cards"]:
            st["key_cards"].remove(cid)
        else:
            st["key_cards"].append(cid)
        save_settings(st)
        refresh()

    main_list.bind("<Double-Button-1>", toggle_key)

    def set_tab(t):
        view["tab"] = t
        st["tab"] = t
        save_settings(st)
        refresh()

    tab_buttons = {}
    for key, text in (("deck", "Deck"), ("bg", "Battlegrounds"), ("builds", "BG Builds")):
        b = tk.Button(tabs, text=text, command=lambda k=key: set_tab(k), relief="flat",
                      font=("Segoe UI", 9, "bold"))
        b.pack(side="left", expand=True, fill="x", padx=2)
        tab_buttons[key] = b

    def load_deck():
        win = tk.Toplevel(root)
        win.title("Load deck")
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        tk.Label(win, text="In Hearthstone: open your deck > Copy Deck.\nPaste it here:",
                 bg=BG, fg=FG, justify="left").pack(padx=10, pady=(10, 4), anchor="w")
        box = tk.Text(win, width=46, height=10, bg=PANEL, fg=FG, insertbackground=FG)
        box.pack(padx=10)
        try:
            box.insert("1.0", root.clipboard_get())
        except tk.TclError:
            pass

        def ok():
            try:
                name, code, cards = decode_deck(box.get("1.0", "end"))
            except Exception as e:
                messagebox.showerror(APP_NAME, "Couldn't read that deck code.\n\n%s" % e, parent=win)
                return
            deck.update(name=name, code=code, cards=cards)
            st["deck_name"], st["deck_code"] = name, code
            save_settings(st)
            win.destroy()
            refresh()

        tk.Button(win, text="Load", command=ok, bg=GOLD, fg=BG, relief="flat",
                  width=12).pack(pady=10)

    def check_log_limit():
        res = ensure_client_config(st.get("hs_folder"))
        if res == "added":
            messagebox.showinfo(APP_NAME, "Turned off Hearthstone's 10 MB log limit, so long games "
                                "don't get cut off.\n\nRestart Hearthstone once for it to work.")
        elif res == "denied":
            if messagebox.askyesno(APP_NAME, "Hearthstone stops writing its game log after 10 MB, which "
                                   "cuts off long games.\n\nFixing it needs permission to change one "
                                   "setting in the Hearthstone folder. Windows will ask you.\n\nFix it now?"):
                if fix_config_as_admin(st.get("hs_folder")):
                    messagebox.showinfo(APP_NAME, "Done. Restart Hearthstone once for it to work.")
                else:
                    messagebox.showwarning(APP_NAME, "Couldn't change it. Right-click ScarTracker and "
                                           "pick 'Run as administrator' once to fix it.")

    def pick_folder():
        f = filedialog.askdirectory(title="Pick your Hearthstone install folder",
                                    initialdir=st.get("hs_folder") or "C:\\")
        if f:
            st["hs_folder"] = os.path.normpath(f)
            save_settings(st)
            tail.path = None
            check_log_limit()

    def reset_record():
        if deck["code"] and messagebox.askyesno(APP_NAME, "Reset the win/loss record for this deck?"):
            st["records"][deck["code"]] = [0, 0]
            save_settings(st)
            refresh()

    def toggle_mode():
        st["bg_mode"] = "duo" if st["bg_mode"] == "solo" else "solo"
        save_settings(st)
        refresh()

    def remove_last():
        mode = st["bg_mode"]
        idx = [i for i, g in enumerate(st["bg_games"]) if g.get("mode", "solo") == mode]
        if not idx:
            return
        g = st["bg_games"][idx[-1]]
        if messagebox.askyesno(APP_NAME, "Remove your last %s game?\n\n#%d  %s" % (
                "Duos" if mode == "duo" else "Solo", g["place"], hero_name(g["hero"]))):
            st["bg_games"].pop(idx[-1])
            if g.get("delta") and st["bg_rating"].get(mode) is not None:
                st["bg_rating"][mode] -= g["delta"]
            save_settings(st)
            refresh()

    def ask_rating(entry):
        """Pop up a small box for your new rating. entry = the game just played (or None)."""
        mode = st["bg_mode"] if entry is None else entry["mode"]
        prev = st["bg_rating"].get(mode)
        win = tk.Toplevel(root)
        win.title("Rating")
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        msg = "New %s rating?" % ("Duos" if mode == "duo" else "Solo")
        if entry is not None:
            msg = "#%d with %s\n%s" % (entry["place"], hero_name(entry["hero"]), msg)
        tk.Label(win, text=msg, bg=BG, fg=FG, justify="left").pack(padx=12, pady=(10, 4), anchor="w")
        box = tk.Entry(win, width=12, bg=PANEL, fg=FG, insertbackground=FG, font=("Segoe UI", 12))
        box.pack(padx=12)
        if prev is not None:
            box.insert(0, str(prev))
            box.select_range(0, "end")
        box.focus_force()

        def save(_e=None):
            txt = box.get().replace(",", "").strip()
            if not txt.isdigit():
                win.destroy()
                return
            new = int(txt)
            if entry is not None and prev is not None:
                entry["delta"] = new - prev
            if entry is not None:
                entry["rating"] = new
            st["bg_rating"][mode] = new
            save_settings(st)
            win.destroy()
            refresh()

        box.bind("<Return>", save)
        win.bind("<Escape>", lambda _e: win.destroy())
        row = tk.Frame(win, bg=BG)
        row.pack(pady=10)
        tk.Button(row, text="Save", command=save, bg=GOLD, fg=BG, relief="flat", width=8).pack(side="left", padx=4)
        tk.Button(row, text="Skip", command=win.destroy, bg=PANEL, fg=FG, relief="flat", width=8).pack(side="left", padx=4)

    act1 = tk.Button(btns, text="Load Deck", command=load_deck, bg=PANEL, fg=FG, relief="flat",
                     activebackground=DIM)
    act1.pack(side="left", expand=True, fill="x", padx=2)
    act2 = tk.Button(btns, text="Reset W/L", command=reset_record, bg=PANEL, fg=FG, relief="flat",
                     activebackground=DIM)
    act2.pack(side="left", expand=True, fill="x", padx=2)
    mode_btn = tk.Button(btns, text="Show Duos", command=toggle_mode, bg=PANEL, fg=FG, relief="flat",
                         activebackground=DIM, disabledforeground=DIM)
    mode_btn.pack(side="left", expand=True, fill="x", padx=2)
    tk.Button(btns, text="HS Folder", command=pick_folder, bg=PANEL, fg=FG, relief="flat",
              activebackground=DIM).pack(side="left", expand=True, fill="x", padx=2)

    def on_game_end():
        if game.is_bg():
            if game.bg_result:
                hero, place, left, board = game.bg_result
                entry = {"t": int(time.time()), "hero": hero, "place": place,
                         "mode": "duo" if game.is_duo() else "solo", "board": board}
                if left:
                    entry["left"] = True
                    entry["delta"] = 0      # teammate left: no rating gained or lost
                st["bg_games"].append(entry)
                save_settings(st)
                if not left:
                    root.after(1500, lambda: ask_rating(entry))
        elif game.result and deck["code"]:
            rec = st["records"].setdefault(deck["code"], [0, 0])
            if game.result == "WON":
                rec[0] += 1
            elif game.result == "LOST":
                rec[1] += 1
            save_settings(st)

    last_kind = {"bg": None}

    def poll():
        try:
            new_file, lines = tail.read(st.get("hs_folder"))
            if new_file:
                game.reset()
                game.active = False
            changed = new_file
            for ln in lines:
                if game.feed(ln) == "end":
                    on_game_end()
                changed = True
            # Jump to the right tab when a game starts.
            if game.active and game.game_type and last_kind["bg"] != game.is_bg():
                last_kind["bg"] = game.is_bg()
                view["tab"] = "bg" if game.is_bg() else "deck"
                if game.is_bg():
                    st["bg_mode"] = "duo" if game.is_duo() else "solo"
                changed = True
            if not game.active:
                last_kind["bg"] = None
            if changed:
                refresh()
        finally:
            root.after(500, poll)

    def load_db():
        db.load()
        root.after(0, refresh)

    threading.Thread(target=load_db, daemon=True).start()

    if ensure_log_config():
        messagebox.showinfo(APP_NAME, "Game logging is now turned on.\n\n"
                            "If Hearthstone is open, restart it once so the tracker can see your games.")
    if not st.get("hs_folder"):
        messagebox.showinfo(APP_NAME, "I couldn't find Hearthstone. Click OK, then pick the folder "
                            "Hearthstone is installed in.")
        pick_folder()
    check_log_limit()

    # Catch up on the current log without counting old games again.
    _, old = tail.read(st.get("hs_folder"))
    for ln in old:
        game.feed(ln)

    refresh()
    root.after(500, poll)
    root.mainloop()


if __name__ == "__main__":
    import sys
    if "--fix-config" in sys.argv:
        i = sys.argv.index("--fix-config")
        ensure_client_config(sys.argv[i + 1] if i + 1 < len(sys.argv) else find_hs_folder())
    else:
        run_app()
