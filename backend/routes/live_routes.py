import asyncio
import json
import logging
from fastapi import APIRouter, HTTPException, Depends, WebSocket, WebSocketDisconnect
from typing import List, Dict, Any

from ..live.api_client import LiveAPIClient, APIClientError
from ..live.match_service import LiveMatchService
from ..live.intelligence import LiveIntelligenceService
from ..live.activity_db import log_live_match
from ..live.ws_manager import ws_manager

logger = logging.getLogger("backend.live_routes")

router = APIRouter(prefix="/api/live", tags=["live"])

def get_api_client():
    return LiveAPIClient()

def get_match_service(client: LiveAPIClient = Depends(get_api_client)):
    return LiveMatchService(client)
    
def get_intelligence_service(client: LiveAPIClient = Depends(get_api_client)):
    return LiveIntelligenceService(client)


@router.get("/matches", response_model=List[Dict[str, Any]])
def get_live_matches(match_service: LiveMatchService = Depends(get_match_service)):
    """Returns currently live matches."""
    matches = match_service.get_live_matches()
    # Log every seen match into the activity DB (upsert by match_id)
    for m in matches:
        try:
            log_live_match(m)
        except Exception:
            pass
    return matches

@router.get("/match/{match_id}")
def get_live_match_state(
    match_id: str,
    client: LiveAPIClient = Depends(get_api_client)
):
    """
    Returns detailed normalized live match information.
    Enriches the raw normalizer state with convenience fields consumed by the
    frontend live/[matchId]/page.tsx:
      - team_a / team_b          (same as batting_team / bowling_team)
      - batting_team / bowling_team
      - target
      - match_format
      - team_a_score / team_b_score  (formatted score strings for MatchCard)
    """
    try:
        scorecard    = client.get_scorecard(match_id)
        over_history = client.get_over_history(match_id)
        commentary   = client.get_commentary(match_id)

        from ..live.normalizer import normalize_live_data
        state = normalize_live_data(scorecard, over_history, commentary)
        state["match_id"] = match_id

        # Batting/bowling team from the normalizer (used by intelligence/features)
        batting_team = state.get("batting_team") or "Team A"
        bowling_team = state.get("bowling_team") or "Team B"
        target       = state.get("target", 0)

        # ── Build consistent team_a / team_b scores from the scorecard ──────
        # We always extract ALL innings from the scorecard and assign the two
        # teams in innings order (innings 1 team = team_a, innings 2 team = team_b
        # for the first time through; for a match in progress we keep the same
        # team identities as the card uses so both views always agree).
        from ..live.match_service import _extract_innings_scores

        all_innings = _extract_innings_scores(scorecard)

        # Determine the two team names from the scorecard innings (order = inning key)
        sc_raw = scorecard.get("data", {}).get("scorecard", {})
        innings_ordered = sorted(
            [(int(k), v) for k, v in sc_raw.items() if str(k).isdigit() and isinstance(v, dict)],
            key=lambda x: x[0],
        )

        def _team_name(inning_dict: dict) -> str:
            return str(inning_dict.get("team", {}).get("name", "")).strip()

        def _inning_score(inning_dict: dict) -> dict:
            t = inning_dict.get("team", {}) or {}
            return {
                "score":   int(t.get("score",  0) or 0),
                "wickets": int(t.get("wicket", 0) or 0),
                "overs":   str(t.get("over", "0.0") or "0.0"),
            }

        # team_a = innings-1 team, team_b = innings-2 team (consistent with card)
        team_a = ""
        team_b = ""
        team_a_inn: dict | None = None
        team_b_inn: dict | None = None

        if len(innings_ordered) >= 2:
            team_a = _team_name(innings_ordered[0][1])
            team_b = _team_name(innings_ordered[1][1])
            team_a_inn = _inning_score(innings_ordered[0][1])
            team_b_inn = _inning_score(innings_ordered[1][1])
        elif len(innings_ordered) == 1:
            team_a = _team_name(innings_ordered[0][1])
            team_b = bowling_team   # only 1 innings yet — bowling team hasn't batted
            team_a_inn = _inning_score(innings_ordered[0][1])
            team_b_inn = None

        # Fall back to the normalizer's batting/bowling labels if scorecard gave nothing
        if not team_a:
            team_a = batting_team
        if not team_b:
            team_b = bowling_team

        state["team_a"] = team_a
        state["team_b"] = team_b

        # ── Score strings ───────────────────────────────────────────────────
        # Format: "runs/wickets" for completed or in-progress innings,
        # "Yet to bat" if the innings hasn't started.
        def _fmt_inn(inn: dict | None, is_active: bool, active_state: dict) -> tuple[str, str]:
            """Return (score_str, overs_str) for a team."""
            if inn is None:
                return "Yet to bat", ""
            # If this team is currently batting (active innings), prefer the
            # live normalizer's values which are more up-to-date than the scorecard.
            if is_active:
                s = active_state.get("current_score", inn["score"])
                w = active_state.get("current_wickets", inn["wickets"])
                o = str(active_state.get("overs", inn["overs"]))
                return f"{s}/{w}", o
            o = inn["overs"]
            return f"{inn['score']}/{inn['wickets']}", o if o not in ("0", "0.0", "") else ""

        # Determine which team is currently batting from the normalizer's batting_team
        team_a_is_batting = team_a.lower() == batting_team.lower() or (
            batting_team.lower() in team_a.lower() or team_a.lower() in batting_team.lower()
        )
        team_b_is_batting = not team_a_is_batting and (
            team_b.lower() == batting_team.lower() or
            batting_team.lower() in team_b.lower() or team_b.lower() in batting_team.lower()
        )

        a_score_str, a_overs_str = _fmt_inn(team_a_inn, team_a_is_batting, state)
        b_score_str, b_overs_str = _fmt_inn(team_b_inn, team_b_is_batting, state)

        state["team_a_score"] = a_score_str
        state["team_a_overs"] = a_overs_str
        state["team_b_score"] = b_score_str
        state["team_b_overs"] = b_overs_str

        # Keep batting_team / bowling_team for the intelligence/feature-adapter
        state["batting_team"] = batting_team
        state["bowling_team"] = bowling_team

        # target stays from normalizer

        # Real innings length derived from the live feed (falls back to T20).
        mo = int(state.get("max_overs", 0) or 0)
        state["max_overs"] = mo
        state["match_format"] = "ODI" if mo >= 40 else "T20"

        return state
    except APIClientError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error normalizing match state: {e}")

