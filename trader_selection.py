"""
Selection tool for Binance Futures Copy Trading lead traders.

Run this locally, not on a cloud/datacenter box — Binance's web edge blocks
those IPs on these endpoints. This hits undocumented endpoints that
binance.com's own leaderboard page calls; there is no official public API
for leaderboard discovery, so field names/paths can change without notice.
If Binance changes the schema, run with DEBUG_DUMP=1 and inspect the raw
JSON written to debug_raw/ to see what's actually coming back.

This only ranks and shortlists candidates. Following a trader and setting
your own stop-loss/take-profit still has to be done manually in the app —
there's no API for that either.
"""

import json
import os
import time

import requests

BASE_URL = "https://www.binance.com/bapi/futures"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Origin": "https://www.binance.com",
    "Referer": "https://www.binance.com/en/futures-activity/leaderboard",
    "clienttype": "web",
    "lang": "en",
    "csrftoken": "d41d8cd98f00b204e9800998ecf8427e",
}
REQUEST_DELAY_SECONDS = 0.5

TRADE_TYPE = "PERPETUAL"
WEEKS_PER_MONTH = 30 / 7

DEBUG_DUMP = os.getenv("DEBUG_DUMP") == "1"
DEBUG_DIR = "debug_raw"

# Binance has quietly moved some of these from v1/public to v2/private without
# actually requiring a login — just the anonymous cookies a browser picks up
# from visiting binance.com. We prime a session for those cookies and try
# known path variants in order since the "current" one isn't stable.
_session = requests.Session()
_session.headers.update(HEADERS)
_primed = False


def _prime_session():
    global _primed
    if _primed:
        return
    try:
        _session.get(
            "https://www.binance.com/en/futures-activity/leaderboard", timeout=15
        )
    except requests.RequestException:
        pass
    _primed = True


def _dump(name, body):
    if not DEBUG_DUMP:
        return
    os.makedirs(DEBUG_DIR, exist_ok=True)
    safe_name = name.strip("/").replace("/", "_")
    with open(f"{DEBUG_DIR}/{safe_name}_{int(time.time() * 1000)}.json", "w") as f:
        json.dump(body, f, indent=2)


def _post_variants(paths, payload):
    _prime_session()
    last_error = None
    for path in paths:
        try:
            resp = _session.post(f"{BASE_URL}{path}", json=payload, timeout=15)
        except requests.RequestException as e:
            last_error = e
            continue

        try:
            body = resp.json()
        except ValueError:
            body = {"non_json_body": resp.text[:2000]}
        _dump(f"{path}_{resp.status_code}", body)

        if resp.ok and isinstance(body, dict) and "data" in body:
            return body.get("data") or []

        last_error = RuntimeError(
            f"{path} -> HTTP {resp.status_code}: {json.dumps(body)[:500]}"
        )

    raise last_error or RuntimeError(f"All path variants failed for {paths}")


def fetch_leaderboard_rank(period_type, statistics_type="ROI"):
    payload = {
        "tradeType": TRADE_TYPE,
        "statisticsType": statistics_type,
        "periodType": period_type,
        "isShared": True,
        "isTrader": False,
    }
    return _post_variants(
        [
            "/v1/public/future/leaderboard/getLeaderboardRank",
            "/v2/private/future/leaderboard/getLeaderboardRank",
            "/v2/public/future/leaderboard/getLeaderboardRank",
        ],
        payload,
    )


def fetch_base_info(encrypted_uid):
    payload = {"encryptedUid": encrypted_uid, "tradeType": TRADE_TYPE}
    return _post_variants(
        [
            "/v2/public/future/leaderboard/getOtherLeaderboardBaseInfo",
            "/v2/private/future/leaderboard/getOtherLeaderboardBaseInfo",
        ],
        payload,
    )


def fetch_positions(encrypted_uid):
    payload = {"encryptedUid": encrypted_uid, "tradeType": TRADE_TYPE}
    return _post_variants(
        [
            "/v2/private/future/leaderboard/getOtherPosition",
            "/v1/public/future/leaderboard/getOtherPosition",
        ],
        payload,
    )


