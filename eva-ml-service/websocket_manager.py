"""
EVA WebSocket Manager — Real-time progress updates
Add to HF app.py and Render app.py
"""
import json
import asyncio
from typing import Dict, Set
from fastapi import WebSocket, WebSocketDisconnect, APIRouter

router = APIRouter()

# ── Connection Manager ────────────────────────────────────────────────────────
class ConnectionManager:
    def __init__(self):
        self.connections: Dict[str, Set[WebSocket]] = {}

    async def connect(self, ws: WebSocket, job_id: str):
        await ws.accept()
        self.connections.setdefault(job_id, set()).add(ws)

    def disconnect(self, ws: WebSocket, job_id: str):
        self.connections.get(job_id, set()).discard(ws)

    async def send(self, job_id: str, data: dict):
        dead = set()
        for ws in self.connections.get(job_id, set()):
            try:
                await ws.send_text(json.dumps(data))
            except Exception:
                dead.add(ws)
        for ws in dead:
            self.connections.get(job_id, set()).discard(ws)

manager = ConnectionManager()

# ── WebSocket Endpoint ────────────────────────────────────────────────────────
@router.websocket("/ws/{job_id}")
async def websocket_endpoint(ws: WebSocket, job_id: str):
    await manager.connect(ws, job_id)
    try:
        while True:
            await ws.receive_text()  # keep alive
    except WebSocketDisconnect:
        manager.disconnect(ws, job_id)

# ── Progress Helper (import this anywhere) ────────────────────────────────────
async def send_progress(job_id: str, step: str, message: str, percent: int = 0, done: bool = False, error: str = None):
    await manager.send(job_id, {
        "job_id": job_id,
        "step": step,
        "message": message,
        "percent": percent,
        "done": done,
        "error": error,
    })
