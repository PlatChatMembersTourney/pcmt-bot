import asyncio
import json
import os
import re
from collections import defaultdict

import discord
from dotenv import load_dotenv

from data_helpers import (
    list_regions, list_seasons, load_teams, load_matches,
    match_file_path, matches_dir, load_puuid_map, save_puuid_map,
)
from build import build_and_sync
from stitch import accumulate

load_dotenv()

HENRIK_API_BASE = "https://api.henrikdev.xyz/valorant/v2/match"


def get_api_key():
    return os.getenv("HENRIK_API_KEY")


def normalize(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


MAPS = [
    "Abyss", "Ascent", "Bind", "Breeze", "Corrode", "Fracture", "Haven",
    "Icebox", "Lotus", "Pearl", "Split", "Summit", "Sunset",
]

# Each step is (action, slot). slot resolves to team1 / team2 / decider.
VETO_TEMPLATES = {
    "BO1": [("bans", "t1"), ("bans", "t2"), ("bans", "t1"), ("bans", "t2"),
            ("bans", "t1"), ("bans", "t2"), ("remains", "decider")],
    "BO3": [("bans", "t1"), ("bans", "t2"), ("picks", "t1"), ("picks", "t2"),
            ("bans", "t1"), ("bans", "t2"), ("remains", "decider")],
    "BO5": [("bans", "t1"), ("bans", "t2"), ("picks", "t1"), ("picks", "t2"),
            ("picks", "t1"), ("picks", "t2"), ("remains", "decider")],
}


def veto_template(best_of):
    return VETO_TEMPLATES.get(f"BO{best_of}", VETO_TEMPLATES["BO3"])


def step_label(action, slot, first, second):
    if slot == "decider":
        return "Decider (map remains)"
    team = first if slot == "t1" else second
    return f"{team} {action}"


def build_veto_string(template, picks, first, second):
    parts = []
    for (action, slot), mp in zip(template, picks):
        if slot == "decider" or action == "remains":
            parts.append(f"{mp} remains")
        else:
            team = first if slot == "t1" else second
            parts.append(f"{team} {action} {mp}")
    return ", ".join(parts)


# API fetch + parse
def extract_match_id(url):
    m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", url, re.I)
    return m.group(0) if m else None


def fetch_match(match_id, api_key):
    import requests
    resp = requests.get(
        f"{HENRIK_API_BASE}/{match_id}",
        headers={"Authorization": api_key},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != 200:
        raise ValueError(f"API status {data.get('status')}: {data.get('errors', '')}")
    return data["data"]


def compute_fk_fd(rounds_data):
    fk, fd = defaultdict(int), defaultdict(int)
    for rnd in rounds_data:
        best_time = float("inf")
        killer = victim = None
        for ps in rnd.get("player_stats", []):
            for ke in ps.get("kill_events", []):
                t = ke.get("kill_time_in_round", float("inf"))
                if t < best_time:
                    best_time = t
                    killer = ke.get("killer_puuid")
                    victim = ke.get("victim_puuid")
        if killer:
            fk[killer] += 1
        if victim:
            fd[victim] += 1
    return dict(fk), dict(fd)


def compute_kast(rounds_data, puuids):
    kast_rounds = defaultdict(int)
    total = len(rounds_data)
    for rnd in rounds_data:
        killers, deaths, assistants, timeline = set(), set(), set(), []
        for ps in rnd.get("player_stats", []):
            pu = ps.get("player_puuid", "")
            if ps.get("kills", 0) > 0:
                killers.add(pu)
            for ke in ps.get("kill_events", []):
                v = ke.get("victim_puuid")
                if v:
                    deaths.add(v)
                for a in ke.get("assistants", []):
                    ap = a.get("assistant_puuid")
                    if ap:
                        assistants.add(ap)
                timeline.append({
                    "time": ke.get("kill_time_in_round", 0),
                    "killer": ke.get("killer_puuid"),
                    "victim": ke.get("victim_puuid"),
                })
        timeline.sort(key=lambda x: x["time"])
        traded = set()
        for i, k in enumerate(timeline):
            for j in range(i + 1, len(timeline)):
                if timeline[j]["time"] - k["time"] > 5000:
                    break
                if timeline[j]["victim"] == k["killer"]:
                    traded.add(k["victim"])
                    break
        for pu in puuids:
            if pu in killers or pu in assistants or pu not in deaths or pu in traded:
                kast_rounds[pu] += 1
    return {pu: kast_rounds[pu] / total if total else 0 for pu in puuids}


def compute_rating(k, d, a, kast, adr, fk, fd, total_rounds):
    if total_rounds == 0:
        return 0.0
    kpr, dpr, apr = k / total_rounds, d / total_rounds, a / total_rounds
    return round(
        0.898 * kpr + 0.228 * apr - 0.434 * dpr
        + 0.0025 * (adr - 140 * kpr)
        + 0.313 * kast + 0.295, 3)


def parse_api_match(data):
    meta = data["metadata"]
    rp = meta["rounds_played"]
    all_players = data["players"]["all_players"]
    rounds_data = data.get("rounds", [])
    puuids = [p["puuid"] for p in all_players]
    fk_map, fd_map = compute_fk_fd(rounds_data)
    kast_map = compute_kast(rounds_data, puuids)

    parsed = []
    for p in all_players:
        s = p["stats"]
        pu = p["puuid"]
        shots = s["headshots"] + s["bodyshots"] + s["legshots"]
        parsed.append({
            "puuid": pu,
            "riot_name": p["name"],
            "riot_tag": p["tag"],
            "team_color": p["team"],
            "agent": p["character"],
            "ACS": round(s["score"] / rp) if rp else 0,
            "K": s["kills"], "D": s["deaths"], "A": s["assists"],
            "KAST": round(kast_map.get(pu, 0), 3),
            "ADR": round(p["damage_made"] / rp, 1) if rp else 0,
            "HS_pct": round(s["headshots"] / shots, 3) if shots else 0,
            "FK": fk_map.get(pu, 0), "FD": fd_map.get(pu, 0),
        })

    return {
        "map_name": meta["map"],
        "rounds_played": rp,
        "red_score": data["teams"]["red"]["rounds_won"],
        "blue_score": data["teams"]["blue"]["rounds_won"],
        "red_players": [p for p in parsed if p["team_color"] == "Red"],
        "blue_players": [p for p in parsed if p["team_color"] == "Blue"],
        "raw_rounds": rounds_data,
    }


# Rounds with a winner, each paired with the color attacking that round
def rounds_with_attackers(raw_rounds):
    atk_start = None
    for rnd in raw_rounds:
        pe = rnd.get("plant_events")
        if pe and pe.get("planted_by"):
            atk_start = pe["planted_by"].get("team")
            break
    if not atk_start:
        atk_start = "Red"
    other = "Blue" if atk_start == "Red" else "Red"

    paired = []
    for rnd in raw_rounds:
        if not rnd.get("winning_team"):
            continue
        n = len(paired) + 1
        if n <= 12:
            atk = atk_start
        elif n <= 24:
            atk = other
        else:  # Overtime swaps every round
            atk = atk_start if (n - 25) % 2 == 0 else other
        paired.append((rnd, atk))
    return paired


def build_round_timeline(raw_rounds, t1_color):
    timeline = []
    for n, (rnd, atk) in enumerate(rounds_with_attackers(raw_rounds), 1):
        wc = rnd["winning_team"]
        winner = 1 if wc.lower() == t1_color else 2
        side = "atk" if wc == atk else "def"
        timeline.append({
            "round": n, "winner": winner, "side": side,
            "endType": rnd.get("end_type", ""),
        })
    return timeline


# Each team's stat lines over only the rounds it attacked, and only the rounds it defended
def build_side_stats(api, teams, player_mapping):
    paired = rounds_with_attackers(api.get("raw_rounds", []))
    if not paired:
        return None
    parsed = {p["puuid"]: p for p in api["red_players"] + api["blue_players"]}

    sides = {"atk": [], "def": []}
    for color, abbr, name in teams:
        for side in ("atk", "def"):
            rounds = [rnd for rnd, atk in paired if (atk.lower() == color) == (side == "atk")]
            players = []
            for pu, a in accumulate(rounds).items():
                p = parsed.get(pu)
                r = a["rounds"]
                if not p or p["team_color"].lower() != color or not r:
                    continue
                shots = a["hs"] + a["bs"] + a["ls"]
                kast = round(a["kast"] / r, 3)
                adr = round(a["damage"] / r, 1)
                players.append({
                    "Player": player_mapping.get(pu, p["riot_name"]),
                    "Agent": p["agent"],
                    "R1.0": compute_rating(a["K"], a["D"], a["A"], kast, adr, a["FK"], a["FD"], r),
                    "ACS": round(a["score"] / r),
                    "K": a["K"], "D": a["D"], "A": a["A"], "PlusMinus": a["K"] - a["D"],
                    "KAST": kast, "ADR": adr, "HS%": round(a["hs"] / shots, 3) if shots else 0,
                    "FK": a["FK"], "FD": a["FD"], "PlusMinus2": a["FK"] - a["FD"],
                    "Rounds": r,
                })
            players.sort(key=lambda x: x["R1.0"], reverse=True)
            sides[side].append({"team": abbr, "teamName": name, "players": players})
    return sides


# Auto-resolution
def detect_color_map(parsed_maps, teams, t1, t2):
    """For each map, decide which in-game color is team1 vs team2 by roster overlap.
    Returns (color_map, low_confidence_maps)."""
    r1 = {normalize(p) for p in teams.get(t1, {}).get("players", [])}
    r2 = {normalize(p) for p in teams.get(t2, {}).get("players", [])}
    color_map, low_conf = {}, []
    for i, api in enumerate(parsed_maps):
        red = {normalize(p["riot_name"]) for p in api["red_players"]}
        blue = {normalize(p["riot_name"]) for p in api["blue_players"]}
        red_t1 = len(red & r1) + len(blue & r2)
        red_t2 = len(red & r2) + len(blue & r1)
        if red_t1 >= red_t2:
            color_map[i] = {"red": t1, "blue": t2}
        else:
            color_map[i] = {"red": t2, "blue": t1}
        if max(red_t1, red_t2) < 2:
            low_conf.append(i)
    return color_map, low_conf


def auto_map_players(parsed_maps, color_map, teams, puuid_map):
    """Resolve each account (puuid) in the game to a PCMT name.

    Returns (mapping, how): mapping is puuid -> name; how is puuid -> (status, riot_id, team), status one of
      "known"      - in the puuid map
      "guessed"    - an unseen account whose in-game name is a rostered player's (saved to the map - worth a check)
      "unresolved" - unseen and not on any roster: kept under its Riot name, shows as a sub
      "clash"      - unseen, with the in-game name of a player already in this game: kept as "Name#tag" so the two
                     don't merge into one player
    """
    rosters = {abbr: {normalize(p): p for p in t.get("players", [])} for abbr, t in teams.items()}
    # Every rostered player in the event, so one subbing for another team keeps their roster spelling
    # (otherwise their in-game name, e.g. "Night", becomes a second player next to "night")
    everyone = {k: v for r in rosters.values() for k, v in r.items()}

    def roster_spelling(name, team):
        """(spelling, on the team's own roster) - the team's roster first, then any roster in the event."""
        if normalize(name) in rosters.get(team, {}):
            return rosters[team][normalize(name)], True
        return everyone.get(normalize(name)), False

    # Each account once, with the team it played for in its first map
    players = {}
    for i, api in enumerate(parsed_maps):
        for color in ("red", "blue"):
            for p in api[f"{color}_players"]:
                players.setdefault(p["puuid"], (p, color_map[i][color]))

    mapping, how = {}, {}
    # 1. Known accounts: the map's name, in roster spelling when rostered. Never their in-game name - accounts get
    #    renamed, and a known player who isn't rostered this season keeps their name
    for pu, (p, team) in players.items():
        if pu in puuid_map:
            mapping[pu] = roster_spelling(puuid_map[pu], team)[0] or puuid_map[pu]
            how[pu] = ("known", f"{p['riot_name']}#{p['riot_tag']}", team)
    taken = {normalize(name) for name in mapping.values()}

    # 2. Unseen accounts, by in-game name - one on its own team's roster first, so it wins a tie with a stranger
    unseen = [(pu, p, team, *roster_spelling(p["riot_name"], team))
              for pu, (p, team) in players.items() if pu not in mapping]
    for pu, p, team, spelled, own in sorted(unseen, key=lambda u: not u[4]):
        riot_id = f"{p['riot_name']}#{p['riot_tag']}"
        if spelled and normalize(spelled) not in taken:
            mapping[pu], status = spelled, "guessed"
            taken.add(normalize(spelled))
        elif spelled:
            mapping[pu], status = riot_id, "clash"
        else:
            mapping[pu], status = p["riot_name"], "unresolved"
        how[pu] = (status, riot_id, team)
    return mapping, how


def account_report(mapping, how):
    """Lines for the channel message about accounts that weren't in the puuid map, with their puuids so they can be
    added by hand (src/data/puuid_map.json in pcmt2)."""
    def entries(status, show_name):
        return [f"- `{riot_id}` ({team})" + (f" -> **{mapping[pu]}**" if show_name else "") + f" `{pu}`"
                for pu, (s, riot_id, team) in how.items() if s == status]

    lines = []
    guessed = entries("guessed", True)
    if guessed:
        lines += ["New accounts matched by in-game name (saved to the puuid map, double-check them):", *guessed]
    clash = entries("clash", False)
    if clash:
        lines += ["New accounts with the name of another player in this game (kept as Name#tag, not saved):", *clash]
    unresolved = entries("unresolved", False)
    if unresolved:
        lines += ["Couldn't match (kept Riot name, will show as sub; add to the puuid map if needed):", *unresolved]
    return lines


# Assembly
def resolve_map(api, t1, t1n, t2, t2n, cmap, player_mapping):
    t1_color = "red" if cmap["red"] == t1 else "blue"
    t2_color = "blue" if t1_color == "red" else "red"
    rounds = build_round_timeline(api.get("raw_rounds", []), t1_color)

    def team_block(players, abbr, name):
        out = []
        for p in players:
            rating = compute_rating(p["K"], p["D"], p["A"], p["KAST"], p["ADR"],
                                    p["FK"], p["FD"], api["rounds_played"])
            out.append({
                "Player": player_mapping.get(p["puuid"], p["riot_name"]),
                "Agent": p["agent"], "R1.0": rating, "ACS": p["ACS"],
                "K": p["K"], "D": p["D"], "A": p["A"], "PlusMinus": p["K"] - p["D"],
                "KAST": p["KAST"], "ADR": p["ADR"], "HS%": p["HS_pct"],
                "FK": p["FK"], "FD": p["FD"], "PlusMinus2": p["FK"] - p["FD"],
            })
        return {"team": abbr, "teamName": name, "players": out}

    t1b = team_block(api[f"{t1_color}_players"], t1, t1n)
    t2b = team_block(api[f"{t2_color}_players"], t2, t2n)
    detail = {
        "name": api["map_name"],
        "score1": api[f"{t1_color}_score"],
        "score2": api[f"{t2_color}_score"],
        "rounds": rounds,
        "stats": [t1b, t2b],
    }
    sides = build_side_stats(api, [(t1_color, t1, t1n), (t2_color, t2, t2n)], player_mapping)
    if sides:
        detail["sides"] = sides
    return detail


def build_match_json(skeleton, parsed_maps, color_map, player_mapping, veto, stream):
    t1, t2 = skeleton["team1"], skeleton["team2"]
    t1n, t2n = skeleton["team1Name"], skeleton["team2Name"]

    resolved = [resolve_map(api, t1, t1n, t2, t2n, color_map[i], player_mapping)
                for i, api in enumerate(parsed_maps)]

    t1_wins = sum(1 for rm in resolved if rm["score1"] > rm["score2"])
    t2_wins = sum(1 for rm in resolved if rm["score2"] > rm["score1"])

    agg = {}
    for i, rm in enumerate(resolved):
        rounds = parsed_maps[i]["rounds_played"]
        for block in rm["stats"]:
            for p in block["players"]:
                name = p["Player"]
                a = agg.setdefault(name, {
                    "rounds": 0, "K": 0, "D": 0, "A": 0, "FK": 0, "FD": 0,
                    "ACS_w": 0, "KAST_w": 0, "ADR_w": 0, "HS_w": 0,
                    "team": block["team"], "teamName": block["teamName"],
                })
                a["rounds"] += rounds
                for key in ("K", "D", "A", "FK", "FD"):
                    a[key] += p[key]
                a["ACS_w"] += p["ACS"] * rounds
                a["KAST_w"] += p["KAST"] * rounds
                a["ADR_w"] += p["ADR"] * rounds
                a["HS_w"] += p["HS%"] * rounds

    combined = {}
    for name, a in agg.items():
        r = a["rounds"]
        acs = round(a["ACS_w"] / r) if r else 0
        kast = round(a["KAST_w"] / r, 3) if r else 0
        adr = round(a["ADR_w"] / r, 1) if r else 0
        hs = round(a["HS_w"] / r, 3) if r else 0
        rating = compute_rating(a["K"], a["D"], a["A"], kast, adr, a["FK"], a["FD"], r)
        key = (a["team"], a["teamName"])
        combined.setdefault(key, {"team": a["team"], "teamName": a["teamName"], "players": []})
        combined[key]["players"].append({
            "Player": name, "R1.0": rating, "ACS": acs,
            "K": a["K"], "D": a["D"], "A": a["A"], "PlusMinus": a["K"] - a["D"],
            "KAST": kast, "ADR": adr, "HS%": hs,
            "FK": a["FK"], "FD": a["FD"], "PlusMinus2": a["FK"] - a["FD"],
        })

    combined_stats = []
    for key in [(t1, t1n), (t2, t2n)]:
        if key in combined:
            combined_stats.append(combined[key])
    for cs in combined_stats:
        cs["players"].sort(key=lambda p: p["R1.0"], reverse=True)
    for rm in resolved:
        for ts in rm["stats"]:
            ts["players"].sort(key=lambda p: p["R1.0"], reverse=True)

    result = {
        "id": skeleton["id"],
        "team1": t1, "team2": t2, "team1Name": t1n, "team2Name": t2n,
        "score1": t1_wins, "score2": t2_wins,
        "completed": True,
        "bestOf": skeleton.get("bestOf", len(resolved)),
        "date": skeleton.get("date", ""),
        "stage": skeleton.get("stage", ""),
        "veto": veto,
        "maps": [{"name": rm["name"], "score1": rm["score1"], "score2": rm["score2"]} for rm in resolved],
        "combinedStats": combined_stats,
        "mapDetails": resolved,
    }
    if stream:
        result["streamLink"] = stream
    return result


# Importing a played game - shared by /match (LinksModal) and !gameimport (bot.py)
class ImportFailed(Exception):
    """A problem to show the user as is (bad link, API error, game already played, ...)."""


# One import at a time: each one rebuilds and pushes, and two at once could also import the same game twice
_import_lock = asyncio.Lock()


async def import_played_match(region, season, match_id, veto, urls, stream):
    """Fetch the maps from the tracker links, save the upcoming game `match_id` as played, learn the puuids and
    rebuild/push. Returns the summary to post in the channel; raises ImportFailed with a message for the user."""
    api_key = get_api_key()
    if not api_key:
        raise ImportFailed("No HENRIK_API_KEY set. Add it to your .env and restart the bot.")
    if not urls:
        raise ImportFailed("No links found.")

    loop = asyncio.get_running_loop()
    parsed_maps = []
    for i, url in enumerate(urls):
        mid = extract_match_id(url)
        if not mid:
            raise ImportFailed(f"Map {i+1}: couldn't find a match id in that URL.")
        try:
            data = await loop.run_in_executor(None, fetch_match, mid, api_key)
            parsed_maps.append(parse_api_match(data))
        except Exception as e:
            raise ImportFailed(f"Map {i+1}: {e}") from e

    async with _import_lock:
        # Checked inside the lock, so a game can't be imported twice
        skeleton = next((m for m in load_matches(region, season) if m["id"] == match_id), None)
        if skeleton is None:
            raise ImportFailed(f"No game `{match_id}` in {region.upper()} {season}. Set it up with /upcoming first.")
        if skeleton.get("completed"):
            raise ImportFailed(f"`{match_id}` has already been played.")

        teams = load_teams(region, season)
        t1, t2 = skeleton["team1"], skeleton["team2"]
        color_map, low_conf = detect_color_map(parsed_maps, teams, t1, t2)

        try:
            puuid_map = load_puuid_map()
        except FileNotFoundError as e:
            raise ImportFailed(str(e)) from e
        player_mapping, how = auto_map_players(parsed_maps, color_map, teams, puuid_map)

        match = build_match_json(skeleton, parsed_maps, color_map, player_mapping, veto, stream)

        os.makedirs(matches_dir(region, season), exist_ok=True)
        with open(match_file_path(region, season, match["id"]), "w") as f:
            json.dump(match, f, indent=2)

        # Learn puuid -> name for known accounts (in their roster spelling) and name matches - never the fallbacks
        for pu, name in player_mapping.items():
            if how[pu][0] in ("known", "guessed"):
                puuid_map[pu] = name
        save_puuid_map(puuid_map)

        # Rebuild off the event loop
        build_note = await loop.run_in_executor(
            None, build_and_sync, region, season,
            f"bot: add match {match['id']} ({region}/{season})")

    lines = [
        f"Saved **{match['team1Name']} {match['score1']} - {match['score2']} {match['team2Name']}**",
        f"{match['stage']} | {len(parsed_maps)} map(s) | id `{match['id']}`",
    ]
    if low_conf:
        maps_txt = ", ".join(parsed_maps[i]["map_name"] for i in low_conf)
        lines.append(f"Low-confidence team/color detection on: {maps_txt}. Double-check those.")
    lines += account_report(player_mapping, how)
    lines.append(build_note.strip() or "Build ran.")
    return "\n".join(lines)


# Discord UI
class RegionSelect(discord.ui.Select):
    def __init__(self, regions):
        options = [discord.SelectOption(label=r.upper(), value=r) for r in regions][:25]
        super().__init__(placeholder="Select region", options=options)

    async def callback(self, interaction):
        view = self.view  # rebuild() detaches self, nulling self.view
        view.region = self.values[0]
        view.rebuild()
        await interaction.response.edit_message(content=view.prompt(), view=view)


class SeasonSelect(discord.ui.Select):
    def __init__(self, seasons):
        options = [discord.SelectOption(label=s, value=s) for s in seasons][:25]
        super().__init__(placeholder="Select season", options=options)

    async def callback(self, interaction):
        view = self.view  # rebuild() detaches self, nulling self.view
        view.season = self.values[0]
        view.rebuild()
        await interaction.response.edit_message(content=view.prompt(), view=view)


class MatchSelect(discord.ui.Select):
    def __init__(self, upcoming):
        options = []
        for m in upcoming[:25]:
            label = f"{m['team1']} vs {m['team2']} - {m.get('stage', '')}"[:90]
            desc = m.get("date", "")[:10]
            options.append(discord.SelectOption(label=label, value=m["id"], description=desc))
        super().__init__(placeholder="Select the game to fill in", options=options)

    async def callback(self, interaction):
        self.view.skeleton = self.view.upcoming_by_id[self.values[0]]
        veto_view = VetoView(self.view.author_id, self.view.region,
                             self.view.season, self.view.skeleton)
        await interaction.response.edit_message(content=veto_view.prompt(), view=veto_view)


class LinksModal(discord.ui.Modal, title="Tracker links"):
    def __init__(self, parent_view):
        super().__init__()
        self.parent_view = parent_view
        self.links = discord.ui.TextInput(
            label="Tracker.gg links (one per line)",
            style=discord.TextStyle.paragraph,
            placeholder="https://tracker.gg/valorant/match/...\nhttps://...",
            required=True,
        )
        self.stream = discord.ui.TextInput(
            label="Stream VOD URL (optional)", required=False,
        )
        self.add_item(self.links)
        self.add_item(self.stream)

    async def on_submit(self, interaction):
        v = self.parent_view
        await interaction.response.defer(ephemeral=True, thinking=True)

        urls = [ln.strip() for ln in str(self.links.value).splitlines() if ln.strip()]
        try:
            summary = await import_played_match(
                v.region, v.season, v.skeleton["id"], getattr(v, "veto_string", ""),
                urls, str(self.stream.value).strip())
        except ImportFailed as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return

        await interaction.channel.send(summary)
        await interaction.followup.send("Saved — posted above.", ephemeral=True)


class TeamFirstSelect(discord.ui.Select):
    def __init__(self, t1, t2):
        options = [discord.SelectOption(label=t1, value=t1),
                   discord.SelectOption(label=t2, value=t2)]
        super().__init__(placeholder="Who bans/picks first?", options=options)

    async def callback(self, interaction):
        v = self.view
        v.first_team = self.values[0]
        v.second_team = v.skeleton["team2"] if v.first_team == v.skeleton["team1"] else v.skeleton["team1"]
        v.rebuild()
        await interaction.response.edit_message(content=v.prompt(), view=v)


class VetoMapSelect(discord.ui.Select):
    def __init__(self, label, available):
        options = [discord.SelectOption(label=m, value=m) for m in available][:25]
        super().__init__(placeholder=label, options=options)

    async def callback(self, interaction):
        view = self.view  # rebuild() detaches self, nulling self.view
        view.picks.append(self.values[0])
        view.step += 1
        view.rebuild()
        if view.step >= len(view.template):
            await interaction.response.edit_message(content=view.summary(), view=view)
        else:
            await interaction.response.edit_message(content=view.prompt(), view=view)


class SkipVetoButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Skip veto", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction):
        self.view.picks = []
        self.view.veto_string = ""
        await interaction.response.send_modal(LinksModal(self.view))


class EnterLinksButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Enter tracker links", style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        await interaction.response.send_modal(LinksModal(self.view))


class RedoVetoButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Redo veto", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction):
        view = self.view  # rebuild() detaches self, nulling self.view
        view.first_team = None
        view.second_team = None
        view.picks = []
        view.step = 0
        view.veto_string = ""
        view.rebuild()
        await interaction.response.edit_message(content=view.prompt(), view=view)


class VetoView(discord.ui.View):
    def __init__(self, author_id, region, season, skeleton):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.region = region
        self.season = season
        self.skeleton = skeleton
        self.template = veto_template(skeleton.get("bestOf", 3))
        self.first_team = None
        self.second_team = None
        self.picks = []
        self.step = 0
        self.veto_string = ""
        self.rebuild()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This isn't your session.", ephemeral=True)
            return False
        return True

    def prompt(self):
        header = (f"Veto for **{self.skeleton['team1']} vs {self.skeleton['team2']}** "
                  f"(BO{self.skeleton.get('bestOf', 3)})")
        if self.first_team is None:
            return header + "\nWho is team 1 in the veto (bans/picks first)?"
        action, slot = self.template[self.step]
        label = step_label(action, slot, self.first_team, self.second_team)
        done = ", ".join(self.picks) if self.picks else "none yet"
        return (header + "\n"
                f"Step {self.step + 1} of {len(self.template)}: **{label}**\n"
                f"Picked so far: {done}")

    def summary(self):
        self.veto_string = build_veto_string(self.template, self.picks, self.first_team, self.second_team)
        return f"Veto:\n`{self.veto_string}`\n\nLooks right? Enter the tracker links."

    def rebuild(self):
        self.clear_items()
        if self.first_team is None:
            self.add_item(TeamFirstSelect(self.skeleton["team1"], self.skeleton["team2"]))
            self.add_item(SkipVetoButton())
        elif self.step < len(self.template):
            action, slot = self.template[self.step]
            available = [m for m in MAPS if m not in self.picks]
            self.add_item(VetoMapSelect(step_label(action, slot, self.first_team, self.second_team), available))
            self.add_item(SkipVetoButton())
        else:
            self.add_item(EnterLinksButton())
            self.add_item(RedoVetoButton())


class MatchView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.region = None
        self.season = None
        self.skeleton = None
        self.upcoming_by_id = {}
        self.rebuild()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This isn't your session.", ephemeral=True)
            return False
        return True

    def prompt(self):
        if self.region is None:
            return "Step 1 of 3. Choose a region:"
        if self.season is None:
            return f"**{self.region.upper()}**\nStep 2 of 3. Choose a season:"
        return f"**{self.region.upper()} / {self.season}**\nStep 3 of 3. Choose the game to fill in:"

    def rebuild(self):
        self.clear_items()
        if self.region is None:
            self.add_item(RegionSelect(list_regions()))
        elif self.season is None:
            self.add_item(SeasonSelect(list_seasons(self.region)))
        else:
            upcoming = [m for m in load_matches(self.region, self.season) if not m.get("completed")]
            self.upcoming_by_id = {m["id"]: m for m in upcoming}
            if upcoming:
                self.add_item(MatchSelect(upcoming))


async def start(interaction):
    if not list_regions():
        await interaction.response.send_message("No regions found under events/.", ephemeral=True)
        return
    view = MatchView(interaction.user.id)
    await interaction.response.send_message(view.prompt(), view=view, ephemeral=True)