import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

THEME_DURATION_SECONDS = 90
TOTAL_THEMES = 5

DEFAULT_THEMES = [
    "오늘 가장 설레었던 첫인상 포인트는?",
    "요즘 나를 웃게 만드는 최애 취미나 음식은?",
    "주말에 함께 가면 좋을 마법 같은 데이트 코스는?",
    "상대방에게 꼭 해주고 싶은 달콤한 한마디는?",
    "오늘 밤, 가장 마음이 끌리는 사람은 누구일까요?",
]

app = FastAPI(title="Festival Blind Lounge")


class JoinRequest(BaseModel):
    room_id: str = "main"
    nickname: str
    gender: str


class ThemesRequest(BaseModel):
    room_id: str = "main"
    themes: List[str]


class VoteRequest(BaseModel):
    room_id: str = "main"
    voter_id: str
    target_id: str


class RoomState:
    def __init__(self, room_id: str):
        self.room_id = room_id
        self.phase: str = "lobby"
        self.participants: Dict[str, dict] = {}
        self.themes: List[str] = list(DEFAULT_THEMES)
        self.current_theme_index: int = 0
        self.theme_remaining_sec: int = THEME_DURATION_SECONDS
        self.votes: Dict[str, str] = {}
        self.result_summary: Optional[dict] = None
        self.logs: List[dict] = []
        self.timer_task: Optional[asyncio.Task] = None

    def format_display_name(self, nickname: str, gender: str) -> str:
        prefix = "[남]" if gender == "M" else "[여]"
        return f"{prefix} {nickname.strip()}"

    def add_log(self, event_type: str, detail: str):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "room_id": self.room_id,
            "phase": self.phase,
            "type": event_type,
            "detail": detail,
        }
        self.logs.append(entry)

        log_file = LOG_DIR / f"room_{self.room_id}.jsonl"
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def snapshot(self) -> dict:
        edges = []

        for voter_id, target_id in self.votes.items():
            voter = self.participants.get(voter_id)
            target = self.participants.get(target_id)

            if voter and target:
                mutual = (
                    self.votes.get(target_id) == voter_id
                    and voter["gender"] != target["gender"]
                )

                edges.append({
                    "from_id": voter_id,
                    "from_name": voter["display_name"],
                    "from_gender": voter["gender"],
                    "to_id": target_id,
                    "to_name": target["display_name"],
                    "to_gender": target["gender"],
                    "mutual": mutual,
                })

        current_theme = (
            self.themes[self.current_theme_index]
            if 0 <= self.current_theme_index < len(self.themes)
            else ""
        )

        return {
            "room_id": self.room_id,
            "phase": self.phase,
            "participants": list(self.participants.values()),
            "themes": self.themes,
            "current_theme": current_theme,
            "current_theme_index": self.current_theme_index,
            "theme_step": self.current_theme_index + 1,
            "total_theme_steps": len(self.themes) if self.themes else TOTAL_THEMES,
            "theme_remaining_sec": self.theme_remaining_sec,
            "theme_duration_sec": THEME_DURATION_SECONDS,
            "votes": self.votes,
            "votes_count": len(self.votes),
            "edges": edges,
            "result": self.result_summary,
        }

    def reset_to_initial(self):
        if self.timer_task and not self.timer_task.done():
            self.timer_task.cancel()

        self.timer_task = None
        self.add_log("RESET", "방 상태가 초기 상태로 복귀되었습니다.")

        self.phase = "lobby"
        self.participants.clear()
        self.current_theme_index = 0
        self.theme_remaining_sec = THEME_DURATION_SECONDS
        self.votes.clear()
        self.result_summary = None


rooms: Dict[str, RoomState] = {"main": RoomState("main")}
connections: Dict[str, List[WebSocket]] = {"main": []}


def get_room(room_id: str) -> RoomState:
    key = (room_id or "main").strip()

    if key not in rooms:
        rooms[key] = RoomState(key)
        connections[key] = []

    return rooms[key]


async def broadcast(room: RoomState):
    payload = json.dumps(
        {"type": "state", "data": room.snapshot()},
        ensure_ascii=False
    )

    dead: List[WebSocket] = []

    for ws in connections.get(room.room_id, []):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)

    for ws in dead:
        if ws in connections.get(room.room_id, []):
            connections[room.room_id].remove(ws)


async def run_themes_loop(room: RoomState):
    """5개의 테마를 각각 90초씩 순차 진행"""

    try:
        total = min(len(room.themes), TOTAL_THEMES)

        if total == 0:
            room.phase = "voting"
            await broadcast(room)
            return

        for idx in range(total):
            room.phase = "themes"
            room.current_theme_index = idx
            room.theme_remaining_sec = THEME_DURATION_SECONDS

            room.add_log(
                "THEME_START",
                f"테마 {idx + 1}/{total} 시작: {room.themes[idx]}"
            )

            await broadcast(room)

            while room.theme_remaining_sec > 0:
                await asyncio.sleep(1)
                room.theme_remaining_sec -= 1

                if (
                    room.theme_remaining_sec % 5 == 0
                    or room.theme_remaining_sec <= 5
                ):
                    await broadcast(room)

        room.phase = "voting"
        room.add_log(
            "PHASE_VOTING",
            "5개 테마 진행 종료, 이성 호감 투표 시작"
        )
        await broadcast(room)

    except asyncio.CancelledError:
        pass


