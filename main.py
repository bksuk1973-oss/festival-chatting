import os
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

# 방별 채팅/투표 상태 저장소와 관리자 영구 로그 저장소 분리
rooms_db = {}
admin_logs = []

# 5단계 테마 설정
THEMES = [
    "1단계: 가벼운 아이스브레이킹 (닉네임을 이렇게 정한 이유는?)",
    "2단계: 취향 및 관심사 공유 (좋아하는 노래나 가수, 아이돌은?)",
    "3단계: 내가 생각하는 이상형",
    "4단계: 상대방에게 정체 밝히기 질문 1개씩",
    "5단계: 자유주제 (시간이 끝날 때까지)"
]

USER_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>축제 블라인드 채팅</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://fonts.googleapis.com/css2?family=Pretendard:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        body { font-family: 'Pretendard', sans-serif; }
        ::-webkit-scrollbar { width: 6px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: #fbcfe8; border-radius: 10px; }
        ::-webkit-scrollbar-thumb:hover { background: #f472b6; }
    </style>
</head>
<body class="bg-gradient-to-br from-pink-100 via-purple-50 to-rose-100 min-h-screen flex items-center justify-center p-4">
    <div class="bg-white/90 backdrop-blur-md w-full max-w-lg rounded-3xl shadow-2xl border border-white/60 p-8 relative overflow-hidden">
        
        <div class="absolute -top-10 -right-10 w-40 h-40 bg-pink-300 rounded-full blur-3xl opacity-40 pointer-events-none"></div>
        <div class="absolute -bottom-10 -left-10 w-40 h-40 bg-purple-300 rounded-full blur-3xl opacity-40 pointer-events-none"></div>

        <!-- 설정 화면 -->
        <div id="setup-screen" class="relative z-10 py-4">
            <div class="text-center mb-8">
                <span class="inline-block p-4 bg-pink-100 text-pink-500 rounded-3xl text-4xl mb-3 shadow-inner">🎪</span>
                <h2 class="text-3xl font-bold text-gray-800 tracking-tight">축제 블라인드 채팅</h2>
                <p class="text-sm text-gray-500 mt-2">두근두근 설레는 만남을 시작해보세요!</p>
            </div>
            <div class="space-y-5">
                <div>
                    <label class="block text-sm font-bold text-gray-700 mb-2 ml-1">방 번호 입력</label>
                    <input type="text" id="room_id" autocomplete="off" class="w-full px-5 py-4 bg-gray-50/80 border border-gray-200 rounded-2xl focus:outline-none focus:ring-2 focus:ring-pink-400 focus:bg-white transition text-base font-medium" placeholder="예: 1">
                </div>
                <div>
                    <label class="block text-sm font-bold text-gray-700 mb-2 ml-1">가명 (닉네임)</label>
                    <input type="text" id="name" autocomplete="off" class="w-full px-5 py-4 bg-gray-50/80 border border-gray-200 rounded-2xl focus:outline-none focus:ring-2 focus:ring-pink-400 focus:bg-white transition text-base font-medium" placeholder="사용할 가명을 입력하세요">
                </div>
                <button onclick="joinRoom()" class="w-full mt-3 bg-gradient-to-r from-pink-500 to-rose-500 text-white py-4 rounded-2xl font-bold text-lg shadow-lg shadow-pink-500/30 hover:shadow-xl hover:from-pink-600 hover:to-rose-600 transition duration-200">입장하기 ✨</button>
            </div>
        </div>

        <!-- 채팅 화면 -->
        <div id="chat-screen" class="hidden flex flex-col h-[600px] relative z-10">
            <div class="bg-gradient-to-r from-pink-50 to-rose-50 border border-pink-100 p-4 rounded-2xl mb-4 shrink-0 flex justify-between items-center shadow-sm">
                <div class="overflow-hidden pr-2">
                    <span id="theme-badge" class="inline-block text-xs bg-gradient-to-r from-pink-500 to-rose-500 text-white px-3 py-1 rounded-full font-bold shadow-sm">1단계 미션</span>
                    <p id="theme-title" class="text-sm font-bold text-gray-800 mt-2 truncate">테마 로딩 중...</p>
                    <button onclick="nextTheme()" class="mt-2.5 text-xs bg-white text-pink-600 border border-pink-200 px-3 py-1.5 rounded-xl hover:bg-pink-50 font-bold shadow-xs transition">다음 테마로 넘어가기 ➡️</button>
                </div>
                <button onclick="requestEndChat()" class="text-xs bg-white text-rose-500 border border-rose-200 px-3.5 py-2.5 rounded-xl hover:bg-rose-50 font-bold h-fit shrink-0 shadow-xs transition">채팅 종료</button>
            </div>

            <div id="chat-messages" class="flex-1 overflow-y-auto space-y-4 p-4 border border-gray-100 rounded-2xl bg-white/70 mb-4 text-base flex flex-col shadow-inner">
                <div class="text-center text-gray-400 text-xs my-2 bg-white/70 py-2 px-4 rounded-full mx-auto shadow-xs">[알림] 채팅방에 입장했습니다. 대화를 시작해보세요!</div>
            </div>

            <div class="flex gap-3 shrink-0 pt-1">
                <input type="text" id="message-input" autocomplete="off" onkeypress="if(event.key==='Enter') sendMessage()" class="flex-1 px-5 py-4 bg-gray-50 border border-gray-200 rounded-2xl focus:outline-none focus:ring-2 focus:ring-pink-400 focus:bg-white text-base transition" placeholder="메시지를 입력하세요...">
                <button onclick="sendMessage()" class="bg-gradient-to-r from-pink-500 to-rose-500 text-white px-6 py-4 rounded-2xl font-bold text-base hover:from-pink-600 hover:to-rose-600 shadow-md shadow-pink-500/20 transition">전송</button>
            </div>
        </div>

        <!-- 오프라인 만남 투표 화면 -->
        <div id="meet-screen" class="hidden text-center space-y-8 py-16 relative z-10">
            <div class="w-20 h-20 bg-pink-100 text-pink-500 rounded-full flex items-center justify-center mx-auto text-3xl shadow-inner">💬</div>
            <div>
                <h2 class="text-2xl font-bold text-gray-800">대화가 종료되었습니다!</h2>
                <p class="text-gray-600 font-semibold mt-3 text-base">오프라인 만남을 하시겠습니까?</p>
            </div>
            <div class="flex gap-4 justify-center pt-2">
                <button onclick="voteMeet(true)" class="flex-1 bg-gradient-to-r from-pink-500 to-rose-500 text-white py-4 rounded-2xl font-bold text-lg shadow-md shadow-pink-500/20 hover:shadow-lg transition">Yes 💖</button>
                <button onclick="voteMeet(false)" class="flex-1 bg-gray-100 text-gray-600 border border-gray-200 py-4 rounded-2xl font-bold text-lg hover:bg-gray-200 transition">No 💧</button>
            </div>
            <p id="vote-waiting" class="text-sm text-pink-500 font-semibold animate-pulse hidden pt-2">상대방의 응답을 기다리는 중입니다...</p>
        </div>

        <!-- 결과 화면 -->
        <div id="result-screen" class="hidden text-center space-y-8 py-14 relative z-10">
            <div id="result-icon" class="text-7xl mb-2 animate-bounce">🎉</div>
            <div>
                <h2 id="result-title" class="text-3xl font-bold text-gray-800">결과 안내</h2>
                <p id="result-desc" class="text-gray-600 font-medium text-base mt-3 px-6 leading-relaxed"></p>
            </div>
            <button id="reset-btn" onclick="resetToHome()" class="w-full bg-gradient-to-r from-pink-500 to-rose-500 text-white py-4 rounded-2xl font-bold text-lg shadow-lg shadow-pink-500/30 hover:shadow-xl transition">처음으로 돌아가기</button>
        </div>
    </div>

    <script>
        let currentRoom = null, currentName = null;
        let lastMessageCount = 0;
        let syncTimer = null;

        function joinRoom() {
            currentRoom = document.getElementById('room_id').value.trim();
            currentName = document.getElementById('name').value.trim();
            
            if(!currentRoom || !currentName) { 
                alert('방 번호와 닉네임을 모두 입력해주세요!'); 
                return; 
            }
            
            document.getElementById('setup-screen').classList.add('hidden');
            document.getElementById('chat-screen').classList.remove('hidden');
            
            syncTimer = setInterval(syncChatData, 1000);
        }

        async function sendMessage() {
            const input = document.getElementById('message-input');
            const text = input.value.trim();
            if(!text) return;
            
            await fetch('/api/send', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({room_id: currentRoom, sender: currentName, message: text})
            });
            input.value = '';
            syncChatData();
        }

        async function nextTheme() {
            await fetch('/api/next_theme', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({room_id: currentRoom})
            });
            syncChatData();
        }

        async function requestEndChat() {
            if(!confirm('채팅을 정말 종료하시겠습니까?')) return;
            await fetch('/api/end_chat', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({room_id: currentRoom})
            });
            syncChatData();
        }

        async function voteMeet(choice) {
            document.querySelectorAll('#meet-screen button').forEach(b => b.disabled = true);
            document.getElementById('vote-waiting').classList.remove('hidden');

            await fetch('/api/vote_meet', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({room_id: currentRoom, sender: currentName, vote: choice})
            });
        }

        async function resetToHome() {
            if (currentRoom) {
                await fetch('/api/reset_room', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({room_id: currentRoom})
                });
            }
            location.reload();
        }

        async function syncChatData() {
            if(!currentRoom) return;
            try {
                const res = await fetch(`/api/get_room?room_id=${currentRoom}`);
                const data = await res.json();
                
                if (data.is_ended && document.getElementById('chat-screen').classList.contains('hidden') === false) {
                    document.getElementById('chat-screen').classList.add('hidden');
                    document.getElementById('meet-screen').classList.remove('hidden');
                }

                if (data.result_status) {
                    clearInterval(syncTimer);
                    document.getElementById('meet-screen').classList.add('hidden');
                    document.getElementById('result-screen').classList.remove('hidden');

                    const title = document.getElementById('result-title');
                    const desc = document.getElementById('result-desc');
                    const icon = document.getElementById('result-icon');

                    if (data.result_status === 'success') {
                        icon.innerText = '💖';
                        title.innerText = '만남 성사!';
                        desc.innerText = '축하드립니다! 두 분의 오프라인 만남이 극적으로 성사되었습니다! ✨';
                    } else {
                        icon.innerText = '😢';
                        title.innerText = '아쉽지만 성립되지 않았습니다';
                        desc.innerText = '상대방 혹은 회원님이 오프라인 만남을 원하지 않아 이번 인연은 아쉽게 마무리되었습니다.';
                    }
                    return;
                }
                
                document.getElementById('theme-badge').innerText = `${data.theme_index + 1}단계 미션`;
                document.getElementById('theme-title').innerText = data.theme_text;
                
                const box = document.getElementById('chat-messages');
                if(data.messages.length !== lastMessageCount) {
                    lastMessageCount = data.messages.length;
                    
                    let html = '<div class="text-center text-gray-400 text-xs my-2 bg-white/70 py-2 px-4 rounded-full mx-auto shadow-xs">[알림] 채팅방에 입장했습니다. 대화를 시작해보세요!</div>';
                    data.messages.forEach(m => {
                        const isMe = m.sender === currentName;
                        html += `
                            <div class="flex flex-col ${isMe ? 'items-end' : 'items-start'} mb-2">
                                <span class="text-xs text-gray-400 mb-1 px-1 font-semibold">${m.sender}</span>
                                <div class="px-4 py-3 rounded-2xl max-w-[80%] break-words text-base shadow-xs ${isMe ? 'bg-gradient-to-r from-pink-500 to-rose-500 text-white rounded-br-xs' : 'bg-white text-gray-800 border border-gray-100 rounded-bl-xs'}">
                                    ${m.message}
                                </div>
                            </div>
                        `;
                    });
                    box.innerHTML = html;
                    box.scrollTop = box.scrollHeight;
                }
            } catch(e) {}
        }
    </script>
