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
from replay import replay


ROOT = Path(author.__file__).resolve().parent
EXAMPLE = ROOT / "examples" / "1.1" / "shared-context.task.json"


def example():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def branching_example():
    doc = example()
    doc["start"]["activity"] = "choose"
    doc["activities"]["choose"] = {
        "assignee": "reader", "goal": "Choose which source should report the issue.",
        "execution": {"kind": "rule"}, "input": {"record": "text"}, "output": {"inspect": "bool"},
        "routes": [
            {"when": ["out.inspect", "eq", True], "exit": {"next": "inspect", "with": {"record": "in.record"}}},
            {"default": {"next": "alternative"}},
        ],
    }
    doc["activities"]["alternative"] = {
        "assignee": "reader", "goal": "Report the issue from the alternate source.",
        "execution": {"kind": "rule"}, "input": {}, "output": {"finding": "ref"},
        "routes": [{"default": {"next": "resolve", "with": {"item": "out.finding"}}}],
    }
    doc["sharedContext"]["activities"]["alternative"] = {
        "open": ["record"], "read": ["dispute"], "register": ["dispute"],
    }
    return doc


class SharedContextAuthorTests(unittest.TestCase):
    def assert_problem(self, document, code="INVALID_DEFINITION", path=None):
        with self.assertRaises(author.Problem) as caught:
            author.validate(document)
        problem = caught.exception.result
        self.assertEqual(problem["code"], code, problem)
        if path is not None:
            self.assertEqual(problem.get("path"), path, problem)

    def assert_invalid_publication(self, document, path):
        with TemporaryDirectory() as temp:
            db = Path(temp) / "definitions.db"
            with self.assertRaises(author.Problem) as caught:
                author.publish(db, json.dumps(document), document, "publication", None)
            problem = caught.exception.result
            self.assertEqual(problem["code"], "INVALID_DEFINITION", problem)
            self.assertEqual(problem.get("path"), path, problem)
            self.assertFalse(db.exists())

    def test_both_local_profiles_and_versions(self):
        self.assertEqual(author.describe()["protocolVersion"], "1.0")
        self.assertIn("1.1", author.describe()["protocolVersions"])
        self.assertEqual(set(author.describe("1.1")["capabilities"]) - set(author.describe()["capabilities"]),
                         {"sharedContext", "check.sync"})
        unavailable = author.describe("1.1")["profile"]["unavailable"]
        self.assertTrue({"sharedContext.crossInstance", "sharedContext.externalSettlement", "dispatchBudget"}
                        <= set(unavailable))
        for path in (ROOT / "review.task.json", EXAMPLE, EXAMPLE.parent / "en" / EXAMPLE.name):
            author.validate(json.loads(path.read_text(encoding="utf-8")))
        doc = example()
        doc["protocolVersion"] = "1.0"
        self.assert_problem(doc)

    def test_review_example_requires_explicit_approval_to_finish(self):
        for directory in (ROOT, ROOT / "examples" / "en"):
            with self.subTest(directory=directory):
                doc = json.loads((directory / "review.task.json").read_text(encoding="utf-8"))
                variants = doc["activities"]["review"]["output"]["variants"]
                variants["defer"] = {"reason": "text"}
                author.validate(doc)
                final = {"summary": "Revised conclusion.", "confirm": False}
                replay(doc, {
                    "name": "defer-then-approve",
                    "start": {
                        "bindings": {"writer": "P1", "reviewer": "P2"},
                        "sources": {"confirmation": "S1"},
                        "input": {"brief": "Review the conclusion.", "caseKey": "C-7"},
                    },
                    "events": [
                        {"op": "submit", "actor": "P1", "key": "draft",
                         "output": {"summary": "Initial conclusion.", "confirm": False}},
                        {"op": "submit", "actor": "P2", "key": "defer",
                         "output": {"kind": "defer", "reason": "Clarify the source."}},
                        {"op": "submit", "actor": "P1", "key": "revise", "output": {"summary": final["summary"]}},
                        {"op": "submit", "actor": "P2", "key": "approve", "output": {"kind": "approve"}},
                    ],
                    "expect": ["OPEN:draft:1", "OPEN:review:1", "OPEN:draft:2", "OPEN:review:2", "DONE"],
                    "outcomes": ["accepted", "accepted", "accepted", "accepted"],
                    "final": final,
                })
                variants["defer"] = {}
                self.assert_problem(doc, path="/activities/review/routes/1/default/reason")

    def test_required_handoff_of_checked_evidence_needs_read_access(self):
        doc = example()
        doc["sharedContext"]["activities"]["deliver"]["read"].remove("verification")
        self.assert_invalid_publication(doc, "/activities/resolve/routes/0/default/with/decision")

        resolve, deliver = (doc["activities"][name] for name in ("resolve", "deliver"))
        resolve["routes"][0].pop("settle")
        resolve["output"]["proof"] = resolve["output"].pop("evidence")
        resolve["checks"][0]["with"]["evidence"] = "out.proof"
        mapping = resolve["routes"][0]["default"]["with"]
        deliver["routes"][0]["default"]["end"] = "result"
        deliver["input"]["decision?"] = deliver["input"].pop("decision")
        author.validate(doc)
        del mapping["decision"], deliver["input"]["decision?"]
        author.validate(doc)
        mapping["record"] = "out.proof"
        deliver["input"]["record?"] = "ref"
        author.validate(doc)
        deliver["input"]["record"] = deliver["input"].pop("record?")
        self.assert_invalid_publication(doc, "/activities/resolve/routes/0/default/with/record")

    def test_unconditional_forward_of_checked_result_needs_read_access(self):
        doc = example()
        doc["activities"]["deliver"]["routes"] = [
            {"default": {"next": "archive", "with": {"report": "in.decision"}}}]
        doc["activities"]["archive"] = {
            "assignee": "reader", "goal": "Archive the report.", "execution": {"kind": "rule"},
            "input": {"report": "resultId"}, "output": {}, "routes": [{"default": {"end": "in.report"}}],
        }
        grant = doc["sharedContext"]["activities"]["archive"] = {"read": ["dispute"]}
        self.assert_invalid_publication(doc, "/activities/deliver/routes/0/default/with/report")
        grant["read"].append("verification")
        author.validate(doc)

        # The relay can instead finish with the checked report and forward an
        # unchecked report from another producer to the restricted archive.
        grant["read"].remove("verification")
        doc["activities"]["deliver"]["output"] = {"finish": "bool"}
        doc["activities"]["deliver"]["routes"].insert(0, {
            "when": ["out.finish", "eq", True], "exit": {"end": "in.decision"}})
        doc["activities"]["inspect"]["routes"][-1]["default"] = {
            "next": "deliver", "with": {"item": "out.issue", "decision": "result"}}
        author.validate(doc)

    def test_rework_must_allow_replacing_evidence_required_fresh_each_round(self):
        doc = example()
        deliver = doc["activities"]["deliver"]
        deliver["output"] = {"retry": "bool"}
        deliver["routes"].insert(0, {
            "when": ["out.retry", "eq", True],
            "exit": {"return": "resolve", "base": "in.decision", "reason": "start.brief", "edit": ["conclusion"]},
        })
        # Recheck a report without closing the issue on the first pass.
        doc["activities"]["resolve"]["routes"][0].pop("settle")
        self.assert_invalid_publication(doc, "/activities/deliver/routes/0/exit/edit")
        deliver["routes"][0]["exit"]["edit"].append("evidence")
        author.validate(doc)

    def test_grants_seeds_and_selectors_resolve_to_declared_names_and_types(self):
        replacements = [
            ("sharedContext.scopes.record.parent", "missing"),
            ("sharedContext.scopes.record.subject", "start.absent"),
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
        scopes["record"]["parent"] = "batch"
        scopes["batch"] = {"parent": "$root", "subject": "start.record"}
        self.assert_invalid_publication(doc, "/activities/inspect/routes/0/exit/with/item")
        doc["sharedContext"]["activities"]["inspect"]["open"].insert(0, "batch")
        with TemporaryDirectory() as temp:
            db = Path(temp) / "definitions.db"
            receipt = author.publish(db, json.dumps(doc), doc, "publication", None)
            self.assertEqual(author.read(db, receipt["definition"])["document"], doc)
        scopes["batch"]["subject"] = "in.record"
        self.assert_problem(doc, path="/sharedContext/scopes/batch/subject")
        scopes["batch"]["parent"] = "record"
        self.assert_problem(doc)

    def test_settlement_checks_each_variant_that_can_take_the_route(self):
        doc = example()
        activity = doc["activities"]["resolve"]
        activity.pop("checks")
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

    def test_issue_evidence_check_requires_supported_and_consistent_inputs(self):
        invalid_definitions = {}
        for label, field, value in (
            ("unknown method", "method", "unknownEvidence@1"),
            ("asynchronous check", "mode", "async"),
        ):
            doc = example()
            doc["activities"]["resolve"]["checks"][0][field] = value
            invalid_definitions[label] = doc
        for label, field, value in (
            ("entry is an issue", "entry", {"const": "dispute"}),
            ("issue uses a different selector", "issue", "in.item"),
        ):
            doc = example()
            doc["activities"]["resolve"]["checks"][0]["with"][field] = value
            invalid_definitions[label] = doc

        doc = example()
        checks = doc["activities"]["resolve"]["checks"]
        checks.append({**checks[0], "criterion": "A second check with a conflicting ID."})
        invalid_definitions["duplicate check ID"] = doc

        doc = example()
        del doc["activities"]["resolve"]["output"]["evidence"]
        invalid_definitions["missing evidence output"] = doc

        doc = example()
        doc["activities"]["resolve"]["output"]["evidence"] = "text"
        invalid_definitions["evidence output is not a reference"] = doc

        doc = example()
        doc["sharedContext"]["entries"]["verification"]["scope"] = "$root"
        invalid_definitions["evidence and issue use different scopes"] = doc

        doc = example()
        doc["sharedContext"]["activities"]["resolve"]["register"].remove("verification")
        invalid_definitions["checker cannot register verification"] = doc

        for label, doc in invalid_definitions.items():
            with self.subTest(case=label):
                with self.assertRaises(author.Problem) as caught:
                    author.validate(doc)
                problem = caught.exception.result
                self.assertTrue(problem.get("path", "").startswith("/activities/resolve/checks"), problem)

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

    def test_publication_rejects_an_issue_without_an_upstream_source(self):
        for registrar in (None, "resolve", "deliver"):
            with self.subTest(registrar=registrar), TemporaryDirectory() as temp:
                doc = example()
                grants = doc["sharedContext"]["activities"]
                for activity, grant in grants.items():
                    if activity != registrar:
                        grant["register"].remove("dispute")

                path = "/activities/inspect/routes/0/exit/with/item"
                self.assert_problem(doc, path=path)
                db = Path(temp) / "definitions.db"
                with self.assertRaises(author.Problem) as caught:
                    author.publish(db, json.dumps(doc), doc, "publication", None)
                self.assertEqual(caught.exception.result["code"], "INVALID_DEFINITION")
                self.assertEqual(caught.exception.result.get("path"), path)
                self.assertFalse(db.exists())

                grants["inspect"]["register"].append("dispute")
                receipt = author.publish(db, json.dumps(doc), doc, "publication", None)
                self.assertEqual(receipt["definition"], "check-record@1")
                self.assertEqual(author.read(db, receipt["definition"])["document"], doc)

    def test_publication_rejects_a_handoff_branch_without_its_own_issue_source(self):
        doc = branching_example()
        doc["sharedContext"]["activities"]["alternative"] = {"read": ["brief"]}
        self.assert_invalid_publication(doc, "/activities/alternative/routes/0/default/with/item")

    def test_publication_rejects_registration_without_an_open_issue_scope(self):
        doc = branching_example()
        del doc["sharedContext"]["activities"]["alternative"]["open"]
        self.assert_invalid_publication(doc, "/activities/alternative/routes/0/default/with/item")

        # Opening is a side effect of registration. An earlier evidence entry
        # can open the same scope, but an unused open grant cannot.
        grant = {"open": ["record"], "read": ["observations"]}
        doc["sharedContext"]["activities"]["choose"] = grant
        self.assert_problem(doc, path="/activities/alternative/routes/0/default/with/item")
        grant["register"] = ["observations"]
        author.validate(doc)

    def test_forwarding_a_frozen_input_preserves_its_source(self):
        doc = branching_example()
        activities = doc["activities"]
        for name in ("inspect", "alternative"):
            for route in activities[name]["routes"]:
                edge = route.get("exit", route.get("default"))
                edge["next"] = "forward"
                edge["with"] = {"original": edge["with"]["item"]}
        activities["forward"] = {
            "assignee": "reader", "goal": "Forward the assigned reference.",
            "execution": {"kind": "rule"}, "input": {"original": "ref"}, "output": {},
            "routes": [{"default": {"next": "resolve", "with": {"item": "in.original"}}}],
        }
        grants = doc["sharedContext"]["activities"]
        grants["forward"] = {"read": ["dispute", "brief"], "open": ["record"], "register": ["dispute"]}
        author.validate(doc)
        grants["alternative"] = {"read": ["brief"]}
        self.assert_invalid_publication(doc, "/activities/alternative/routes/0/default/with/original")

        # A conditional exit can legitimately send ordinary evidence elsewhere.
        activities["forward"]["output"] = {"done": "bool"}
        activities["forward"]["routes"].insert(0, {"when": ["out.done", "eq", True], "exit": {"end": "result"}})
        author.validate(doc)

    def test_same_input_can_assign_different_issue_entries_by_branch(self):
        doc = branching_example()
        context = doc["sharedContext"]
        context["entries"]["question"] = dict(context["entries"]["dispute"])
        context["activities"]["alternative"].update(read=["question"], register=["question"])
        for name in ("resolve", "deliver"):
            context["activities"][name]["read"].append("question")
        resolve = doc["activities"]["resolve"]
        resolve["output"]["question"] = "bool"
        default = resolve["routes"][0]
        resolve["routes"].insert(0, {
            "when": ["out.question", "eq", True], "exit": default["default"],
            "settle": dict(default["settle"], entry="question"),
        })
        author.validate(doc)

    def test_a_return_can_make_an_issue_available_for_a_later_output(self):
        doc = branching_example()
        doc["sharedContext"]["activities"]["inspect"]["register"].remove("dispute")
        doc["activities"]["choose"]["routes"][1]["default"]["with"] = {"base": "result"}
        alternate = doc["activities"]["alternative"]
        alternate["input"]["base"] = "resultId"
        alternate["output"]["retry"] = "bool"
        alternate["routes"].insert(0, {
            "when": ["out.retry", "eq", True],
            "exit": {"return": "choose", "base": "in.base", "edit": ["inspect"], "reason": "start.brief"},
        })
        author.validate(doc)
        alternate["routes"].pop(0)
        self.assert_problem(doc, path="/activities/inspect/routes/0/exit/with/item")

    def test_a_cycle_cannot_supply_its_own_first_required_input(self):
        doc = example()
        doc["sharedContext"]["activities"]["inspect"]["register"].remove("dispute")
        resolve = doc["activities"]["resolve"]
        resolve["output"]["retry"] = "bool"
        resolve["routes"].insert(0, {
            "when": ["out.retry", "eq", True],
            "exit": {"next": "inspect", "with": {"record": "start.record"}},
        })
        self.assert_invalid_publication(doc, "/activities/inspect/routes/0/exit/with/item")

    def test_visible_issue_is_not_assigned_by_an_empty_optional_slot(self):
        doc = example()
        resolve = doc["activities"]["resolve"]
        resolve["input"] = {"item?": "ref"}
        resolve["routes"][0].update(
            settle={"entry": "dispute", "from": "out.settledItem", "at": "accept"},
            default={"next": "deliver", "with": {"item": "out.settledItem", "decision": "result"}},
        )
        doc["sharedContext"]["activities"]["resolve"]["register"].remove("dispute")
        for route in doc["activities"]["inspect"]["routes"]:
            route.get("exit", route.get("default")).pop("with")
        self.assert_invalid_publication(doc, "/activities/resolve/routes/0/settle/from")
        doc["activities"]["inspect"]["routes"][1]["default"]["with"] = {"item": "out.issue"}
        author.validate(doc)

        # The formal result may carry the assigned issue inside a typed field.
        inspect = doc["activities"]["inspect"]
        resolve["input"] = {"bundle": "resultId"}
        inspect["routes"] = [{"default": {"next": "resolve", "with": {"bundle": "result"}}}]
        inspect["output"] = {"issue": "ref"}
        author.validate(doc)
        inspect["output"]["issue"] = "text"
        self.assert_problem(doc, path="/activities/resolve/routes/0/settle/from")

    def test_each_branch_can_complete_with_its_own_installed_issue_reference(self):
        doc = branching_example()
        author.validate(doc)
        issue = {"$context": "branchIssue"}
        evidence = {"$context": "branchVerification"}
        for activity, choice, output in (
            ("inspect", True, {"kind": "report", "issue": issue}),
            ("alternative", False, {"finding": issue}),
        ):
            with self.subTest(activity=activity):
                replay(doc, {
                    "name": activity,
                    "start": {
                        "bindings": {"reader": "P1", "checker": "P2", "recipient": "P3"},
                        "input": {"brief": "Check the record.", "record": "Sample-1"},
                    },
                    "events": [
                        {"op": "submit", "actor": "P1", "key": "choose", "output": {"inspect": choice}},
                        {"op": "registerContext", "actor": "P1", "key": "register", "entry": "dispute",
                         "businessKey": "item-a", "value": activity, "as": "branchIssue"},
                        {"op": "submit", "actor": "P1", "key": "handoff", "output": output},
                        {"op": "getWork", "actor": "P2", "key": "review", "expectWork": {"input": {"item": issue}}},
                        {"op": "registerContext", "actor": "P2", "key": "verify", "entry": "verification",
                         "businessKey": "item-a", "value": "Checked the record.", "basis": [issue],
                         "as": "branchVerification"},
                        {"op": "submit", "actor": "P2", "key": "resolve",
                         "output": {"conclusion": "Confirmed.", "settledItem": issue, "evidence": evidence},
                         "basis": [evidence]},
                        {"op": "submit", "actor": "P3", "key": "deliver", "output": {}},
                    ],
                    "expect": ["OPEN:choose:1", f"OPEN:{activity}:1", f"OPEN:{activity}:1",
                               "OPEN:resolve:1", "OPEN:resolve:1", "OPEN:resolve:1", "OPEN:deliver:1", "DONE"],
                    "outcomes": ["accepted", "registered", "accepted", "work", "registered", "accepted", "accepted"],
                    "final": {"conclusion": "Confirmed.", "settledItem": {"id": "C2", "version": 1},
                              "evidence": {"id": "C3", "version": 1}},
                })

    def test_handoff_can_carry_an_issue_seeded_at_launch(self):
        doc = example()
        context = doc["sharedContext"]
        context["entries"]["dispute"].update(scope="$root", initial={"key": "report", "from": "start.brief"})
        context["entries"]["verification"]["scope"] = "$root"
        for grant in context["activities"].values():
            grant["register"].remove("dispute")
        author.validate(doc)

    def test_wait_settlement_and_budget_fail_closed_in_the_offline_profile(self):
        doc = example()
        route = doc["activities"]["resolve"]["routes"][0]
        rule = route["settle"]
        doc["sources"] = ["confirmation"]
        wait = {"mode": "observe", "source": "confirmation", "subject": "start.record", "semantics": "state",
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
