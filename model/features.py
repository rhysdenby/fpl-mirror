"""Build the per-player, per-gameweek expected points table for 2026/27.

Rates start from 2025/26 per-match history (vaastav mirror) joined onto current
prices, positions and availability from the live FPL mirror. From 24 Sep 2026
three self-weighting blends pull in 2026/27 data as it accumulates:

1. START BLEND. p(start) is updated with 2026/27 starts as a Bayesian average,
   (START_ALPHA * prior + starts) / (START_ALPHA + team games played).
2. ATTACK BLEND. g_90 / a_90 are blended with 2026/27 rates, weight
   w = minutes / (minutes + ATTACK_M0). Chosen by Rhys 24 Sep 2026 over a
   fixed alpha, so the weight grows on its own and fringe players stay shrunk.
3. TEAM BLEND. team_blend.blend() folds opponent-adjusted 2026/27 team xG and
   xGC into the 2025/26 team strengths, weight n / (n + BLEND_K).

In-season club movers (a club change after GW1) are excluded from 1 and 2,
because their 2026/27 numbers were produced at more than one club.

Further changes 24 Sep 2026 (items 2-4 of claude/13-fix-guide.md, delegated by Rhys):

4. AVAILABILITY per fixture, not per horizon. A doubtful flag tapers over three
   gameweeks (AVAIL_TAPER); an injury or suspension with a dated return in the news
   counts only until that date, with the first week back at RETURN_WEEK_AVAIL for
   injuries; undated absences keep the full haircut.
5. MINUTES BLEND. mins_if_start blends 2026/27 minutes per start, (MINS_K * prior +
   starts * mps) / (MINS_K + starts), from horizon GW MINS_BLEND_FROM_GW (GW7).
6. PROMOTED PRIOR measured from 12 promoted team-seasons (PROMOTED_REL) and exempt
   from the 30% shrink.
7. SEASON-PHASE correction (phase.py) restored for GW6-8 on its original taper, but
   applied only to the (1 - attack_w) prior share of the attacking rate. Each row
   carries attack_w for that purpose.

Build 4 (25 Oct 2026, approved by Rhys):

8. DEFCON BLEND. dc_hit (per-start probability of crossing the DefCon threshold)
   was pure 2025/26. It now blends 2026/27 hits at the current club as a Bayesian
   average, (DC_K * prior + hits) / (DC_K + starts). DC_K = 5 was fitted, not
   chosen: one-step-ahead Brier on 902 2026/27 starts (220 players, GW1-8) is
   flat for K 4-6 at 0.121, against 0.129 for the pure prior. Players outside
   element_summaries.json keep the prior.

Build 5 (26 Oct 2026, approved by Rhys):

9. IN-SEASON MOVERS ON CURRENT-CLUB DATA. Movers were frozen on the 2025/26
   prior (attack_w 0, start prior only), which priced Enzo (CHE -> MCI after GW1)
   on Chelsea rates: 21.4 decayed xP v 15.0 on his City data. They now blend
   exactly like everyone else, but only on matches for their CURRENT club, the
   same rule build 4 uses for DefCon: start blend over current-club team games,
   attack blend over current-club minutes, minutes-per-start over current-club
   starts. A mover with no current-club matches keeps the prior.

Build 6 (3 Dec 2026, approved by Rhys: "the start formula needs to be based on
this season"):

10. START RECENCY. The season blend (item 1) ignored order: a 13/13 starter with a
   weak 2025/26 prior sat at 0.89, and a regular benched twice in a row stayed at
   0.92. Now p_rec = (START_REC_K * season blend + sum w*start) / (START_REC_K +
   sum w), weights halving every START_HL = 1 match, current-club finished
   fixtures from element_summaries.json. Horizon week k uses season blend +
   START_REC_LAMBDA[k] * (p_rec - season blend): 1.0, 0.6, 0.4, 0.4, 0.4, then 0.3.
   Fitted, not chosen (in-sample, 276 players): one-step Brier 0.1605 -> 0.1362,
   week+1 0.1762 -> 0.1669, weeks +2 to +4 about 2% better. A pure this-season
   rate with no 2025/26 prior was WORSE than the old blend beyond week +1, so the
   prior stays in the season blend; recency carries the near weeks. Empirical
   check among regulars: benched last match, 48% start next (n 108); benched last
   two, 36% (n 22). Players outside element_summaries.json keep the season blend.

Build 7 (19 Dec 2026, approved by Rhys):

11. BONUS BLEND. bonus_90 was pure 2025/26 with the BONUS_CONFIDENCE haircut, so a
   player's 2026/27 bonus never reached his projection (Wirtz: 0.87 bonus/90 this
   season, modelled 0.51). It now blends like the attack rate, weight
   minutes / (minutes + BONUS_M0), with the haircut and position tilt applied to the
   prior share only. Movers blend on current-club bonus (build 5 rule). Walk-forward
   GW4-15, 2,535 player-GWs: bonus error (minutes-conditioned) -0.0105 +/- 0.005,
   better in GW4-9 and GW10-15; total xP MSE -0.025 +/- 0.016. ATTACK_M0 left at 540:
   lower values cut total MSE only by lifting the level, and make the per-minute
   attacking rate slightly worse (see claude/16-build7-prior-weight.md).
"""