@router.get("/match/{match_id}/intelligence")
def get_match_intelligence(
    match_id: str,
    intel_service: LiveIntelligenceService = Depends(get_intelligence_service)
):
    """
    Returns live state + momentum prediction + win prediction.
    """
    result = intel_service.get_live_intelligence(match_id)
    if "error" in result:
        status = 502 if result["error"] == "API Error" else 500
        raise HTTPException(status_code=status, detail=result.get("details", result["error"]))
    return result


@router.websocket("/ws/{match_id}")
async def live_websocket_endpoint(
    websocket: WebSocket,
    match_id: str,
):
    """
    WebSocket endpoint for real-time live match intelligence streaming.
    Clients receive an immediate initial payload and live updates/heartbeats.
    """
    await ws_manager.connect(match_id, websocket)
    intel_service = LiveIntelligenceService()
    try:
        # Send initial match intelligence payload immediately
        try:
            intel = intel_service.get_live_intelligence(match_id)
            await websocket.send_json({
                "type": "initial_state",
                "match_id": match_id,
                "data": intel,
            })
        except Exception as e:
            logger.warning(f"Failed to send initial intelligence over WebSocket for {match_id}: {e}")
            await websocket.send_json({
                "type": "error",
                "match_id": match_id,
                "detail": str(e),
            })

        # Keep connection open, handle client requests and push periodic updates
        while True:
            try:
                # Wait for client messages with 10s timeout
                data = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
                try:
                    payload = json.loads(data)
                    action = payload.get("action")
                    if action == "refresh":
                        intel = intel_service.get_live_intelligence(match_id)
                        await websocket.send_json({
                            "type": "refresh",
                            "match_id": match_id,
                            "data": intel,
                        })
                    elif action == "ping":
                        await websocket.send_json({"type": "pong"})
                except Exception as parse_err:
                    logger.debug(f"Non-JSON or invalid client message: {parse_err}")
            except asyncio.TimeoutError:
                # Heartbeat / live poll push
                try:
                    intel = intel_service.get_live_intelligence(match_id)
                    await websocket.send_json({
                        "type": "update",
                        "match_id": match_id,
                        "data": intel,
                    })
                except Exception:
                    await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        await ws_manager.disconnect(match_id, websocket)
    except Exception as e:
        logger.info(f"WebSocket closed for {match_id}: {e}")
        await ws_manager.disconnect(match_id, websocket)