def compute_results(room: RoomState) -> dict:
    """왕, 여왕, 이성 간 상호 호감 커플 집계"""

    vote_counts: Dict[str, int] = {
        uid: 0 for uid in room.participants
    }

    for _, target_id in room.votes.items():
        if target_id in vote_counts:
            vote_counts[target_id] += 1

    male_candidates = sorted(
        [
            {
                **p,
                "votes": vote_counts.get(p["id"], 0)
            }
            for p in room.participants.values()
            if p["gender"] == "M"
        ],
        key=lambda x: x["votes"],
        reverse=True,
    )

    female_candidates = sorted(
        [
            {
                **p,
                "votes": vote_counts.get(p["id"], 0)
            }
            for p in room.participants.values()
            if p["gender"] == "F"
        ],
        key=lambda x: x["votes"],
        reverse=True,
    )

    kings = (
        [
            c for c in male_candidates
            if c["votes"] == male_candidates[0]["votes"]
        ]
        if male_candidates and male_candidates[0]["votes"] > 0
        else []
    )

    queens = (
        [
            c for c in female_candidates
            if c["votes"] == female_candidates[0]["votes"]
        ]
        if female_candidates and female_candidates[0]["votes"] > 0
        else []
    )

    couples = []
    seen_pairs = set()

    for a_id, b_id in room.votes.items():
        if room.votes.get(b_id) == a_id and a_id != b_id:
            p_a = room.participants.get(a_id)
            p_b = room.participants.get(b_id)

            if p_a and p_b and p_a["gender"] != p_b["gender"]:
                pair_key = tuple(sorted([a_id, b_id]))

                if pair_key not in seen_pairs:
                    seen_pairs.add(pair_key)

                    male_p = p_a if p_a["gender"] == "M" else p_b
                    female_p = p_b if p_a["gender"] == "M" else p_a

                    couples.append({
                        "male": male_p,
                        "female": female_p,
                        "label": (
                            f"{male_p['display_name']} ♥ "
                            f"{female_p['display_name']}"
                        ),
                    })

    return {
        "kings": kings,
        "queens": queens,
        "couples": couples,
        "male_ranking": male_candidates,
        "female_ranking": female_candidates,
    }
    @app.post("/api/join")
async def join_room(req: JoinRequest):
    if req.gender not in ("M", "F"):
        raise HTTPException(
            status_code=400,
            detail="성별은 'M' 또는 'F'여야 합니다."
        )

    if not req.nickname.strip():
        raise HTTPException(
            status_code=400,
            detail="닉네임을 입력해 주세요."
        )

    room = get_room(req.room_id)
    user_id = str(uuid.uuid4())[:8]
    display_name = room.format_display_name(req.nickname, req.gender)

    user = {
        "id": user_id,
        "nickname": req.nickname.strip(),
        "gender": req.gender,
        "display_name": display_name,
    }

    room.participants[user_id] = user
    room.add_log("JOIN", f"{display_name} ({user_id}) 입장")

    await broadcast(room)

    return {
        "user": user,
        "state": room.snapshot()
    }


@app.post("/api/set-themes")
async def set_themes(req: ThemesRequest):
    """관리자가 입력한 5개의 테마 저장"""

    room = get_room(req.room_id)
    cleaned = [
        t.strip()
        for t in req.themes
        if t and t.strip()
    ]

    if len(cleaned) != TOTAL_THEMES:
        raise HTTPException(
            status_code=400,
            detail="5개의 테마를 모두 입력해 주세요."
        )

    room.themes = cleaned
    room.add_log(
        "THEMES_UPDATED",
        f"5개 테마 등록 완료: {cleaned}"
    )

    await broadcast(room)

    return {
        "themes": room.themes,
        "state": room.snapshot()
    }


@app.post("/api/start-themes/{room_id}")
async def start_themes(room_id: str):
    """5개의 테마를 각각 90초씩 순차 진행"""

    room = get_room(room_id)

    if len(room.themes) != TOTAL_THEMES:
        raise HTTPException(
            status_code=400,
            detail="먼저 5개의 테마를 저장해 주세요."
        )

    if room.timer_task and not room.timer_task.done():
        room.timer_task.cancel()

    room.votes.clear()
    room.result_summary = None

    room.timer_task = asyncio.create_task(
        run_themes_loop(room)
    )

    return {
        "ok": True,
        "state": room.snapshot()
    }


