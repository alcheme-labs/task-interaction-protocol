// Single-instance, synchronous shared-context profile for the Node replay consumer.
const own = (object, key) => Object.hasOwn(object, key);
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const nonblank = value => typeof value === 'string' && value.trim().length > 0;
const root = '$root';

function requireThat(condition, message) {
  if (!condition) throw new Error(message);
}

function exactFields(value, allowed) {
  requireThat(record(value) && Object.keys(value).every(k => allowed.includes(k)),
    'unexpected shared-context fields');
}

export function isEntryRef(value) {
  return record(value) && Object.keys(value).length === 2 && own(value, 'id') && own(value, 'version') &&
    nonblank(value.id) && Number.isSafeInteger(value.version) && value.version > 0;
}

function strings(value) {
  return Array.isArray(value) && value.every(nonblank) && new Set(value).size === value.length;
}

function portName(expression, pattern) {
  requireThat(typeof expression === 'string' && pattern.test(expression), 'invalid shared-context input binding');
  return expression.split('.')[1];
}

function settleShapes(activity, index) {
  if (!own(activity.output, 'variants')) return [activity.output];
  const variants = Object.entries(activity.output.variants).filter(([name]) => {
    const excluded = new Map();
    for (let i = 0; i <= index; ++i) {
      const route = activity.routes[i];
      if (!route.when) return i === index;
      const [field, , value] = route.when;
      const literal = record(value) ? value.const : value;
      if (field === 'out.kind' && name !== literal) continue;
      const earlier = excluded.get(field) ?? new Set();
      if (earlier.has(literal)) continue;
      if (i === index) return true;
      earlier.add(literal);
      if (field === 'out.kind' || earlier.has(true) && earlier.has(false)) return false;
      excluded.set(field, earlier);
    }
    return false;
  });
  return variants.map(([, fields]) => fields);
}

export function inspectContext(definition) {
  const rules = definition.sharedContext;
  if (rules === undefined) return;
  requireThat(definition.protocolVersion === '1.1', 'sharedContext requires protocol 1.1');
  exactFields(rules, ['scopes', 'entries', 'activities']);
  const {scopes, entries, activities} = rules;
  requireThat(record(scopes) && record(entries) && record(activities), 'invalid shared-context declaration');
  for (const [name, scope] of Object.entries(scopes)) {
    exactFields(scope, ['parent', 'subject']);
    requireThat(name !== root && (scope.parent === root || own(scopes, scope.parent)), 'unknown scope parent');
    const field = portName(scope.subject, /^(?:start|in)\.[^.]+$/);
    if (scope.subject.startsWith('start.')) requireThat(definition.start.input[field] === 'text', 'scope subject requires mandatory text');
    const seen = new Set();
    let ancestor = name;
    while (ancestor !== root) {
      requireThat(own(scopes, ancestor) && !seen.has(ancestor), 'unknown or cyclic scope');
      seen.add(ancestor);
      ancestor = scopes[ancestor].parent;
    }
  }
  for (const rule of Object.values(entries)) {
    exactFields(rule, ['scope', 'kind', 'valueType', 'initial']);
    requireThat(rule.scope === root || own(scopes, rule.scope), 'unknown entry scope');
    requireThat(['evidence', 'value', 'issue'].includes(rule.kind) && ['text', 'bool', 'ref'].includes(rule.valueType), 'invalid entry kind or value type');
    if (own(rule, 'initial')) {
      exactFields(rule.initial, ['key', 'from']);
      const field = portName(rule.initial.from, /^start\.[^.]+$/);
      requireThat(rule.scope === root && nonblank(rule.initial.key) && definition.start.input[field] === rule.valueType, 'invalid initial entry');
    }
  }
  for (const [name, grant] of Object.entries(activities)) {
    requireThat(own(definition.activities, name), 'unknown context activity');
    const activity = definition.activities[name];
    exactFields(grant, ['read', 'register', 'open']);
    for (const [permission, catalog] of [['open', scopes], ['read', entries], ['register', entries]]) {
      const names = grant[permission] ?? [];
      requireThat(strings(names) && names.every(n => own(catalog, n)), 'invalid ' + permission + ' declaration');
    }
    const readable = grant.read ?? [];
    requireThat((grant.register ?? []).every(entry => readable.includes(entry)), 'registration requires a read grant');
    const relevantScopes = [...(grant.open ?? []), ...readable.map(entry => entries[entry].scope)];
    for (let scope of relevantScopes) {
      while (scope !== root) {
        const {parent, subject} = scopes[scope];
        if (subject.startsWith('in.')) requireThat(activity.input[subject.slice(3)] === 'text', 'scope subject requires a mandatory work input');
        scope = parent;
      }
    }
  }
  for (const [name, activity] of Object.entries(definition.activities)) {
    const readable = own(activities, name) ? activities[name].read ?? [] : [];
    for (const [index, route] of activity.routes.entries()) {
      if (!own(route, 'settle')) continue;
      const s = route.settle;
      exactFields(s, ['entry', 'from', 'at', 'versionFrom']);
      requireThat(s.at === 'accept' && !own(route.exit ?? route.default, 'wait'), 'local replay supports settlement on non-wait acceptance only');
      requireThat(readable.includes(s.entry) && entries[s.entry].kind === 'issue', 'issue settlement requires an authorized issue rule');
      const field = portName(s.from, /^(?:in|out)\.[^.]+$/);
      const fromInput = s.from.startsWith('in.');
      const shapes = fromInput ? [activity.input] : settleShapes(activity, index);
      requireThat(shapes.length && shapes.every(shape => shape[field] === 'ref'), 'settlement requires a mandatory mapped ref');
      if (own(s, 'versionFrom')) {
        const versionField = portName(s.versionFrom, /^out\.[^.]+$/);
        const outputs = settleShapes(activity, index);
        requireThat(fromInput && outputs.length && outputs.every(shape => shape[versionField] === 'ref'),
          'versionFrom requires an assigned issue input and a mandatory output ref');
      }
    }
  }
}