import json
import math
import pathlib

import numpy as np
import pandas as pd

import phase
import team_blend

ROOT = pathlib.Path(__file__).resolve().parent.parent
D = ROOT / "data"

POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
GOAL_PTS = {"GK": 10, "DEF": 6, "MID": 5, "FWD": 4}
CS_PTS = {"GK": 4, "DEF": 4, "MID": 1, "FWD": 0}
DEFCON_THRESHOLD = {"GK": 999, "DEF": 10, "MID": 12, "FWD": 12}

# BPS was rebalanced for 2026/27. Any bonus estimate from 2025/26 is misspecified.
# Haircut it, and tilt by position group in the direction the rebalance points:
# stationary centre-backs lose (CBI cut from 1-per-2 to 1-per-3), keepers and
# attacking players gain (new save categories, tackled-penalty removed).
BONUS_CONFIDENCE = 0.75
BONUS_POS_TILT = {"GK": 1.15, "DEF": 0.80, "MID": 1.05, "FWD": 1.05}


def load():
    players = pd.DataFrame(json.load(open(D / "players.json")))
    teams = pd.DataFrame(json.load(open(D / "teams.json")))
    fixtures = pd.DataFrame(json.load(open(D / "fixtures.json")))
    hist = pd.read_csv(D / "merged_gw_2526.csv")
    old = pd.read_csv(D / "hist_players_2526.csv")
    return players, teams, fixtures, hist, old


def per_match_history(hist, old, players):
    """Attach the stable player `code` to 2025/26 match rows so they join to 2026/27."""
    id2code = dict(zip(old["id"], old["code"]))
    hist = hist.copy()
    hist["code"] = hist["element"].map(id2code)
    hist = hist.dropna(subset=["code"])
    hist["code"] = hist["code"].astype(int)
    valid = set(players["code"])
    return hist[hist["code"].isin(valid)]


def player_rates(hist, players):
    """Per-90 rates and minutes profile from 2025/26."""
    g = hist.groupby("code")
    played = hist[hist["minutes"] > 0]
    gp = played.groupby("code")

    # A raw starts/38 rate punishes anyone who had an injury spell, which is the
    # wrong signal for a player who is fit now. Drop gameweeks that fall inside a
    # run of 3+ consecutive blanks (almost always injury or suspension) and
    # measure the start rate over the gameweeks he was actually available.
    def fit_start_rate(d):
        d = d.sort_values("GW")
        zero = (d["minutes"] == 0).to_numpy()
        blocked = np.zeros(len(d), dtype=bool)
        i = 0
        while i < len(zero):
            if zero[i]:
                j = i
                while j < len(zero) and zero[j]:
                    j += 1
                if j - i >= 3:
                    blocked[i:j] = True
                i = j
            else:
                i += 1
        avail = d[~blocked]
        if len(avail) < 5:
            return np.nan
        return avail["starts"].mean()

    fit_rate = hist.groupby("code")[["GW", "minutes", "starts"]].apply(fit_start_rate)
    fit_rate.name = "fit_start_rate"

    rates = pd.DataFrame({
        "apps": g.size(),
        "starts_25": g["starts"].sum(),
        "mins_25": g["minutes"].sum(),
        "mins_when_started": played[played["starts"] == 1].groupby("code")["minutes"].mean(),
        "start_rate": g["starts"].mean(),
        "xg": g["expected_goals"].sum(),
        "xa": g["expected_assists"].sum(),
        "xgc": g["expected_goals_conceded"].sum(),
        "goals": g["goals_scored"].sum(),
        "assists": g["assists"].sum(),
        "saves": g["saves"].sum(),
        "bonus": g["bonus"].sum(),
        "yellows": g["yellow_cards"].sum(),
        "reds": g["red_cards"].sum(),
        "pens_missed": g["penalties_missed"].sum(),
        "pens_saved": g["penalties_saved"].sum(),
    })
    m90 = rates["mins_25"].clip(lower=1) / 90.0
    for c in ["xg", "xa", "saves", "bonus", "yellows", "reds"]:
        rates[c + "_90"] = rates[c] / m90
    # Blend raw xG/xA with actual output. Pure xG under-rates elite finishers and
    # over-rates volume shooters; 75/25 toward xG is the usual compromise.
    rates["g_90"] = 0.75 * rates["xg_90"] + 0.25 * (rates["goals"] / m90)
    rates["a_90"] = 0.75 * rates["xa_90"] + 0.25 * (rates["assists"] / m90)

    # DefCon is a threshold, not a rate. Use the empirical per-match hit rate
    # conditional on starting, which is what actually matters.
    starts_only = hist[hist["starts"] == 1]
    dc = starts_only.groupby("code").apply(
        lambda d: pd.Series({
            "dc_starts": len(d),
            "dc_mean": d["defensive_contribution"].mean(),
            "dc_hit_def": (d["defensive_contribution"] >= 10).mean(),
            "dc_hit_mid": (d["defensive_contribution"] >= 12).mean(),
        }), include_groups=False)
    rates = rates.join(dc).join(fit_rate)
    # Which club he played for in 2025/26, so a transfer can be adjusted for.
    rates = rates.join(hist.groupby("code")["team"].agg(lambda s: s.mode().iloc[0]).rename("old_team"))
    return rates


