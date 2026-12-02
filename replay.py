"""Replay registered task documents against offline protocol conformance vectors.

The definition has already passed the registry's structural and semantic validation.
The fixture supplies actor identities, submissions and source observations. Each case
starts with an empty in-memory instance. No external service is called.
Run: python3 replay.py TASK.json VECTORS.json [--first-work]
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from replay_context import (EVIDENCE_REQUIRED, SharedContext, check_context_profile, evidence_criterion,
                            integer, is_ref, required_issue_inputs)


MISSING = object()
PORT_TYPES = {"text", "bool", "resultId", "factId"}


def only(obj, keys):
    if not isinstance(obj, dict) or set(obj) - set(keys):
        raise ValueError(f"unsupported fields, expected a subset of {sorted(keys)}")


def load_json(path, integer_literals=False):
    def unique_members(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError(f"duplicate JSON member in {path.name}")
        return obj

    def invalid_number(value):
        raise ValueError(f"invalid JSON number in {path.name}: {value}")

    def number(literal):
        value = float(literal)
        return int(value) if integer_literals and integer(value) else value

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_members,
                      parse_constant=invalid_number, parse_float=number)


def check_ports(declaration, context_refs=False):
    allowed = PORT_TYPES | {"ref"} if context_refs else PORT_TYPES
    if not isinstance(declaration, dict) or any(t not in allowed for t in declaration.values()):
        raise ValueError(f"replay supports these port types: {sorted(allowed)}")


def check_mapping(value):
    if isinstance(value, dict) and set(value) == {"const"}:
        if value["const"] is None or type(value["const"]) in (bool, str, int, float):
            return
    if type(value) in (bool, int, float) or value is None:
        return
    if isinstance(value, str):
        fields = value.split(".")
        if value in ("result", "factId") or (len(fields) == 2 and fields[0] in ("start", "in", "out", "fact") and fields[1]):
            return
    raise ValueError(f"unsupported path or literal: {value!r}")


def check_condition(condition):
    if len(condition) != 3 or condition[1] != "eq":
        raise ValueError("replay supports typed eq conditions")
    check_mapping(condition[0])
    constant = condition[2]
    if isinstance(constant, (dict, list)):
        check_mapping(constant)


def check_exit(edge):
    kinds = set(edge) & {"next", "return", "wait", "end"}
    if len(kinds) != 1:
        raise ValueError("each exit requires one target")
    kind = kinds.pop()
    only(edge, {"next": {"next", "with"}, "return": {"return", "base", "edit", "reason"},
                "wait": {"wait"}, "end": {"end"}}[kind])
    if kind == "next":
        for binding in edge.get("with", {}).values():
            check_mapping(binding)
    elif kind == "return":
        check_mapping(edge["base"])
        check_mapping(edge["reason"])
        if not all(isinstance(field, str) and "." not in field for field in edge["edit"]):
            raise ValueError("replay supports only flat edit fields")
    elif kind == "end":
        check_mapping(edge["end"])


def check_profile(doc):
    """Reject features which this offline consumer cannot faithfully simulate."""
    version = doc["protocolVersion"]
    allowed = {"protocolVersion", "taskId", "goal", "roles", "distinctRoles", "sources", "start", "activities", "waits", "after"}
    if version == "1.1":
        allowed.add("sharedContext")
        if "dispatchBudget" in doc:
            raise ValueError("dispatchBudget requires a host capable of reserving and settling dispatch costs")
        check_context_profile(doc)
    only(doc, allowed)
    if version not in ("1.0", "1.1") or doc.get("after"):
        raise ValueError("replay requires protocol 1.0 or 1.1 and an empty after-hook set")
    context_refs = version == "1.1" and "sharedContext" in doc
    only(doc["start"], {"input", "activity", "with"})
    check_ports(doc["start"]["input"])
    for binding in doc["start"].get("with", {}).values():
        check_mapping(binding)
    for node in doc["activities"].values():
        only(node, {"assignee", "goal", "execution", "input", "output", "routes", "checks", "resourceUses"})
        only(node["execution"], {"kind", "instructions"})
        if node["execution"]["kind"] != "rule" or (node.get("checks") and not context_refs) or node.get("resourceUses"):
            raise ValueError("execution requires a method, check or resource provider outside the replay profile")
        check_ports(node["input"], context_refs)
        output = node["output"]
        if "variants" in output:
            only(output, {"variants"})
            for ports in output["variants"].values():
                check_ports(ports, context_refs)
        else:
            check_ports(output, context_refs)
        routes = node["routes"]
        settlement = {"settle"} if context_refs else set()
        if not routes or "default" not in routes[-1]:
            raise ValueError("routes require a final default exit")
        only(routes[-1], {"default"} | settlement)
        for route in routes[:-1]:
            only(route, {"when", "exit"} | settlement)
            check_condition(route["when"])
            check_exit(route["exit"])
        check_exit(routes[-1]["default"])
    for wait in doc.get("waits", {}).values():
        only(wait, {"mode", "source", "subject", "semantics", "fact", "when", "resume", "resourceUses"})
        if (wait["mode"], wait["semantics"]) != ("observe", "state") or wait.get("resourceUses"):
            raise ValueError("replay supports observed state facts without resource access")
        check_mapping(wait["subject"])
        check_ports(wait["fact"])
        check_condition(wait["when"])
        if not ({"next", "end"} & set(wait["resume"])):
            raise ValueError("wait must resume to an activity or end")
        check_exit(wait["resume"])


def read(expr, context):
    if isinstance(expr, dict):
        return expr["const"]
    if not isinstance(expr, str):
        return expr
    value = context
    for part in expr.split("."):
        if not isinstance(value, dict) or part not in value:
            return MISSING
        value = value[part]
    return value


def equal(left, right):
    return type(left) is type(right) and left == right


def digest_value(value):
    # A transient test key for comparing data, including the difference between true and 1.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def matches(condition, context):
    left, _, constant = condition
    if isinstance(constant, dict):
        constant = constant["const"]
    return equal(read(left, context), constant)


def mapped(spec, context):
    values = {key: read(expr, context) for key, expr in spec.items()}
    return {key: value for key, value in values.items() if value is not MISSING}


class Instance:
    def __init__(self, doc, start):
        self.doc = doc
        self.bindings = start["bindings"]
        self.sources = start.get("sources", {})
        only(start, {"bindings", "sources", "input"})
        if set(self.bindings) != set(doc["roles"]) or set(self.sources) != set(doc.get("sources", [])):
            raise ValueError("fixture bindings must resolve every declared role and source")
        if not all(isinstance(v, str) and v.strip() for v in (*self.bindings.values(), *self.sources.values())):
            raise ValueError("fixture bindings require concrete actor/source identifiers")
        seen_pairs = set()
        for pair in doc.get("distinctRoles", []):
            if not isinstance(pair, list) or len(pair) != 2 or any(role not in self.bindings for role in pair):
                raise ValueError("distinctRoles requires pairs of declared roles")
            left, right = pair
            unordered = frozenset(pair)
            if left == right or unordered in seen_pairs:
                raise ValueError("distinctRoles requires unique pairs of different roles")
            if self.bindings[left] == self.bindings[right]:
                raise ValueError(f"INVALID_BINDINGS: {left} and {right} require different actors")
            seen_pairs.add(unordered)
        self.results, self.facts = {}, {}
        self.submissions, self.signals, self.waits = {}, {}, {}
        self.last_wait = None
        self.visits = Counter()
        self.final = None
        self.context = None
        self.view_seq = 1
        entry = doc["start"]
        if not self.valid(entry["input"], start["input"]):
            raise ValueError("invalid fixture start input")
        self.start_input = start["input"].copy()
        if "sharedContext" in doc:
            self.context = SharedContext(doc["sharedContext"], self.start_input)
            self.issue_inputs = required_issue_inputs(doc)
        self.open_work(entry["activity"], mapped(entry.get("with", {}), {"start": self.start_input}))

    def valid(self, ports, value):
        if not isinstance(value, dict):
            return False
        if isinstance(ports.get("variants"), dict):
            kind = value.get("kind")
            if not isinstance(kind, str) or kind not in ports["variants"]:
                return False
            return self.valid(ports["variants"][kind], {k: v for k, v in value.items() if k != "kind"})
        if set(value) - {k.removesuffix("?") for k in ports}:
            return False
        for key, kind in ports.items():
            item = value.get(key.removesuffix("?"), MISSING)
            if item is MISSING and key.endswith("?"):
                continue
            if kind == "bool" and type(item) is bool:
                continue
            if kind == "ref" and self.context and is_ref(item):
                continue
            if isinstance(item, str) and item.strip():
                if kind == "text" or (kind == "resultId" and item in self.results) or (kind == "factId" and item in self.facts):
                    continue
            return False
        return True

    def open_work(self, name, inputs, rework=None):
        if not self.valid(self.doc["activities"][name]["input"], inputs):
            raise ValueError(f"mapped input for {name} does not match its declaration")
        self.visits["OPEN", name] += 1
        self.phase, self.name, self.round = "OPEN", name, self.visits["OPEN", name]
        self.inputs, self.rework = inputs.copy(), rework
        if self.context:
            self.context.joined = self.context.membership(name, self.inputs)

    def state(self):
        if self.phase == "DONE":
            return "DONE"
        if self.phase == "WAIT":
            return "WAIT:" + self.name
        return f"OPEN:{self.name}:{self.round}"

    def registration_receipt(self, actor, request_id):
        if not self.context:
            return None
        prior = self.context.receipts.get((actor, request_id))
        if prior:
            origin = prior["work"][0]
            if (self.bindings[self.doc["activities"][origin]["assignee"]] == actor
                    and self.context.can_read(prior["ref"], origin, prior["inputs"], prior["joined"])):
                return {"requestId": request_id, "ref": prior["ref"], "outcome": "registered"}
        return None

    def register_context(self, event):
        only(event, {"op", "actor", "key", "entry", "businessKey", "value", "basis", "expectedVersion",
                     "expectedViewSeq", "activity", "round"})
        if self.context is None:
            raise ValueError("registration requires a shared-context definition")
        actor, request_key = event["actor"], event["key"]
        if actor not in self.bindings.values():
            return "NOT_VISIBLE", None
        prior = self.context.receipts.get((actor, request_key))
        previous = prior["work"] if prior else (self.name, self.round, self.view_seq)
        work = (event.get("activity", previous[0]), event.get("round", previous[1]),
                event.get("expectedViewSeq", previous[2]))
        body = {k: event[k] for k in ("entry", "businessKey", "value", "basis", "expectedVersion") if k in event}
        digest = digest_value([work, body])
        if prior:
            if self.registration_receipt(actor, request_key) is None:
                return "NOT_VISIBLE", None
            return ("registered", prior["ref"]) if prior["digest"] == digest else ("KEY_CONFLICT", None)
        if self.phase != "OPEN" or work[:2] != (self.name, self.round):
            return "STALE_WORK", None
        if self.bindings[self.doc["activities"][self.name]["assignee"]] != actor:
            return "FORBIDDEN", None
        if not integer(work[2]) or work[2] != self.view_seq:
            return "STALE_VIEW", None
        basis = event.get("basis", [])
        if not isinstance(basis, list) or ("expectedVersion" in event and event["expectedVersion"] is None):
            return "rejected", None
        outcome, ref = self.context.register(
            self.name, self.inputs, event["entry"], event["businessKey"], event["value"], basis,
            event.get("expectedVersion"), (actor, self.name, self.round))
        if ref:
            self.context.receipts[actor, request_key] = {"work": work, "inputs": self.inputs,
                                                        "digest": digest, "ref": ref, "joined": self.context.joined}
        return outcome, ref

    @staticmethod
    def ports_for(declaration, values):
        if isinstance(declaration.get("variants"), dict):
            return declaration["variants"][values["kind"]]
        return declaration

    def typed_fields(self, declaration, values):
        for port, kind in self.ports_for(declaration, values).items():
            field = port.removesuffix("?")
            if field in values:
                yield field, kind, values[field]

    def material_record(self, kind, identifier, prospective):
        if kind == "resultId":
            record = prospective.get((kind, identifier)) or self.results.get(identifier)
            if record is not None:
                return self.doc["activities"][record["activity"]]["output"], record["output"]
        else:
            record = prospective.get((kind, identifier)) or self.facts.get(identifier)
            if record is not None:
                return self.doc["waits"][record["wait"]]["fact"], record["fact"]
        return None

    def readable_material(self, kind, value, activity, inputs, joined, prospective=None):
        # Use the same declared fields for handoff, pin expansion and settlement.
        refs = []
        materials = {"results": {}, "facts": {}, "resources": []}
        pending = [(kind, value)]
        prospective = prospective or {}
        while pending:
            kind, value = pending.pop()
            if kind == "ref":
                if not self.context.can_use(value, activity, inputs, joined):
                    return None
                refs.append(value)
            elif kind in ("resultId", "factId"):
                records = materials["results" if kind == "resultId" else "facts"]
                if value in records:
                    continue
                record = self.material_record(kind, value, prospective)
                if record is None:
                    return None
                declaration, body = record
                records[value] = body
                pending.extend((t, field_value) for _, t, field_value in self.typed_fields(declaration, body))
        return refs, materials

    def can_deliver(self, kind, value, activity, inputs, joined, prospective=None):
        return self.readable_material(kind, value, activity, inputs, joined, prospective) is not None

    def project_fields(self, declaration, values, activity, inputs):
        visible = values.copy()
        refs = []
        materials = {"results": {}, "facts": {}, "resources": []}
        joined = self.context.joined if self.context else None
        for key, kind, value in self.typed_fields(declaration, values):
            found = self.readable_material(kind, value, activity, inputs, joined)
            if found is None:
                del visible[key]
                continue
            field_refs, nested = found
            refs.extend(field_refs)
            materials["results"].update(nested["results"])
            materials["facts"].update(nested["facts"])
        return visible, refs, materials

    def read_terminal(self, actor):
        final_id, decision_id = self.terminal_results
        decision = self.results[decision_id]
        activity, inputs = decision["activity"], decision["input"]
        if actor != self.bindings[self.doc["activities"][activity]["assignee"]]:
            return {}
        refs = []
        materials = {"results": {}, "facts": {}, "resources": []}
        for result_id in dict.fromkeys((final_id, decision_id)):
            declaration, body = self.material_record("resultId", result_id, {})
            visible, result_refs, nested = self.project_fields(declaration, body, activity, inputs)
            refs.extend(result_refs)
            materials["results"].update(nested["results"])
            materials["facts"].update(nested["facts"])
            materials["results"][result_id] = visible
        view = {"materials": materials}
        if self.context and refs:
            view.update(self.context.project(activity, inputs, actor, refs, materials["results"], terminal=True))
        return view

    def read_work(self, actor, request_id=None):
        if actor not in self.bindings.values():
            return "NOT_VISIBLE", {}
        view = {}
        if request_id is not None:
            receipt = self.registration_receipt(actor, request_id)
            if receipt:
                view["contextReceipt"] = receipt
            submission = self.submissions.get((actor, request_id))
            if submission and "receipt" in submission:
                view["receipt"] = submission["receipt"]
        if self.phase == "DONE":
            view.update(self.read_terminal(actor))
        if self.phase != "OPEN" or actor != self.bindings[self.doc["activities"][self.name]["assignee"]]:
            return "progress", view
        activity = self.doc["activities"][self.name]
        view["goal"] = activity["goal"]
        if activity.get("checks"):
            view["checks"] = [evidence_criterion(activity, check) for check in activity["checks"]]
        view["inputSchema"] = activity["input"]
        view["input"], refs, materials = self.project_fields(view["inputSchema"], self.inputs, self.name, self.inputs)
        if self.rework:
            joined = self.context.joined if self.context else None
            original = self.readable_material("resultId", self.rework["base"], self.name, self.inputs, joined)
            if original is not None:
                baseline_refs, baseline_materials = original
                refs.extend(baseline_refs)
                materials["results"].update(baseline_materials["results"])
                materials["facts"].update(baseline_materials["facts"])
                view["rework"] = self.rework
        if materials["results"] or materials["facts"]:
            view["materials"] = materials
        if self.context:
            view.update(self.context.project(self.name, self.inputs, actor, refs, materials["results"]))
        return "work", view

    def matches_assigned_issue(self, activity, field, value):
        entries = self.issue_inputs.get((activity, field))
        if entries is None:
            return True
        item = self.context.resolve(value)
        return item is not None and item.entry in entries

    def prepare_delivery(self, edge, context, prospective=None, from_signal=False, *, rejected_fields=None):
        """Validate and project the actual successor before accepting its predecessor."""
        if rejected_fields is None:
            rejected_fields = set()
        if "next" in edge:
            destination = edge["next"]
            sources = edge.get("with", {})
            inputs = mapped(sources, context)
            rework = None
        elif "return" in edge:
            destination = edge["return"]
            base = read(edge["base"], context)
            original = (prospective or {}).get(("resultId", base)) or self.results.get(base)
            reason = read(edge["reason"], context)
            if not original or original["activity"] != destination or not isinstance(reason, str) or not reason.strip():
                if not self.context:
                    raise ValueError("rework requires a result from the target activity and a reason")
                if from_signal:
                    return "not_matched(invalidated)", None
                field = edge["base"] if not original or original["activity"] != destination else edge["reason"]
                from_candidate = field == "result" or isinstance(field, str) and field.startswith("out.")
                if from_candidate and field != "result":
                    rejected_fields.add(field[4:])
                return ("rejected" if from_candidate else "invalidated"), None
            inputs = original["input"].copy()
            sources = {key: edge["base"] for key in inputs}
            rework = {"base": base, "edit": edge["edit"], "reason": reason}
        else:
            return None, None
        if self.context:
            ports = self.doc["activities"][destination]["input"]
            joined = self.context.membership(destination, inputs)
            failure = None
            for declaration, kind in ports.items():
                key = declaration.removesuffix("?")
                if (key in inputs and self.can_deliver(kind, inputs[key], destination, inputs, joined, prospective)
                        and self.matches_assigned_issue(destination, key, inputs[key])):
                    continue
                if declaration.endswith("?"):
                    inputs.pop(key, None)
                    continue
                source = sources.get(key)
                if from_signal:
                    return "not_matched(invalidated)", None
                if source == "result" or isinstance(source, str) and source.startswith("out."):
                    failure = failure or "rejected"
                    if source == "result":
                        # Point to the submitted field, never the receiver's private material.
                        declaration = self.doc["activities"][self.name]["output"]
                        for field, field_type, value in self.typed_fields(declaration, context["out"]):
                            if not self.can_deliver(field_type, value, destination, inputs, joined, prospective):
                                rejected_fields.add(field)
                    else:
                        rejected_fields.add(source[4:])
                else:
                    failure = "invalidated"
            if rework is not None and not self.can_deliver("resultId", rework["base"], destination, inputs, joined,
                                                         prospective):
                return "invalidated", None
            if failure:
                return failure, None
        return None, (destination, inputs, rework)

    def transition(self, edge, context, delivery=None):
        if "next" in edge or "return" in edge:
            self.open_work(*delivery)
        elif "wait" in edge:
            name = edge["wait"]
            spec = self.doc["waits"][name]
            subject = read(spec["subject"], context)
            if not isinstance(subject, str) or not subject.strip():
                raise ValueError("this replay profile requires a text observation subject")
            self.visits["WAIT", name] += 1
            self.phase, self.name, self.round = "WAIT", name, self.visits["WAIT", name]
            self.last_wait = (name, self.round)
            self.waits[self.last_wait] = {"subject": subject, "context": context.copy(), "version": -1,
                                          "fact": None, "consumed": False}
        else:
            final_id = read(edge["end"], context)
            self.final = self.results[final_id]["output"]
            self.terminal_results = (final_id, context["result"])
            self.phase = "DONE"

    def submit(self, event):
        version_11 = self.doc["protocolVersion"] == "1.1"
        keys = {"op", "actor", "key", "output", "activity", "round"}
        if version_11:
            keys.add("expectedViewSeq")
        if self.context:
            keys.add("basis")
        only(event, keys)
        actor = event["actor"]
        key = (actor, event["key"])
        if actor not in self.bindings.values():
            return "NOT_VISIBLE"
        prior = self.submissions.get(key)
        implicit_target = prior["target"] if prior else (self.name, self.round)
        target = (event.get("activity", implicit_target[0]), event.get("round", implicit_target[1]))
        seq = event.get("expectedViewSeq", prior["viewSeq"] if prior else self.view_seq)
        envelope = [target, event["output"]]
        if version_11:
            envelope.append(seq)
        if "basis" in event:
            envelope.append(event["basis"])
        payload = digest_value(envelope)
        if prior:
            return prior["outcome"] if payload == prior["digest"] else "KEY_CONFLICT"
        if self.phase != "OPEN" or target != (self.name, self.round):
            return "STALE_WORK"
        node = self.doc["activities"][self.name]
        if actor != self.bindings[node["assignee"]]:
            return "FORBIDDEN"
        if version_11 and (not integer(seq) or seq != self.view_seq):
            return "STALE_VIEW"

        rejected_fields = set()

        def finish(outcome, result_id=None, reason=None, basis_error=False):
            self.view_seq += 1
            row = {"target": target, "digest": payload, "outcome": outcome, "viewSeq": seq}
            if version_11:
                details = {"kind": outcome}
                if outcome == "accepted":
                    details.update(resultId=result_id, transitionId=f"T{self.view_seq}", appliedSeq=self.view_seq)
                elif outcome == "rejected":
                    fields = rejected_fields
                    if self.rework:
                        fields = fields.intersection(self.rework["edit"])
                    details.update(reason=reason or "The candidate does not satisfy the activity or handoff contract.",
                                   paths=["/basis"] if basis_error else sorted(
                                       "/output/" + field.replace("~", "~0").replace("/", "~1") for field in fields))
                else:
                    details.update(reason="The required handoff cannot be installed.")
                row["receipt"] = {"requestId": event["key"], "attemptId": f"A{len(self.submissions) + 1}",
                                  "outcome": details}
            self.submissions[key] = row
            return outcome

        output = event["output"]
        if self.rework and isinstance(output, dict):
            baseline = self.results[self.rework["base"]]["output"]
            editable = set(self.rework["edit"])
            if any(k not in editable and not equal(baseline.get(k, MISSING), v) for k, v in output.items()):
                return finish("rejected")
            output = {**baseline, **output}
        basis = event.get("basis", [])
        inputs = self.inputs.copy()
        if self.context:
            inputs, refs, _ = self.project_fields(node["input"], self.inputs, self.name, self.inputs)
            if not isinstance(basis, list) or not all(is_ref(ref) for ref in basis):
                return finish("rejected")
            if any(port not in inputs for port in node["input"] if not port.endswith("?")):
                return "NOT_VISIBLE"
        if not self.valid(node["output"], output):
            for check in node.get("checks", []):
                field = check["with"]["evidence"][4:]
                if isinstance(output, dict) and not is_ref(output.get(field)):
                    rejected_fields.add(field)
            if rejected_fields:
                return finish("rejected", reason=EVIDENCE_REQUIRED)
            return finish("rejected")
        if self.context:
            visible, _, _ = self.project_fields(node["output"], output, self.name, self.inputs)
            if len(visible) != len(output) or any(not self.context.can_use(ref, self.name, self.inputs) for ref in basis):
                return "NOT_VISIBLE"
        result_id = f"R{len(self.results) + 1}"
        context = {"start": self.start_input, "in": inputs, "out": output, "result": result_id}
        route = next(route for route in node["routes"] if "default" in route or matches(route["when"], context))
        edge = route.get("exit", route.get("default"))
        issue = settlement_failure = None
        if "settle" in route:
            settlement_failure, issue = self.context.settlement(route["settle"], self.name, self.inputs, context,
                                                                (actor, self.name, self.round), refs, rejected_fields)
            # A permanent delivery failure takes priority over a correctable settlement rejection.
            if settlement_failure not in (None, "rejected"):
                return settlement_failure
        result = {"activity": self.name, "round": self.round, "input": inputs,
                  "output": output, "basis": tuple(basis)}
        failure, delivery = self.prepare_delivery(edge, context, {("resultId", result_id): result},
                                                  rejected_fields=rejected_fields)
        if failure or settlement_failure:
            reason = ("Supply references permitted for this handoff." if failure else
                      "Check the issue required by the selected settlement rule.")
            return finish(failure or settlement_failure, reason=reason)
        missing_basis = False
        for check in node.get("checks", []):
            args = mapped(check["with"], context)
            if not self.context.verifies_issue(args["entry"], args["evidence"], args["issue"],
                                               (actor, self.name, self.round)):
                rejected_fields.add(check["with"]["evidence"][4:])
            elif args["evidence"] not in basis:
                missing_basis = True
        if rejected_fields:
            return finish("rejected", reason=EVIDENCE_REQUIRED)
        if missing_basis:
            return finish("rejected", reason="Include the submitted evidence reference in basis.", basis_error=True)
        self.results[result_id] = result
        self.transition(edge, context, delivery)
        if issue:
            self.context.close(issue, result_id)
        return finish("accepted", result_id)

    def signal(self, event):
        only(event, {"op", "source", "key", "subject", "version", "fact", "wait", "round"})
        implicit_target = self.last_wait or (None, None)
        target = (event.get("wait", implicit_target[0]), event.get("round", implicit_target[1]))
        row = self.waits.get(target)
        if row is None:
            return "NOT_VISIBLE"
        wait = self.doc["waits"][target[0]]
        if event["source"] != self.sources[wait["source"]]:
            return "NOT_VISIBLE"
        key = (target, event["source"], event["key"])
        payload = digest_value([event["subject"], event["version"], event["fact"]])
        if key in self.signals:
            saved, outcome = self.signals[key]
            return outcome if saved == payload else "KEY_CONFLICT"
        if not equal(event["subject"], row["subject"]):
            return "NOT_VISIBLE"
        version, fact = event["version"], event["fact"]
        valid_version = integer(version) if self.doc["protocolVersion"] == "1.1" else type(version) is int
        if not valid_version or version < 0 or not self.valid(wait["fact"], fact):
            return "INVALID_FACT"
        if row["consumed"]:
            outcome = "already_resumed"
        elif version < row["version"]:
            outcome = "not_matched(stale)"
        elif version == row["version"] and digest_value(fact) != digest_value(row["fact"]):
            outcome = "SOURCE_CONFLICT"
        else:
            row["version"], row["fact"] = version, fact
            fact_id = f"F{len(self.facts) + 1}"
            fact_record = {"wait": target[0], "fact": fact}
            self.facts[fact_id] = fact_record
            context = {**row["context"], "fact": fact, "factId": fact_id}
            outcome = "not_matched(condition)"
            if matches(wait["when"], context):
                failure, delivery = self.prepare_delivery(wait["resume"], context,
                                                          {("factId", fact_id): fact_record}, from_signal=True)
                if failure:
                    outcome = failure
                else:
                    self.transition(wait["resume"], context, delivery)
                    self.view_seq += 1
                    row["consumed"] = True
                    outcome = "resumed"
        self.signals[key] = (payload, outcome)
        return outcome


def expand_fixture_refs(value, aliases):
    if isinstance(value, list):
        return [expand_fixture_refs(part, aliases) for part in value]
    if not isinstance(value, dict):
        return value
    if "$context" not in value:
        return {k: expand_fixture_refs(v, aliases) for k, v in value.items()}
    only(value, {"$context", "version"})
    alias = value["$context"]
    if not isinstance(alias, str) or alias not in aliases:
        raise ValueError(f"unknown fixture context alias: {alias!r}")
    ref = aliases[alias].copy()
    if "version" in value:
        ref["version"] = value["version"]
    return ref


def matches_rows(expected, rows):
    if not isinstance(expected, list) or len(expected) != len(rows):
        return False
    if not all(isinstance(pattern, dict) for pattern in expected):
        return False

    def matches_field(row, key, value):
        if value is None and key in ("basis", "source", "settledBy"):
            return key not in row
        return key in row and equal(value, row[key])

    candidates = [
        [index for index, row in enumerate(rows)
         if all(matches_field(row, key, value) for key, value in pattern.items())]
        for pattern in expected
    ]
    row_owners, pattern_matches = {}, {}
    for pattern in range(len(expected)):
        # Find an unused row, moving earlier matches along the path if necessary.
        pending = [pattern]
        reached_by = {}
        free_row = None
        while pending and free_row is None:
            current = pending.pop()
            for row in candidates[current]:
                if row in reached_by:
                    continue
                reached_by[row] = current
                if row not in row_owners:
                    free_row = row
                    break
                pending.append(row_owners[row])
        if free_row is None:
            return False
        while free_row is not None:
            current = reached_by[free_row]
            row_owners[free_row] = current
            previous_row = pattern_matches.get(current)
            pattern_matches[current] = free_row
            free_row = previous_row
    return True


def check_work_view(expected, actual):
    only(expected, {"goal", "checks", "input", "inputSchema", "actions", "actionInputs", "items", "pinned", "contextReceipt",
                    "receipt", "materials", "rework"})
    for key, value in expected.items():
        if key in ("input", "inputSchema"):
            matched = equal(value, actual.get(key, {}))
        elif key in ("goal", "checks", "actionInputs", "contextReceipt", "receipt", "materials", "rework"):
            matched = equal(value, actual.get(key))
        elif key == "actions":
            matched = isinstance(value, list) and sorted(value) == sorted(actual.get(key, []))
        else:
            matched = matches_rows(value, actual.get(key, []))
        if not matched:
            raise ValueError(f"getWork {key} mismatch: expected {value!r}, observed {actual.get(key)!r}")


def replay(doc, case):
    run = Instance(doc, case["start"])
    states = [run.state()]
    outcomes = []
    aliases = {}
    for raw in case["events"]:
        event = expand_fixture_refs(raw, aliases) if run.context else raw
        if not isinstance(event.get("key"), str) or not event["key"].strip():
            raise ValueError("fixture event requires a nonempty key")
        if "round" in event:
            valid_round = integer(event["round"]) if doc["protocolVersion"] == "1.1" else type(event["round"]) is int
            if not valid_round or event["round"] < 1:
                raise ValueError("fixture target round must be a positive integer")
        if event["op"] == "submit":
            outcomes.append(run.submit(event))
        elif event["op"] == "signal":
            outcomes.append(run.signal(event))
        elif event["op"] == "registerContext" and run.context:
            alias = event.pop("as", None)
            outcome, ref = run.register_context(event)
            if ref and alias is not None:
                if not isinstance(alias, str) or not alias.strip() or (alias in aliases and aliases[alias] != ref):
                    raise ValueError("fixture alias must identify one exact context revision")
                aliases[alias] = ref
            outcomes.append(outcome)
        elif event["op"] == "getWork" and doc["protocolVersion"] == "1.1":
            only(event, {"op", "actor", "key", "requestId", "expectWork"})
            request_id = event.get("requestId")
            if "requestId" in event and (not isinstance(request_id, str) or not request_id.strip()):
                raise ValueError("receipt lookup requires a nonempty registration request id")
            outcome, view = run.read_work(event["actor"], request_id)
            check_work_view(event.get("expectWork", {}), view)
            outcomes.append(outcome)
        else:
            raise ValueError(f"unsupported fixture operation: {event['op']}")
        states.append(run.state())
    result = {"name": case["name"], "states": states, "outcomes": outcomes, "final": run.final}
    if states != case["expect"] or outcomes != case["outcomes"] or digest_value(run.final) != digest_value(case["final"]):
        raise ValueError(f"trace mismatch: {json.dumps(result, ensure_ascii=False)}")
    return result


def first_work(doc, case):
    """Read the first work as the assignee identified by this trusted fixture."""
    run = Instance(doc, case["start"])
    node = doc["activities"][run.name]
    role = node["assignee"]
    result = {"name": case["name"], "role": role, "actor": run.bindings[role],
              "goal": node["goal"], "input": run.inputs, "output": node["output"]}
    if run.context:
        _, visible = run.read_work(run.bindings[role])
        result["input"] = visible["input"]
        if "checks" in visible:
            result["checks"] = visible["checks"]
        result["context"] = {key: visible[key] for key in ("items", "pinned", "actions", "actionInputs") if key in visible}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("definition", type=Path)
    parser.add_argument("vectors", type=Path)
    parser.add_argument("--first-work", action="store_true",
                        help="show the first assigned work as its bound fixture actor, without applying events")
    args = parser.parse_args()
    try:
        doc = load_json(args.definition)
        check_profile(doc)
        vector_set = load_json(args.vectors, integer_literals=doc["protocolVersion"] == "1.1")
        observe = first_work if args.first_work else replay
        results = [observe(doc, case) for case in vector_set["cases"]]
        print(json.dumps(results, ensure_ascii=False, indent=2))
    except (KeyError, TypeError, ValueError, OSError, IndexError) as exc:
        print(f"replay: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
