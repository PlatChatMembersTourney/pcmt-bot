# pcmt-bot
Discord bot to enter data into PCMT website

screw it we go back to python

Download [discord.py](https://discordpy.readthedocs.io/en/stable/) using
```
pip3 install discord.py
```
or
```
conda install -c conda-forge discord.py
```

Contact me if you want to be added to the list of testers.

## Importing a played game by message

Besides `/match`, a played game can be imported by posting this in the bot channel:

```
!gameimport <base64-encoded JSON>
```

The JSON (one tracker link per map; `veto` and `streamLink` can be left empty):

```json
{
  "event": "s4-na",
  "matchId": "edg-vs-cr-s4-group-b-2026-12-14",
  "veto": "EDG bans Bind, CR bans Breeze, EDG picks Haven, CR picks Ascent, EDG bans Split, CR bans Lotus, Sunset remains",
  "trackerLinks": ["https://tracker.gg/valorant/match/<map-1-uuid>", "https://tracker.gg/valorant/match/<map-2-uuid>"],
  "streamLink": "https://www.youtube.com/watch?v=<video-id>"
}
```

The game must already be set up with `/upcoming`. It's imported exactly like `/match` and the result is posted in
the channel. It only works in the channel set by `GAMEIMPORT_CHANNEL_ID` (see `bot.py`; `.env` can override it).

## Player accounts (puuid map)

The map from Riot accounts (puuids) to PCMT player names is `src/data/puuid_map.json` in the pcmt2 repo, not in
this repo. After each game the bot adds the accounts it learned and commits and pushes the map with the game's data.
To add or fix an account by hand, edit it there. It's kept sorted by puuid, so put new entries in order.
