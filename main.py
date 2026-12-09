python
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

TOTAL_THEMES = 5
DEFAULT_THEMES = [
    "오늘 가장 설레었던 첫인상 포인트는?",
    "요즘 나를 웃게 만드는 최애 취미나 음식은?",
    "주말에 함께 가면 좋을 마법 같은 데이트 코스는?",
    "상대방에게 꼭 해주고 싶은 달콤한 한마디는?",
    "오늘 밤, 가장 마음이 끌리는 사람은 누구일까요?",
]

app = FastAPI(title="Festival Blind Lounge 1:1")


class JoinRequest(BaseModel):
    room_id: str
    nickname: str
    gender: str  # "M" or "F"


class ThemesRequest(BaseModel):
    room_id: str = "main"
    themes: List[str]


class NextThemeDecisionRequest(BaseModel):
    room_id: str
    user_id: str
    decision: str  # "stay" | "leave"


class OfflineDecisionRequest(BaseModel):
    room_id: str
    user_id: str
    want_offline: bool


class RoomState:
    def __init__(self, room_id: str):
        self.room_id = room_id
        # "lobby" | "themes" | "confirm_next" | "offline_choice" | "result" | "aborted" | "finished"
        self.phase: str = "lobby"
        self.participants: Dict[str, dict] = {}
        self.themes: List[str] = list(DEFAULT_THEMES)
        self.current_theme_index: int = 0
        self.next_decisions: Dict[str, str] = {}  # user_id -> "stay" | "leave"
        self.offline_choices: Dict[str, bool] = {}  # user_id -> True | False
        self.result_summary: Optional[dict] = None
        self.logs: List[dict] = []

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
            "next_decisions": self.next_decisions,
            "offline_choices": self.offline_choices,
            "result": self.result_summary,
        }

    def reset_to_initial(self):
        self.add_log("RESET", "방 상태가 초기 상태로 복귀되었습니다.")
        self.phase = "lobby"
        self.participants.clear()
        self.current_theme_index = 0
        self.next_decisions.clear()
        self.offline_choices.clear()
        self.result_summary = None


rooms: Dict[str, RoomState] = {}
connections: Dict[str, List[WebSocket]] = {}
admin_connections: List[WebSocket] = []


def get_room(room_id: str) -> RoomState:
    key = (room_id or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="방 번호를 입력해 주세요.")
    if key not in rooms:
        rooms[key] = RoomState(key)
        connections[key] = []
    return rooms[key]


def all_rooms_snapshot() -> List[dict]:
    return [r.snapshot() for r in rooms.values()]


async def broadcast_admins():
    payload = json.dumps({"type": "rooms_state", "data": all_rooms_snapshot()}, ensure_ascii=False)
    dead: List[WebSocket] = []
    for ws in list(admin_connections):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in admin_connections:
            admin_connections.remove(ws)


async def broadcast(room: RoomState):
    payload = json.dumps({"type": "state", "data": room.snapshot()}, ensure_ascii=False)
    dead: List[WebSocket] = []
    for ws in list(connections.get(room.room_id, [])):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in connections.get(room.room_id, []):
            connections[room.room_id].remove(ws)
    await broadcast_admins()


def compute_offline_results(room: RoomState) -> dict:
    people = list(room.participants.values())
    male = next((p for p in people if p["gender"] == "M"), None)
    female = next((p for p in people if p["gender"] == "F"), None)

    male_want = room.offline_choices.get(male["id"], False) if male else False
    female_want = room.offline_choices.get(female["id"], False) if female else False
    matched = bool(male and female and male_want and female_want)

    return {
        "matched": matched,
        "male": male,
        "female": female,
        "male_want": male_want,
        "female_want": female_want,
        "message": (
            f"💞 축하합니다! {male['display_name']}님과 {female['display_name']}님의 오프라인 만남이 성사되었습니다!"
            if matched
            else "아쉽게도 이번 라운드에서는 오프라인 만남이 성사되지 않았습니다."
        ),
    }


@app.post("/api/join")
async def join_room(req: JoinRequest):
    if req.gender not in ("M", "F"):
        raise HTTPException(status_code=400, detail="성별은 'M' 또는 'F'여야 합니다.")
    if not req.nickname.strip():
        raise HTTPException(status_code=400, detail="닉네임을 입력해 주세요.")
    if not req.room_id.strip():
        raise HTTPException(status_code=400, detail="방 번호를 입력해 주세요.")

    room = get_room(req.room_id)
    if room.phase != "lobby":
        raise HTTPException(
            status_code=400,
            detail="해당 방은 이미 진행 중이거나 종료되었습니다. 다른 방 번호를 입력해 주세요.",
        )

    if len(room.participants) >= 2:
        raise HTTPException(status_code=400, detail="이 방은 이미 남녀 1:1 정원(2명)이 모두 찼습니다.")

    if any(p["gender"] == req.gender for p in room.participants.values()):
        gender_label = "남자" if req.gender == "M" else "여자"
        raise HTTPException(
            status_code=400,
            detail=f"해당 방에는 이미 {gender_label} 참가자가 입장해 있습니다. 다른 방 번호를 이용해 주세요.",
        )

    user_id = str(uuid.uuid4())[:8]
    display_name = room.format_display_name(req.nickname, req.gender)

    user = {
        "id": user_id,
        "nickname": req.nickname.strip(),
        "gender": req.gender,
        "display_name": display_name,
    }
    room.participants[user_id] = user
    room.add_log("JOIN", f"[방 {room.room_id}] {display_name} ({user_id}) 입장")
    await broadcast(room)
    return {"user": user, "state": room.snapshot()}


