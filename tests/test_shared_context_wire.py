"""Run with python -m unittest discover -s tests using jsonschema 4.18–4.x."""

import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator
from referencing import Registry, Resource


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIRS = {"1.0": ROOT, "1.1": ROOT / "versions" / "1.1"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def envelope(version, operation, **body):
    return {"protocolVersion": version, "op": operation, **body}


class SharedContextWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = []
        for directory in SCHEMA_DIRS.values():
            for name in ("definition", "messages"):
                path = directory / f"{name}.schema.json"
                schema = load(path)
                Draft202012Validator.check_schema(schema)
                resource = Resource.from_contents(schema)
                resources.append((path.as_uri(), resource))
                if "$id" in schema:
                    resources.append((schema["$id"], resource))
        cls.registry = Registry().with_resources(resources)
        cls.schemas = {
            (version, name): Draft202012Validator(
                {"$ref": (directory / f"{name}.schema.json").as_uri()}, registry=cls.registry
            )
            for version, directory in SCHEMA_DIRS.items()
            for name in ("definition", "messages")
        }

    def expect(self, valid, message):
        schema = self.schemas[message["protocolVersion"], "messages"]
        if valid:
            schema.validate(message)
        else:
            self.assertFalse(schema.is_valid(message), message)

    def test_all_relative_schema_references_resolve_offline(self):
        def references(node):
            if isinstance(node, dict):
                if isinstance(node.get("$ref"), str):
                    yield node["$ref"]
                for value in node.values():
                    yield from references(value)
            elif isinstance(node, list):
                for value in node:
                    yield from references(value)

        for directory in SCHEMA_DIRS.values():
            for filename in ("definition.schema.json", "messages.schema.json"):
                path = directory / filename
                lookup = self.registry.resolver(path.as_uri()).lookup
                for ref in set(references(load(path))):
                    with self.subTest(path=path, ref=ref):
                        lookup(ref)

    def test_versioned_publication_and_readback(self):
        for locale in ("", "en"):
            with self.subTest(locale=locale):
                shared = load(ROOT / "examples" / "1.1" / locale / "shared-context.task.json")
                legacy = load((ROOT / "examples" / "en" if locale else ROOT) / "review.task.json")
                for version, doc, other in (("1.0", legacy, shared), ("1.1", shared, legacy)):
                    self.schemas[version, "definition"].validate(doc)
                    self.assertFalse(self.schemas[version, "definition"].is_valid(other))
                    for candidate, valid in ((doc, True), (other, False)):
                        self.expect(valid, envelope(version, "publishDefinition", params={
                            "document": candidate, "baseDefinition": None, "requestId": "publish-1"
                        }))
                        self.expect(valid, envelope(version, "readDefinition", result={
                            "definition": "published@1", "document": candidate
                        }))
                self.assertFalse(self.schemas["1.0", "definition"].is_valid(
                    {**legacy, "sharedContext": shared["sharedContext"]}
                ))
                self.expect(True, envelope("1.1", "validateDefinition", params={"document": shared}))
                self.expect(False, envelope("1.1", "validateDefinition", params={"document": legacy}))

    def test_discovery_negotiates_the_operation(self):
        discovery = {"protocolVersions": ["1.0", "1.1"], "operations": ["getWork"], "capabilities": []}
        self.expect(True, envelope("1.0", "describeTaskProtocol", result=discovery))
        extended = {**discovery, "operations": ["getWork", "registerContext"], "capabilities": ["sharedContext"]}
        self.expect(True, envelope("1.1", "describeTaskProtocol", result=extended))
        self.expect(False, envelope("1.0", "describeTaskProtocol", result=extended))

    def test_dispatch_budget_has_a_named_unit_and_integral_amounts(self):
        task = load(ROOT / "review.task.json")
        budget = {"unit": "request", "limit": 12, "maxPerDispatch": 2}
        self.assertFalse(self.schemas["1.0", "definition"].is_valid({**task, "dispatchBudget": budget}))
        task = {**task, "protocolVersion": "1.1", "dispatchBudget": budget}
        self.schemas["1.1", "definition"].validate(task)
        for patch in ({"unit": " "}, {"limit": 0}, {"maxPerDispatch": 1.5}):
            with self.subTest(budget=patch):
                self.assertFalse(self.schemas["1.1", "definition"].is_valid(
                    {**task, "dispatchBudget": {**budget, **patch}}
                ))

    def test_register_guards_and_exact_receipt(self):
        params = {
            "instanceId": "I", "workId": "W", "round": 1, "expectedViewSeq": 1,
            "requestId": "register-1", "entry": "dispute", "key": "day-69", "value": "Check the unit."
        }
        ref = {"id": "finding", "version": 1}
        receipt = {"requestId": "register-1", "ref": ref, "outcome": "registered"}
        self.expect(True, envelope("1.1", "registerContext", params=params))
        self.expect(True, envelope("1.1", "registerContext", params={**params, "basis": [ref], "expectedVersion": 1}))
        self.expect(True, envelope("1.1", "registerContext", result=receipt))
        self.expect(False, envelope("1.0", "registerContext", params=params))
        self.expect(False, envelope("1.0", "registerContext", result=receipt))
        for field in ("instanceId", "workId", "round", "expectedViewSeq", "requestId", "entry", "key", "value"):
            with self.subTest(missing=field):
                self.expect(False, envelope("1.1", "registerContext", params={k: v for k, v in params.items() if k != field}))
        for replacement in ({"expectedVersion": 0}, {"basis": [{"id": "unversioned"}]},
                            {"scopeId": "another-team"}, {"actor": "another-reader"}, {"round": 0},
                            {"source": {"instanceId": "I", "workId": "another-work", "round": 1}},
                            {"settledBy": {"instanceId": "I", "resultId": "another-result"}}):
            with self.subTest(replacement=replacement):
                self.expect(False, envelope("1.1", "registerContext", params={**params, **replacement}))
        self.expect(False, envelope("1.1", "registerContext", result={**receipt, "ref": {"id": "finding"}}))

    def test_work_details_and_state_gate_registration(self):
        work = {
            "activityId": "inspect", "assignee": {"role": "reader", "actor": {"kind": "member", "id": "P1"}},
            "goal": "Check the source.", "execution": {"kind": "rule", "instructions": "Read the source."},
            "inputSchema": {}, "input": {}, "output": {"issue": "ref"}, "checks": []
        }
        current = {
            "instanceId": "I", "definition": "published@1", "viewSeq": 1, "lifecycle": "running",
            "position": {"state": "ACTIVE", "phase": "OPEN", "workId": "W", "round": 1},
            "work": work, "allowedActions": ["registerContext", "submitResult"],
            "context": {"actions": ["dispute"], "actionInputs": {"dispute": {"kind": "issue", "valueType": "text"}},
                        "items": [{
                "entry": "dispute", "key": "day-69", "ref": {"id": "finding", "version": 1},
                "kind": "issue", "state": "open", "value": "Check the unit."
            }]}
        }
        self.expect(True, envelope("1.1", "getWork", result=current))
        self.expect(True, envelope("1.1", "getWork", result={**current, "context": {**current["context"], "items": []}}))
        without_inputs = {key: value for key, value in current["context"].items() if key != "actionInputs"}
        self.expect(False, envelope("1.1", "getWork", result={**current, "context": without_inputs}))
        for action_inputs in ({}, {"dispute": {"kind": "issue"}}, {"dispute": {"kind": "issue", "valueType": "int"}}):
            self.expect(False, envelope("1.1", "getWork", result={
                **current, "context": {**current["context"], "actionInputs": action_inputs},
            }))
        live_item = current["context"]["items"][0]
        source = {"instanceId": "I", "workId": "W", "round": 1}
        closing_result = {"instanceId": "I", "resultId": "R2"}
        pinned = {**live_item, "source": source, "ref": {"id": "finding", "version": 1}, "state": "open"}
        live = {**live_item, "ref": {"id": "finding", "version": 2}, "state": "closed", "settledBy": closing_result}
        projection = {**current["context"], "items": [live], "pinned": [pinned]}
        receipt = {"requestId": "register-1", "ref": pinned["ref"], "outcome": "registered"}
        self.expect(True, envelope("1.1", "getWork", result={**current, "context": projection, "contextReceipt": receipt}))
        seed = {"entry": "brief", "key": "commission", "kind": "evidence", "ref": {"id": "brief", "version": 1},
                "source": {"instanceId": "I", "startInput": "brief"}}
        resumed = {**live, "settledBy": {**closing_result, "factId": "saved-original"}}
        self.expect(True, envelope("1.1", "getWork", result={**current, "context": {**projection, "items": [seed, resumed]}}))
        for patch in ({"ref": {"id": "finding", "version": 0}}, {"kind": "evidence", "state": "open"},
                      {"source": {"instanceId": "I", "workId": "W"}}, {"source": {**source, "startInput": "brief"}},
                      {"settledBy": closing_result}, {"state": "closed", "settledBy": {"instanceId": "I", "factId": "F"}},
                      {"kind": "value", "state": "closed", "settledBy": closing_result}):
            with self.subTest(invalid_pinned=patch):
                self.expect(False, envelope("1.1", "getWork", result={
                    **current, "context": {**projection, "pinned": [{**pinned, **patch}]}
                }))
        self.expect(False, envelope("1.0", "getWork", result=current))
        self.expect(False, envelope("1.0", "getWork", result={**current, "allowedActions": ["submitResult"]}))
        pending = {**current, "position": {**current["position"], "phase": "PENDING", "attemptId": "attempt"}}
        self.expect(False, envelope("1.1", "getWork", result=pending))
        self.expect(False, envelope("1.1", "getWork", result={**pending, "allowedActions": []}))
        self.expect(False, envelope("1.1", "getWork", result={
            **pending, "allowedActions": [], "context": {**pending["context"], "actions": []},
        }))
        read_only = {**pending, "allowedActions": [], "context": {**without_inputs, "actions": []}}
        self.expect(True, envelope("1.1", "getWork", result=read_only))
        progress = {k: v for k, v in read_only.items() if k not in ("work", "context")}
        progress["position"] = {"state": "ACTIVE"}
        self.expect(True, envelope("1.1", "getWork", result=progress))
        self.expect(False, envelope("1.1", "getWork", result={**progress, "context": read_only["context"]}))

    def test_completed_work_can_resolve_exact_deliverable_references_without_actions(self):
        original = {"id": "finding", "version": 1}
        pinned = {"entry": "dispute", "key": "day-69", "ref": original, "kind": "issue", "state": "open"}
        current = {**pinned, "ref": {**original, "version": 2}, "state": "closed",
                   "settledBy": {"instanceId": "I", "resultId": "R2"}}
        progress = {
            "instanceId": "I", "definition": "published@1", "viewSeq": 3, "lifecycle": "completed",
            "position": {"state": "COMPLETED"}, "allowedActions": []
        }
        materials = {"results": {"R2": {"issue": original}}, "facts": {}, "resources": []}
        context = {"items": [current], "pinned": [pinned], "actions": []}
        for selector in ("finalResultId", "decisionResultId"):
            with self.subTest(selector=selector):
                terminal = {**progress, "position": {**progress["position"], selector: "R2"}, "materials": materials}
                self.expect(True, envelope("1.0", "getWork", result=terminal))
                self.expect(False, envelope("1.0", "getWork", result={**terminal, "context": context}))
                resolved = {**terminal, "context": context}
                self.expect(True, envelope("1.1", "getWork", result=resolved))
                self.expect(False, envelope("1.1", "getWork", result={
                    **resolved, "materials": {**materials, "results": {}},
                }))
                self.expect(False, envelope("1.1", "getWork", result={
                    **resolved, "context": {**context, "actions": ["dispute"]},
                }))
                self.expect(False, envelope("1.1", "getWork", result={**resolved, "allowedActions": ["submitResult"]}))
                without_materials = {field: value for field, value in resolved.items() if field != "materials"}
                self.expect(False, envelope("1.1", "getWork", result=without_materials))

        self.expect(True, envelope("1.1", "getWork", result=progress))
        self.expect(False, envelope("1.1", "getWork", result={**progress, "materials": materials, "context": context}))
        waiting = {**progress, "position": {"state": "WAITING_EXTERNAL", "waitId": "W"}}
        self.expect(False, envelope("1.1", "getWork", result={**waiting, "context": context}))

    def test_work_materials_pair_each_exact_version_with_its_current_uses(self):
        source = {"id": "manuscript-a", "version": 4}
        draft = {"id": "manuscript-b", "version": 5}
        appendix = {"id": "manuscript-c", "version": 2}
        earlier = {**draft, "version": 4}
        newer = {**source, "version": 5}
        work = {
            "activityId": "revise", "assignee": {"role": "editor", "actor": {"kind": "agent", "id": "P1"}},
            "goal": "Read the reference and revise both drafts.",
            "execution": {"kind": "rule", "instructions": "Report a relevant new version before changing the basis."},
            "inputSchema": {"source": "ref", "draft": "ref", "comparison": "ref", "packet": "resultId"},
            "input": {"source": source, "draft": draft, "comparison": draft, "packet": "R1"},
            "output": {}, "checks": [], "rework": {"base": "R2", "edit": ["draft"], "reason": "Review the figures."},
        }
        read = {"kind": "capability", "name": "read-version"}
        resources = [
            {"ref": source, "read": read, "uses": [{"target": "in.source", "mode": "readVersion"}]},
            {"ref": draft, "read": read, "uses": [
                {"target": "in.draft", "mode": "readVersion"}, {"target": "in.draft", "mode": "replace"},
                {"target": "in.comparison", "mode": "readVersion"},
            ]},
            {"ref": appendix, "read": read, "uses": [
                {"target": "in.packet.appendix", "mode": "readVersion"},
                {"target": "in.packet.appendix", "mode": "edit"},
            ]},
            {"ref": earlier, "read": read, "uses": [{"target": "rework.draft", "mode": "readVersion"}]},
            {"ref": newer, "read": read},
        ]
        materials = {"results": {"R1": {"appendix": appendix}, "R2": {"draft": earlier}},
                     "facts": {}, "resources": resources}
        current = {
            "instanceId": "I", "definition": "review-packet@1", "viewSeq": 2, "lifecycle": "running",
            "position": {"state": "ACTIVE", "phase": "OPEN", "workId": "W", "round": 2},
            "allowedActions": ["submitResult"], "work": work, "materials": materials,
            "context": {"items": [{"entry": "observations", "key": "new-source", "kind": "evidence",
                                  "ref": {"id": "observation", "version": 1}, "value": newer}], "actions": []},
        }
        self.expect(True, envelope("1.1", "getWork", result=current))
        self.expect(False, envelope("1.0", "getWork", result=current))
        bare = {**materials, "resources": [{"ref": row["ref"], "read": read} for row in resources]}
        self.expect(True, envelope("1.1", "getWork", result={**current, "materials": bare}))
        pending = {**current, "allowedActions": [], "position": {**current["position"],
                   "phase": "PENDING", "attemptId": "A1"}}
        self.expect(True, envelope("1.1", "getWork", result=pending))

        for uses in ([], [{"target": "work.source", "mode": "readVersion"}],
                     [{"target": "in.", "mode": "readVersion"}],
                     [{"target": "in.source", "mode": "write"}],
                     [{"target": "rework.draft", "mode": "replace"}],
                     resources[0]["uses"] * 2):
            with self.subTest(uses=uses):
                malformed = {**materials, "resources": [{**resources[0], "uses": uses}]}
                self.expect(False, envelope("1.1", "getWork", result={**current, "materials": malformed}))

        terminal = {key: value for key, value in current.items() if key not in ("work", "context")}
        terminal_materials = {"results": {"R2": {"draft": earlier}}, "facts": {}, "resources": [resources[3]]}
        terminal.update(position={"state": "COMPLETED", "decisionResultId": "R2"}, allowedActions=[],
                        materials=terminal_materials)
        self.expect(False, envelope("1.1", "getWork", result=terminal))
        deliver = {**terminal, "materials": {**terminal_materials, "resources": [{"ref": earlier, "read": read}]}}
        self.expect(True, envelope("1.1", "getWork", result=deliver))
        self.expect(True, envelope("1.0", "getWork", result=deliver))

    def test_authorized_wait_can_read_a_confirmed_external_effect(self):
        progress = {
            "instanceId": "I", "definition": "published@1", "viewSeq": 3, "lifecycle": "cancelled",
            "position": {"state": "WAITING_EXTERNAL", "waitId": "W"}, "allowedActions": [],
        }
        for effect in ({"status": "notApplied"},
                       {"status": "applied", "factId": "F", "saved": {"id": "draft", "version": 4}}):
            result = {**progress, "externalEffect": effect}
            self.expect(True, envelope("1.1", "getWork", result=result))
            self.expect(False, envelope("1.0", "getWork", result=result))
            for position in ({"state": "WAITING_EXTERNAL"}, {"state": "COMPLETED"}):
                self.expect(False, envelope("1.1", "getWork", result={**result, "position": position}))
        for bad in ({"status": "unknown"}, {"status": "notApplied", "saved": {"id": "draft", "version": 4}}):
            self.expect(False, envelope("1.1", "getWork", result={**progress, "externalEffect": bad}))
        receipt = {"waitId": "W", "eventId": "E", "outcome": {"kind": "not_applied"}}
        self.expect(True, envelope("1.1", "signal", result=receipt))
        self.expect(False, envelope("1.0", "signal", result=receipt))
        self.expect(False, envelope("1.1", "signal", result={
            **receipt, "outcome": {**receipt["outcome"], "transitionId": "T4"},
        }))

    def test_state_signal_numeric_versions_use_the_portable_11_range(self):
        signal = {"waitId": "W", "eventId": "E", "subject": "draft", "fact": {"ready": True}}
        for version in ("1.0", "1.1"):
            for source_version in (0, 2**53 - 1, "9007199254740992"):
                self.expect(True, envelope(version, "signal", params={**signal, "sourceVersion": source_version}))
            self.expect(version == "1.0", envelope(version, "signal", params={**signal, "sourceVersion": 2**53}))

    def test_submission_freezes_versioned_evidence(self):
        params = {
            "instanceId": "I", "workId": "W", "round": 1, "expectedViewSeq": 1,
            "requestId": "submit-1", "output": {"conclusion": "checked"}
        }
        for version in ("1.0", "1.1"):
            self.expect(True, envelope(version, "submitResult", params=params))
            frozen = {**params, "basis": [{"id": "checked-evidence", "version": 2}]}
            self.expect(version == "1.1", envelope(version, "submitResult", params=frozen))
        self.expect(True, envelope("1.1", "submitResult", params={
            **params, "basis": [{"id": "source-figure", "version": "rev-103"}]
        }))
        self.expect(False, envelope("1.1", "submitResult", params={**params, "basis": [{"id": "current"}]}))


if __name__ == "__main__":
    unittest.main()
