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

    def test_plain_11_work_reads_mapped_result_fact_and_final_delivery(self):
        directory = ROOT / "examples" / "en"
        task = json.loads((directory / "review.task.json").read_text(encoding="utf-8"))
        task["protocolVersion"] = "1.1"
        case = json.loads((directory / "conformance.json").read_text(encoding="utf-8"))["cases"][1]
        draft, signal, approval = (case["events"][index] for index in (0, 5, -1))
        ready = {**signal, "version": 2**53 - 1}
        too_large = {**signal, "key": "unsafe-version", "version": 2**53}
        materials = {"results": {"R1": draft["output"]}, "facts": {"F1": ready["fact"]}, "resources": []}
        read = {"op": "getWork", "actor": "P2", "key": "read-draft", "expectWork": {
            "input": {"item": "R1", "evidence": "F1"}, "materials": materials,
        }}
        deliver = {"op": "getWork", "actor": "P2", "key": "read-delivery", "expectWork": {
            "materials": {"results": {"R1": draft["output"], "R2": approval["output"]}, "facts": {}, "resources": []},
        }}
        self.check_variant(task, case["start"], [draft, too_large, ready, read, approval, deliver],
                           ["OPEN:draft:1", "WAIT:confirmation", "WAIT:confirmation",
                            "OPEN:review:1", "OPEN:review:1", "DONE", "DONE"],
                           ["accepted", "INVALID_FACT", "resumed", "work", "accepted", "progress"],
                           final=draft["output"])

    def test_optional_constructor_port_delivers_result_material(self):
        task, start, event = self.handoff_example()
        task["activities"]["resolve"]["input"]["constructor?"] = "resultId"
        for route in task["activities"]["inspect"]["routes"]:
            (route.get("exit") or route["default"])["with"]["constructor"] = "result"
        submit = event["corrected-handoff"]
        read = {"op": "getWork", "actor": "P2", "key": "read-result", "expectWork": {
            "input": {"item": submit["output"]["issue"], "constructor": "R1"},
            "materials": {"results": {"R1": submit["output"]}, "facts": {}, "resources": []},
        }}
        self.check_variant(task, start, [event["release-issue"], submit, read],
                           ["OPEN:inspect:1"] * 2 + ["OPEN:resolve:1"] * 2,
                           ["registered", "accepted", "work"])

    def handoff_example(self, *, evidence_check=True):
        task = json.loads((EXAMPLE / "shared-context.task.json").read_text(encoding="utf-8"))
        if not evidence_check:
            resolve = task["activities"]["resolve"]
            resolve.pop("checks")
            resolve["output"].pop("evidence")
        cases = json.loads((EXAMPLE / "conformance.json").read_text(encoding="utf-8"))["cases"]
        case = next(row for row in cases if row["name"] == "reject-unreadable-handoff-and-correct")
        return task, case["start"], {event["key"]: event for event in case["events"]}

    def test_fresh_role_reads_registration_inputs_and_both_original_receipts(self):
        task, start, event = self.handoff_example()
        entries = task["sharedContext"]["entries"]
        entries["observations"]["valueType"] = "bool"
        names = task["sharedContext"]["activities"]["inspect"]["register"]
        read = {"op": "getWork", "actor": "P1", "key": "read-first-work", "expectWork": {
            "actions": names, "items": [{"entry": "brief"}],
            "actionInputs": {name: {key: entries[name][key] for key in ("kind", "valueType")} for name in names},
        }}
        register = event["release-issue"]
        submit = {**event["corrected-handoff"], "key": register["key"]}
        lookup = {"op": "getWork", "actor": "P1", "key": "recover-receipts", "requestId": register["key"],
                  "expectWork": {
                      "contextReceipt": {"requestId": register["key"], "outcome": "registered",
                                         "ref": {"$context": register["as"]}},
                      "receipt": {"requestId": register["key"], "attemptId": "A1", "outcome": {
                          "kind": "accepted", "resultId": "R1", "transitionId": "T2", "appliedSeq": 2,
                      }},
                      "actionInputs": None,
                  }}
        other = {**lookup, "actor": "P2", "key": "cannot-read-original-receipts",
                 "expectWork": {"receipt": None, "contextReceipt": None}}
        unknown = {**lookup, "key": "read-unknown", "requestId": "unknown", "expectWork": other["expectWork"]}
        self.check_variant(task, start, [read, register, submit, lookup, other, submit, unknown],
                           ["OPEN:inspect:1"] * 3 + ["OPEN:resolve:1"] * 5,
                           ["work", "registered", "accepted", "progress", "work", "accepted", "progress"])

    def test_material_report_preserves_inputs_until_an_approved_handoff(self):
        """Exercise version binding with shared entries in the local replay profile."""
        def activity(role, instructions, inputs, output, edge):
            return {"assignee": role, "goal": instructions, "execution": {"kind": "rule"},
                    "input": inputs, "output": output, "routes": [{"default": edge}]}

        ports = {"source": "ref", "draft": "ref", "appendix": "ref"}
        inherited = {name: f"in.{name}" for name in ports}
        task = {
            "protocolVersion": "1.1", "taskId": "approve-material-change",
            "goal": "Keep three assigned materials fixed until a new draft is approved.",
            "roles": ["preparer", "editor", "approver"], "distinctRoles": [["editor", "approver"]],
            "start": {"input": {}, "activity": "prepare"},
            "activities": {
                "prepare": activity("preparer", "Bind the material versions.", {}, ports,
                                    {"next": "review", "with": {name: f"out.{name}" for name in ports}}),
                "review": activity("editor", "Report changed material under change and send it to the approver.", ports,
                                   {"report": "ref", "proposedDraft": "ref"}, {"next": "approve", "with": {
                                       **inherited, "report": "out.report", "proposedDraft": "out.proposedDraft",
                                   }}),
                "approve": activity("approver", "Decide whether to adopt the proposed draft.",
                                    {**ports, "report": "ref", "proposedDraft": "ref"}, {"approvedDraft": "ref"},
                                    {"next": "edit", "with": {**inherited, "draft": "out.approvedDraft",
                                                               "approval": "result", "report": "in.report"}}),
                "edit": activity("editor", "Use the approved draft, keeping the other inputs fixed.",
                                 {**ports, "approval": "resultId", "report": "ref"}, {"finished": "bool"}, {"end": "result"}),
            },
            "sharedContext": {"scopes": {}, "entries": {
                **{name: {"scope": "$root", "kind": "value", "valueType": "text"} for name in ports},
                "change": {"scope": "$root", "kind": "evidence", "valueType": "text"},
            }, "activities": {
                "prepare": {"read": list(ports), "register": list(ports)},
                "review": {"read": [*ports, "change"], "register": ["change"]},
                "approve": {"read": [*ports, "change"]}, "edit": {"read": [*ports, "change"]},
            }},
        }
        start = {"bindings": {"preparer": "P1", "editor": "P2", "approver": "P3"}, "input": {}}

        def register(actor, entry, key, value, **fields):
            return {"op": "registerContext", "actor": actor, "entry": entry, "key": key,
                    "value": value, "businessKey": entry, "as": key, **fields}

        def submit(actor, key, output, **fields):
            return {"op": "submit", "actor": actor, "key": key, "output": output, **fields}

        def read(actor, key, **expectation):
            return {"op": "getWork", "actor": actor, "key": key, "expectWork": expectation}

        original = {name: {"$context": name} for name in ports}
        current = {"$context": "draft-new"}
        report = {"$context": "report-change"}
        pinned = [{"entry": "draft", "ref": original["draft"], "value": "Original draft."}]
        approve = {"approvedDraft": current}
        final = {"finished": True}
        self.check_variant(task, start, [
            register("P1", "source", "source", "Reference record."),
            register("P1", "draft", "draft", "Original draft."),
            register("P1", "appendix", "appendix", "Original appendix."),
            register("P1", "draft", "draft-new", "Draft with corrected entries.", expectedVersion=1),
            submit("P1", "assign-materials", original),
            read("P2", "read-assignment", input=original, pinned=pinned,
                 actionInputs={"change": {"kind": "evidence", "valueType": "text"}}),
            submit("P2", "try-bypassing-approval", approve),
            register("P2", "change", "report-change", "The new draft changes the listed entries.",
                     basis=[original["draft"], current]),
            {**read("P2", "read-report-receipt", input=original, pinned=pinned, contextReceipt={
                "requestId": "report-change", "outcome": "registered", "ref": report,
            }), "requestId": "report-change"},
            submit("P2", "ask-for-approval", {"report": report, "proposedDraft": current},
                   basis=[original["draft"], current, report]),
            read("P3", "review-proposal", input={**original, "report": report, "proposedDraft": current},
                 items=[{"entry": name} for name in ports] + [{
                     "entry": "change", "ref": report, "basis": [original["draft"], current],
                 }]),
            submit("P2", "try-approving-as-editor", approve),
            submit("P3", "approve-new-draft", approve, basis=[current, report]),
            read("P2", "read-approved-handoff", input={**original, "draft": current, "approval": "R3", "report": report},
                 materials={"results": {"R3": approve}, "facts": {}, "resources": []}),
            submit("P2", "finish-editing", final, basis=[original["source"], current, original["appendix"]]),
        ], ["OPEN:prepare:1"] * 5 + ["OPEN:review:1"] * 5 + ["OPEN:approve:1"] * 3 + ["OPEN:edit:1"] * 2 + ["DONE"],
           ["registered"] * 4 + ["accepted", "work", "rejected", "registered", "work", "accepted",
                                  "work", "FORBIDDEN", "accepted", "work", "accepted"],
           final=final)

    def test_evidence_is_enforced_even_without_instructions_and_after_renaming(self):
        task, start, e = self.handoff_example()
        resolve = task["activities"]["resolve"]
        resolve["goal"] = "Review."
        resolve["output"]["proof"] = resolve["output"].pop("evidence")
        check = resolve["checks"][0]
        check["with"]["evidence"] = "out.proof"
        issue = e["corrected-handoff"]["output"]["issue"]
        events = [e["release-issue"], e["corrected-handoff"]]
        states = ["OPEN:inspect:1", "OPEN:inspect:1", "OPEN:resolve:1"]
        outcomes = ["registered", "accepted"]

        def step(op, key, outcome, **fields):
            events.append(dict(op=op, key=key, actor="P2", **fields))
            outcomes.append(outcome)
            states.append("OPEN:deliver:1" if outcome == "accepted" else "OPEN:resolve:1")

        step("getWork", "hints", "work", expectWork={"checks": [{
            "id": check["id"], "method": check["method"],
            "criterion": "out.proof must reference verification registered this round with out.settledItem in its basis. "
                         "Include out.proof in the submission basis. out.settledItem must identify the same issue as in.item.",
        }]})
        output = {"conclusion": "Checked.", "settledItem": issue}
        step("submit", "missing", "rejected", output=output)
        step("getWork", "receipt", "work", requestId="missing", expectWork={"receipt": {
            "requestId": "missing", "attemptId": "A2", "outcome": {
                "kind": "rejected", "paths": ["/output/proof"],
                "reason": "Supply evidence registered in this round for the exact issue version.",
            },
        }})
        step("submit", "issue-as-proof", "rejected", output=dict(output, proof=issue), basis=[issue])

        def register(key, basis):
            step("registerContext", key, "registered", entry="verification", businessKey="check",
                 value="Status confirmed.", basis=basis, **{"as": key})
            return {"$context": key}

        unlinked = register("unlinked", [])
        step("submit", "unlinked-proof", "rejected", output=dict(output, proof=unlinked), basis=[unlinked])
        old = register("old", [issue])
        step("registerContext", "update", "registered", entry="dispute", businessKey="item-a",
             value="Revised finding.", **{"as": "updated"})
        output = dict(output, settledItem={"$context": "updated"})
        step("submit", "old-proof", "rejected", output=dict(output, proof=old), basis=[old])
        proof = register("checked", [output["settledItem"]])
        output["proof"] = proof
        step("submit", "wrong-basis", "rejected", output=output, basis=[old])
        step("getWork", "basis-receipt", "work", requestId="wrong-basis", expectWork={"receipt": {
            "requestId": "wrong-basis", "attemptId": "A6", "outcome": {
                "kind": "rejected", "paths": ["/basis"],
                "reason": "Include the submitted evidence reference in basis.",
            },
        }})
        step("submit", "valid", "accepted", output=output, basis=[proof])
        self.check_variant(task, start, events, states, outcomes)

    def test_a_second_round_requires_fresh_verification_even_for_the_same_issue_version(self):
        task, start, e = self.handoff_example()
        task["activities"]["resolve"]["routes"].insert(0, {
            "when": ["out.conclusion", "eq", "repeat"],
            "exit": {"next": "resolve", "with": {"item": "in.item"}},
        })
        issue = e["corrected-handoff"]["output"]["issue"]
        first = {"$context": "first"}
        second = {"$context": "second"}
        register = {"op": "registerContext", "key": "verify", "actor": "P2", "entry": "verification",
                    "businessKey": "finding", "value": "Status confirmed.", "basis": [issue], "as": "first"}
        submit = {"op": "submit", "actor": "P2", "key": "repeat", "basis": [first],
                  "output": {"conclusion": "repeat", "settledItem": issue, "evidence": first}}
        reused = dict(submit, key="reuse", output=dict(submit["output"], conclusion="Checked."))
        fresh = dict(reused, key="finish", basis=[second], output=dict(reused["output"], evidence=second))
        self.check_variant(task, start,
            [e["release-issue"], e["corrected-handoff"], register, submit, reused,
             {**register, "key": "recheck", "as": "second"}, fresh],
            ["OPEN:inspect:1"] * 2 + ["OPEN:resolve:1"] * 2 + ["OPEN:resolve:2"] * 3 + ["OPEN:deliver:1"],
            ["registered", "accepted", "registered", "accepted", "rejected", "registered", "accepted"])

    def check_variant(self, task, start, events, states, outcomes, *, final=None):
        case = {"name": self.id(), "start": start, "events": events,
                "expect": states, "outcomes": outcomes, "final": final}
        with TemporaryDirectory() as temp:
            definition, vectors = Path(temp) / "task.json", Path(temp) / "vectors.json"
            definition.write_text(json.dumps(task), encoding="utf-8")
            vectors.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
            self.check_replays(definition, vectors)

    def test_mandatory_relay_rejects_wrong_issue_while_sender_can_still_correct_it(self):
        task, start, e = self.handoff_example()
        task["activities"]["inspect"]["routes"][-1]["default"] = {
            "next": "relay", "with": {"original": "out.issue"},
        }
        relay = task["activities"]["relay"] = {
            "assignee": "checker", "goal": "Forward the assigned reference.",
            "execution": {"kind": "rule"}, "input": {"original": "ref"}, "output": {},
            "routes": [{"default": {"next": "resolve", "with": {"item": "in.original"}}}],
        }
        task["sharedContext"]["activities"]["relay"] = {"read": ["brief", "dispute"]}
        # The seeded brief is readable at both ends, but it isn't an issue.
        wrong = {"op": "submit", "actor": "P1", "key": "wrong",
                 "output": {"kind": "report", "issue": {"id": "C1", "version": 1}}}
        receipt = {"op": "getWork", "actor": "P1", "key": "correct", "requestId": "wrong",
                   "expectWork": {"receipt": {"requestId": "wrong", "attemptId": "A1", "outcome": {
                       "kind": "rejected", "reason": "Supply references permitted for this handoff.",
                       "paths": ["/output/issue"],
                   }}}}
        forward = {"op": "submit", "actor": "P2", "key": "forward", "output": {}}
        read = {"op": "getWork", "actor": "P2", "key": "read",
                "expectWork": {"input": {"item": e["corrected-handoff"]["output"]["issue"]}}}
        events = [wrong, receipt, e["release-issue"], e["corrected-handoff"], forward, read]
        states = ["OPEN:inspect:1"] * 4 + ["OPEN:relay:1", "OPEN:resolve:1", "OPEN:resolve:1"]
        outcomes = ["rejected", "work", "registered", "accepted", "accepted", "work"]
        self.check_variant(task, start, events, states, outcomes)

        # Waiting does not change the fixed input in the continuation.
        task["sources"] = ["confirmation"]
        start["sources"] = {"confirmation": "provider"}
        target = relay["routes"][0]["default"]
        task["waits"] = {"ready": {
            "mode": "observe", "source": "confirmation", "semantics": "state", "subject": "start.record",
            "fact": {"ready": "bool"}, "when": ["fact.ready", "eq", True], "resume": target,
        }}
        relay["routes"][0]["default"] = {"wait": "ready"}
        signal = {"op": "signal", "key": "ready", "source": "provider", "subject": start["input"]["record"],
                  "version": 1, "fact": {"ready": True}}
        self.check_variant(task, start, events[:-1] + [signal, read],
                           states[:-2] + ["WAIT:ready"] + states[-2:], outcomes[:-1] + ["resumed", "work"])

        # A different exit can legitimately use ordinary evidence.
        relay["output"] = {"done": "bool"}
        relay["routes"].insert(0, {"when": ["out.done", "eq", True], "exit": {"end": "result"}})
        self.check_variant(task, start, [wrong, dict(forward, output={"done": True})],
                           ["OPEN:inspect:1", "OPEN:relay:1", "DONE"], ["accepted", "accepted"], final={"done": True})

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
                "expectWork": {"goal": task["activities"]["resolve"]["goal"],
                               "input": {"item": issue, "bundle": "R1"}}}
        lookup = {"op": "getWork", "actor": "P1", "key": "read-rejection", "requestId": wrapped["key"],
                  "expectWork": {"receipt": {"requestId": wrapped["key"], "attemptId": "A1", "outcome": {
                      "kind": "rejected", "reason": "Supply references permitted for this handoff.",
                      "paths": ["/output/note"],
                  }}}}
        before = event["no-successor-opened"]
        before["requestId"] = wrapped["key"]
        before["expectWork"].update(goal=None, receipt=None)
        self.check_variant(task, start,
            [event["private-review"], event["release-issue"], wrapped, wrapped, lookup, before, public, read, lookup],
            ["OPEN:inspect:1"] * 7 + ["OPEN:resolve:1"] * 3,
            ["registered", "registered", "rejected", "rejected", "work", "progress", "accepted", "work", "progress"])

    def test_matched_observation_preserves_wait_if_successor_cannot_read_input(self):
        task, start, event = self.handoff_example()
        task["sources"] = ["confirmation"]
        start["sources"] = {"confirmation": "provider"}
        task["activities"]["inspect"]["routes"] = [{"default": {"wait": "ready"}}]
        task["waits"] = {"ready": {
            "mode": "observe", "semantics": "state", "source": "confirmation", "subject": "start.record",
            "fact": {"ready": "bool"}, "when": ["fact.ready", "eq", True],
            "resume": {"next": "resolve", "with": {"item": "out.issue"}}
        }}
        signal = {"op": "signal", "source": "provider", "key": "confirmed", "subject": start["input"]["record"],
                  "version": 1, "fact": {"ready": True}}
        self.check_variant(task, start,
            [event["private-review"], event["hand-private-ref"], signal, signal, event["no-successor-opened"]],
            ["OPEN:inspect:1"] * 2 + ["WAIT:ready"] * 4,
            ["registered", "accepted", "not_matched(invalidated)", "not_matched(invalidated)", "progress"])

    def test_mapped_result_pins_and_assigns_a_nested_issue(self):
        task, start, event = self.handoff_example(evidence_check=False)
        inspect = task["activities"]["inspect"]
        resolve = task["activities"]["resolve"]
        for route in inspect["routes"]:
            edge = route.get("exit") or route["default"]
            edge["with"] = {"bundle": "result"}
        resolve["input"] = {"bundle": "resultId"}
        task["sharedContext"]["activities"]["resolve"].pop("register")
        resolve["routes"] = [{
            "default": {"next": "deliver", "with": {"item": "out.settledItem", "decision": "result"}},
            "settle": {"entry": "dispute", "from": "out.settledItem", "at": "accept"},
        }]
        old = event["corrected-handoff"]["output"]["issue"]
        latest = {"$context": "new-report"}
        first = event["release-issue"]
        report = {**first, "key": "new-report", "value": "A second report for the same issue.", "as": "new-report"}
        other = {"$context": "other-issue"}
        unrelated = {**first, "key": "other-issue", "businessKey": "item-b", "as": "other-issue"}
        open_issue = {"entry": "dispute", "key": first["businessKey"], "kind": "issue", "state": "open"}
        other_issue = {**open_issue, "key": unrelated["businessKey"], "ref": other}
        read = {"op": "getWork", "actor": "P2", "key": "read-nested-revision", "expectWork": {
            "input": {"bundle": "R1"},
            "materials": {"results": {"R1": event["corrected-handoff"]["output"]}, "facts": {}, "resources": []},
            "pinned": [{**open_issue, "ref": old, "value": first["value"]}],
            "items": [{"entry": "brief"}, {**open_issue, "ref": latest}, other_issue],
        }}
        output = {"conclusion": "Checked the current issue.", "settledItem": latest}
        settle = {"op": "submit", "actor": "P2", "key": "settle-nested-revision", "output": output}
        substitute = {**settle, "key": "settle-unassigned-issue", "output": {**output, "settledItem": other}}
        verify = {"op": "getWork", "actor": "P3", "key": "verify-nested-settlement", "expectWork": {
            "input": {"item": latest, "decision": "R2"},
            "items": [{**open_issue, "ref": {**latest, "version": 3}, "state": "closed",
                       "settledBy": {"instanceId": "I1", "resultId": "R2"}}, other_issue],
            "materials": {"results": {"R2": output}, "facts": {}, "resources": []},
        }}
        self.check_variant(task, start, [first, report, unrelated, event["corrected-handoff"], read, substitute, settle, verify],
                           ["OPEN:inspect:1"] * 4 + ["OPEN:resolve:1"] * 3 + ["OPEN:deliver:1"] * 2,
                           ["registered", "registered", "registered", "accepted", "work", "NOT_VISIBLE", "accepted", "work"])

    def test_inherited_required_failure_wins_in_either_port_order(self):
        task, start, event = self.handoff_example(evidence_check=False)
        inspect, resolve, deliver = (task["activities"][name] for name in ("inspect", "resolve", "deliver"))
        for fields in inspect["output"]["variants"].values():
            fields["carried"] = "ref"
        for route in inspect["routes"]:
            edge = route.get("exit") or route["default"]
            edge["with"]["carried"] = "out.carried"
        resolve["input"]["carried"] = "ref"
        resolve["output"]["newEvidence"] = "ref"
        resolve["routes"][0]["default"]["with"].update(carried="in.carried", newEvidence="out.newEvidence")
        issue = event["corrected-handoff"]["output"]["issue"]
        inherited = {"$context": "inherited"}
        fresh = {"$context": "fresh"}
        record_inherited = {"op": "registerContext", "actor": "P1", "key": "inspect-observation",
                            "entry": "observations", "businessKey": "status-rule", "value": "Inspection", "as": "inherited"}
        handoff = {**event["corrected-handoff"], "output": {**event["corrected-handoff"]["output"], "carried": inherited}}
        record_fresh = {**record_inherited, "actor": "P2", "key": "resolve-observation", "value": "Review", "as": "fresh"}
        another_issue = {**event["release-issue"], "key": "another-issue", "businessKey": "item-c", "as": "other"}
        submit = {"op": "submit", "actor": "P2", "key": "handoff-two-unreadable-fields",
                  "output": {"conclusion": "Checked the entry.", "settledItem": issue, "newEvidence": fresh}}
        wrong_issue = {**submit, "key": "wrong-issue", "output": {**submit["output"], "settledItem": {"$context": "other"}}}
        read = {"op": "getWork", "actor": "P2", "key": "read-unsettled-issue", "expectWork": {
            "input": {"item": issue, "carried": inherited},
            "items": [{"entry": "brief"}, {"entry": "dispute", "ref": issue, "state": "open", "settledBy": None},
                      {"entry": "dispute", "ref": {"$context": "other"}, "state": "open", "settledBy": None},
                      {"entry": "observations", "ref": inherited}, {"entry": "observations", "ref": fresh}],
        }}
        original_ports = deliver["input"].copy()
        for first, second in (("carried", "newEvidence"), ("newEvidence", "carried")):
            with self.subTest(first_failed_port=first):
                deliver["input"] = {**original_ports, first: "ref", second: "ref"}
                self.check_variant(task, start,
                    [event["release-issue"], another_issue, record_inherited, handoff, record_fresh, wrong_issue, submit, submit, read],
                    ["OPEN:inspect:1"] * 4 + ["OPEN:resolve:1"] * 6,
                    ["registered", "registered", "registered", "accepted", "registered",
                     "invalidated", "invalidated", "invalidated", "work"])

    def test_inserting_an_earlier_exit_does_not_move_settlement(self):
        task, start, event = self.handoff_example()
        routes = task["activities"]["resolve"]["routes"]
        routes.insert(0, {"when": ["out.conclusion", "eq", "Needs another check."], "exit": routes[0]["default"]})
        issue = event["corrected-handoff"]["output"]["issue"]
        evidence = {"$context": "verified"}
        record_evidence = {"op": "registerContext", "actor": "P2", "key": "verify-issue", "entry": "verification",
                           "businessKey": "item-a", "value": "Checked the record.", "basis": [issue], "as": "verified"}
        for conclusion, state, version in (("Needs another check.", "open", 1), ("Checked.", "closed", 2)):
            with self.subTest(conclusion=conclusion):
                submit = {"op": "submit", "actor": "P2", "key": "resolve-result",
                          "output": {"conclusion": conclusion, "settledItem": issue, "evidence": evidence},
                          "basis": [evidence]}
                settled_by = {"instanceId": "I1", "resultId": "R2"} if state == "closed" else None
                read = {"op": "getWork", "actor": "P3", "key": "read-settlement-result", "expectWork": {
                    "input": {"item": issue, "decision": "R2"},
                    "items": [
                        {"entry": "dispute", "ref": {**issue, "version": version}, "state": state,
                         "settledBy": settled_by},
                        {"entry": "verification", "ref": evidence, "basis": [issue]},
                    ],
                }}
                self.check_variant(task, start,
                                   [event["release-issue"], event["corrected-handoff"], record_evidence, submit, read],
                                   ["OPEN:inspect:1"] * 2 + ["OPEN:resolve:1"] * 2 + ["OPEN:deliver:1"] * 2,
                                   ["registered", "accepted", "registered", "accepted", "work"])

    def test_settlement_link_requires_readable_result_in_work_view(self):
        task, start, event = self.handoff_example(evidence_check=False)
        deliver = task["activities"]["deliver"]
        deliver["assignee"] = "checker"
        deliver["input"].pop("decision")
        deliver["routes"] = [{"default": {"end": "result"}}]
        task["activities"]["resolve"]["routes"][0]["default"]["with"].pop("decision")
        issue = event["corrected-handoff"]["output"]["issue"]
        submit = {"op": "submit", "actor": "P2", "key": "resolve-result",
                  "output": {"conclusion": "Checked.", "settledItem": issue}}
        read = {"op": "getWork", "actor": "P2", "key": "read-own-closure", "expectWork": {
            "input": {"item": issue}, "materials": None,
            "items": [{"entry": "dispute", "ref": {**issue, "version": 2}, "state": "closed", "settledBy": None}],
        }}
        self.check_variant(task, start, [event["release-issue"], event["corrected-handoff"], submit, read],
                           ["OPEN:inspect:1"] * 2 + ["OPEN:resolve:1"] + ["OPEN:deliver:1"] * 2,
                           ["registered", "accepted", "accepted", "work"])

    def test_three_roles_resume_the_same_issue_from_two_returned_work_items(self):
        def activity(assignee, goal, inputs, output, routes):
            return {"assignee": assignee, "goal": goal, "execution": {"kind": "rule"},
                    "input": inputs, "output": output, "routes": routes}

        def forward(target, **mapping):
            return {"default": {"next": target, "with": mapping}}

        edit = ["finding", "checked"]
        send_back = {"when": ["out.kind", "eq", "return"], "exit": {
            "return": "draft", "base": "in.draft", "edit": edit, "reason": "out.reason",
        }}
        review_inputs = {"item": "ref", "draft": "resultId"}
        task = {
            "protocolVersion": "1.1", "taskId": "three-role-return",
            "goal": "Review and deliver the resolution of the assigned issue.",
            "roles": ["writer", "reviewer", "approver"],
            "distinctRoles": [["writer", "reviewer"], ["writer", "approver"], ["reviewer", "approver"]],
            "start": {"input": {}, "activity": "intake"},
            "activities": {
                "intake": activity("writer", "Register the assigned issue.", {}, {"item": "ref"},
                                   [forward("draft", item="out.item")]),
                "draft": activity("writer", "Revise the evidence and finding.", {"item": "ref"},
                                  {"issue": "ref", "finding": "text", "checked": "ref"},
                                  [forward("review", item="in.item", draft="result")]),
                "review": activity("reviewer", "Review the supporting evidence.", review_inputs,
                                   {"variants": {"return": {"reason": "text"}, "forward": {}}},
                                   [send_back, forward("approve", item="in.item", draft="in.draft")]),
                "approve": activity("approver", "Approve the assigned issue or ask for revision.",
                                    review_inputs, {"variants": {
                                        "return": {"reason": "text"},
                                        "accept": {"checked": "ref", "summary": "text"},
                                    }}, [send_back, {
                                        **forward("deliver", item="in.item", decision="result"),
                                        "settle": {"entry": "dispute", "from": "in.item",
                                                   "versionFrom": "out.checked", "at": "accept"},
                                    }]),
                "deliver": activity("approver", "Read the closure and deliver the resolution.",
                                    {"item": "ref", "decision": "resultId"}, {}, [{"default": {"end": "in.decision"}}]),
            },
        }
        task["sharedContext"] = {
            "scopes": {}, "entries": {"dispute": {"scope": "$root", "kind": "issue", "valueType": "text"}},
            "activities": {name: {"read": ["dispute"], "register": ["dispute"]} for name in task["activities"]},
        }
        start = {"input": {}, "bindings": {"writer": "A", "reviewer": "B", "approver": "C"}}
        events, outcomes, states = [], [], ["OPEN:intake:1"]

        def step(op, actor, key, outcome, position=None, **fields):
            events.append({"op": op, "actor": actor, "key": key, **fields})
            outcomes.append(outcome)
            states.append(position or states[-1])

        def register(actor, name, value, business_key="item-a"):
            step("registerContext", actor, name, "registered", entry="dispute",
                 businessKey=business_key, value=value, **{"as": name})
            return {"$context": name}

        def submit(actor, key, output, position=None, outcome="accepted"):
            step("submit", actor, key, outcome, position, output=output)

        def materials(results):
            return {"results": results, "facts": {}, "resources": []}

        def returned(key, base, draft, reason, current, *historical):
            step("getWork", "A", key, "work", expectWork={
                "input": {"item": first},
                "rework": {"base": base, "edit": edit, "reason": reason},
                "materials": materials({base: draft}),
                "items": [{"ref": current, "state": "open"}, {"ref": other, "state": "open"}],
                "pinned": [{"ref": ref} for ref in historical],
            })

        first = register("A", "issue-v1", "Check the status of item A.")
        submit("A", "assign-issue", {"item": first}, "OPEN:draft:1")
        initial_draft = {"issue": first, "checked": first, "finding": "Initial finding."}
        submit("A", "first-draft", initial_draft, "OPEN:review:1")
        second = register("B", "issue-v2", "Use the revised review criteria.")
        other = register("B", "unrelated-issue", "An unrelated entry is disputed.", business_key="item-b")
        first_reason = "Recheck the review criteria."
        submit("B", "review-return", {"kind": "return", "reason": first_reason}, "OPEN:draft:2")
        returned("read-first-return", "R2", initial_draft, first_reason, second, first)
        step("getWork", "B", "read-other-assignee-return", "progress", expectWork={
            "rework": None, "materials": None, "input": {}, "items": [], "pinned": [],
        })
        submit("A", "replace-fixed-issue", {"issue": other}, outcome="rejected")
        revised = {"checked": second, "finding": "Revised criteria applied."}
        submit("A", "second-draft", revised, "OPEN:review:2")
        submit("B", "forward-revision", {"kind": "forward"}, "OPEN:approve:1")
        third = register("C", "issue-v3", "Confirm the selected entry.")
        second_reason = "Verify the record identifier."
        submit("C", "approval-return", {"kind": "return", "reason": second_reason}, "OPEN:draft:3")
        # Version 2 is reachable only through the returned baseline's checked field.
        returned("read-second-return", "R4", {**initial_draft, **revised}, second_reason, third, first, second)
        submit("A", "third-draft", {"checked": third, "finding": "Selected entry verified."}, "OPEN:review:3")
        submit("B", "forward-final-draft", {"kind": "forward"}, "OPEN:approve:2")
        approved = {"kind": "accept", "checked": third, "summary": "Verified after both corrections."}
        submit("C", "close-other-issue", {**approved, "checked": other}, outcome="rejected")
        step("getWork", "C", "read-wrong-issue", "work", requestId="close-other-issue", expectWork={
            "receipt": {"requestId": "close-other-issue", "attemptId": "A10", "outcome": {
                "kind": "rejected", "reason": "Check the issue required by the selected settlement rule.",
                "paths": ["/output/checked"],
            }},
        })
        submit("C", "accept-assigned-issue", approved, "OPEN:deliver:1")
        submit("C", "accept-assigned-issue", approved, "OPEN:deliver:1")
        step("getWork", "C", "verify-closure", "work", expectWork={
            "input": {"item": first, "decision": "R9"}, "rework": None,
            "items": [{"ref": {**third, "version": 4}, "state": "closed",
                       "settledBy": {"instanceId": "I1", "resultId": "R9"}},
                      {"ref": other, "state": "open"}],
            "materials": materials({"R9": approved}),
        })
        submit("C", "deliver-resolution", {}, "DONE")
        step("getWork", "C", "read-delivered-resolution", "progress", expectWork={
            "materials": materials({"R9": approved, "R10": {}}),
            "pinned": [{"ref": third}], "actions": [], "rework": None,
        })
        self.check_variant(task, start, events, states, outcomes,
                           final={**approved, "checked": {"id": "C1", "version": 3}})


if __name__ == "__main__":
    unittest.main()