function requiredIssueInputs(definition) {
  const activities = Object.entries(definition.activities);
  const slots = new Map();
  for (const [name, activity] of activities) {
    const read = new Set(definition.sharedContext.activities[name]?.read ?? []);
    const inputs = new Map();
    for (const [field, kind] of Object.entries(activity.input)) {
      if (kind === 'ref') inputs.set(field.replace(/\?$/, ''), {read, upstream: []});
    }
    slots.set(name, inputs);
  }

  const pending = new Set();
  for (const [name, activity] of activities) {
    const inputs = slots.get(name);
    for (const {settle} of activity.routes) {
      if (!settle?.from.startsWith('in.')) continue;
      const slot = inputs.get(settle.from.slice(3));
      (slot.allowed ??= new Set()).add(settle.entry);
      pending.add(slot);
    }

    // Conditional exits do not impose their successor's input rule on earlier work.
    // A sole wait freezes the same input until its resume edge installs the successor.
    if (activity.routes.length !== 1) continue;
    const exit = activity.routes[0].default;
    const edge = exit.wait ? definition.waits[exit.wait].resume : exit;
    if (!edge.next) continue;
    const target = slots.get(edge.next);
    for (const [field, expression] of Object.entries(edge.with ?? {})) {
      const destination = target.get(field);
      if (!destination || typeof expression !== 'string' || !expression.startsWith('in.')) continue;
      const source = inputs.get(expression.slice(3));
      if (source) destination.upstream.push(source);
    }
  }

  while (pending.size) {
    const slot = pending.values().next().value;
    pending.delete(slot);
    const allowed = new Set([...slot.allowed].filter(entry => slot.read.has(entry)));
    for (const source of slot.upstream) {
      if (source.allowed && [...source.allowed].every(entry => allowed.has(entry))) continue;
      source.allowed = source.allowed ? new Set([...source.allowed].filter(entry => allowed.has(entry))) : allowed;
      pending.add(source);
    }
  }

  return new Map([...slots].map(([name, inputs]) => [name,
    new Map([...inputs].map(([field, slot]) => [field, slot.allowed]))]));
}

export class ReplayContext {
  constructor(rules, initialInput) {
    this.rules = rules;
    this.initialInput = initialInput;
    this.scopes = new Set(['[]']);
    this.items = new Map();
    this.byKey = new Map();

    for (const [entry, declaration] of Object.entries(rules.entries)) {
      if (declaration.initial) {
        const {from, key} = declaration.initial;
        this.append(entry, key, '[]', initialInput[from.slice(6)], [], {from});
      }
    }
  }

