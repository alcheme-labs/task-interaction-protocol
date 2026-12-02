"""Shared-context state owned by one offline replay instance.

Only runtime-issued local references resolve here. Production content authorization,
cross-instance dispatch and external effects belong to the host acceptance cases.
"""

from dataclasses import dataclass, field


def integer(value):
    return ((type(value) is int or type(value) is float and value.is_integer())
            and abs(value) <= 2**53 - 1)


def is_ref(value):
    return (isinstance(value, dict) and set(value) == {"id", "version"}
            and isinstance(value["id"], str) and bool(value["id"].strip())
            and integer(value["version"]) and value["version"] > 0)


def fields(obj, allowed, required=()):
    if not isinstance(obj, dict) or set(obj) - set(allowed) or set(required) - set(obj):
        raise ValueError("invalid shared-context declaration fields")


def port(expression, namespaces):
    if isinstance(expression, str):
        parts = expression.split(".")
        if len(parts) == 2 and parts[0] in namespaces and parts[1]:
            return parts
    raise ValueError("invalid shared-context port expression")


def source_value(expression, start, inputs):
    namespace, name = expression.split(".")
    return (start if namespace == "start" else inputs).get(name)


def check_context_profile(doc):
    if "sharedContext" not in doc:
        return
    config = doc["sharedContext"]
    required = ("scopes", "entries", "activities")
    fields(config, required, required)
    scopes, entries, grants = (config[name] for name in required)
    if not all(isinstance(catalog, dict) for catalog in (scopes, entries, grants)):
        raise ValueError("shared-context rules must be named maps")
    if "$root" in scopes:
        raise ValueError("the implicit root scope cannot be declared")
    for name, scope in scopes.items():
        fields(scope, ("parent", "subject"), ("parent", "subject"))
        namespace, field_name = port(scope["subject"], ("in", "start"))
        if namespace == "start" and doc["start"]["input"].get(field_name) != "text":
            raise ValueError("scope subject requires a mandatory text input")
        seen = set()
        rule = name
        while rule != "$root":
            if rule in seen or rule not in scopes:
                raise ValueError("invalid shared scope parent for " + name)
            seen.add(rule)
            rule = scopes[rule]["parent"]
    for name, spec in entries.items():
        fields(spec, ("scope", "kind", "valueType", "initial"), ("scope", "kind", "valueType"))
        if spec["scope"] != "$root" and spec["scope"] not in scopes:
            raise ValueError("unknown scope for entry " + name)
        if spec["kind"] not in ("value", "issue", "evidence") or spec["valueType"] not in ("text", "bool", "ref"):
            raise ValueError("unsupported entry type for " + name)
        if "initial" in spec:
            seed = spec["initial"]
            fields(seed, ("key", "from"), ("key", "from"))
            _, field_name = port(seed["from"], ("start",))
            if (spec["scope"] != "$root" or spec["valueType"] == "ref" or
                    doc["start"]["input"].get(field_name) != spec["valueType"] or
                    not isinstance(seed["key"], str) or not seed["key"].strip()):
                raise ValueError("local launch seed requires a named, typed root text or boolean input")
    for activity, grant in grants.items():
        fields(grant, ("open", "read", "register", "settle"))
        if activity not in doc["activities"]:
            raise ValueError("unknown activity in shared context")
        node = doc["activities"][activity]
        for permission, catalog in (("open", scopes), ("read", entries), ("register", entries)):
            names = grant.get(permission, [])
            if not isinstance(names, list) or len(set(names)) != len(names) or set(names) - set(catalog):
                raise ValueError("unknown or duplicate " + permission + " grant")
        readers = set(grant.get("read", []))
        if set(grant.get("register", [])) - readers:
            raise ValueError("registration requires read access")
        for scope in set(grant.get("open", [])) | {entries[n]["scope"] for n in readers}:
            while scope != "$root":
                rule = scopes[scope]
                namespace, field_name = port(rule["subject"], ("in", "start"))
                if namespace == "in" and node["input"].get(field_name) != "text":
                    raise ValueError("scope subject requires a mandatory work input")
                scope = rule["parent"]
        assigned_routes = set()
        if not isinstance(grant.get("settle", []), list):
            raise ValueError("invalid settlement list")
        for settle in grant.get("settle", []):
            keys = ("at", "entry", "route", "from")
            fields(settle, keys, keys)
            if settle["at"] != "accept":
                raise ValueError("external settlement requires a host provider")
            if settle["entry"] not in readers or entries[settle["entry"]]["kind"] != "issue":
                raise ValueError("settlement requires read access to an issue")
            index = settle["route"]
            routes = node["routes"]
            if not integer(index) or not 0 <= index < len(routes) or index in assigned_routes:
                raise ValueError("settlement requires one declared route")
            index = int(index)
            route = routes[index]
            if "wait" in route.get("exit", route.get("default", {})):
                raise ValueError("local settlement requires a non-wait exit")
            namespace, field_name = port(settle["from"], ("in", "out"))
            if namespace == "in":
                shapes = [node["input"]]
            elif "variants" not in node["output"]:
                shapes = [node["output"]]
            else:
                shapes = [shape for kind, shape in node["output"]["variants"].items()
                          if selects_variant(routes, index, kind)]
            if not shapes or any(shape.get(field_name) != "ref" for shape in shapes):
                raise ValueError("settlement requires a mandatory typed ref on its selected route")
            assigned_routes.add(index)