@app.post("/api/set-themes")
async def set_themes(req: ThemesRequest):
    room = get_room(req.room_id)
    cleaned = [t.strip() for t in req.themes if t and t.strip()]
    if len(cleaned) != TOTAL_THEMES:
        raise HTTPException(status_code=400, detail="5개의 테마를 모두 입력해 주세요.")

    room.themes = cleaned
    room.add_log("THEMES_UPDATED", f"5개 테마 등록 완료: {cleaned}")
    await broadcast(room)
    return {"themes": room.themes, "state": room.snapshot()}


@app.post("/api/start-themes/{room_id}")
async def start_themes(room_id: str):
    room = get_room(room_id)
    if len(room.themes) != TOTAL_THEMES:
        raise HTTPException(status_code=400, detail="먼저 5개의 테마를 저장해 주세요.")
    if len(room.participants) < 2:
        raise HTTPException(status_code=400, detail="남녀 각 1명(총 2명)이 모두 입장해야 시작할 수 있습니다.")

    room.next_decisions.clear()
    room.offline_choices.clear()
    room.result_summary = None
    room.current_theme_index = 0
    room.phase = "themes"
    room.add_log("THEMES_STARTED", "1:1 테마 진행 시작 (테마 1)")
    await broadcast(room)
    return {"ok": True, "state": room.snapshot()}


@app.post("/api/advance-theme/{room_id}")
async def advance_theme(room_id: str):
    """시간 조작 없이 임의로 현재 테마를 마치고 '방 나가기 여부 확인' 단계로 전환"""
    room = get_room(room_id)
    if room.phase != "themes":
        raise HTTPException(status_code=400, detail="현재 테마 진행 중이 아닙니다.")

    room.next_decisions.clear()
    room.phase = "confirm_next"
    room.add_log("CONFIRM_NEXT", f"테마 {room.current_theme_index + 1} 종료 후 계속 진행 여부 확인")
    await broadcast(room)
    return {"ok": True, "state": room.snapshot()}


@app.post("/api/next-decision")
async def submit_next_decision(req: NextThemeDecisionRequest):
    """테마를 넘길 때마다 방을 나갈지 계속할지 선택. 한 명이라도 나가면 즉시 두 명 모두 퇴장 처리"""
    room = get_room(req.room_id)
    if room.phase != "confirm_next":
        raise HTTPException(status_code=400, detail="현재는 진행 여부를 선택하는 단계가 아닙니다.")
    if req.user_id not in room.participants:
        raise HTTPException(status_code=404, detail="참가자 정보를 찾을 수 없습니다.")
    if req.decision not in ("stay", "leave"):
        raise HTTPException(status_code=400, detail="잘못된 선택입니다.")

    user = room.participants[req.user_id]

    if req.decision == "leave":
        room.add_log("ROOM_ABORTED", f"{user['display_name']}님이 나가기를 선택하여 두 참가자 모두 퇴장 처리되었습니다.")
        room.phase = "aborted"
        await broadcast(room)
        await asyncio.sleep(2.5)
        room.reset_to_initial()
        await broadcast(room)
        return {"ok": True, "aborted": True, "state": room.snapshot()}

    room.next_decisions[req.user_id] = "stay"
    room.add_log("DECISION_STAY", f"{user['display_name']}님이 다음 단계 진행을 선택했습니다.")

    if len(room.next_decisions) >= len(room.participants):
        if room.current_theme_index + 1 < len(room.themes):
            room.current_theme_index += 1
            room.next_decisions.clear()
            room.phase = "themes"
