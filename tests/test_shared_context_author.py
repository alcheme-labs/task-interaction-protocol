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
        self.assertIn("dispatchBudget", author.describe("1.1")["profile"]["unavailable"])
        for path in (ROOT / "review.task.json", EXAMPLE, EXAMPLE.parent / "en" / EXAMPLE.name):
            author.validate(json.loads(path.read_text(encoding="utf-8")))
        doc = example()
        doc["protocolVersion"] = "1.0"
        self.assert_problem(doc, path="/sharedContext")

    def test_grants_seeds_and_selectors_resolve_to_declared_names_and_types(self):
        replacements = [
            ("scopes.figure.parent", "missing"),
            ("scopes.figure.subject", "start.absent"),
            ("entries.dispute.scope", "missing"),
            ("entries.brief.initial.from", "start.absent"),
            ("entries.brief.valueType", "bool"),
            ("activities.inspect.open", ["missing"]),
            ("activities.inspect.read", ["unknown"]),
            ("activities.inspect.register", ["unknown"]),
            ("activities.unassigned", {"read": ["dispute"]}),
            ("activities.resolve.settle.0.route", 2),
            ("activities.resolve.settle.0.entry", "brief"),
            ("activities.resolve.settle.0.from", "out.conclusion"),
            ("activities.resolve.settle.0.at", "resume"),
        ]
        for field, value in replacements:
            with self.subTest(field=field):
                doc = example()
                target = doc["sharedContext"]
                *parents, leaf = field.split(".")
                for parent in parents:
                    target = target[int(parent)] if isinstance(target, list) else target[parent]
                target[leaf] = value
                self.assert_problem(doc)

        doc = example()
        grant = doc["sharedContext"]["activities"]["resolve"]
        grant["read"].remove("dispute")
        grant["register"].remove("dispute")
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle/0/entry")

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
        rules = doc["sharedContext"]["activities"]["resolve"]["settle"]
        rules[0].update({"route": 1, "from": "out.resolved"})
        author.validate(doc)
        rules.append({**rules[0], "from": "in.item"})
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle/1/route")
        rules.pop()
        activity["routes"].pop(0)
        rules[0]["route"] = 0
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle/0/from")

    def test_wait_settlement_and_budget_fail_closed_in_the_offline_profile(self):
        doc = example()
        rule = doc["sharedContext"]["activities"]["resolve"]["settle"][0]
        route = doc["activities"]["resolve"]["routes"][0]
        doc["sources"] = ["confirmation"]
        wait = {"mode": "observe", "source": "confirmation", "subject": "start.figure", "semantics": "state",
                "fact": {"ready": "bool"}, "when": ["fact.ready", "eq", True], "resume": route["default"]}
        doc["waits"] = {"save": wait}
        route["default"] = {"wait": "save"}
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle/0/at")
        rule["at"] = "resume"
        self.assert_problem(doc, path="/sharedContext/activities/resolve/settle/0/at")
        wait.update({"mode": "request", "method": "save@1"})
        self.assert_problem(doc, "UNSUPPORTED_CAPABILITY", "/waits/save")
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