  scopeChain(rule, input) {
    const chain = [];
    for (let name = rule; name !== root; name = this.rules.scopes[name].parent) {
      const {subject} = this.rules.scopes[name];
      const split = subject.indexOf('.');
      const source = subject.startsWith('start.') ? this.initialInput : input;
      const value = source[subject.slice(split + 1)];
      requireThat(nonblank(value), 'invalid scope subject at dispatch');
      chain.unshift([name, value]);
    }
    return chain.map(([name], i) => ({name, id: JSON.stringify(chain.slice(0, i + 1))}));
  }

  bind(activity, input, actor) {
    const grant = own(this.rules.activities, activity) ? this.rules.activities[activity] : {};
    const chains = new Map(), joined = new Set(['[]']);
    for (const entry of grant.read ?? []) {
      const chain = this.scopeChain(this.rules.entries[entry].scope, input);
      chains.set(entry, chain);
      const id = chain.at(-1)?.id ?? '[]';
      if (this.scopes.has(id)) joined.add(id);
    }
    return {actor, grant, chains, joined, registered: new Set()};
  }

  append(entry, key, scope, value, basis, source) {
    const {kind} = this.rules.entries[entry];
    const identity = JSON.stringify([scope, entry, key]);
    let item = kind === 'evidence' ? undefined : this.byKey.get(identity);
    if (!item) {
      const id = 'C' + (this.items.size + 1);
      item = {id, scope, entry, key, kind, history: []};
      this.items.set(id, item);
      if (kind !== 'evidence') this.byKey.set(identity, item);
    }
    const ref = {id: item.id, version: item.history.length + 1};
    item.history.push({ref, value, basis, source, originVersion: ref.version, ...(kind === 'issue' && {state: 'open'})});
    return ref;
  }

  canRead(binding, ref) {
    if (!isEntryRef(ref)) return false;
    const item = this.items.get(ref.id);
    return Boolean(item?.history[ref.version - 1] && binding?.joined.has(item.scope) &&
      binding.grant.read?.includes(item.entry));
  }

  canUse(binding, ref) {
    // A reference-valued entry can only point to an already registered, immutable revision.
    while (this.canRead(binding, ref)) {
      const item = this.items.get(ref.id);
      if (this.rules.entries[item.entry].valueType !== 'ref') return true;
      ref = item.history[ref.version - 1].value;
    }
    return false;
  }

  matchesIssue(ref, entries) {
    const item = this.items.get(ref.id);
    return item?.kind === 'issue' && entries.has(item.entry);
  }

  issueInputs(definition, activity) {
    this.requiredIssueInputs ??= requiredIssueInputs(definition);
    return this.requiredIssueInputs.get(activity);
  }

  canRegister(binding, entry) {
    if (!binding.grant.register?.includes(entry)) return false;
    const chain = binding.chains.get(entry);
    const scope = chain.at(-1)?.id ?? '[]';
    if (binding.joined.has(scope)) return true;
    return chain.filter(part => !this.scopes.has(part.id)).every(part => binding.grant.open?.includes(part.name)) &&
      !this.scopes.has(scope);
  }

  register(work, request, actor) {
    const {entry, key, value, expectedVersion, basis = []} = request;
    const binding = work.binding;
    if (!this.canRegister(binding, entry)) return 'FORBIDDEN';
    const rule = this.rules.entries[entry];
    if (!nonblank(key) || !Array.isArray(basis) || expectedVersion !== undefined &&
        (!Number.isSafeInteger(expectedVersion) || expectedVersion < 1 || rule.kind !== 'value')) return 'rejected';
    if (rule.valueType === 'text' && !nonblank(value) || rule.valueType === 'bool' && typeof value !== 'boolean' ||
        rule.valueType === 'ref' && !isEntryRef(value) || !basis.every(isEntryRef)) return 'rejected';
    if (!basis.every(ref => this.canUse(binding, ref)) || rule.valueType === 'ref' && !this.canUse(binding, value)) return 'NOT_VISIBLE';
    const chain = binding.chains.get(entry), scope = chain.at(-1)?.id ?? '[]';
    const item = this.byKey.get(JSON.stringify([scope, entry, key]));
    if (rule.kind === 'value' && expectedVersion !== item?.history.length) return 'VERSION_CONFLICT';
    if (rule.kind === 'issue' && item?.history.at(-1).state === 'closed') return 'CLOSED_ISSUE';
    for (const part of chain) {
      this.scopes.add(part.id);
      binding.joined.add(part.id);
    }
    const ref = this.append(entry, key, scope, value, basis, {actor, activity: work.activity, round: work.round});
    binding.registered.add(ref.id);
    return ref;
  }