코드를 사용할 때는 주의가 필요합니다.
room.add_log("THEME_NEXT", f"테마 {room.current_theme_index + 1} 시작")
else:
room.next_decisions.clear()
room.offline_choices.clear()
room.phase = "offline_choice"
room.add_log("PHASE_OFFLINE", "5개 테마 종료, 오프라인 만남 희망 여부 선택 시작")
await broadcast(room)
return {"ok": True, "aborted": False, "state": room.snapshot()}
@app.post("/api/offline-choice")
async def submit_offline_choice(req: OfflineDecisionRequest):
"""마지막 단계: 오프라인 만남 희망 여부 선택"""
room = get_room(req.room_id)
if room.phase != "offline_choice":
raise HTTPException(status_code=400, detail="현재는 오프라인 만남 선택 시간이 아닙니다.")
if req.user_id not in room.participants:
raise HTTPException(status_code=404, detail="참가자 정보를 찾을 수 없습니다.")
if req.user_id in room.offline_choices:
raise HTTPException(status_code=400, detail="이미 선택을 완료했습니다.")
user = room.participants[req.user_id]
room.offline_choices[req.user_id] = req.want_offline
choice_text = "오프라인 만남 원함" if req.want_offline else "원하지 않음"
room.add_log("OFFLINE_CHOICE", f"{user['display_name']} -> {choice_text}")
if len(room.offline_choices) >= len(room.participants):
room.result_summary = compute_offline_results(room)
room.phase = "result"
room.add_log("RESULT", "오프라인 만남 최종 결과 집계 완료")
await broadcast(room)
return {"ok": True, "state": room.snapshot()}
@app.post("/api/finish/{room_id}")
async def finish_and_reset(room_id: str):
room = get_room(room_id)
room.add_log("APP_FINISHED", "최종 결과 확인 후 방 초기화")
room.phase = "finished"
await broadcast(room)
await asyncio.sleep(2.0)
room.reset_to_initial()
await broadcast(room)
return {"ok": True, "state": room.snapshot()}
@app.get("/api/state/{room_id}")
async def get_room_state(room_id: str):
room = get_room(room_id)
return {"state": room.snapshot()}
@app.get("/api/admin/rooms")
async def get_all_rooms():
return {"rooms": all_rooms_snapshot()}
@app.websocket("/ws/admin")
async def admin_websocket(websocket: WebSocket):
await websocket.accept()
admin_connections.append(websocket)
await websocket.send_text(
json.dumps({"type": "rooms_state", "data": all_rooms_snapshot()}, ensure_ascii=False)
)
try:
while True:
raw = await websocket.receive_text()
try:
msg = json.loads(raw)
except json.JSONDecodeError:
continue
if msg.get("type") == "ping":
await websocket.send_text(json.dumps({"type": "pong"}))
except WebSocketDisconnect:
if websocket in admin_connections:
admin_connections.remove(websocket)
@app.websocket("/ws/{room_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str):
room = get_room(room_id)
await websocket.accept()
connections[room.room_id].append(websocket)
await websocket.send_text(
json.dumps({"type": "state", "data": room.snapshot()}, ensure_ascii=False)
)
try:
while True:
raw = await websocket.receive_text()
try:
msg = json.loads(raw)
except json.JSONDecodeError:
continue
if msg.get("type") == "ping":
await websocket.send_text(json.dumps({"type": "pong"}))
except WebSocketDisconnect:
if websocket in connections.get(room.room_id, []):
connections[room.room_id].remove(websocket)
USER_HTML = r"""




설렘 블라인드 라운지 · 1:1

:root {
--sky-light: #e0f4ff;
--sky-mid: #bae6fd;
--sky-accent: #38bdf8;
--pink-light: #ffe4f1;
--pink-mid: #fbcfe8;
--pink-accent: #f472b6;
--text-main: #2b2d42;
--text-sub: #5c637a;
--glass-bg: rgba(255, 255, 255, 0.78);
--glass-border: rgba(255, 255, 255, 0.92);
}
* { box-sizing: border-box; }
body {
margin: 0;
min-height: 100vh;
font-family: "Pretendard", -apple-system, BlinkMacSystemFont, "Noto Sans KR", sans-serif;
color: var(--text-main);
background:
radial-gradient(circle at 12% 18%, rgba(251, 207, 232, 0.85) 0%, transparent 45%),
radial-gradient(circle at 88% 15%, rgba(186, 230, 253, 0.9) 0%, transparent 48%),
radial-gradient(circle at 50% 90%, rgba(253, 230, 243, 0.8) 0%, transparent 55%),
linear-gradient(135deg, #f0f9ff 0%, #fff1f7 52%, #e8f6ff 100%);
overflow-x: hidden;
}
/* 웹 인터랙티브 배경 오브제 */
.ambient-layer {
position: fixed;
inset: 0;
pointer-events: none;
z-index: 0;
overflow: hidden;
}
.glow-blob {
position: absolute;
border-radius: 50%;
filter: blur(55px);
opacity: 0.65;
animation: drift 10s ease-in-out infinite alternate;
}
.blob-sky { width: 340px; height: 340px; background: #7dd3fc; top: -60px; right: -40px; }
.blob-pink { width: 360px; height: 360px; background: #f9a8d4; bottom: -70px; left: -50px; animation-delay: -4s; }
.float-particle {
position: absolute;
bottom: -30px;
font-size: 18px;
opacity: 0;
animation: floatUp linear infinite;
}
@keyframes drift {
from { transform: translate(0, 0) scale(1); }
to { transform: translate(-25px, 25px) scale(1.08); }
}
@keyframes floatUp {
0% { transform: translateY(0) scale(0.8); opacity: 0; }
20% { opacity: 0.7; }
100% { transform: translateY(-105vh) translateX(20px) scale(1.15); opacity: 0; }
}
@keyframes popIn {
from { opacity: 0; transform: translateY(14px) scale(0.98); }
to { opacity: 1; transform: translateY(0) scale(1); }
}
.app-shell {
position: relative;
z-index: 1;
max-width: 720px;
margin: 0 auto;
padding: 32px 18px 60px;
}
/* 상단 헤더 & 인터랙티브 프로그레스 스텝퍼 */
.brand-header {
text-align: center;
margin-bottom: 24px;
}
.brand-pill {
display: inline-flex;
align-items: center;
gap: 6px;
padding: 6px 14px;
border-radius: 999px;
background: linear-gradient(90deg, rgba(186,230,253,0.75), rgba(251,207,232,0.75));
border: 1px solid #fff;
font-size: 0.85rem;
font-weight: 700;
color: #4a5568;
box-shadow: 0 4px 14px rgba(244, 114, 182, 0.12);
}
.brand-header h1 {
margin: 12px 0 6px;
font-size: 1.95rem;
font-weight: 800;
background: linear-gradient(120deg, #0284c7, #ec4899);
-webkit-background-clip: text;
-webkit-text-fill-color: transparent;
letter-spacing: -0.02em;
}
.brand-header p {
margin: 0;
color: var(--text-sub);
font-size: 0.96rem;
}
.stepper-bar {
display: flex;
justify-content: space-between;
align-items: center;
background: var(--glass-bg);
backdrop-filter: blur(16px);
border: 1px solid var(--glass-border);
border-radius: 999px;
padding: 8px 14px;
margin-bottom: 22px;
box-shadow: 0 8px 24px rgba(148, 163, 184, 0.12);
}
.step-item {
flex: 1;
text-align: center;
font-size: 0.82rem;
font-weight: 700;
color: #94a3b8;
padding: 6px 4px;
border-radius: 999px;
transition: all 0.3s ease;
}
.step-item.active {
background: linear-gradient(135deg, #38bdf8, #f472b6);
color: #fff;
box-shadow: 0 4px 12px rgba(244, 114, 182, 0.3);
}
/* 모던 글래스 카드 (종이 질감 배제, 입체적 광택과 블러 강조) */
.modern-panel {
background: var(--glass-bg);
backdrop-filter: blur(20px);
-webkit-backdrop-filter: blur(20px);
border: 1.5px solid var(--glass-border);
border-radius: 28px;
padding: 28px;
margin-bottom: 18px;
box-shadow:
0 20px 45px rgba(56, 189, 248, 0.1),
0 8px 20px rgba(244, 114, 182, 0.08);
animation: popIn 0.4s cubic-bezier(0.16, 1, 0.3, 1);
}
.modern-panel h2 {
margin: 0 0 16px;
font-size: 1.25rem;
font-weight: 800;
color: #1e293b;
display: flex;
align-items: center;
gap: 8px;
}
.form-grid {
display: grid;
grid-template-columns: 1fr 1fr;
gap: 12px;
}
.form-full { grid-column: 1 / -1; }
.field-label {
display: block;
font-size: 0.85rem;
font-weight: 700;
color: #475569;
margin-bottom: 6px;
}
input, select {
width: 100%;
padding: 13px 16px;
border-radius: 16px;
border: 1.5px solid #e2e8f0;
background: rgba(255, 255, 255, 0.9);
color: var(--text-main);
font-size: 1rem;
font-weight: 600;
transition: all 0.2s ease;
outline: none;
}
input:focus, select:focus {
border-color: #f472b6;
box-shadow: 0 0 0 4px rgba(244, 114, 182, 0.16);
}
/* 인터랙티브 버튼 */
.btn-primary {
width: 100%;
padding: 14px 20px;
border-radius: 18px;
border: none;
background: linear-gradient(135deg, #38bdf8 0%, #f472b6 100%);
color: #fff;
font-size: 1.02rem;
font-weight: 800;
cursor: pointer;
box-shadow: 0 10px 24px rgba(244, 114, 182, 0.32);
transition: transform 0.18s ease, box-shadow 0.18s ease, opacity 0.18s ease;
}
.btn-primary:hover:not(:disabled) {
transform: translateY(-2px);
box-shadow: 0 14px 28px rgba(56, 189, 248, 0.36);
}
.btn-primary:active:not(:disabled) { transform: translateY(0); }
.btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }
.btn-sky {
padding: 14px 20px;
border-radius: 18px;
border: none;
background: linear-gradient(135deg, #38bdf8, #0284c7);
color: #fff;
font-size: 1rem;
font-weight: 800;
cursor: pointer;
box-shadow: 0 8px 20px rgba(56, 189, 248, 0.3);
transition: transform 0.18s ease;
}
.btn-pink {
padding: 14px 20px;
border-radius: 18px;
border: none;
background: linear-gradient(135deg, #f472b6, #db2777);
color: #fff;
font-size: 1rem;
font-weight: 800;
cursor: pointer;
box-shadow: 0 8px 20px rgba(244, 114, 182, 0.3);
transition: transform 0.18s ease;
}
.btn-soft {
padding: 14px 20px;
border-radius: 18px;
border: 1.5px solid #cbd5e1;
background: rgba(255, 255, 255, 0.85);
color: #475569;
font-size: 1rem;
font-weight: 700;
cursor: pointer;
transition: all 0.18s ease;
}
.btn-sky:hover, .btn-pink:hover, .btn-soft:hover { transform: translateY(-2px); }
/* 1:1 매칭 슬롯 시각화 */
.duo-slots {
display: grid;
grid-template-columns: 1fr auto 1fr;
align-items: center;
gap: 12px;
margin: 18px 0;
}
.slot-card {
padding: 18px 14px;
border-radius: 22px;
text-align: center;
border: 1.5px dashed #cbd5e1;
background: rgba(255, 255, 255, 0.65);
transition: all 0.3s ease;
}
.slot-card.filled-m {
border: 1.5px solid #7dd3fc;
background: linear-gradient(145deg, #e0f2fe, #f0f9ff);
}
.slot-card.filled-f {
border: 1.5px solid #f9a8d4;
background: linear-gradient(145deg, #fce7f3, #fff1f2);
}
.slot-avatar {
width: 48px;
height: 48px;
margin: 0 auto 8px;
border-radius: 50%;
display: flex;
align-items: center;
justify-content: center;
font-size: 1.4rem;
background: #fff;
box-shadow: 0 4px 12px rgba(0, 0, 0, 0.06);
}
.heart-connector {
font-size: 1.5rem;
color: #f472b6;
animation: pulseHeart 1.6s infinite;
}
@keyframes pulseHeart {
0%, 100% { transform: scale(1); }
50% { transform: scale(1.22); }
}
/* 테마 스테이지 */
.theme-stage {
background: linear-gradient(135deg, rgba(224,242,254,0.85), rgba(252,231,243,0.85));
border: 1.5px solid #fff;
border-radius: 26px;
padding: 32px 22px;
text-align: center;
box-shadow: inset 0 0 24px rgba(255, 255, 255, 0.8);
}
.theme-progress-dots {
display: flex;
justify-content: center;
gap: 8px;
margin-bottom: 18px;
}
.t-dot {
width: 28px;
height: 8px;
border-radius: 999px;
background: rgba(148, 163, 184, 0.3);
transition: all 0.3s ease;
}
.t-dot.done { background: #7dd3fc; }
.t-dot.current {
width: 44px;
background: linear-gradient(90deg, #38bdf8, #f472b6);
}
.theme-question-title {
font-size: 1.42rem;
font-weight: 800;
line-height: 1.5;
color: #1e293b;
margin: 10px 0 22px;
word-break: keep-all;
}
.choice-row {
display: grid;
grid-template-columns: 1fr 1fr;
gap: 12px;
margin-top: 16px;
}
.error-msg {
color: #e11d48;
font-size: 0.9rem;
font-weight: 700;
margin-top: 10px;
min-height: 20px;
}
.info-pill {
display: inline-block;
padding: 6px 14px;
border-radius: 999px;
background: #fff;
color: #0284c7;
font-weight: 700;
font-size: 0.88rem;
box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
}
.hidden { display: none !important; }
@media (max-width: 540px) {
.form-grid, .choice-row { grid-template-columns: 1fr; }
.duo-slots { grid-template-columns: 1fr; }
.heart-connector { transform: rotate(90deg); }
}






🩵
🩷
✨
💞
🩵 하늘빛 설렘 · 핑크빛 두근거림 🩷
1:1 블라인드 설렘 라운지
배정받은 방 번호를 입력하고, 단둘만의 5가지 테마 여행을 시작해 보세요.
1. 1:1 입장
2. 테마 토크
3. 만남 선택
4. 최종 매칭
🚪 1:1 전용 방 입장하기

방 번호
성별 (방당 남1 · 여1)
남자 🩵
여자 🩷


내 닉네임
설렘 방 입장하기 ✨


🎈 방 번호 #- 대기실
0 / 2명 입장
🩵
남자 참가자 대기 중...

💞

🩷
여자 참가자 대기 중...

남녀 1:1 입장이 완료되면 관리자가 첫 번째 테마를 열어드립니다.
🎀 테마 1 / 5
테마를 불러오는 중...
상대방과 충분히 이야기를 나누셨다면, 아래 버튼을 눌러 다음 단계로 넘어가세요.
이 테마 마치고 다음으로 넘어가기 →
💬 잠깐! 다음 테마로 넘어가기 전 확인
이 채팅방을 나가시겠습니까?
한 분이라도 ‘방 나가기’를 선택하시면 즉시 두 분 모두 방에서 퇴장됩니다.

두 분 모두 ‘계속 대화하기’를 선택하면 다음 단계로 이어집니다.
선택을 기다리는 중입니다...


계속 대화하기 💞
방 나가기 🚪
🌟 5가지 테마 완료 · 마지막 설렘 선택
상대방과의 오프라인 만남을 원하시나요?
투표 대신 두 분의 진심을 확인합니다.

서로 ‘오프라인 만남을 원해요’를 선택하시면 최종 매칭이 성사됩니다!
신중하게 마음을 선택해 주세요.


오프라인 만남을 원해요 🩷
원하지 않아요
✨ 1:1 오프라인 만남 최종 결과 ✨

확인 및 처음 화면으로
🚪 채팅방이 종료되었습니다
참가자 중 한 분이 방 나가기를 선택하여 두 분 모두 퇴장되었습니다.

잠시 후 초기 입장 화면으로 돌아갑니다.
let me = null;
let currentRoomId = null;
let latestState = null;
let ws = null;
let reconnectTimer = null;
function escapeHtml(value) {
return String(value).replace(/[&<>"']/g, ch => ({'&':'&','<':'<','>':'>','"':'"',"'":'''}[ch]));
}
function connectSocket(roomId) {
if (!roomId) return;
if (ws) {
try { ws.close(); } catch () {}
}
ws = new WebSocket(${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/${encodeURIComponent(roomId)});
ws.onmessage = (ev) => {
let msg;
try { msg = JSON.parse(ev.data); } catch () { return; }
if (msg.type === 'state' && msg.data) {
latestState = msg.data;
renderUserState(latestState);
}
};
ws.onclose = () => {
clearTimeout(reconnectTimer);
if (currentRoomId) {
reconnectTimer = setTimeout(() => connectSocket(currentRoomId), 2000);
}
};
}
async function refreshUserState() {
if (!currentRoomId) return;
try {
const res = await fetch(/api/state/${encodeURIComponent(currentRoomId)}, { cache: 'no-store' });
if (!res.ok) return;
const data = await res.json();
if (data.state) {
latestState = data.state;
renderUserState(latestState);
}
} catch (_) {}
}
setInterval(refreshUserState, 2000);
async function joinRoom() {
const btn = document.getElementById('join-button');
const roomId = document.getElementById('room-id-input').value.trim();
const nickname = document.getElementById('nickname').value.trim();
const gender = document.getElementById('gender').value;
const errBox = document.getElementById('join-error');
errBox.textContent = '';
if (!roomId) { errBox.textContent = '방 번호를 입력해 주세요.'; return; }
if (!nickname) { errBox.textContent = '닉네임을 입력해 주세요.'; return; }
btn.disabled = true;
btn.textContent = '입장 확인 중...';
try {
const res = await fetch('/api/join', {
method: 'POST',
headers: { 'Content-Type': 'application/json' },
body: JSON.stringify({ room_id: roomId, nickname, gender })
});
const data = await res.json();
if (!res.ok) throw new Error(data.detail || '입장에 실패했습니다.');
me = data.user;
currentRoomId = roomId;
latestState = data.state;
connectSocket(currentRoomId);
renderUserState(latestState);
} catch (err) {
errBox.textContent = err.message;
} finally {
btn.disabled = false;
btn.textContent = '설렘 방 입장하기 ✨';
}
}
async function advanceTheme() {
if (!currentRoomId) return;
const res = await fetch(/api/advance-theme/${encodeURIComponent(currentRoomId)}, { method: 'POST' });
const data = await res.json();
if (!res.ok) alert(data.detail || '다음 단계로 넘길 수 없습니다.');
else if (data.state) renderUserState(data.state);
}
async function sendNextDecision(decision) {
if (!me || !currentRoomId) return;
const res = await fetch('/api/next-decision', {
method: 'POST',
headers: { 'Content-Type': 'application/json' },
body: JSON.stringify({ room_id: currentRoomId, user_id: me.id, decision })
});
const data = await res.json();
if (!res.ok) alert(data.detail || '처리 중 오류가 발생했습니다.');
else if (data.state) renderUserState(data.state);
}
async function sendOfflineChoice(wantOffline) {
if (!me || !currentRoomId) return;
const res = await fetch('/api/offline-choice', {
method: 'POST',
headers: { 'Content-Type': 'application/json' },
body: JSON.stringify({ room_id: currentRoomId, user_id: me.id, want_offline: wantOffline })
});
const data = await res.json();
if (!res.ok) alert(data.detail || '선택 처리 중 오류가 발생했습니다.');
else if (data.state) renderUserState(data.state);
}
async function finishFromUser() {
if (currentRoomId) {
await fetch(/api/finish/${encodeURIComponent(currentRoomId)}, { method: 'POST' });
}
resetClientToLobby();
}
function resetClientToLobby() {
me = null;
currentRoomId = null;
latestState = null;
if (ws) { try { ws.close(); } catch (_) {} ws = null; }
updateStepper('lobby');
['lobby-box','waiting-box','themes-box','confirm-next-box','offline-box','result-box','aborted-box']
.forEach(id => document.getElementById(id).classList.toggle('hidden', id !== 'lobby-box'));
}
function updateStepper(phase) {
const map = {
lobby: 'step-lobby',
themes: 'step-themes',
confirm_next: 'step-themes',
offline_choice: 'step-offline',
result: 'step-result',
finished: 'step-result',
aborted: 'step-lobby'
};
const activeId = map[phase] || 'step-lobby';
['step-lobby', 'step-themes', 'step-offline', 'step-result'].forEach(id => {
document.getElementById(id).classList.toggle('active', id === activeId);
});
}
function renderUserState(s) {
if (!s) return;
const phase = s.phase;
// 방이 리셋되어 내가 명단에 없으면 초기 화면으로 복귀
if (me && phase === 'lobby' && !(s.participants || []).some(p => p.id === me.id)) {
resetClientToLobby();
return;
}
const joined = Boolean(me);
updateStepper(joined ? phase : 'lobby');
document.getElementById('lobby-box').classList.toggle('hidden', joined);
document.getElementById('waiting-box').classList.toggle('hidden', !joined || phase !== 'lobby');
document.getElementById('themes-box').classList.toggle('hidden', !joined || phase !== 'themes');
document.getElementById('confirm-next-box').classList.toggle('hidden', !joined || phase !== 'confirm_next');
document.getElementById('offline-box').classList.toggle('hidden', !joined || phase !== 'offline_choice');
document.getElementById('result-box').classList.toggle('hidden', !joined || (phase !== 'result' && phase !== 'finished'));
document.getElementById('aborted-box').classList.toggle('hidden', !joined || phase !== 'aborted');
const people = s.participants || [];
const male = people.find(p => p.gender === 'M');
const female = people.find(p => p.gender === 'F');
document.getElementById('display-room-id').textContent = s.room_id || '-';
document.getElementById('room-capacity-badge').textContent = ${people.length} / 2명 입장;
if (me) {
document.getElementById('welcome-text').textContent = ${me.display_name}님, 방 #${s.room_id}에 입장하셨습니다.;
}
const maleSlot = document.getElementById('slot-male');
const femaleSlot = document.getElementById('slot-female');
maleSlot.classList.toggle('filled-m', Boolean(male));
femaleSlot.classList.toggle('filled-f', Boolean(female));
document.getElementById('slot-male-name').textContent = male ? male.display_name : '남자 참가자 대기 중...';
document.getElementById('slot-male-name').style.color = male ? '#0284c7' : '#64748b';
document.getElementById('slot-female-name').textContent = female ? female.display_name : '여자 참가자 대기 중...';
document.getElementById('slot-female-name').style.color = female ? '#db2777' : '#64748b';
if (phase === 'themes') {
const step = s.theme_step || 1;
const total = s.total_theme_steps || 5;
document.getElementById('theme-counter').textContent = ${step} / ${total};
document.getElementById('theme-question').textContent = s.current_theme || '';
let dotsHtml = '';
for (let i = 1; i <= total; i++) {
const cls = i < step ? 't-dot done' : (i === step ? 't-dot current' : 't-dot');
dotsHtml += <span class="${cls}"></span>;
}
document.getElementById('theme-dots').innerHTML = dotsHtml;
}
if (phase === 'confirm_next') {
const myDecided = me && Object.prototype.hasOwnProperty.call(s.next_decisions || {}, me.id);
document.getElementById('confirm-buttons').classList.toggle('hidden', myDecided);
document.getElementById('confirm-status-msg').textContent = myDecided
? '상대방의 선택을 기다리는 중입니다... ⏳'
: '계속 대화할지, 방을 나갈지 선택해 주세요.';
}
if (phase === 'offline_choice') {
const myChosen = me && Object.prototype.hasOwnProperty.call(s.offline_choices || {}, me.id);
document.getElementById('offline-buttons').classList.toggle('hidden', myChosen);
document.getElementById('offline-status-msg').textContent = myChosen
? '선택 완료! 상대방의 마음을 기다리는 중입니다... 💓'
: '상대방과 오프라인에서 만나고 싶으신가요?';
}
if ((phase === 'result' || phase === 'finished') && s.result) {
document.getElementById('final-result-card').innerHTML = escapeHtml(s.result.message || '');
}
}



"""
ADMIN_HTML = r"""




관리자 대시보드 · 1:1 설렘 블라인드 라운지

* { box-sizing: border-box; }
body {
margin: 0;
min-height: 100vh;
font-family: "Pretendard", -apple-system, BlinkMacSystemFont, "Noto Sans KR", sans-serif;
color: #1e293b;
background:
radial-gradient(circle at 15% 15%, rgba(186, 230, 253, 0.85), transparent 45%),
radial-gradient(circle at 85% 20%, rgba(251, 207, 232, 0.85), transparent 48%),
linear-gradient(135deg, #f0f9ff 0%, #fff1f7 55%, #e0f2fe 100%);
}
.wrap { max-width: 1080px; margin: 28px auto; padding: 0 18px 60px; }
.header-bar {
display: flex;
justify-content: space-between;
align-items: center;
flex-wrap: wrap;
gap: 12px;
margin-bottom: 20px;
}
.header-bar h1 {
margin: 0;
font-size: 1.7rem;
font-weight: 800;
background: linear-gradient(120deg, #0284c7, #db2777);
-webkit-background-clip: text;
-webkit-text-fill-color: transparent;
}
.card {
background: rgba(255, 255, 255, 0.82);
backdrop-filter: blur(18px);
border: 1.5px solid rgba(255, 255, 255, 0.95);
border-radius: 24px;
padding: 22px;
margin-bottom: 18px;
box-shadow: 0 14px 34px rgba(148, 163, 184, 0.14);
}
h2 { margin: 0 0 14px; font-size: 1.2rem; font-weight: 800; color: #0f172a; }
.theme-inputs { display: grid; gap: 10px; }
.theme-row {
display: flex;
align-items: center;
gap: 10px;
background: rgba(240, 249, 255, 0.75);
border: 1px solid #bae6fd;
border-radius: 14px;
padding: 8px 12px;
}
.theme-tag {
padding: 4px 10px;
border-radius: 999px;
background: linear-gradient(135deg, #38bdf8, #f472b6);
color: #fff;
font-weight: 700;
font-size: 0.82rem;
white-space: nowrap;
}
.theme-row input {
flex: 1;
padding: 8px 12px;
border-radius: 10px;
border: 1px solid #cbd5e1;
background: #fff;
font-size: 0.95rem;
}
.btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; align-items: center; }
button {
padding: 9px 15px;
border-radius: 12px;
border: none;
background: linear-gradient(135deg, #38bdf8, #f472b6);
color: #fff;
font-weight: 700;
font-size: 0.9rem;
cursor: pointer;
box-shadow: 0 4px 12px rgba(244, 114, 182, 0.25);
transition: transform 0.15s ease;
}
button:hover { transform: translateY(-1px); }
button.btn-sky { background: linear-gradient(135deg, #38bdf8, #0284c7); }
button.btn-outline {
background: #fff;
color: #475569;
border: 1px solid #cbd5e1;
box-shadow: none;
}
/* 진행 중인 방 목록 그리드 */
.rooms-grid {
display: grid;
grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
gap: 16px;
}
.room-card {
background: linear-gradient(145deg, rgba(255,255,255,0.95), rgba(240,249,255,0.9));
border: 1.5px solid #bae6fd;
border-radius: 20px;
padding: 18px;
box-shadow: 0 8px 20px rgba(56, 189, 248, 0.08);
}
.room-header {
display: flex;
justify-content: space-between;
align-items: center;
margin-bottom: 10px;
}
.room-title { font-size: 1.15rem; font-weight: 800; color: #0369a1; }
.phase-badge {
padding: 4px 11px;
border-radius: 999px;
font-size: 0.8rem;
font-weight: 800;
background: #fce7f3;
color: #be185d;
}
.participant-chip {
display: inline-block;
padding: 5px 10px;
margin: 3px 4px 3px 0;
border-radius: 999px;
font-size: 0.85rem;
font-weight: 700;
background: #e0f2fe;
color: #0369a1;
}
.participant-chip.female { background: #fce7f3; color: #be185d; }
.room-detail-box {
margin-top: 10px;
padding: 10px 12px;
border-radius: 12px;
background: rgba(255, 255, 255, 0.85);
border: 1px solid #e2e8f0;
font-size: 0.88rem;
line-height: 1.5;
}





🎛️ 관리자 제어판 · 1:1 설렘 블라인드 라운지
● 실시간 모니터링 연결 중...
1. 공통 5개 테마 설정 (각 방에 일괄 적용)


모든 방에 5개 테마 저장 적용
2. 진행 중인 전체 방 현황 (0개 방)
새로고침

현재 생성된 방이 없습니다. 사용자가 방 번호를 입력해 입장하면 이곳에 실시간 표시됩니다.
const defaultAdminThemes = [
"오늘 가장 설레었던 첫인상 포인트는?",
"요즘 나를 웃게 만드는 최애 취미나 음식은?",
"주말에 함께 가면 좋을 마법 같은 데이트 코스는?",
"상대방에게 꼭 해주고 싶은 달콤한 한마디는?",
"오늘 밤, 가장 마음이 끌리는 사람은 누구일까요?"
];
let cachedRooms = [];
const themeInputsBox = document.getElementById('theme-inputs');
themeInputsBox.innerHTML = defaultAdminThemes.map((val, idx) => <div class="theme-row"> <span class="theme-tag">테마 ${idx + 1}</span> <input id="theme-input-${idx}" type="text" value="${val}" /> </div>).join('');
function escapeHtml(value) {
return String(value).replace(/[&<>"']/g, ch => ({'&':'&','<':'<','>':'>','"':'"',"'":'''}[ch]));
}
let adminWs = null;
function connectAdminSocket() {
if (adminWs && (adminWs.readyState === WebSocket.OPEN || adminWs.readyState === WebSocket.CONNECTING)) return;
adminWs = new WebSocket(${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/admin);
adminWs.onopen = () => {
document.getElementById('admin-conn-status').textContent = '● 전체 방 실시간 모니터링 중';
};
adminWs.onmessage = (ev) => {
try {
const msg = JSON.parse(ev.data);
if (msg.type === 'rooms_state') {
cachedRooms = msg.data || [];
renderRooms(cachedRooms);
}
} catch (_) {}
};
adminWs.onclose = () => {
document.getElementById('admin-conn-status').textContent = '재연결 시도 중...';
setTimeout(connectAdminSocket, 2000);
};
}
connectAdminSocket();
async function refreshAllRooms() {
try {
const res = await fetch('/api/admin/rooms', { cache: 'no-store' });
if (!res.ok) return;
const data = await res.json();
cachedRooms = data.rooms || [];
renderRooms(cachedRooms);
} catch (_) {}
}
setInterval(refreshAllRooms, 2500);
refreshAllRooms();
function readThemeInputs() {
const arr = [];
for (let i = 0; i < 5; i++) arr.push(document.getElementById(theme-input-${i}).value.trim());
return arr;
}
async function saveThemesAllRooms() {
const themes = readThemeInputs();
if (themes.some(t => !t)) return alert('5개의 테마를 모두 입력해 주세요.');
const targetIds = cachedRooms.length ? cachedRooms.map(r => r.room_id) : ['101'];
for (const rid of targetIds) {
await fetch('/api/set-themes', {
method: 'POST',
headers: { 'Content-Type': 'application/json' },
body: JSON.stringify({ room_id: rid, themes })
});
}
alert('입력한 5개 테마가 적용되었습니다.');
refreshAllRooms();
}
async function startRoomThemes(roomId) {
const themes = readThemeInputs();
if (!themes.some(t => !t)) {
await fetch('/api/set-themes', {
method: 'POST',
headers: { 'Content-Type': 'application/json' },
body: JSON.stringify({ room_id: roomId, themes })
});
}
const res = await fetch(/api/start-themes/${encodeURIComponent(roomId)}, { method: 'POST' });
const data = await res.json();
if (!res.ok) alert(data.detail || '시작 실패');
}
async function advanceRoomTheme(roomId) {
const res = await fetch(/api/advance-theme/${encodeURIComponent(roomId)}, { method: 'POST' });
const data = await res.json();
if (!res.ok) alert(data.detail || '테마 넘기기 실패');
}
async function resetRoom(roomId) {
if (!confirm(방 #${roomId}을 초기 상태로 리셋하시겠습니까?)) return;
await fetch(/api/finish/${encodeURIComponent(roomId)}, { method: 'POST' });
}
function renderRooms(roomsList) {
document.getElementById('total-rooms-count').textContent = roomsList.length;
const container = document.getElementById('rooms-container');
if (!roomsList.length) {
container.innerHTML = '현재 생성된 방이 없습니다. 사용자가 방 번호를 입력해 입장하면 이곳에 실시간 표시됩니다.';
return;
}
const phaseLabels = {
lobby: '1:1 입장 대기',
themes: '테마 진행 중',
confirm_next: '방 나가기 여부 확인 중',
offline_choice: '오프라인 만남 선택 중',
result: '최종 결과 공개',
aborted: '참가자 퇴장 종료',
finished: '라운드 종료'
};
container.innerHTML = roomsList.map(r => {
const people = r.participants || [];
const peopleHtml = people.length
? people.map(p => <span class="participant-chip ${p.gender === 'F' ? 'female' : ''}">${escapeHtml(p.display_name)}</span>).join('')
: '입장한 참가자 없음';
let statusDetail = '';
if (r.phase === 'themes') {
statusDetail = <strong>테마 ${r.theme_step}/${r.total_theme_steps}:</strong> ${escapeHtml(r.current_theme)};
} else if (r.phase === 'confirm_next') {
const decidedCount = Object.keys(r.next_decisions || {}).length;
statusDetail = 계속 진행 여부 응답: <strong>${decidedCount} / ${people.length}명</strong>;
} else if (r.phase === 'offline_choice') {
const chosenCount = Object.keys(r.offline_choices || {}).length;
statusDetail = 오프라인 만남 선택 완료: <strong>${chosenCount} / ${people.length}명</strong>;
} else if ((r.phase === 'result' || r.phase === 'finished') && r.result) {
statusDetail = <strong>결과:</strong> ${escapeHtml(r.result.message)};
} else {
statusDetail = 인원: ${people.length} / 2명;
}
return <div class="room-card"> <div class="room-header"> <span class="room-title">🚪 방 #${escapeHtml(r.room_id)}</span> <span class="phase-badge">${phaseLabels[r.phase] || r.phase}</span> </div> <div>${peopleHtml}</div> <div class="room-detail-box">${statusDetail}</div> <div class="btn-row"> <button class="btn-sky" onclick="startRoomThemes('${escapeHtml(r.room_id)}')">테마 시작</button> <button onclick="advanceRoomTheme('${escapeHtml(r.room_id)}')">테마 넘기기</button> <button class="btn-outline" onclick="resetRoom('${escapeHtml(r.room_id)}')">방 초기화</button> </div> </div>;
}).join('');
}



"""
@app.get("/", response_class=HTMLResponse)
async def index_page():
return HTMLResponse(USER_HTML)
@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
return HTMLResponse(ADMIN_HTML)
if name == "main":
host = os.getenv("HOST", "0.0.0.0")
port = int(os.getenv("PORT", "8000"))
uvicorn.run("main:app", host=host, port=port, reload=False)
