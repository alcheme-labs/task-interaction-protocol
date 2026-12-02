"""Replay the published bilingual examples with the two independent consumers."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "1.1" / "en"


class PublishedReplayTests(unittest.TestCase):
    def command(self, *args):
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def check_replays(self, source, vectors):
        with TemporaryDirectory() as temp:
            db = Path(temp) / "definitions.db"
            author = (sys.executable, "author.py")
            receipt = self.command(*author, "publish", source, "--db", db, "--request-id", "publication")
            readback = self.command(*author, "read", receipt["definition"], "--db", db)
            self.assertEqual(readback["document"], json.loads(source.read_text(encoding="utf-8")))
            published = Path(temp) / "published.json"
            published.write_text(json.dumps(readback["document"], ensure_ascii=False), encoding="utf-8")
            expected = [
                {"name": case["name"], "states": case["expect"], "outcomes": case["outcomes"], "final": case["final"]}
                for case in json.loads(vectors.read_text(encoding="utf-8"))["cases"]
            ]
            for command in ((sys.executable, "replay.py"), ("node", "replay.mjs")):
                with self.subTest(consumer=command[1]):
                    self.assertEqual(self.command(*command, published, vectors), expected)

    def test_published_examples_replay_in_python_and_node(self):
        for version, task_file, chinese, english in (
            ("1.0", "review.task.json", ROOT, ROOT / "examples" / "en"),
            ("1.1", "shared-context.task.json", ROOT / "examples" / "1.1", ROOT / "examples" / "1.1" / "en"),
        ):
            for locale, directory in (("zh", chinese), ("en", english)):
                with self.subTest(version=version, locale=locale):
                    self.check_replays(directory / task_file, directory / "conformance.json")

    def handoff_example(self):
        task = json.loads((EXAMPLE / "shared-context.task.json").read_text(encoding="utf-8"))
        cases = json.loads((EXAMPLE / "conformance.json").read_text(encoding="utf-8"))["cases"]
        case = next(row for row in cases if row["name"] == "reject-unreadable-handoff-and-correct")
        return task, case["start"], {event["key"]: event for event in case["events"]}

    def check_variant(self, task, start, events, states, outcomes):
        case = {"name": self.id(), "start": start, "events": events,
                "expect": states, "outcomes": outcomes, "final": None}
        with TemporaryDirectory() as temp:
            definition, vectors = Path(temp) / "task.json", Path(temp) / "vectors.json"
            definition.write_text(json.dumps(task), encoding="utf-8")
            vectors.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
            self.check_replays(definition, vectors)

    def test_required_result_cannot_carry_a_private_reference(self):
        task, start, event = self.handoff_example()
        task["activities"]["resolve"]["input"]["bundle"] = "resultId"
        for route in task["activities"]["inspect"]["routes"]:
            edge = route.get("exit") or route["default"]
            edge["with"] = {"item": "out.issue", "bundle": "result"}
        public = event["corrected-handoff"]
        issue = public["output"]["issue"]
        # The direct item is public. Only reading the result reveals its private note.
        wrapped = {**public, "key": "private-result", "output": {
            "kind": "withNote", "issue": issue, "note": {"$context": "note"}
        }}
        read = {"op": "getWork", "actor": "P2", "key": "receive-bundle",
                "expectWork": {"input": {"item": issue, "bundle": "R1"}}}
        self.check_variant(task, start,
            [event["private-reading"], event["release-issue"], wrapped, wrapped, event["no-successor-opened"], public, read],
            ["OPEN:inspect:1"] * 6 + ["OPEN:resolve:1"] * 2,
            ["registered", "registered", "rejected", "rejected", "progress", "accepted", "work"])

    def test_matched_observation_preserves_wait_if_successor_cannot_read_input(self):
        task, start, event = self.handoff_example()
        task["sources"] = ["confirmation"]
        start["sources"] = {"confirmation": "provider"}
        task["activities"]["inspect"]["routes"] = [{"default": {"wait": "ready"}}]
        task["waits"] = {"ready": {
            "mode": "observe", "semantics": "state", "source": "confirmation", "subject": "start.figure",
            "fact": {"ready": "bool"}, "when": ["fact.ready", "eq", True],
            "resume": {"next": "resolve", "with": {"item": "out.issue"}}
        }}
        signal = {"op": "signal", "source": "provider", "key": "confirmed", "subject": start["input"]["figure"],
                  "version": 1, "fact": {"ready": True}}
        self.check_variant(task, start,
            [event["private-reading"], event["hand-private-ref"], signal, signal, event["no-successor-opened"]],
            ["OPEN:inspect:1"] * 2 + ["WAIT:ready"] * 4,
            ["registered", "accepted", "not_matched(invalidated)", "not_matched(invalidated)", "progress"])


if __name__ == "__main__":
    unittest.main()