def team_strength(teams, hist):
    """Team attack (xG for) and defence (xG against) per match, home and away.

    The API's granular strength_attack_* / strength_defence_* fields are all zero
    pre-season, so they are useless here. Derive real numbers from 2025/26 match
    data instead: team xG is the sum of player expected_goals in a fixture, team
    xGC is the (team-level, replicated) expected_goals_conceded.

    Promoted sides have no PL history, so they fall back to a promoted-team prior.
    Everything is shrunk toward the league mean because squads turn over.
    """
    g = hist.groupby(["team", "fixture", "was_home"]).agg(
        xg=("expected_goals", "sum"), xgc=("expected_goals_conceded", "max"))
    g = g.reset_index()
    obs = g.groupby(["team", "was_home"]).agg(xg=("xg", "mean"), xgc=("xgc", "mean")).unstack()
    obs.columns = [f"{a}_{'home' if b else 'away'}" for a, b in obs.columns]

    ts = teams.set_index("id")[["name", "short_name", "strength_overall_home", "strength_overall_away"]].copy()
    ts = ts.join(obs, on="name")

    # Promoted-side prior. Measured 24 Sep 2026 on the 12 promoted team-seasons
    # 2022/23 to 2025/26 (Fulham, Bournemouth, Forest; Burnley, Sheffield Utd, Luton;
    # Leicester, Ipswich, Southampton; Leeds, Burnley, Sunderland), each relative to
    # its own season's league mean, excluding 2022/23 fixtures before FPL published xG.
    # Stored as ratios so it scales with the baseline season. Replaces hand-set
    # constants (1.05 / 0.85 / 1.60 / 1.90) that, after shrinkage, rated promoted
    # defences better than Bournemouth's measured one.
    PROMOTED_REL = {"xg_home": 0.721, "xg_away": 0.709, "xgc_home": 1.280, "xgc_away": 1.223}
    ts["promoted"] = ts["xg_home"].isna()
    base = ts.loc[~ts["promoted"]]
    n_p, n = int(ts["promoted"].sum()), len(ts)
    for c, r in PROMOTED_REL.items():
        # Ratios were measured against the all-team mean, promoted sides included,
        # so solve p = r * (sum_others + n_p * p) / n for p.
        p_val = (n - n_p) * r * base[c].mean() / (n - n_p * r)
        ts[c] = ts[c].fillna(p_val)

    # Shrink 30% toward the league mean: a summer of transfers moves teams around.
    # Promoted sides are exempt: their prior is already a population mean, so
    # shrinking it again would pull them toward mid-table twice.
    SHRINK = 0.30
    for c in PROMOTED_REL:
        mean = ts[c].mean()
        ts.loc[~ts["promoted"], c] = (1 - SHRINK) * ts.loc[~ts["promoted"], c] + SHRINK * mean

    return add_relative(ts)


# Movers keep their OLD club's start rate under the shipped model, which is wrong
# in a predictable direction: a player nailed at a mid-table side is not nailed at
# a top side. Blend the inherited rate with the price-rank pecking-order prior at
# the NEW club. MOVER_BLEND = weight on the inherited rate (1.0 reproduces shipped).
MOVER_BLEND = 0.50

# 2026/27 blends. See module docstring. Neither needs weekly tuning.
START_ALPHA = 3.0     # pseudo-gameweeks of prior in the start blend
ATTACK_M0 = 540.0     # minutes at which 2026/27 attacking data carries 50% weight

# Decided 24 Sep 2026 (Rhys delegated items 2-4 of claude/13-fix-guide.md).
# Availability haircut on a DOUBTFUL flag applies to the flagged gameweek and fades:
# share of the haircut kept in horizon week k. Beyond the table it is gone.
AVAIL_TAPER = {0: 1.0, 1: 0.5, 2: 0.25}
# Minutes-per-start blend: pseudo-starts of 2025/26 prior, and first horizon GW it
# applies from (deferred until after the GW6 Wildcard so the Wildcard solve is on
# the model version that was reviewed).
MINS_K = 3.0
MINS_BLEND_FROM_GW = 7
# Availability in the first week after an injured player's stated return date.
RETURN_WEEK_AVAIL = 0.75
# Build 3 (24 Sep 2026): season-phase correction applies to the prior share only.
PHASE_ON_PRIOR_SHARE = True
# Build 4 (25 Oct 2026): pseudo-starts of 2025/26 prior in the DefCon hit-rate blend.
DC_K = 5.0
# Build 5 (26 Oct 2026): in-season movers blend on current-club 2026/27 data only.
MOVER_CURRENT_CLUB = True
# Build 6 (3 Dec 2026, approved by Rhys): recency term on p(start), fitted on
# 2026/27 one-step and k-step-ahead Brier (276 players, 2,721 targets).
START_RECENCY = True
START_HL = 1.0        # half-life, in team matches, of the recency weights
START_REC_K = 1.0     # pseudo-weight of the season blend inside the recency estimate
# Share of (recency - season blend) kept in horizon week k; beyond the table 0.3.
START_REC_LAMBDA = {0: 1.0, 1: 0.6, 2: 0.4, 3: 0.4, 4: 0.4}
# Build 7 (19 Dec 2026, approved by Rhys): pseudo-minutes of 2025/26 prior in the bonus blend.
BONUS_M0 = 1080.0

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def _return_date(pl):
    """Parse 'Expected back 12 Oct' / 'Suspended until 17 Oct' from FPL news.

    Returns a UTC Timestamp or None. The year is the first one that puts the date
    on or after the day the news was posted.
    """
    import re
    news = pl.get("news") or ""
    m = re.search(r"(?:back|until)\s+(\d{1,2})\s+([A-Z][a-z]{2})", news)
    if not m or m.group(2) not in _MONTHS:
        return None
    added = pd.to_datetime(pl.get("news_added"), utc=True, errors="coerce")
    ref = added if pd.notna(added) else pd.Timestamp.now(tz="UTC")
    for yr in (ref.year, ref.year + 1):
        try:
            d = pd.Timestamp(year=yr, month=_MONTHS[m.group(2)], day=int(m.group(1)), tz="UTC")
        except ValueError:
            return None
        if d >= ref.normalize():
            return d
    return None


