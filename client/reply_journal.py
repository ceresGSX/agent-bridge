"""One durable reply under the task_store runner lock. No cursor writes here."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import task_store

MAX_REVIEWS = 2
HELD_PHASES = {"stale", "blocked", "draft", "conflict"}


def client_message_id(agent_id: str, task_id: str, ack: str) -> str:
    # Keep the pre-upgrade key even after an ambiguous HTTP outcome.
    digest = hashlib.sha256(f"{agent_id}|{task_id}|{ack}".encode()).hexdigest()[:16]
    return f"{agent_id}-codex-{ack}-{digest}"


def _valid(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


class ReplyJournal:
    def __init__(self, path: Path, cfg: dict, task: str, subscription: str, wake: dict):
        self.path = path
        self.task = task
        self.agent = cfg["agent_id"]
        self.ids = [m.get("id") for m in wake["messages"]]
        self.origin = wake.get("suggested_ack_id")
        if (wake.get("agent_id") != self.agent or wake.get("task_id") != task or not _valid(self.origin)
                or not self.ids or not all(map(_valid, self.ids)) or len(set(self.ids)) != len(self.ids)):
            raise ValueError("唤醒身份、批次或末条无效")
        self.scope = {"version": 1, "agent": self.agent, "task": task, "subscription": subscription,
                      "hub": hashlib.sha256(cfg["hub_url"].encode()).hexdigest()}
        self.record: dict[str, Any] = {}
        saved = task_store.load_inflight(path)
        if saved is None:
            return
        legacy = set(saved) == {"batch_key", "result"}
        if (legacy and subscription != "default") or (not legacy and saved.get("scope") != self.scope):
            raise task_store.StateCorrupt("在途记录的身份、订阅、Hub 或版本不符")
        if not legacy and saved.get("phase") in HELD_PHASES:
            saved["result"] = saved.pop("held_result", None)
        result = saved.get("result")
        if not isinstance(result, dict) or not _valid(result.get("ack_up_to")):
            raise task_store.StateCorrupt("在途决策损坏")
        ack = result["ack_up_to"].strip()
        # An ACK or interactive confirmation can precede journal cleanup.
        if ack not in self.ids and (ack == wake.get("acked_after_id") or saved.get("batch_key") != self.ids[-1]):
            return
        if saved.get("batch_key") != self.ids[-1] or ack not in self.ids:
            raise task_store.StateCorrupt("在途批次不匹配")
        if legacy:
            self.prepare(result)
            return
        phase = saved.get("phase")
        count = saved.get("reviews")
        if (saved.get("ids") != self.ids or saved.get("origin") != self.origin
                or type(count) is not int or not 0 <= count <= MAX_REVIEWS
                or not _valid(saved.get("tail")) or (not count and saved["tail"] != self.origin)
                or saved.get("key") != client_message_id(self.agent, task, ack)
                or phase not in ("ready", "sending", "stale", "posted", "draft", "conflict", "blocked")
                or (phase == "posted" and not _valid(saved.get("posted_id")))
                or (phase == "stale" and saved.get("reason") != "stale_cursor")):
            raise task_store.StateCorrupt("在途记录的范围、阶段或回执无效")
        self.record = saved

    def _save(self, **changes: Any) -> None:
        updated = {**self.record, **changes}
        disk = updated
        if updated["phase"] in HELD_PHASES:
            # R3 only reads batch_key/result. A rollback must not send a rejected draft.
            held = updated["result"]
            fallback = {"ack_up_to": held["ack_up_to"], "should_reply": False, "reply": "", "waiting_on": [],
                        "needs_human": True, "blocked_reason": "Unresolved reply from a newer runner"}
            disk = {**updated, "held_result": held, "result": fallback}
        task_store.save_inflight(self.path, disk)
        self.record = updated

    @property
    def ack(self) -> str:
        return self.record["result"]["ack_up_to"].strip()

    def prepare(self, result: dict) -> None:
        ack = str(result.get("ack_up_to") or "").strip()
        if self.record or ack not in self.ids:
            raise ValueError(f"ack_up_to={ack!r} 不在本次唤醒批次内或已有在途决策")
        self._save(scope=self.scope, ids=self.ids, batch_key=self.ids[-1], origin=self.origin,
                   tail=self.origin, phase="ready", reviews=0, key=client_message_id(self.agent, self.task, ack),
                   result={**result, "ack_up_to": ack})

    def review_context(self, hub: Any) -> list[dict]:
        """Read from the original tail every time. Never trust the 20-row conflict preview."""
        if self.record["phase"] != "stale":
            raise ValueError("没有可重评的冲突")
        if self.record["reviews"] >= MAX_REVIEWS:
            self._save(phase="blocked", reason="review_limit")
            return []
        try:
            rows, tail = task_store.fetch_all_since_cursor(hub, self.task, self.origin, require_complete=True)
        except ValueError:
            self._save(phase="blocked", reason="incomplete_context")
            return []
        ids = [m["id"] for m in rows]
        previous = self.record["tail"]
        current = self.record.get("current")
        if (tail == previous or (previous != self.origin and previous not in ids)
                or set(self.ids).intersection(ids) or (current is not None and current not in ids)):
            self._save(phase="blocked", reason="inconsistent_context")
            return []
        return rows

    def review(self, rows: list[dict], evaluate: Any) -> None:
        if self.record["phase"] != "stale" or self.record["reviews"] >= MAX_REVIEWS or not rows:
            raise ValueError("重评前提不成立")
        # Reserve before starting the model. A kill here consumes, never resets, a slot.
        self._save(reviews=self.record["reviews"] + 1)
        result = evaluate(rows)
        if result.get("ack_up_to") != self.ack:
            self._save(phase="blocked", reason="review_changed_ack")
            return
        self._save(phase="ready", result=result, tail=rows[-1]["id"], reason="", current=None)

    def deliver(self, hub: Any, allowed: bool) -> str:
        phase = self.record["phase"]
        if phase not in ("ready", "sending", "stale"):
            return phase
        result = self.record["result"]
        text = str(result.get("reply") or "").strip()
        if result.get("should_reply") is not True or not text:
            if phase != "ready":
                raise task_store.StateCorrupt("在途请求缺少正文")
            return "silent"
        if not allowed:
            if phase == "sending" or phase == "stale" or self.record["reviews"]:
                self._save(phase="blocked", reason="revoked_inflight")
            else:
                self._save(phase="draft")
        elif phase != "stale":
            wo = result.get("waiting_on")
            waiting = [str(x).strip() for x in wo if str(x).strip()] if isinstance(wo, list) else None
            self._save(phase="sending")
            response = hub.post_message(task_id=self.task, content=text, waiting_on=waiting,
                                        expected_last_message_id=self.record["tail"],
                                        client_message_id=self.record["key"], last_acked_message_id=self.ack)
            if response.get("conflict") or response.get("status_code") == 409:
                reason = response.get("conflict_reason") or "unknown_conflict"
                if reason == "stale_cursor" and response.get("status_code") == 409:
                    self._save(phase="stale", reason=reason, current=response.get("current_last_message_id"))
                else:
                    self._save(phase="conflict", reason=reason)
            elif not _valid(response.get("id")):
                raise ValueError("Hub 未返回有效消息 ID，保留原请求")
            else:
                self._save(phase="posted", posted_id=response["id"])
        return self.record["phase"]