def score_candidate(weekly_roi, monthly_roi, follower_count, position_shared):
    if weekly_roi <= 0 or monthly_roi <= 0:
        return 0.0, {"reason": "negative or zero ROI in one of the compared windows"}

    # A trader's current weekly ROI can be a one-off spike. Comparing it against
    # the monthly ROI spread evenly across weeks catches that: a steady performer
    # has the two numbers close together, a recent-lucky-streak trader doesn't.
    implied_weekly_from_monthly = monthly_roi / WEEKS_PER_MONTH
    consistency = min(weekly_roi, implied_weekly_from_monthly) / max(
        weekly_roi, implied_weekly_from_monthly
    )

    # Cap the raw ROI's contribution — beyond ~100%/week it's almost always
    # max leverage on a single lucky move, not something repeatable at 20%/week.
    roi_score = min(weekly_roi, 100) / 100

    follower_score = min(follower_count, 500) / 500
    shared_bonus = 1.0 if position_shared else 0.0

    score = 0.40 * roi_score + 0.35 * consistency + 0.15 * follower_score + 0.10 * shared_bonus
    breakdown = {
        "roi_score": round(roi_score, 3),
        "consistency": round(consistency, 3),
        "follower_score": round(follower_score, 3),
        "shared_bonus": shared_bonus,
    }
    return score, breakdown


def profile_url(encrypted_uid):
    return f"https://www.binance.com/en/futures-activity/leaderboard/user?encryptedUid={encrypted_uid}&tradeType={TRADE_TYPE}"


def select_top_traders(top_n=10, candidate_pool_size=50):
    weekly = fetch_leaderboard_rank("WEEKLY")[:candidate_pool_size]
    time.sleep(REQUEST_DELAY_SECONDS)
    monthly = fetch_leaderboard_rank("MONTHLY")[:candidate_pool_size]
    time.sleep(REQUEST_DELAY_SECONDS)

    monthly_by_uid = {e["encryptedUid"]: e for e in monthly}

    # Require presence in both windows: a trader who only shows up on the
    # weekly board but not the monthly one hasn't proven anything yet.
    candidates = [e for e in weekly if e["encryptedUid"] in monthly_by_uid]

    scored = []
    for entry in candidates:
        uid = entry["encryptedUid"]
        monthly_entry = monthly_by_uid[uid]
        score, breakdown = score_candidate(
            weekly_roi=entry.get("roi", 0) * 100,
            monthly_roi=monthly_entry.get("roi", 0) * 100,
            follower_count=entry.get("followerCount", 0),
            position_shared=entry.get("positionShared", False),
        )
        if score <= 0:
            continue
        scored.append(
            {
                "nickName": entry.get("nickName"),
                "encryptedUid": uid,
                "weekly_roi_pct": round(entry.get("roi", 0) * 100, 2),
                "monthly_roi_pct": round(monthly_entry.get("roi", 0) * 100, 2),
                "follower_count": entry.get("followerCount", 0),
                "position_shared": entry.get("positionShared", False),
                "score": round(score, 4),
                "breakdown": breakdown,
                "profile_url": profile_url(uid),
            }
        )

    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored[:top_n]


if __name__ == "__main__":
    results = select_top_traders()
    if not results:
        print("No candidates passed the filters. Try again later or widen candidate_pool_size.")
    for i, c in enumerate(results, start=1):
        print(f"{i}. {c['nickName']} (score {c['score']})")
        print(f"   weekly ROI {c['weekly_roi_pct']}%  monthly ROI {c['monthly_roi_pct']}%  "
              f"followers {c['follower_count']}  shared {c['position_shared']}")
        print(f"   {c['profile_url']}")
        print("   NOTE: review manually in the Binance app before following — this is a "
              "shortlist, not a recommendation to auto-copy.")
