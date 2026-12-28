"""Run directly. The integration cases use the local Worker and SQLite only."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import real_hub
from client_box import Box, ME, answer
import task_store
from reply_journal import ReplyJournal


def stale(current):
    return {"status_code": 409, "conflict": True, "conflict_reason": "stale_cursor",
            "current_last_message_id": current, "new_messages": [{"id": "preview-only"}]}


def page(*ids, more=False):
    return {"messages": [{"id": i} for i in ids], "next_after_id": ids[-1] if ids else "", "has_more": more}


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "inflight.json"
        self.hub = Mock()
        self.wake = {"agent_id": ME, "task_id": "t", "messages": [{"id": "a"}, {"id": "b"}],
                     "suggested_ack_id": "sync"}
        self.j = self.restart()
        self.j.prepare(answer("a", "first"))

    def restart(self, sub="default"):
        return ReplyJournal(self.path, {"agent_id": ME, "hub_url": "https://example.invalid"}, "t", sub, self.wake)

    def test_repeated_conflicts_reread_original_tail(self):
        self.hub.post_message.side_effect = [stale("n1"), stale("n2"), stale("n3")]
        self.hub.get_task.side_effect = [page("n1"), page("n1", more=True), page("n2")]
        for n in (1, 2):
            self.assertEqual(self.restart().deliver(self.hub, True), "stale")
            j = self.restart()
            rows = j.review_context(self.hub)
            self.assertEqual([m["id"] for m in rows], [f"n{i}" for i in range(1, n + 1)])
            j.review(rows, lambda _: answer("a", f"revised{n}"))
        self.assertEqual(self.restart().deliver(self.hub, True), "stale")
        self.assertEqual(self.restart().review_context(self.hub), [])
        self.assertEqual(self.restart().deliver(self.hub, True), "blocked")
        self.assertEqual([c.kwargs["after_id"] for c in self.hub.get_task.call_args_list], ["sync", "sync", "n1"])
        requests = [c.kwargs for c in self.hub.post_message.call_args_list]
        self.assertEqual([r["expected_last_message_id"] for r in requests], ["sync", "n1", "n2"])
        self.assertEqual([r["content"] for r in requests], ["first", "revised1", "revised2"])
        self.assertEqual({r["last_acked_message_id"] for r in requests}, {"a"})

    def test_kill_during_review_consumes_budget(self):
        self.hub.post_message.return_value = stale("new")
        self.hub.get_task.return_value = page("new")
        self.j.deliver(self.hub, True)
        model = Mock(side_effect=InterruptedError)
        for _ in range(2):
            j = self.restart()
            with self.assertRaises(InterruptedError):
                j.review(j.review_context(self.hub), model)
        self.assertEqual(self.restart().review_context(self.hub), [])
        self.assertEqual((model.call_count, self.hub.post_message.call_count), (2, 1))

    def test_timeout_replays_exact_revised_request(self):
        self.hub.post_message.side_effect = [stale("n"), TimeoutError, {"id": "receipt", "deduplicated": True}]
        self.hub.get_task.return_value = page("n")
        self.j.deliver(self.hub, True)
        self.j.review(self.j.review_context(self.hub), lambda _: answer("a", "revised", waiting_on=["peer"]))
        with self.assertRaises(TimeoutError):
            self.j.deliver(self.hub, True)
        self.assertEqual(self.restart().deliver(self.hub, True), "posted")
        self.assertEqual(self.restart().deliver(self.hub, False), "posted")
        _, first, replay = self.hub.post_message.call_args_list
        self.assertEqual(first, replay)

    def test_unknown_then_revoked_never_resends(self):
        self.hub.post_message.return_value = {"id": " "}
        with self.assertRaises(ValueError):
            self.j.deliver(self.hub, True)
        self.assertEqual(self.restart().deliver(self.hub, False), "blocked")
        self.assertEqual(self.restart().deliver(self.hub, True), "blocked")
        self.hub.post_message.assert_called_once()

    def test_no_ack_expansion(self):
        self.hub.post_message.return_value = stale("new")
        self.hub.get_task.return_value = page("new")
        self.j.deliver(self.hub, True)
        self.j.review(self.j.review_context(self.hub), lambda _: answer("b", "wrong prefix"))
        self.assertEqual(self.restart().deliver(self.hub, True), "blocked")
        self.assertEqual(self.restart().ack, "a")

    def test_bad_pages_and_truncation_stop(self):
        for pages in ([page()], [page("sync")], [page("a")], [page("n", "n")], [page("other")],
                      [{**page("n"), "next_after_id": "wrong"}], [page("n", more=True), page("n")],
                      [page(str(n), more=True) for n in range(30)]):
            with self.subTest(size=len(pages)):
                j = self.j
                self.hub.get_task.side_effect = pages
                self.hub.post_message.return_value = stale("n")
                j.deliver(self.hub, True)
                self.assertEqual(j.review_context(self.hub), [])
                self.assertEqual(self.restart().deliver(self.hub, True), "blocked")
                self.path.unlink()
                self.j = self.restart()
                self.j.prepare(answer("a", "first"))

    def test_other_conflicts_never_trigger_review(self):
        self.hub.post_message.return_value = {"status_code": 409, "conflict_reason": "idempotency_mismatch"}
        self.assertEqual(self.j.deliver(self.hub, True), "conflict")
        self.assertEqual(self.restart().deliver(self.hub, True), "conflict")
        self.hub.post_message.assert_called_once()
        self.hub.get_task.assert_not_called()

    def test_corrupt_or_foreign_record_is_not_replaced(self):
        with self.assertRaises(task_store.StateCorrupt):
            self.restart("another")
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(task_store.StateCorrupt):
            self.restart()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{")


@unittest.skipIf(real_hub.unavailable(), real_hub.unavailable())
class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hub = real_hub.RealHub()
        self.addCleanup(hub.close)
        self.b = b = Box(Path(tmp.name), "journal", hub)
        self.addCleanup(b.close)
        b.watch()
        self.mid = b.say("original")
        self.concurrent = ["-c", f"""