@app.post("/api/vote")
async def submit_vote(req: VoteRequest):
    """이성 참가자 중 가장 호감 가는 상대 1명에게 투표"""

    room = get_room(req.room_id)

    voter = room.participants.get(req.voter_id)
    target = room.participants.get(req.target_id)

    if room.phase != "voting":
        raise HTTPException(
            status_code=400,
            detail="현재는 투표 시간이 아닙니다."
        )

    if not voter or not target:
        raise HTTPException(
            status_code=404,
            detail="참가자 정보를 찾을 수 없습니다."
        )

    if req.voter_id == req.target_id:
        raise HTTPException(
            status_code=400,
            detail="본인에게는 투표할 수 없습니다."
        )

    if voter["gender"] == target["gender"]:
        raise HTTPException(
            status_code=400,
            detail="이성 참가자에게만 투표할 수 있습니다."
        )

    if req.voter_id in room.votes:
        raise HTTPException(
            status_code=400,
            detail="이미 투표를 완료했습니다."
        )

    room.votes[req.voter_id] = req.target_id

    room.add_log(
        "VOTE",
        f"{voter['display_name']} -> {target['display_name']} 투표"
    )

    eligible_voters = sum(
        1
        for p in room.participants.values()
        if any(
            q["gender"] != p["gender"]
            for q in room.participants.values()
        )
    )

    if len(room.votes) >= eligible_voters:
        room.result_summary = compute_results(room)
        room.phase = "result"

        room.add_log(
            "RESULT",
            "왕/여왕 및 상호 이성 커플 집계 완료"
        )

    await broadcast(room)

    return {
        "ok": True,
        "state": room.snapshot()
    }


@app.post("/api/finalize-vote/{room_id}")
async def finalize_vote(room_id: str):
    """관리자가 투표를 마감하고 결과 집계"""

    room = get_room(room_id)

    room.result_summary = compute_results(room)
    room.phase = "result"

    room.add_log(
        "RESULT",
        "관리자 마감으로 왕/여왕 및 상호 이성 커플 집계 완료"
    )

    await broadcast(room)

    return {
        "ok": True,
        "result": room.result_summary,
        "state": room.snapshot()
    }


@app.post("/api/finish/{room_id}")
async def finish_and_reset(room_id: str):
    """최종 결과 확인 후 초기 상태로 복귀"""

    room = get_room(room_id)

    room.add_log(
        "APP_FINISHED",
        "최종 결과 및 호감 관계도 확인 후 앱 마무리 및 초기 상태 복귀"
    )

    room.reset_to_initial()
    room.phase = "finished"

    await broadcast(room)

    await asyncio.sleep(2.5)

    room.phase = "lobby"
    await broadcast(room)

    return {
        "ok": True,
        "state": room.snapshot()
    }


@app.post("/api/reset/{room_id}")
async def reset_room(room_id: str):
    """초기 상태로 복귀"""

    room = get_room(room_id)
    room.reset_to_initial()

    await broadcast(room)

    return {
        "ok": True,
        "state": room.snapshot()
    }


@app.get("/api/admin/logs/{room_id}")
async def get_admin_logs(room_id: str):
    room = get_room(room_id)

    return {
        "room_id": room.room_id,
        "logs": room.logs,
        "state": room.snapshot()
    }


@app.websocket("/ws/{room_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str):
    room = get_room(room_id)

    await websocket.accept()
    connections[room.room_id].append(websocket)

    await websocket.send_text(
        json.dumps(
            {"type": "state", "data": room.snapshot()},
            ensure_ascii=False
        )
    )

    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)

            if msg.get("type") == "ping":
                await websocket.send_text(
                    json.dumps({"type": "pong"})
                )

    except WebSocketDisconnect:
        if websocket in connections.get(room.room_id, []):
            connections[room.room_id].remove(websocket)