def fixture_avail(pl, k, kickoff):
    """Availability multiplier for one fixture, k = horizon week index (0 = next GW).

    - status d (doubtful): the haircut tapers per AVAIL_TAPER, so a one-match knock
      does not cost eight gameweeks of projection (the GW2 Anderson case).
    - status i or s with a parseable return date in the news: out before it, fit after.
    - anything else flagged (i/s/u/n without a date): full haircut, whole horizon.
    """
    a = float(pl["avail"])
    if a >= 1.0:
        return 1.0
    if pl["status"] == "d":
        return 1.0 - (1.0 - a) * AVAIL_TAPER.get(k, 0.0)
    rd = pl.get("_return_date")
    if rd is not None and pd.notna(rd) and kickoff:
        ko = pd.Timestamp(kickoff)
        if ko < rd:
            return a
        # Injury return dates slip and first games back are often managed, so the
        # first week after an injury return date counts at RETURN_WEEK_AVAIL.
        # Suspensions end cleanly and are not discounted.
        if pl["status"] == "i" and ko < rd + pd.Timedelta(days=7):
            return RETURN_WEEK_AVAIL
        return 1.0
    return a


def minutes_per_start_2627(p):
    """2026/27 minutes per start and number of starts, per player row in p.

    Uses per-match history from element_summaries.json where available (PL only,
    start matches only); otherwise approximates from season totals, which slightly
    overstates for players with sub appearances.
    """
    starts = pd.to_numeric(p["starts"], errors="coerce").fillna(0)
    mins = pd.to_numeric(p["minutes"], errors="coerce").fillna(0)
    mps = (mins / starts.where(starts > 0)).clip(upper=90)
    try:
        es = json.load(open(D / "element_summaries.json"))
    except FileNotFoundError:
        es = {}
    exact = {}
    for pid, v in es.items():
        st = [h["minutes"] for h in v.get("history", []) if h.get("starts") == 1]
        if st:
            exact[int(pid)] = (sum(st) / len(st), len(st))
    ex = p["id"].map(lambda i: exact.get(i, (np.nan, np.nan)))
    mps = pd.Series([e[0] for e in ex], index=p.index).fillna(mps)
    nst = pd.Series([e[1] for e in ex], index=p.index).fillna(starts)
    return mps.fillna(0), nst.fillna(0)


def defcon_hits_2627(p):
    """2026/27 DefCon hits and starts at the player's CURRENT club, per row in p.

    Per-match, from element_summaries.json (starts only, threshold by position).
    Starts at a previous club are dropped, so in-season movers blend only on what
    they have done in their current role. Players not in the file get (0, 0),
    which leaves the 2025/26 prior untouched.
    """
    thr = {"DEF": 10, "MID": 12, "FWD": 12}
    try:
        es = json.load(open(D / "element_summaries.json"))
        fx = {f["id"]: f for f in json.load(open(D / "fixtures.json"))}
    except FileNotFoundError:
        es, fx = {}, {}
    pos = dict(zip(p["id"], p["pos"]))
    team = dict(zip(p["id"], p["team"]))
    out = {}
    for pid, v in es.items():
        pid = int(pid)
        if pos.get(pid) not in thr:
            continue
        hits = starts = 0
        for h in v.get("history", []):
            f = fx.get(h.get("fixture"))
            if h.get("starts") != 1 or not f:
                continue
            own = f["team_h"] if h["was_home"] else f["team_a"]
            if own != team[pid]:
                continue
            starts += 1
            hits += int((h.get("defensive_contribution") or 0) >= thr[pos[pid]])
        out[pid] = (hits, starts)
    hs = p["id"].map(lambda i: out.get(i, (0, 0)))
    return (pd.Series([x[0] for x in hs], index=p.index, dtype=float),
            pd.Series([x[1] for x in hs], index=p.index, dtype=float))


