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
GLOBAL_THEMES: List[str] = list(DEFAULT_THEMES)
app = FastAPI(title="Festival Blind Lounge 1:1")

class JoinRequest(BaseModel):
    room_id: str
    nickname: str
    gender: str

class ThemesRequest(BaseModel):
    room_id: str = "main"
    themes: List[str]

class NextThemeDecisionRequest(BaseModel):
    room_id: str
    user_id: str
    decision: str

class OfflineDecisionRequest(BaseModel):
    room_id: str
    user_id: str
    want_offline: bool

class ChatMessageRequest(BaseModel):
    room_id: str
    user_id: str
    text: str

class RoomState:
    def __init__(self, room_id: str):
        self.room_id = room_id
        self.phase: str = "lobby"
        self.participants: Dict[str, dict] = {}
        self.themes: List[str] = list(GLOBAL_THEMES)
        self.current_theme_index: int = 0
        self.next_decisions: Dict[str, str] = {}
        self.offline_choices: Dict[str, bool] = {}
        self.result_summary: Optional[dict] = None
        self.logs: List[dict] = []
        self.messages: List[dict] = []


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
           "messages": self.messages[-100:],
        }

    def reset_to_initial(self):
        self.add_log("RESET", "방 상태가 초기 상태로 복귀되었습니다.")
        self.phase = "lobby"
        self.participants.clear()
        self.current_theme_index = 0
        self.next_decisions.clear()
        self.offline_choices.clear()
        self.result_summary = None
        self.messages.clear()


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
        raise HTTPException(status_code=400, detail="해당 방은 이미 진행 중이거나 종료되었습니다. 다른 방 번호를 입력해 주세요.")
    if len(room.participants) >= 2:
        raise HTTPException(status_code=400, detail="이 방은 이미 남녀 1:1 정원(2명)이 모두 찼습니다.")
    if any(p["gender"] == req.gender for p in room.participants.values()):
        gender_label = "남자" if req.gender == "M" else "여자"
        raise HTTPException(status_code=400, detail=f"해당 방에는 이미 {gender_label} 참가자가 입장해 있습니다. 다른 방 번호를 이용해 주세요.")
    user_id = str(uuid.uuid4())[:8]
    display_name = room.format_display_name(req.nickname, req.gender)
    user = {"id": user_id, "nickname": req.nickname.strip(), "gender": req.gender, "display_name": display_name}
    room.participants[user_id] = user
    room.add_log("JOIN", f"[방 {room.room_id}] {display_name} ({user_id}) 입장")
    await broadcast(room)
    return {"user": user, "state": room.snapshot()}

@app.post("/api/chat")
async def send_chat_message(req: ChatMessageRequest):
    room = get_room(req.room_id)
    if room.phase != "themes":
        raise HTTPException(status_code=400, detail="현재는 대화 시간이 아닙니다.")
    if req.user_id not in room.participants:
        raise HTTPException(status_code=404, detail="참가자 정보를 찾을 수 없습니다.")
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="메시지를 입력해 주세요.")
    user = room.participants[req.user_id]
    msg = {
        "id": str(uuid.uuid4())[:8],
        "user_id": user["id"],
        "display_name": user["display_name"],
        "gender": user["gender"],
        "text": text[:300],
        "time": datetime.now(timezone.utc).strftime("%H:%M"),
    }
    room.messages.append(msg)
    room.add_log("CHAT", f"{user['display_name']}: {text[:100]}")
    await broadcast(room)
    return {"ok": True}

@app.post("/api/set-themes")
async def set_themes(req: ThemesRequest):
    global GLOBAL_THEMES
    cleaned = [t.strip() for t in req.themes if t and t.strip()]
    if len(cleaned) != TOTAL_THEMES:
        raise HTTPException(status_code=400, detail="5개의 테마를 모두 입력해 주세요.")
    GLOBAL_THEMES = list(cleaned)
    if req.room_id == "ALL":
        for r in rooms.values():
            r.themes = list(cleaned)
            r.add_log("THEMES_UPDATED", f"관리자 공통 5개 테마 적용: {cleaned}")
            await broadcast(r)
        return {"themes": GLOBAL_THEMES}
    room = get_room(req.room_id)
    room.themes = list(cleaned)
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
    await websocket.send_text(json.dumps({"type": "rooms_state", "data": all_rooms_snapshot()}, ensure_ascii=False))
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
    await websocket.send_text(json.dumps({"type": "state", "data": room.snapshot()}, ensure_ascii=False))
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

@app.get("/", response_class=HTMLResponse)
async def index_page():
    return HTMLResponse((BASE_DIR / "index.html").read_text(encoding="utf-8"))

@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return HTMLResponse((BASE_DIR / "admin.html").read_text(encoding="utf-8"))

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host=host, port=port, reload=False)