USER_HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>마법의 축제 블라인드 라운지</title>
  <style>
    * { box-sizing: border-box; }

    body {
      margin: 0;
      min-height: 100vh;
      font-family: "Pretendard", "Noto Sans KR", sans-serif;
      color: #f8f6ff;
      background:
        radial-gradient(circle at 20% 20%, rgba(255, 110, 199, 0.28), transparent 45%),
        radial-gradient(circle at 80% 15%, rgba(123, 97, 255, 0.35), transparent 50%),
        radial-gradient(circle at 50% 85%, rgba(72, 229, 255, 0.22), transparent 55%),
        linear-gradient(160deg, #0b071d 0%, #190d38 48%, #09152b 100%);
      overflow-x: hidden;
      position: relative;
    }

    .magic-sky {
      position: fixed;
      inset: 0;
      pointer-events: none;
      z-index: 0;
      overflow: hidden;
    }

    .magic-orb {
      position: absolute;
      border-radius: 50%;
      filter: blur(48px);
      opacity: 0.45;
      animation: floatOrb 9s ease-in-out infinite alternate;
    }

    .orb-1 {
      width: 280px;
      height: 280px;
      background: #ff6ec7;
      top: 8%;
      left: 10%;
    }

    .orb-2 {
      width: 340px;
      height: 340px;
      background: #7b61ff;
      bottom: 10%;
      right: 8%;
      animation-delay: -3s;
    }

    .orb-3 {
      width: 220px;
      height: 220px;
      background: #67e8f9;
      top: 52%;
      left: 55%;
      animation-delay: -5s;
    }

    .floating-heart {
      position: absolute;
      bottom: -40px;
      color: rgba(255, 158, 216, 0.78);
      text-shadow: 0 0 14px rgba(255, 110, 199, 0.85);
      animation: riseHeart linear infinite;
      user-select: none;
    }

    @keyframes floatOrb {
      0% { transform: translate(0, 0) scale(1); }
      100% { transform: translate(24px, -28px) scale(1.12); }
    }

    @keyframes riseHeart {
      0% {
        transform: translateY(0) translateX(0) scale(0.85) rotate(-8deg);
        opacity: 0;
      }
      15% { opacity: 0.85; }
      80% { opacity: 0.7; }
      100% {
        transform: translateY(-110vh) translateX(28px) scale(1.15) rotate(12deg);
        opacity: 0;
      }
    }

    @keyframes cuteBob {
      0%, 100% { transform: translateY(0px); }
      50% { transform: translateY(-6px); }
    }

    .container {
      position: relative;
      z-index: 1;
      max-width: 800px;
      margin: 36px auto;
      padding: 0 18px 48px;
    }

    .hero-title {
      text-align: center;
      margin-bottom: 24px;
    }

    .hero-title h1 {
      margin: 0;
      font-size: 2rem;
      text-shadow: 0 0 24px rgba(196, 148, 255, 0.65);
    }

    .hero-title p {
      margin: 8px 0 0;
      color: #d9d0ff;
      font-size: 0.96rem;
    }

    .glass-card {
      background: rgba(22, 16, 48, 0.62);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      border: 1px solid rgba(255, 255, 255, 0.2);
      border-radius: 24px;
      padding: 24px;
      margin-bottom: 18px;
      box-shadow: 0 16px 40px rgba(4, 2, 16, 0.48);
    }

    .glass-card h2 {
      margin-top: 0;
      font-size: 1.25rem;
      color: #ffe6fa;
    }

    .row-controls {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
    }

    input, select {
      padding: 11px 14px;
      border-radius: 14px;
      border: 1px solid rgba(255, 255, 255, 0.25);
      background: rgba(12, 9, 28, 0.75);
      color: #fff;
      font-size: 0.98rem;
    }

    button {
      padding: 11px 18px;
      border-radius: 14px;
      border: 1px solid rgba(255, 200, 240, 0.45);
      background: linear-gradient(135deg, rgba(255, 110, 199, 0.45), rgba(123, 97, 255, 0.55));
      color: #fff;
      font-weight: 600;
      cursor: pointer;
    }

    .badge {
      display: inline-block;
      padding: 6px 12px;
      margin: 5px 6px 0 0;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.14);
      border: 1px solid rgba(255, 255, 255, 0.22);
      font-size: 0.92rem;
    }

    .cute-theme-stage {
      background: linear-gradient(145deg, rgba(255, 166, 224, 0.22), rgba(173, 150, 255, 0.22));
      border: 2px dashed rgba(255, 210, 242, 0.65);
      border-radius: 28px;
      padding: 34px 24px;
      text-align: center;
      animation: cuteBob 3.2s ease-in-out infinite;
    }

    .cute-chip-row {
      display: flex;
      justify-content: center;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 16px;
    }

    .cute-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 14px;
      border-radius: 999px;
      background: rgba(255, 228, 247, 0.22);
      border: 1px solid rgba(255, 228, 247, 0.55);
      color: #fff2fc;
      font-size: 0.9rem;
      font-weight: 600;
    }

    .cute-theme-text {
      margin: 12px auto 0;
      max-width: 620px;
      font-size: 1.45rem;
      line-height: 1.5;
      font-weight: 700;
      color: #ffffff;
      text-shadow: 0 2px 16px rgba(255, 130, 210, 0.55);
    }

    .cute-subnote {
      margin-top: 14px;
      font-size: 0.9rem;
      color: #f3e4ff;
    }

    .vote-grid {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 12px;
    }

    svg.graph-svg {
      width: 100%;
      height: 320px;
      display: block;
      margin-top: 14px;
      background: rgba(8, 6, 22, 0.72);
      border-radius: 14px;
      border: 1px solid rgba(255, 255, 255, 0.16);
    }
  </style>