def recent_starts_2627(p):
    """Recency-weighted 2026/27 starts at the player's CURRENT club (build 6).

    From element_summaries.json, finished fixtures only (a scoreline exists), most
    recent match weight 1, halving every START_HL matches. Returns (sum w*start,
    sum w) per row in p; players not in the file get (0, 0), which leaves the
    season blend untouched.
    """
    try:
        es = json.load(open(D / "element_summaries.json"))
        fxl = json.load(open(D / "fixtures.json"))
        fxl = fxl if isinstance(fxl, list) else fxl.get("fixtures", [])
        fx = {f["id"]: f for f in fxl if f.get("team_h_score") is not None}
    except FileNotFoundError:
        es, fx = {}, {}
    team = dict(zip(p["id"], p["team"]))
    out = {}
    for pid, v in es.items():
        pid = int(pid)
        if pid not in team:
            continue
        rows = []
        for h in v.get("history", []):
            f = fx.get(h.get("fixture"))
            if not f:
                continue
            own = f["team_h"] if h["was_home"] else f["team_a"]
            if own != team[pid]:
                continue
            rows.append((h.get("kickoff_time") or "", int(h.get("starts") or 0)))
        rows.sort()
        n = len(rows)
        w = [0.5 ** ((n - 1 - i) / START_HL) for i in range(n)]
        out[pid] = (sum(wi * r[1] for wi, r in zip(w, rows)), sum(w))
    hs = p["id"].map(lambda i: out.get(i, (0.0, 0.0)))
    return (pd.Series([x[0] for x in hs], index=p.index, dtype=float),
            pd.Series([x[1] for x in hs], index=p.index, dtype=float))


def current_club_2627(p):
    """2026/27 per-match totals at the player's CURRENT club, per row in p.

    For in-season movers only (build 5). From element_summaries.json: team games
    (finished fixtures of the current club in his history), starts, minutes,
    minutes per start, xG, xA, goals and assists. Missing players get zeros,
    which leaves the prior untouched.
    """
    cols = ["cc_games", "cc_starts", "cc_mins", "cc_mps", "cc_xg", "cc_xa", "cc_goals", "cc_assists",
            "cc_bonus"]
    try:
        es = json.load(open(D / "element_summaries.json"))
        fx = {f["id"]: f for f in json.load(open(D / "fixtures.json"))}
    except FileNotFoundError:
        es, fx = {}, {}
    team = dict(zip(p["id"], p["team"]))
    out = {}
    for pid, v in es.items():
        pid = int(pid)
        if pid not in team:
            continue
        r = dict.fromkeys(cols, 0.0)
        smins = 0.0
        for h in v.get("history", []):
            f = fx.get(h.get("fixture"))
            if not f or not f.get("finished"):
                continue
            own = f["team_h"] if h["was_home"] else f["team_a"]
            if own != team[pid]:
                continue
            m = float(h.get("minutes") or 0)
            r["cc_games"] += 1
            r["cc_mins"] += m
            r["cc_xg"] += float(h.get("expected_goals") or 0)
            r["cc_xa"] += float(h.get("expected_assists") or 0)
            r["cc_goals"] += float(h.get("goals_scored") or 0)
            r["cc_assists"] += float(h.get("assists") or 0)
            r["cc_bonus"] += float(h.get("bonus") or 0)
            if h.get("starts") == 1:
                r["cc_starts"] += 1
                smins += m
        r["cc_mps"] = min(90.0, smins / r["cc_starts"]) if r["cc_starts"] else 0.0
        out[pid] = r
    rows = [out.get(i, dict.fromkeys(cols, 0.0)) for i in p["id"]]
    return pd.DataFrame(rows, index=p.index, columns=cols)


def add_relative(ts):
    """(Re)compute the *_rel columns. Must run after anything that edits team strengths,
    otherwise opponent multipliers keep using the pre-blend values."""
    for c in ["xg_home", "xg_away", "xgc_home", "xgc_away"]:
        ts[c + "_rel"] = ts[c] / ts[c].mean()
    return ts


def team_games_played(fixtures):
    """Finished fixtures per team id this season."""
    f = fixtures[fixtures["finished"] == True]  # noqa: E712
    return pd.concat([f["team_h"], f["team_a"]]).value_counts()


def in_season_movers():
    """Player ids whose 2026/27 match history shows more than one club.

    Only covers the ~280 players in element_summaries.json. Anyone outside it is
    treated as not having moved, which is the safe side for low-minutes players.
    """
    try:
        es = json.load(open(D / "element_summaries.json"))
        fx = json.load(open(D / "fixtures.json"))
        players = json.load(open(D / "players.json"))
    except FileNotFoundError:
        return set()
    by_fx = {f["id"]: f for f in fx}
    cur_team = {p["id"]: p["team"] for p in players}
    movers = set()
    for pid, v in es.items():
        pid = int(pid)
        for h in v.get("history", []):
            f = by_fx.get(h["fixture"])
            if not f or h.get("minutes", 0) == 0:
                continue
            own = f["team_h"] if h["was_home"] else f["team_a"]
            if own != cur_team.get(pid):
                movers.add(pid)
                break
    return movers


