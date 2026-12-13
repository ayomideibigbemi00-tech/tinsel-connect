"""Wire protocol between the hub and device agents (JSON over WebSocket).

Every frame is a JSON object with a "type" field.

Agent -> hub:
  {"type": "hello", "token": str, "agent_version": str, "platform": str,
   "capabilities": [action names], "info": {...}}
  {"type": "progress", "task_id": str, "message": str}
  {"type": "result", "task_id": str, "ok": bool, "output": {...}, "error": str | None}
  {"type": "pong"}

Hub -> agent:
  {"type": "welcome", "device_id": str, "device_name": str}
  {"type": "task", "task_id": str, "action": str, "params": {...}, "timeout_s": float}
  {"type": "cancel", "task_id": str}
  {"type": "ping"}

The agent never receives free-form shell text: "action" must be one of its own
registered capabilities and "params" are validated by the agent again.
"""

from __future__ import annotations

PROTOCOL_VERSION = 1

AGENT_TO_HUB = {"hello", "progress", "result", "pong"}
HUB_TO_AGENT = {"welcome", "task", "cancel", "ping"}

# Close codes used on the agent socket.
CLOSE_UNAUTHORISED = 4401
CLOSE_REPLACED = 4409
CLOSE_PROTOCOL = 4400