  snapshot(binding, ref) {
    const item = this.items.get(ref.id);
    const {entry, key, kind} = item;
    const {value, state, basis, source, originVersion, result} = item.history[ref.version - 1];
    const visible = {entry, key, kind, ref};
    if (source.from) {
      visible.source = {instanceId: 'I1', startInput: source.from.slice(6)};
    } else if (source.actor === binding.actor || binding.pins.has(JSON.stringify([ref.id, originVersion]))) {
      visible.source = {instanceId: 'I1', workId: source.activity + ':' + source.round, round: source.round};
    }
    if (binding.results.has(result)) {
      visible.settledBy = {instanceId: 'I1', resultId: result};
    }
    if (this.rules.entries[entry].valueType !== 'ref' || this.canRead(binding, value)) visible.value = value;
    if (state) visible.state = state;
    const readableBasis = basis.filter(r => this.canRead(binding, r));
    if (readableBasis.length) visible.basis = readableBasis;
    return visible;
  }

  projection(binding, material, terminal = false) {
    const {refs, results} = material;
    const sourceBinding = {...binding, results, pins: new Set(refs.map(ref => JSON.stringify([ref.id, ref.version])))};
    const items = [];
    const visited = new Set();
    const pending = [...refs];
    if (!terminal) {
      for (const item of this.items.values()) {
        const {ref} = item.history.at(-1);
        if (this.canRead(binding, ref)) pending.push(ref);
      }
    }
    const pinned = [];
    for (let i = 0; i < pending.length; i++) {
      const ref = pending[i];
      const identity = JSON.stringify([ref.id, ref.version]);
      if (visited.has(identity) || !this.canRead(binding, ref)) continue;
      visited.add(identity);
      const row = this.snapshot(sourceBinding, ref);
      (ref.version === this.items.get(ref.id).history.length ? items : pinned).push(row);
      if (isEntryRef(row.value)) pending.push(row.value);
      if (row.basis) pending.push(...row.basis);
    }
    const actions = terminal ? [] : (binding.grant.register ?? []).filter(entry => this.canRegister(binding, entry));
    const view = {items, actions};
    if (actions.length > 0) {
      view.actionInputs = Object.fromEntries(actions.map(entry => {
        const {kind, valueType} = this.rules.entries[entry];
        return [entry, {kind, valueType}];
      }));
    }
    if (pinned.length > 0) view.pinned = pinned;
    return view;
  }

  settlement(binding, rule, candidate, assignedRefs) {
    if (!rule) return {};
    const [source, field] = rule.from.split('.');
    const anchor = candidate[source][field];
    const ref = rule.versionFrom ? candidate.out[rule.versionFrom.slice(4)] : anchor;
    if (!this.canUse(binding, anchor) || !this.canUse(binding, ref)) return {failure: 'NOT_VISIBLE'};
    const item = this.items.get(anchor.id);
    if (item.entry !== rule.entry) return {failure: 'rejected', fields: source === 'out' ? [field] : []};
    if (anchor.id !== ref.id) return {failure: 'rejected', fields: [rule.versionFrom.slice(4)]};
    const assigned = binding.registered.has(ref.id) || assignedRefs.some(value => value.id === ref.id);
    if (!assigned) return {failure: 'NOT_VISIBLE'};
    if (item.history.at(-1).state === 'closed') return {failure: 'CLOSED_ISSUE'};
    if (item.history.length !== ref.version) return {failure: 'VERSION_CONFLICT'};
    return {item};
  }

  checkIssueEvidence(work, entry, evidence, issue) {
    const evidenceItem = this.items.get(evidence.id);
    const issueItem = this.items.get(issue.id);
    if (evidenceItem.entry !== entry || issueItem.kind !== 'issue' || evidenceItem.scope !== issueItem.scope) return false;
    const {source, basis} = evidenceItem.history[evidence.version - 1];
    return source.actor === work.binding.actor && source.activity === work.activity && source.round === work.round &&
      basis.some(ref => ref.id === issue.id && ref.version === issue.version);
  }

  close(item, result) {
    const original = item.history.at(-1);
    item.history.push({...original, ref: {id: item.id, version: original.ref.version + 1}, state: 'closed', result});
  }
}