</head>
<body>
  <div class="magic-sky" aria-hidden="true">
    <div class="magic-orb orb-1"></div>
    <div class="magic-orb orb-2"></div>
    <div class="magic-orb orb-3"></div>

    <span class="floating-heart" style="left:8%; font-size:20px; animation-duration:11s; animation-delay:0s;">♥</span>
    <span class="floating-heart" style="left:21%; font-size:28px; animation-duration:14s; animation-delay:-4s;">♡</span>
    <span class="floating-heart" style="left:36%; font-size:18px; animation-duration:10s; animation-delay:-2s;">♥</span>
    <span class="floating-heart" style="left:53%; font-size:26px; animation-duration:13s; animation-delay:-7s;">♥</span>
    <span class="floating-heart" style="left:69%; font-size:22px; animation-duration:12s; animation-delay:-5s;">♡</span>
    <span class="floating-heart" style="left:84%; font-size:30px; animation-duration:15s; animation-delay:-9s;">♥</span>
  </div>

  <main class="container">
    <header class="hero-title">
      <h1>✨ 마법의 축제 블라인드 라운지 ✨</h1>
      <p>
        하트와 별빛이 흐르는 공간에서 5개의 테마와 이성 투표로
        오늘의 왕과 여왕, 커플을 만나보세요.
      </p>
    </header>

    <section id="lobby-box" class="glass-card">
      <h2>1. 입장 및 성별 선택</h2>

      <div class="row-controls">
        <input id="nickname" placeholder="닉네임 입력" />

        <select id="gender">
          <option value="M">남자</option>
          <option value="F">여자</option>
        </select>

        <button onclick="joinRoom()">방 입장하기</button>
      </div>

      <div id="participants-list" style="margin-top:14px;"></div>
    </section>

    <section id="themes-box" class="glass-card" style="display:none;">
      <div class="cute-theme-stage">
        <div class="cute-chip-row">
          <span class="cute-pill">
            🎀 테마 <span id="theme-counter">1 / 5</span>
          </span>
        </div>

        <div id="theme-question" class="cute-theme-text">
          테마를 불러오는 중이에요...
        </div>

        <div class="cute-subnote">
          🌸 마음속으로 살포시 생각을 정리해 보아요 🌸
        </div>
      </div>
    </section>

    <section id="voting-box" class="glass-card" style="display:none;">
      <h2>3. 가장 호감 가는 이성에게 투표</h2>
      <div id="opposite-list" class="vote-grid"></div>
    </section>

    <section id="result-box" class="glass-card" style="display:none;">
      <h2>4. 소개팅의 왕 · 여왕 · 커플 & 호감 관계도</h2>

      <div id="king-queen-result"></div>

      <svg id="user-graph" class="graph-svg" viewBox="0 0 760 320"></svg>

      <div style="margin-top:16px;">
        <button onclick="finishFromUser()">확인 후 앱 마무리</button>
      </div>
    </section>

    <section id="finished-box" class="glass-card" style="display:none; text-align:center;">
      <h2>✨ 오늘의 축제가 마무리되었습니다 ✨</h2>
      <p>참여해 주셔서 감사합니다. 잠시 후 초기 화면으로 돌아갑니다.</p>
    </section>
  </main>

  <script>
    let me = null;
    let latestState = null;

    const ws = new WebSocket(
      `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/main`
    );

    async function joinRoom() {
      const nickname = document.getElementById('nickname').value;
      const gender = document.getElementById('gender').value;

      const res = await fetch('/api/join', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          room_id: 'main',
          nickname,
          gender
        })
      });

      const data = await res.json();

      if (res.ok) {
        me = data.user;

        if (latestState) {
          renderUserState(latestState);
        }
      } else {
        alert(data.detail || '입장 중 오류가 발생했습니다.');
      }
    }


    async function sendVote(targetId) {
      if (!me) {
        return alert('먼저 입장해 주세요.');
      }

      const res = await fetch('/api/vote', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          room_id: 'main',
          voter_id: me.id,
          target_id: targetId
        })
      });

      const data = await res.json();

      if (!res.ok) {
        alert(data.detail || '투표 중 오류가 발생했습니다.');
      }
    }


    async function finishFromUser() {
      await fetch('/api/finish/main', {
        method: 'POST'
      });

      me = null;
    }


    function renderGraph(svgEl, participants, edges) {
      svgEl.innerHTML = '';

      if (!participants.length) {
        return;
      }

      const cx = 380;
      const cy = 160;
      const rx = 240;
      const ry = 105;

      const coords = {};

      participants.forEach((p, idx) => {
        const angle =
          (2 * Math.PI * idx) / participants.length - Math.PI / 2;

        coords[p.id] = {
          x: cx + rx * Math.cos(angle),
          y: cy + ry * Math.sin(angle),
          p
        };
      });

      const defs = document.createElementNS(
        'http://www.w3.org/2000/svg',
        'defs'
      );

      defs.innerHTML = `
        <marker id="u-arrow-one" markerWidth="8" markerHeight="8"
          refX="18" refY="3" orient="auto">
          <path d="M0,0 L0,6 L8,3 z" fill="#b794f4" />
        </marker>

        <marker id="u-arrow-mutual" markerWidth="8" markerHeight="8"
          refX="18" refY="3" orient="auto">
          <path d="M0,0 L0,6 L8,3 z" fill="#ff79c6" />
        </marker>
      `;

      svgEl.appendChild(defs);

      edges.forEach((e) => {
        const a = coords[e.from_id];
        const b = coords[e.to_id];

        if (!a || !b) {
          return;
        }

        const line = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'line'
        );

        line.setAttribute('x1', a.x);
        line.setAttribute('y1', a.y);
        line.setAttribute('x2', b.x);
        line.setAttribute('y2', b.y);

        line.setAttribute(
          'stroke',
          e.mutual ? '#ff79c6' : '#b794f4'
        );

        line.setAttribute(
          'stroke-width',
          e.mutual ? '3.2' : '1.8'
        );

        line.setAttribute(
          'stroke-dasharray',
          e.mutual ? 'none' : '5,4'
        );

        line.setAttribute(
          'marker-end',
          e.mutual
            ? 'url(#u-arrow-mutual)'
            : 'url(#u-arrow-one)'
        );

        svgEl.appendChild(line);
      });

      Object.values(coords).forEach(({ x, y, p }) => {
        const g = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'g'
        );

        const circle = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'circle'
        );

        circle.setAttribute('cx', x);
        circle.setAttribute('cy', y);
        circle.setAttribute('r', '20');

        circle.setAttribute(
          'fill',
          p.gender === 'M' ? '#3b82f6' : '#ec4899'
        );

        circle.setAttribute('stroke', '#fff');
        circle.setAttribute('stroke-width', '2');

        const label = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'text'
        );

        label.setAttribute('x', x);
        label.setAttribute('y', y + 34);
        label.setAttribute('text-anchor', 'middle');
        label.setAttribute('fill', '#fff');
        label.setAttribute('font-size', '12');
        label.textContent = p.display_name;

        g.appendChild(circle);
        g.appendChild(label);

        svgEl.appendChild(g);
      });
    }


    function renderUserState(s) {
      document.getElementById('lobby-box').style.display =
        s.phase === 'lobby' ? 'block' : 'none';

      document.getElementById('themes-box').style.display =
        s.phase === 'themes' ? 'block' : 'none';

      document.getElementById('voting-box').style.display =
        s.phase === 'voting' ? 'block' : 'none';

      document.getElementById('result-box').style.display =
        s.phase === 'result' ? 'block' : 'none';

      document.getElementById('finished-box').style.display =
        s.phase === 'finished' ? 'block' : 'none';


      document.getElementById('participants-list').innerHTML =
        (s.participants || [])
          .map(p => `<span class="badge">${p.display_name}</span>`)
          .join('');


      if (s.phase === 'themes') {
        document.getElementById('theme-counter').textContent =
          `${s.theme_step} / ${s.total_theme_steps}`;

        document.getElementById('theme-question').textContent =
          s.current_theme || '';
      }


      if (s.phase === 'voting') {
        if (!me) {
          document.getElementById('opposite-list').innerHTML =
            '<p>투표하려면 먼저 입장해 주세요.</p>';
        } else {
          const opp = (s.participants || []).filter(
            p => p.gender !== me.gender
          );

          const alreadyVoted = Object.prototype.hasOwnProperty.call(
            s.votes || {},
            me.id
          );

          document.getElementById('opposite-list').innerHTML =
            alreadyVoted
              ? '<p>투표를 완료했습니다. 결과를 기다려 주세요.</p>'
              : (
                  opp.length
                    ? opp.map(
                        p => `<button onclick="sendVote('${p.id}')">♥ ${p.display_name} 에게 투표</button>`
                      ).join('')
                    : '<p>투표 가능한 이성 참가자가 없습니다.</p>'
                );
        }
      }


      if (s.phase === 'result' && s.result) {
        const kings = s.result.kings
          .map(k => k.display_name)
          .join(', ') || '해당 없음';

        const queens = s.result.queens
          .map(q => q.display_name)
          .join(', ') || '해당 없음';

        const couples = s.result.couples
          .map(c => c.label)
          .join(', ') || '성사된 커플 없음';

        document.getElementById('king-queen-result').innerHTML = `
          <p><strong>👑 소개팅의 왕:</strong> ${kings}</p>
          <p><strong>👸 소개팅의 여왕:</strong> ${queens}</p>
          <p><strong>💞 성사된 커플:</strong> ${couples}</p>
        `;

        renderGraph(
          document.getElementById('user-graph'),
          s.participants || [],
          s.edges || []
        );
      }
    }


    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);

      if (msg.type !== 'state') {
        return;
      }

      latestState = msg.data;
      renderUserState(latestState);
    };
  </script>