from pathlib import Path
import sys, json
sys.path.insert(0, {str(b.client)!r})
import hub_api
if not Path({str(b.calls)!r}).exists():
    peer = hub_api.HubClient(dict(agent_id='a', api_token='ta', hub_url={hub.url!r}))
    for i in range(63):
        peer.post_message({b.task!r}, 'concurrent-%03d' % i, waiting_on=['b'] if i == 31 else [])
    peer.close()
"""]

    def test_paged_context_keeps_new_mention_for_next_wake(self):
        b = self.b
        res = b.runner(answer(self.mid, "reassessed"), meanwhile=self.concurrent)
        self.assertTrue(res["replied"])
        self.assertEqual((b.model_calls(), b.cursor(), b.posts()), (2, self.mid, ["reassessed"]))
        prompt = b.prompt.read_text(encoding="utf-8")
        for i in range(63):
            self.assertEqual(prompt.count(f"concurrent-{i:03d}"), 1)
        self.assertEqual([m["content"] for m in b.watch()["messages"]], ["concurrent-031"])

    def test_revoke_during_review(self):
        b = self.b
        self.concurrent[1] += f"""else:
    p = Path({str(b.cfg)!r})
    cfg = json.loads(p.read_text(encoding='utf-8'))
    cfg['auth'] = {{}}
    p.write_text(json.dumps(cfg), encoding='utf-8')
"""
        res = b.runner(answer(self.mid, "not sent"), meanwhile=self.concurrent, rc=3)
        self.assertEqual(res["reason"], "revoked_inflight")
        self.assertEqual((b.cursor(), b.posts(), b.pending()), (b.seed, [], [(self.mid, "post_conflict")]))
        self.assertEqual(b.runner(None, rc=3)["event"], "reply_conflict")
        self.assertEqual(b.model_calls(), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