</body>
</html>
"""

ADMIN_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>관리자 대시보드</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://fonts.googleapis.com/css2?family=Pretendard:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>body { font-family: 'Pretendard', sans-serif; }</style>
</head>
<body class="bg-gray-100 min-h-screen p-6">
    <div class="max-w-4xl mx-auto space-y-6">
        <div class="bg-white p-6 rounded-3xl shadow-xl border border-gray-100">
            <h1 class="text-xl font-bold text-gray-800 mb-4 flex items-center gap-2">🛡️ 관리자 모니터링 대시보드 (영구 보존)</h1>
            <div id="live-logs" class="h-72 bg-gray-900 text-green-400 p-4 rounded-2xl font-mono text-sm overflow-y-auto space-y-2 shadow-inner">
                <p class="text-gray-500">[시스템] 로그 수신 대기 중...</p>
            </div>
        </div>
    </div>
    <script>
        setInterval(async () => {
            const res = await fetch('/api/all_logs');
            const data = await res.json();
            const logs = document.getElementById('live-logs');
            if(data.logs.length > 0) {
                logs.innerHTML = data.logs.map(l => `<p><span class="text-pink-400">[방 ${l.room_id}]</span> <span class="text-yellow-300">${l.sender}</span>: ${l.message}</p>`).join('');
                logs.scrollTop = logs.scrollHeight;
            }
        }, 1500);
    </script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def user_index():
    return USER_HTML

@app.get("/admin", response_class=HTMLResponse)
async def admin_index():
    return ADMIN_HTML

@app.post("/api/send")
async def api_send(data: dict):
    room_id = str(data.get("room_id"))
    sender = data.get("sender")
    message = data.get("message")
    if room_id not in rooms_db:
        rooms_db[room_id] = {"theme_index": 0, "messages": [], "is_ended": False, "votes": {}, "result_status": None}
    
    rooms_db[room_id]["messages"].append({"sender": sender, "message": message})
    admin_logs.append({"room_id": room_id, "sender": sender, "message": message})
    return {"status": "ok"}

@app.post("/api/next_theme")
async def api_next_theme(data: dict):
    room_id = str(data.get("room_id"))
    if room_id in rooms_db:
        rooms_db[room_id]["theme_index"] = (rooms_db[room_id]["theme_index"] + 1) % len(THEMES)
    return {"status": "ok"}

@app.post("/api/end_chat")
async def api_end_chat(data: dict):
    room_id = str(data.get("room_id"))
    if room_id in rooms_db:
        rooms_db[room_id]["is_ended"] = True
    return {"status": "ok"}

@app.post("/api/vote_meet")
async def api_vote_meet(data: dict):
    room_id = str(data.get("room_id"))
    sender = data.get("sender")
    vote = data.get("vote")
    
    if room_id in rooms_db:
        rooms_db[room_id]["votes"][sender] = vote
        votes = rooms_db[room_id]["votes"]
        
        if len(votes) >= 2:
            all_yes = all(v == True for v in votes.values())
            if all_yes:
                rooms_db[room_id]["result_status"] = "success"
            else:
                rooms_db[room_id]["result_status"] = "fail"
    return {"status": "ok"}

@app.post("/api/reset_room")
async def api_reset_room(data: dict):
    room_id = str(data.get("room_id"))
    if room_id in rooms_db:
        rooms_db[room_id] = {"theme_index": 0, "messages": [], "is_ended": False, "votes": {}, "result_status": None}
    return {"status": "ok"}

@app.get("/api/get_room")
async def api_get_room(room_id: str):
    if room_id not in rooms_db:
        rooms_db[room_id] = {"theme_index": 0, "messages": [], "is_ended": False, "votes": {}, "result_status": None}
    room = rooms_db[room_id]
    idx = room["theme_index"]
    return {
        "theme_index": idx, 
        "theme_text": THEMES[idx], 
        "messages": room["messages"],
        "is_ended": room["is_ended"],
        "result_status": room["result_status"]
    }

@app.get("/api/all_logs")
async def api_all_logs():
    return {"logs": admin_logs}