</body>
</html>
"""
ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>관리자 - 마법의 축제 블라인드 라운지</title>

  <style>
    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      min-height: 100vh;
      font-family: "Pretendard", "Noto Sans KR", sans-serif;
      color: #f8f6ff;
      background:
        radial-gradient(circle at 18% 18%, rgba(255, 110, 199, 0.24), transparent 45%),
        radial-gradient(circle at 82% 20%, rgba(123, 97, 255, 0.32), transparent 50%),
        linear-gradient(155deg, #090617 0%, #170c33 55%, #091326 100%);
    }

    .wrap {
      max-width: 960px;
      margin: 28px auto;
      padding: 0 18px 48px;
    }

    .card {
      background: rgba(20, 15, 44, 0.72);
      backdrop-filter: blur(12px);
      border: 1px solid rgba(255, 255, 255, 0.18);
      border-radius: 22px;
      padding: 20px;
      margin-bottom: 16px;
    }

    h1, h2 {
      margin-top: 0;
    }

    .theme-inputs {
      display: grid;
      grid-template-columns: 1fr;
      gap: 10px;
      margin-top: 10px;
    }

    .theme-row {
      display: flex;
      align-items: center;
      gap: 10px;
      background: rgba(255, 200, 240, 0.08);
      border: 1px solid rgba(255, 210, 242, 0.28);
      border-radius: 16px;
      padding: 10px 12px;
    }

    .theme-tag {
      padding: 5px 10px;
      border-radius: 999px;
      background: rgba(255, 145, 214, 0.25);
      color: #ffe8f7;
      font-weight: 700;
      font-size: 0.85rem;
      white-space: nowrap;
    }

    .theme-row input {
      flex: 1;
      padding: 9px 12px;
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.22);
      background: rgba(10, 8, 24, 0.75);
      color: #fff;
      font-size: 0.95rem;
    }

    .btn-row {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 14px;
      align-items: center;
    }

    button {
      padding: 10px 16px;
      border-radius: 14px;
      border: 1px solid rgba(255, 200, 240, 0.4);
      background: linear-gradient(135deg, rgba(255, 110, 199, 0.42), rgba(123, 97, 255, 0.52));
      color: #fff;
      font-weight: 600;
      cursor: pointer;
    }

    .badge {
      display: inline-block;
      padding: 5px 11px;
      margin: 4px 6px 0 0;
      border-radius: 999px;
      background: rgba(255,255,255,0.14);
      font-size: 0.9rem;
    }

    .highlight-box {
      padding: 14px;
      border-radius: 14px;
      background: rgba(255, 110, 199, 0.14);
      border: 1px solid rgba(255, 180, 230, 0.35);
      margin-top: 10px;
    }

    svg.graph-svg {
      width: 100%;
      max-width: 760px;
      height: 340px;
      display: block;
      margin: 12px auto 0;
      background: rgba(8, 6, 22, 0.72);
      border-radius: 14px;
      border: 1px solid rgba(255,255,255,0.15);
    }
  </style>
</head>

<body>
  <div class="wrap">

    <h1>🎛️ 관리자 제어판 · 마법의 축제 블라인드 라운지</h1>

    <section class="card">
      <h2>1. 5개 슬라이드 테마 입력 (각 90초 순차 진행)</h2>

      <div class="theme-inputs" id="theme-inputs"></div>

      <div class="btn-row">
        <button onclick="saveThemes()">5개 테마 저장</button>
        <button onclick="startThemes()">5개 테마 슬라이드 시작(90초/개)</button>
      </div>
    </section>


    <section class="card">
      <h2>
        2. 진행 상태 및 참가자
        (<span id="phase-label">lobby</span>)
      </h2>

      <div id="admin-participants"></div>

      <div class="btn-row">
        <button onclick="finalizeVote()">
          투표 마감 및 왕·여왕·커플 집계
        </button>

        <button onclick="finishApp()">
          호감 관계도 확인 후 앱 마무리
        </button>
      </div>
    </section>


    <section class="card">
      <h2>3. 소개팅의 왕 · 여왕 · 매칭 커플</h2>

      <div id="admin-winners" class="highlight-box">
        아직 결과가 집계되지 않았습니다.
      </div>
    </section>


    <section class="card">
      <h2>4. 호감 관계 도식화</h2>

      <p style="margin:0; color:#d8ceff; font-size:0.9rem;">
        핑크 양방향선 = 이성 상호 호감(커플)
        · 연보라 화살표 = 단방향 호감 표시
      </p>

      <svg
        id="admin-graph"
        class="graph-svg"
        viewBox="0 0 760 340">
      </svg>
    </section>

  </div>


  <script>
    const defaultAdminThemes = [
      "오늘 가장 설레었던 첫인상 포인트는?",
      "요즘 나를 웃게 만드는 최애 취미나 음식은?",
      "주말에 함께 가면 좋을 마법 같은 데이트 코스는?",
      "상대방에게 꼭 해주고 싶은 달콤한 한마디는?",
      "오늘 밤, 가장 마음이 끌리는 사람은 누구일까요?"
    ];


    const themeInputsBox = document.getElementById('theme-inputs');

    themeInputsBox.innerHTML = defaultAdminThemes.map((val, idx) => `
      <div class="theme-row">
        <span class="theme-tag">🎀 테마 ${idx + 1}</span>

        <input
          id="theme-input-${idx}"
          type="text"
          value="${val}"
          placeholder="${idx + 1}번째 테마를 입력하세요"
        />
      </div>
    `).join('');


    const ws = new WebSocket(
      `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/main`
    );


    function readThemeInputs() {
      const arr = [];

      for (let i = 0; i < 5; i++) {
        arr.push(
          document.getElementById(`theme-input-${i}`).value.trim()
        );
      }

      return arr;
    }


    async function saveThemes() {
      const themes = readThemeInputs();

      if (themes.some(t => !t)) {
        return alert('5개의 테마를 모두 입력해 주세요.');
      }

      const res = await fetch('/api/set-themes', {
        method: 'POST',

        headers: {
          'Content-Type': 'application/json'
        },

        body: JSON.stringify({
          room_id: 'main',
          themes
        })
      });

      const data = await res.json();

      if (!res.ok) {
        alert(data.detail || '테마 저장 실패');
      } else {
        alert('5개 테마가 저장되었습니다.');
      }
    }


    async function startThemes() {
      const res = await fetch(
        '/api/start-themes/main',
        { method: 'POST' }
      );

      const data = await res.json();

      if (!res.ok) {
        alert(data.detail || '테마 시작 실패');
      }
    }


    async function finalizeVote() {
      const res = await fetch(
        '/api/finalize-vote/main',
        { method: 'POST' }
      );

      const data = await res.json();

      if (!res.ok) {
        alert(data.detail || '집계 실패');
      }
    }


    async function finishApp() {
      if (
        !confirm(
          '호감 관계 도식화를 확인하셨나요? 앱을 마무리하고 초기 상태로 돌아갑니다.'
        )
      ) {
        return;
      }

      await fetch('/api/finish/main', {
        method: 'POST'
      });
    }


    function renderGraph(svgEl, participants, edges) {
      svgEl.innerHTML = '';

      if (!participants.length) {
        return;
      }

      const cx = 380;
      const cy = 170;
      const rx = 250;
      const ry = 115;

      const coords = {};

      participants.forEach((p, idx) => {
        const angle =
          (2 * Math.PI * idx) / participants.length - Math.PI / 2;

        coords[p.id] = {
          x: cx + rx * Math.cos(angle),
          y: cy + ry * Math.sin(angle),
          p
        };
      });


      const defs = document.createElementNS(
        'http://www.w3.org/2000/svg',
        'defs'
      );

      defs.innerHTML = `
        <marker id="arrow-one" markerWidth="8" markerHeight="8"
          refX="18" refY="3" orient="auto">
          <path d="M0,0 L0,6 L8,3 z" fill="#b794f4" />
        </marker>

        <marker id="arrow-mutual" markerWidth="8" markerHeight="8"
          refX="18" refY="3" orient="auto">
          <path d="M0,0 L0,6 L8,3 z" fill="#ff79c6" />
        </marker>
      `;

      svgEl.appendChild(defs);


      edges.forEach((e) => {
        const a = coords[e.from_id];
        const b = coords[e.to_id];

        if (!a || !b) {
          return;
        }

        const line = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'line'
        );

        line.setAttribute('x1', a.x);
        line.setAttribute('y1', a.y);
        line.setAttribute('x2', b.x);
        line.setAttribute('y2', b.y);

        line.setAttribute(
          'stroke',
          e.mutual ? '#ff79c6' : '#b794f4'
        );

        line.setAttribute(
          'stroke-width',
          e.mutual ? '3.2' : '1.8'
        );

        line.setAttribute(
          'stroke-dasharray',
          e.mutual ? 'none' : '5,4'
        );

        line.setAttribute(
          'marker-end',
          e.mutual
            ? 'url(#arrow-mutual)'
            : 'url(#arrow-one)'
        );

        svgEl.appendChild(line);
      });


      Object.values(coords).forEach(({ x, y, p }) => {
        const g = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'g'
        );

        const circle = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'circle'
        );

        circle.setAttribute('cx', x);
        circle.setAttribute('cy', y);
        circle.setAttribute('r', '22');

        circle.setAttribute(
          'fill',
          p.gender === 'M' ? '#3b82f6' : '#ec4899'
        );

        circle.setAttribute('stroke', '#ffffff');
        circle.setAttribute('stroke-width', '2');


        const label = document.createElementNS(
          'http://www.w3.org/2000/svg',
          'text'
        );

        label.setAttribute('x', x);
        label.setAttribute('y', y + 36);
        label.setAttribute('text-anchor', 'middle');
        label.setAttribute('fill', '#ffffff');
        label.setAttribute('font-size', '12');
        label.textContent = p.display_name;

        g.appendChild(circle);
        g.appendChild(label);

        svgEl.appendChild(g);
      });
    }


    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);

      if (msg.type !== 'state') {
        return;
      }

      const s = msg.data;

      document.getElementById('phase-label').textContent =
        s.phase;


      if (Array.isArray(s.themes) && s.themes.length === 5) {
        s.themes.forEach((t, idx) => {
          const inp = document.getElementById(`theme-input-${idx}`);

          if (inp && document.activeElement !== inp) {
            inp.value = t;
          }
        });
      }


      document.getElementById('admin-participants').innerHTML =
        (s.participants || [])
          .map(
            p => `<span class="badge">${p.display_name}</span>`
          )
          .join('') || '참가자 없음';


      if (s.result) {
        const kings = s.result.kings
          .map(k => `${k.display_name} (${k.votes}표)`)
          .join(', ') || '없음';

        const queens = s.result.queens
          .map(q => `${q.display_name} (${q.votes}표)`)
          .join(', ') || '없음';

        const couples = s.result.couples
          .map(c => c.label)
          .join(', ') || '성사된 커플 없음';

        document.getElementById('admin-winners').innerHTML = `
          <div>
            <strong>👑 소개팅의 왕:</strong> ${kings}
          </div>

          <div style="margin-top:6px;">
            <strong>👸 소개팅의 여왕:</strong> ${queens}
          </div>

          <div style="margin-top:6px;">
            <strong>💞 매칭 커플(이성 상호 호감):</strong> ${couples}
          </div>
        `;
      }


      renderGraph(
        document.getElementById('admin-graph'),
        s.participants || [],
        s.edges || []
      );
    };

  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index_page():
    return HTMLResponse(USER_HTML)


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return HTMLResponse(ADMIN_HTML)


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))

    uvicorn.run(
        "main:app",
        host=host,
        port=port,
        reload=False
    )