def build(horizon_start=1, horizon=8, mover_blend=None, attack_m0=None, start_alpha=None,
          use_team_blend=True):
    mover_blend = MOVER_BLEND if mover_blend is None else mover_blend
    attack_m0 = ATTACK_M0 if attack_m0 is None else attack_m0
    start_alpha = START_ALPHA if start_alpha is None else start_alpha
    players, teams, fixtures, hist, old = load()
    hist = per_match_history(hist, old, players)
    rates = player_rates(hist, players)
    ts = team_strength(teams, hist)
    if use_team_blend:
        ts = team_blend.blend(ts, players, fixtures, teams)
        ts = add_relative(ts)

    p = players.copy()
    p["pos"] = p["element_type"].map(POS)
    p["price"] = p["now_cost"] / 10.0
    p = p.join(rates, on="code", rsuffix="_h25")

    # Availability
    p["avail"] = 1.0
    p.loc[p["status"].isin(["i", "s", "u", "n"]), "avail"] = 0.0
    cop = pd.to_numeric(p["chance_of_playing_next_round"], errors="coerce")
    p.loc[cop.notna(), "avail"] = cop[cop.notna()] / 100.0
    p.loc[p["status"] == "d", "avail"] = p.loc[p["status"] == "d", "avail"].fillna(0.5).clip(upper=0.75)

    # Minutes model. Anyone with no 2025/26 PL history (new signings, promoted
    # club players) gets a price-informed prior rather than being zeroed out.
    price_rank = p.groupby("team")["price"].rank(pct=True)
    prior_start = (0.15 + 0.75 * price_rank).clip(0.05, 0.90)
    # Weight the availability-adjusted rate most, keep some pull from the raw
    # rate so a chronically injured player is not treated as nailed.
    base = 0.75 * p["fit_start_rate"] + 0.25 * p["start_rate"]
    base = base.fillna(p["fit_start_rate"]).fillna(p["start_rate"]).fillna(prior_start)
    p["p_start"] = base.clip(0, 0.97) * p["avail"]
    p["_prior_start"] = prior_start
    p["_base_start"] = base
    p["mins_if_start"] = p["mins_when_started"].fillna(78.0).clip(45, 90)
    # Small cameo probability for non-starters.
    p["p_cameo"] = ((1 - p["p_start"]) * 0.30 * p["avail"]).clip(0, 0.5)
    p["xmins"] = p["p_start"] * p["mins_if_start"] + p["p_cameo"] * 22

    # Rate fallbacks for players with no history.
    pos_median = p.groupby("pos")[["g_90", "a_90", "saves_90", "bonus_90", "yellows_90"]].transform("median")
    for c in ["g_90", "a_90", "saves_90", "bonus_90", "yellows_90"]:
        p[c] = p[c].fillna(pos_median[c] * 0.6)
    p["dc_hit"] = np.where(p["pos"] == "DEF", p["dc_hit_def"], p["dc_hit_mid"])
    dc_pos_median = p.groupby("pos")["dc_hit"].transform("median")
    p["dc_hit"] = p["dc_hit"].fillna(dc_pos_median * 0.6).fillna(0.0)
    p.loc[p["pos"] == "GK", "dc_hit"] = 0.0
    # DEFCON BLEND (build 4). Shrink the 2025/26 hit rate toward 2026/27 hits.
    dc_hits26, dc_starts26 = defcon_hits_2627(p)
    p["dc_hit_prior"] = p["dc_hit"]
    p["dc_hits26"], p["dc_starts26"] = dc_hits26, dc_starts26
    p["dc_hit"] = (DC_K * p["dc_hit"] + dc_hits26) / (DC_K + dc_starts26)
    p.loc[p["pos"] == "GK", "dc_hit"] = 0.0

    # Transfer adjustment. A player's 2025/26 attacking rate was produced by his
    # old team's chance creation. Moving clubs changes that, and roughly a fifth
    # of the player pool moves each summer. Scale by the ratio of new team to old
    # team attacking strength, clipped so one transfer cannot dominate the model.
    team_xg = ((ts["xg_home"] + ts["xg_away"]) / 2)
    xg_by_name = dict(zip(ts["name"], team_xg))
    league_xg = team_xg.mean()
    new_xg = p["team"].map(dict(zip(ts.index, team_xg)))
    old_xg = p["old_team"].map(xg_by_name)
    p["club_move_mult"] = (new_xg / old_xg).fillna(1.0).clip(0.70, 1.50)
    p["moved"] = p["old_team"].notna() & (p["old_team"] != p["team"].map(dict(zip(ts.index, ts["name"]))))
    p.loc[~p["moved"].fillna(False), "club_move_mult"] = 1.0

    # Minutes adjustment for movers. The attacking adjustment above already accepts
    # that a transfer changes a player's context; leaving p(start) untouched is
    # inconsistent, and biased upward for anyone moving to a stronger squad.
    mv = p["moved"].fillna(False)
    blended = mover_blend * p["_base_start"] + (1 - mover_blend) * p["_prior_start"]
    prior = p["_base_start"].where(~mv, blended).clip(0, 0.97)

    # START BLEND. Bayesian update of the prior with 2026/27 starts at the current
    # club. In-season movers blend on current-club games only (build 5).
    ism = p["id"].isin(in_season_movers())
    n_team = p["team"].map(team_games_played(fixtures)).fillna(0)
    starts26 = pd.to_numeric(p["starts"], errors="coerce").fillna(0).clip(upper=n_team)
    cc = current_club_2627(p)
    if MOVER_CURRENT_CLUB:
        n_team = n_team.where(~ism, cc["cc_games"])
        starts26 = starts26.where(~ism, cc["cc_starts"].clip(upper=cc["cc_games"]))
    post = (start_alpha * prior + starts26) / (start_alpha + n_team)
    p["_start_prior"] = prior
    # p_start_fit is the fit-player start probability. Availability is applied per
    # fixture in the loop below (see fixture_avail), so a one-week knock no longer
    # docks all eight horizon gameweeks. p_start / xmins here are the first-week view.
    p["p_start_fit"] = (post if MOVER_CURRENT_CLUB else prior.where(ism, post)).clip(0, 0.97)
    # RECENCY (build 6). Shrink a recency-weighted start share toward the season
    # blend; the horizon loop keeps START_REC_LAMBDA[k] of the gap in week k.
    p["p_start_season"] = p["p_start_fit"]
    if START_RECENCY:
        rws, rw = recent_starts_2627(p)
        rec = (START_REC_K * p["p_start_season"] + rws) / (START_REC_K + rw)
        p["p_start_rec"] = rec.clip(0, 0.97)
        p["p_start_fit"] = p["p_start_rec"]
    else:
        p["p_start_rec"] = p["p_start_season"]

    # MINUTES BLEND (active from MINS_BLEND_FROM_GW). mins_if_start was a pure
    # 2025/26 average; blend in 2026/27 minutes per start, shrunk by starts made.
    if horizon_start >= MINS_BLEND_FROM_GW:
        mps, nst = minutes_per_start_2627(p)
        if MOVER_CURRENT_CLUB:
            mps = mps.where(~ism, cc["cc_mps"])
            nst = nst.where(~ism, cc["cc_starts"])
            use = nst > 0
        else:
            use = (~ism) & (nst > 0)
        blended_mins = (MINS_K * p["mins_if_start"] + nst * mps) / (MINS_K + nst)
        p.loc[use, "mins_if_start"] = blended_mins[use].clip(45, 90)

    p["p_start"] = p["p_start_fit"] * p["avail"]
    p["p_cameo"] = ((1 - p["p_start"]) * 0.30 * p["avail"]).clip(0, 0.5)
    p["xmins"] = p["p_start"] * p["mins_if_start"] + p["p_cameo"] * 22
    p["_return_date"] = p.apply(_return_date, axis=1)

    # ATTACK BLEND. The club-move multiplier adjusts the 2025/26 prior only; 2026/27
    # numbers were already produced at the new club. Same 75/25 xG-to-actual mix
    # as the prior so the two halves are on the same footing.
    mins26 = pd.to_numeric(p["minutes"], errors="coerce").fillna(0)
    m90_26 = (mins26 / 90.0).clip(lower=1 / 90)
    cur = {
        "g_90": 0.75 * pd.to_numeric(p["expected_goals"], errors="coerce").fillna(0) / m90_26
                + 0.25 * p["goals_scored"] / m90_26,
        "a_90": 0.75 * pd.to_numeric(p["expected_assists"], errors="coerce").fillna(0) / m90_26
                + 0.25 * p["assists"] / m90_26,
    }
    if MOVER_CURRENT_CLUB:
        # Movers: replace season totals with current-club totals before the blend.
        mins26 = mins26.where(~ism, cc["cc_mins"])
        m90_26 = (mins26 / 90.0).clip(lower=1 / 90)
        cur = {
            "g_90": cur["g_90"].where(~ism, (0.75 * cc["cc_xg"] + 0.25 * cc["cc_goals"]) / m90_26),
            "a_90": cur["a_90"].where(~ism, (0.75 * cc["cc_xa"] + 0.25 * cc["cc_assists"]) / m90_26),
        }
        w = mins26 / (mins26 + attack_m0) if attack_m0 > 0 else mins26 * 0.0
    else:
        w = (mins26 / (mins26 + attack_m0)).where(~ism, 0.0) if attack_m0 > 0 else mins26 * 0.0
    p["attack_w"] = w
    # BONUS BLEND (build 7). Same minutes base as the attack blend (current club for
    # movers), its own prior weight. The BPS haircut and tilt stay on the prior share.
    bonus26 = pd.to_numeric(p["bonus"], errors="coerce").fillna(0)
    if MOVER_CURRENT_CLUB:
        bonus26 = bonus26.where(~ism, cc["cc_bonus"])
    p["bonus_w"] = mins26 / (mins26 + BONUS_M0) if BONUS_M0 > 0 else mins26 * 0.0 + 1.0
    p["bonus_90_cur"] = bonus26 / m90_26
    for c in ["g_90", "a_90"]:
        p[c + "_prior"] = p[c] * p["club_move_mult"]
        p[c] = (1 - w) * p[c + "_prior"] + w * cur[c]

    fx = fixtures[fixtures["event"].between(horizon_start, horizon_start + horizon - 1)].copy()
    by_team = {t: fx[(fx["team_h"] == t) | (fx["team_a"] == t)] for t in teams["id"]}

    rows = []
    for _, pl in p.iterrows():
        tid = pl["team"]
        for _, f in by_team[tid].iterrows():
            home = f["team_h"] == tid
            opp = f["team_a"] if home else f["team_h"]
            fdr = f["team_h_difficulty"] if home else f["team_a_difficulty"]
            ha = "home" if home else "away"
            opp_ha = "away" if home else "home"

            # Attacking multiplier. The player's own g_90/a_90 already embeds his
            # team's attacking output averaged across all opponents, so adjusting
            # by our own attack strength again would double-count. Only the
            # fixture-specific parts apply: opponent defence and venue.
            opp_def = ts.loc[opp, f"xgc_{opp_ha}_rel"]
            att_mult = float(opp_def) * (1.08 if home else 0.94)

            # Expected goals conceded by our player's team in this fixture.
            own_def = ts.loc[tid, f"xgc_{ha}"]
            opp_att = ts.loc[opp, f"xg_{opp_ha}_rel"]
            xgc = float(own_def * opp_att)

            # Availability for THIS fixture, not the whole horizon.
            a_g = fixture_avail(pl, int(f["event"]) - horizon_start, f["kickoff_time"])
            k_wk = int(f["event"]) - horizon_start
            lam = START_REC_LAMBDA.get(k_wk, 0.3) if START_RECENCY else 0.0
            ps_fit = pl["p_start_season"] + lam * (pl["p_start_rec"] - pl["p_start_season"])
            p_start_g = min(0.97, max(0.0, ps_fit)) * a_g
            p_cameo_g = min(0.5, max(0.0, (1 - p_start_g) * 0.30 * a_g))
            xmins_g = p_start_g * pl["mins_if_start"] + p_cameo_g * 22

            m90 = xmins_g / 90.0
            pos = pl["pos"]
            p_play = min(1.0, p_start_g + p_cameo_g)
            p_60 = p_start_g * (0.90 if pl["mins_if_start"] > 70 else 0.55)

            xp_apps = p_60 * 2 + (p_play - p_60) * 1
            xp_goals = pl["g_90"] * m90 * att_mult * GOAL_PTS[pos]
            xp_assists = pl["a_90"] * m90 * att_mult * 3
            p_cs = math.exp(-xgc) * p_60  # clean sheet only pays if 60+ minutes
            xp_cs = p_cs * CS_PTS[pos]
            xp_conc = -(xgc * m90 / 2.0) if pos in ("GK", "DEF") else 0.0
            xp_saves = (pl["saves_90"] * m90 / 3.0) if pos == "GK" else 0.0
            xp_defcon = pl["dc_hit"] * p_start_g * 2.0
            xp_bonus = ((1 - pl["bonus_w"]) * pl["bonus_90"] * BONUS_CONFIDENCE * BONUS_POS_TILT[pos]
                        + pl["bonus_w"] * pl["bonus_90_cur"]) * m90
            xp_cards = -pl["yellows_90"] * m90

            rows.append({
                "code": pl["code"], "id": pl["id"], "name": pl["web_name"], "pos": pos,
                "team": tid, "price": pl["price"], "sel": float(pl["selected_by_percent"]),
                "gw": int(f["event"]), "opp": opp, "home": home, "fdr": fdr,
                "xmins": xmins_g, "p_start": p_start_g, "avail_g": a_g, "attack_w": pl["attack_w"],
                "xp": xp_apps + xp_goals + xp_assists + xp_cs + xp_conc + xp_saves
                      + xp_defcon + xp_bonus + xp_cards,
                "xp_att": xp_goals + xp_assists, "xp_cs": xp_cs, "xp_defcon": xp_defcon,
                "xp_bonus": xp_bonus, "xp_apps": xp_apps,
                "status": pl["status"], "news": pl["news"] or "",
            })

    df = pd.DataFrame(rows)
    df["xp"] = df["xp"].clip(lower=0)

    # Season-phase correction. Season-average rates applied to an 8 GW horizon
    # starting at GW1 are biased for players whose scoring rate is not stationary
    # across the season. Cold-start device, retire around GW4-GW6.
    df = phase.apply_phase(df)
    return df, p


if __name__ == "__main__":
    import sys
    # Default the horizon to the next gameweek in meta.json, not GW1.
    try:
        start = int(sys.argv[1]) if len(sys.argv) > 1 else int(json.load(open(D / "meta.json"))["next_event"])
    except (FileNotFoundError, KeyError, ValueError):
        start = 1
    df, p = build(horizon_start=start)
    (ROOT / "out").mkdir(exist_ok=True)
    df.to_parquet(ROOT / "out" / "xp.parquet")
    print(f"2026/27 blends: start alpha {START_ALPHA}, attack M0 {ATTACK_M0:.0f}, "
          f"team blend K {team_blend.BLEND_K}")
    print(f"{len(df):,} player-gameweek rows, GW{df.gw.min()}-{df.gw.max()}")
    if "phase_mult" in df.columns:
        n = (df["phase_mult"] != 1.0).groupby(df["code"]).first().sum()
        print(f"season-phase correction applied to {n} players "
              f"(enabled={phase.PHASE_ENABLED})")
    top = df[df.gw == start].nlargest(20, "xp")
    print(top[["name", "pos", "price", "sel", "opp", "home", "xmins", "xp",
               "xp_att", "xp_cs", "xp_defcon", "xp_bonus"]].round(2).to_string(index=False))
