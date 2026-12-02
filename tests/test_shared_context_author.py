"""Publication and readback checks for the offline 1.1 definition profile."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import author


ROOT = Path(author.__file__).resolve().parent
EXAMPLE = ROOT / "examples" / "1.1" / "shared-context.task.json"


def example():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


class SharedContextAuthorTests(unittest.TestCase):
    def assert_problem(self, document, code="INVALID_DEFINITION", path=None):
        with self.assertRaises(author.Problem) as caught:
            author.validate(document)
        problem = caught.exception.result
        self.assertEqual(problem["code"], code, problem)
        if path is not None:
            self.assertEqual(problem.get("path"), path, problem)

    def test_both_local_profiles_and_versions(self):
        self.assertEqual(author.describe()["protocolVersion"], "1.0")
        self.assertIn("1.1", author.describe()["protocolVersions"])
        self.assertEqual(set(author.describe("1.1")["capabilities"]) - set(author.describe()["capabilities"]),
                         {"sharedContext"})
        unavailable = author.describe("1.1")["profile"]["unavailable"]
        self.assertTrue({"sharedContext.crossInstance", "sharedContext.externalSettlement", "dispatchBudget"}
                        <= set(unavailable))
        for path in (ROOT / "review.task.json", EXAMPLE, EXAMPLE.parent / "en" / EXAMPLE.name):
            author.validate(json.loads(path.read_text(encoding="utf-8")))
        doc = example()
        doc["protocolVersion"] = "1.0"
        self.assert_problem(doc)

    def test_grants_seeds_and_selectors_resolve_to_declared_names_and_types(self):
        replacements = [
            ("sharedContext.scopes.figure.parent", "missing"),
            ("sharedContext.scopes.figure.subject", "start.absent"),
            ("sharedContext.entries.dispute.scope", "missing"),
            ("sharedContext.entries.brief.initial.from", "start.absent"),
            ("sharedContext.entries.brief.valueType", "bool"),
            ("sharedContext.activities.inspect.open", ["missing"]),
            ("sharedContext.activities.inspect.read", ["unknown"]),
            ("sharedContext.activities.inspect.register", ["unknown"]),
            ("sharedContext.activities.unassigned", {"read": ["dispute"]}),
            ("activities.resolve.routes.0.settle.route", 2),
            ("activities.resolve.routes.0.settle.entry", "brief"),
            ("activities.resolve.routes.0.settle.from", "in.absent"),
            ("activities.resolve.routes.0.settle.from", "out.settledItem"),
            ("activities.resolve.routes.0.settle.versionFrom", "in.item"),
            ("activities.resolve.routes.0.settle.versionFrom", "out.conclusion"),
            ("activities.resolve.routes.0.settle.at", "resume"),
        ]
        for field, value in replacements:
            with self.subTest(field=field):
                doc = example()
                target = doc
                *parents, leaf = field.split(".")
                for parent in parents:
                    target = target[int(parent)] if isinstance(target, list) else target[parent]
                target[leaf] = value
                self.assert_problem(doc)

        doc = example()
        grant = doc["sharedContext"]["activities"]["resolve"]
        grant["read"].remove("dispute")
        grant["register"].remove("dispute")
        self.assert_problem(doc, path="/activities/resolve/routes/0/settle/entry")

    def test_old_positional_settlement_and_settlement_without_context_are_invalid(self):
        doc = example()
        rule = doc["activities"]["resolve"]["routes"][0].pop("settle")
        doc["sharedContext"]["activities"]["resolve"]["settle"] = [{**rule, "route": 0}]
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle")

        doc = json.loads((ROOT / "review.task.json").read_text(encoding="utf-8"))
        doc["protocolVersion"] = "1.1"
        doc["activities"]["draft"]["routes"][0]["settle"] = {"entry": "dispute", "from": "in.item", "at": "accept"}
        self.assert_problem(doc, path="/activities/draft/routes/0/settle")

    def test_all_granted_scopes_have_resolvable_ancestor_subjects(self):
        doc = example()
        scopes = doc["sharedContext"]["scopes"]
        scopes["figure"]["parent"] = "paper"
        scopes["paper"] = {"parent": "$root", "subject": "start.figure"}
        author.validate(doc)
        scopes["paper"]["subject"] = "in.figure"
        self.assert_problem(doc, path="/sharedContext/scopes/paper/subject")
        scopes["paper"]["parent"] = "figure"
        self.assert_problem(doc)

    def test_settlement_checks_each_variant_that_can_take_the_route(self):
        doc = example()
        activity = doc["activities"]["resolve"]
        edge = activity["routes"][0]["default"]
        activity["output"] = {"variants": {"defer": {}, "accept": {"resolved": "ref"}}}
        activity["routes"].insert(0, {"when": ["out.kind", "eq", "defer"], "exit": edge})
        settlement = activity["routes"][1]["settle"]
        settlement["versionFrom"] = "out.resolved"
        author.validate(doc)

        output = activity["output"]["variants"]["accept"]
        output["resolved"] = "text"
        self.assert_problem(doc, path="/activities/resolve/routes/1/settle/versionFrom")
        output["resolved"] = "ref"

        activity["routes"].pop(0)
        self.assert_problem(doc, path="/activities/resolve/routes/0/settle/versionFrom")

    def test_publication_requires_a_possible_issue_source_for_settlement(self):
        grant = {"read": ["finding"]}
        doc = {
            "protocolVersion": "1.1", "taskId": "review-finding", "goal": "Resolve a finding.",
            "roles": ["reviewer"],
            "start": {"input": {"finding": "text"}, "activity": "review"},
            "activities": {"review": {
                "assignee": "reviewer", "goal": "Resolve the finding.", "execution": {"kind": "rule"},
                "input": {}, "output": {"finding": "ref"}, "routes": [{
                    "default": {"end": "result"},
                    "settle": {"entry": "finding", "from": "out.finding", "at": "accept"},
                }],
            }},
            "sharedContext": {
                "scopes": {}, "activities": {"review": grant},
                "entries": {"finding": {
                    "scope": "$root", "kind": "issue", "valueType": "text",
                    "initial": {"key": "report", "from": "start.finding"},
                }},
            },
        }
        with TemporaryDirectory() as temp:
            db = Path(temp) / "definitions.db"
            raw_without_source = json.dumps(doc)
            with self.assertRaises(author.Problem) as caught:
                author.publish(db, raw_without_source, doc, "publication", None)
            problem = caught.exception.result
            self.assertEqual(problem["code"], "INVALID_DEFINITION", problem)
            self.assertEqual(problem["path"], "/activities/review/routes/0/settle/from", problem)
            self.assertFalse(db.exists())

            grant["register"] = ["finding"]
            raw_with_source = json.dumps(doc)
            receipt = author.publish(db, raw_with_source, doc, "publication", None)
            self.assertEqual(receipt["definition"], "review-finding@1")
            self.assertEqual(author.read(db, receipt["definition"])["document"], doc)

            unbound = json.loads(raw_without_source)
            with self.assertRaises(author.Problem) as caught:
                author.publish(db, raw_without_source, unbound, "revision", receipt["definition"])
            self.assertEqual(caught.exception.result["code"], "INVALID_DEFINITION")
            self.assertEqual(author.publish(db, raw_with_source, doc, "publication", None), receipt)
            self.assertEqual(author.read(db, receipt["definition"])["document"], doc)

    def test_wait_settlement_and_budget_fail_closed_in_the_offline_profile(self):
        doc = example()
        route = doc["activities"]["resolve"]["routes"][0]
        rule = route["settle"]
        doc["sources"] = ["confirmation"]
        wait = {"mode": "observe", "source": "confirmation", "subject": "start.figure", "semantics": "state",
                "fact": {"ready": "bool"}, "when": ["fact.ready", "eq", True], "resume": route["default"]}
        doc["waits"] = {"save": wait}
        route["default"] = {"wait": "save"}
        self.assert_problem(doc, path="/activities/resolve/routes/0/settle/at")
        rule["at"] = "resume"
        self.assert_problem(doc, path="/activities/resolve/routes/0/settle/at")
        wait.update({"mode": "request", "method": "save@1"})
        self.assert_problem(doc, "UNSUPPORTED_CAPABILITY", "/activities/resolve/routes/0/settle/at")
        doc = example()
        doc["dispatchBudget"] = {"unit": "request", "limit": 1, "maxPerDispatch": 2}
        self.assert_problem(doc, path="/dispatchBudget/maxPerDispatch")
        doc["dispatchBudget"]["maxPerDispatch"] = 1
        self.assert_problem(doc, "UNSUPPORTED_CAPABILITY", "/dispatchBudget")

    def test_cli_retries_and_reads_original_documents_across_versions(self):
        def run(*args, ok=True):
            reply = subprocess.run([sys.executable, str(ROOT / "author.py"), *map(str, args)],
                                   capture_output=True, text=True)
            self.assertEqual(reply.returncode, 0 if ok else 1, reply.stderr or reply.stdout)
            return json.loads(reply.stdout)

        with TemporaryDirectory() as temp:
            db = Path(temp) / "definitions.db"
            legacy = ROOT / "review.task.json"
            old = json.loads(legacy.read_text(encoding="utf-8"))
            candidate = {**example(), "taskId": old["taskId"]}
            new = Path(temp) / "new.json"
            raw = json.dumps(candidate, indent=3, ensure_ascii=False) + "\n"
            new.write_text(raw, encoding="utf-8")
            first = run("publish", legacy, "--db", db, "--request-id", "first")
            second = run("publish", new, "--db", db, "--request-id", "second", "--base", first["definition"])
            self.assertEqual(first, run("publish", legacy, "--db", db, "--request-id", "first"))
            self.assertEqual(second, run("publish", new, "--db", db, "--request-id", "second", "--base", first["definition"]))
            self.assertEqual(run("publish", new, "--db", db, "--request-id", "first", ok=False)["code"], "KEY_CONFLICT")
            stale = run("publish", new, "--db", db, "--request-id", "stale", "--base", first["definition"], ok=False)
            self.assertEqual((stale["code"], stale["current"]), ("STALE_BASE", second["definition"]))
            self.assertEqual(run("read", first["definition"], "--db", db)["document"], old)
            self.assertEqual(run("read", second["definition"], "--db", db)["document"], candidate)
            with closing(sqlite3.connect(db)) as connection:
                rows = connection.execute("SELECT document FROM task_definitions ORDER BY revision").fetchall()
            self.assertEqual(rows, [(legacy.read_text(encoding="utf-8"),), (raw,)])