def selects_variant(routes, index, kind):
    # An earlier matching discriminator accepts this kind before it reaches the route.
    for position, route in enumerate(routes[:index + 1]):
        if "when" not in route:
            return position == index
        expression, _, expected = route["when"]
        if expression == "out.kind":
            if isinstance(expected, dict):
                expected = expected["const"]
            if kind == expected:
                return position == index
            if position == index:
                return False
    return True


@dataclass
class Item:
    id: str
    entry: str
    key: str
    scope: tuple
    history: list = field(default_factory=list)

    @property
    def ref(self):
        return {"id": self.id, "version": len(self.history)}


class SharedContext:
    def __init__(self, spec, start_inputs):
        self.scopes = spec["scopes"]
        self.entries = spec["entries"]
        self.activities = spec["activities"]
        self.start = start_inputs
        self.open_scopes = {()}
        self.joined = set()
        self.items = {}
        self.by_key = {}
        self.receipts = {}
        for entry, rule in self.entries.items():
            initial = rule.get("initial")
            if initial:
                value = source_value(initial["from"], self.start, {})
                if not self.valid_value(rule["valueType"], value):
                    raise ValueError("unavailable launch input for " + entry)
                self.record((), entry, initial["key"], value, [], ("start", initial["from"]))

    def scope(self, rule, inputs):
        parts = []
        while rule != "$root":
            definition = self.scopes[rule]
            subject = source_value(definition["subject"], self.start, inputs)
            if not isinstance(subject, str) or not subject.strip():
                return None
            parts.append((rule, subject))
            rule = definition["parent"]
        return tuple(reversed(parts))

    def membership(self, activity, inputs):
        # A dispatch binds this round to existing declared scopes. A read never joins one.
        joined = {()}
        for entry in self.activities.get(activity, {}).get("read", []):
            scope = self.scope(self.entries[entry]["scope"], inputs)
            if scope in self.open_scopes:
                joined.add(scope)
        return joined

    def can_open(self, scope, grant):
        if scope is None:
            return False
        if scope in self.open_scopes:
            return scope in self.joined
        for depth, (rule, _) in enumerate(scope, 1):
            if scope[:depth] not in self.open_scopes and rule not in grant.get("open", []):
                return False
        return True

    def record(self, scope, entry, key, value, basis, source):
        rule = self.entries[entry]
        identity = (scope, entry, key)
        item = self.by_key.get(identity)
        if item is None:
            item = Item("C" + str(len(self.items) + 1), entry, key, scope)
            self.items[item.id] = item
            if rule["kind"] != "evidence":
                self.by_key[identity] = item
        revision = {"value": value, "basis": basis, "source": source, "sourceVersion": len(item.history) + 1}
        if rule["kind"] == "issue":
            revision["state"] = "open"
        item.history.append(revision)
        return item.ref

    def resolve(self, ref):
        if not is_ref(ref):
            return None
        item = self.items.get(ref["id"])
        return item if item and ref["version"] <= len(item.history) else None

    def can_read(self, ref, activity, inputs, joined=None):
        item = self.resolve(ref)
        grant = self.activities.get(activity, {})
        return (item is not None and item.scope in (self.joined if joined is None else joined)
                and item.entry in grant.get("read", [])
                and item.scope == self.scope(self.entries[item.entry]["scope"], inputs))

    def can_use(self, ref, activity, inputs, joined=None):
        # A visible header can refer to a value whose payload is not released.
        while self.can_read(ref, activity, inputs, joined):
            item = self.resolve(ref)
            if self.entries[item.entry]["valueType"] != "ref":
                return True
            ref = item.history[int(ref["version"]) - 1]["value"]
        return False

    def valid_value(self, kind, value):
        if kind == "text":
            return isinstance(value, str) and bool(value.strip())
        if kind == "bool":
            return type(value) is bool
        return kind == "ref" and is_ref(value)

    def actions(self, activity, inputs):
        grant = self.activities.get(activity, {})
        return [entry for entry in grant.get("register", [])
                if self.can_open(self.scope(self.entries[entry]["scope"], inputs), grant)]

    def snapshot(self, ref, activity, inputs, actor, visible_results):
        item = self.resolve(ref)
        revision = item.history[int(ref["version"]) - 1]
        data = {"entry": item.entry, "key": item.key, "ref": ref,
                "kind": self.entries[item.entry]["kind"]}
        if "state" in revision:
            data["state"] = revision["state"]
        source = revision["source"]
        if len(source) == 2:
            data["source"] = {"instanceId": "I1", "startInput": source[1].split(".")[1]}
        else:
            source_ref = {"id": item.id, "version": revision["sourceVersion"]}
            if source[0] == actor or source_ref in inputs.values():
                data["source"] = {"instanceId": "I1", "workId": f"{source[1]}:{source[2]}", "round": source[2]}
        settlement = revision.get("settledBy")
        if settlement and (settlement[0] == actor or settlement[1] in visible_results):
            data["settledBy"] = {"instanceId": "I1", "resultId": settlement[1]}
        value = revision["value"]
        if not is_ref(value) or self.can_read(value, activity, inputs):
            data["value"] = value
        basis = [dep for dep in revision["basis"] if self.can_read(dep, activity, inputs)]
        if basis:
            data["basis"] = basis
        return data

    def project(self, activity, inputs, actor, visible_results):
        items = [self.snapshot(item.ref, activity, inputs, actor, visible_results) for item in self.items.values()
                 if self.can_read(item.ref, activity, inputs)]
        view = {"items": items, "actions": self.actions(activity, inputs)}
        # Follow only the edges actually released in each projected revision.
        seen = {(row["ref"]["id"], row["ref"]["version"]) for row in items}
        queue = [ref for ref in inputs.values() if is_ref(ref)]
        for row in items:
            queue.extend(row.get("basis", []))
            if is_ref(row.get("value")):
                queue.append(row["value"])
        pinned = []
        while queue:
            ref = queue.pop()
            identity = ref["id"], ref["version"]
            if identity in seen or not self.can_read(ref, activity, inputs):
                continue
            seen.add(identity)
            row = self.snapshot(ref, activity, inputs, actor, visible_results)
            pinned.append(row)
            queue.extend(row.get("basis", []))
            if is_ref(row.get("value")):
                queue.append(row["value"])
        if pinned:
            view["pinned"] = pinned
        return view

    def register(self, activity, inputs, entry, key, value, basis, expected, source):
        grant = self.activities.get(activity, {})
        if entry not in grant.get("register", []):
            return "FORBIDDEN", None
        rule = self.entries[entry]
        scope = self.scope(rule["scope"], inputs)
        if not self.can_open(scope, grant):
            return "FORBIDDEN", None
        if (not isinstance(key, str) or not key.strip() or not self.valid_value(rule["valueType"], value)
                or not all(is_ref(ref) for ref in basis)):
            return "rejected", None
        current = self.by_key.get((scope, entry, key))
        if expected is not None and (rule["kind"] != "value" or not integer(expected) or expected < 1):
            return "rejected", None
        if (any(not self.can_use(ref, activity, inputs) for ref in basis)
                or (rule["valueType"] == "ref" and not self.can_use(value, activity, inputs))):
            return "NOT_VISIBLE", None
        if rule["kind"] == "value" and expected != (len(current.history) if current else None):
            return "VERSION_CONFLICT", None
        if current and current.history[-1].get("state") == "closed":
            return "CLOSED_ISSUE", None
        chain = {scope[:i] for i in range(1, len(scope) + 1)}
        self.open_scopes.update(chain)
        self.joined.update(chain)
        return "registered", self.record(scope, entry, key, value, basis, source)

    def settlement(self, activity, inputs, route_index, candidate, source):
        to_close = []
        for settle in self.activities.get(activity, {}).get("settle", []):
            if settle["route"] != route_index:
                continue
            namespace, field_name = settle["from"].split(".")
            ref = candidate[namespace].get(field_name)
            if not self.can_use(ref, activity, inputs):
                return "NOT_VISIBLE", []
            item = self.resolve(ref)
            if item.entry != settle["entry"] or item.id in to_close:
                return "rejected", []
            mapped = any(is_ref(value) and value["id"] == item.id for value in inputs.values())
            issued = any(version["source"] == source for version in item.history)
            if not (mapped or issued):
                return "NOT_VISIBLE", []
            if item.history[-1]["state"] == "closed":
                return "CLOSED_ISSUE", []
            if ref != item.ref:
                return "VERSION_CONFLICT", []
            to_close.append(item.id)
        return None, to_close

    def close(self, identifiers, result_id, actor):
        for identity in identifiers:
            item = self.items[identity]
            item.history.append({**item.history[-1], "state": "closed", "settledBy": (actor, result_id)})
