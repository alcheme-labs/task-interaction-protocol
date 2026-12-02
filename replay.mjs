#!/usr/bin/env node
// Independent in-memory consumer of the portable rule / observe-state profile.
import { readFileSync } from 'node:fs';
import { isDeepStrictEqual as equal } from 'node:util';
import { inspectContext, isEntryRef, ReplayContext } from './replay-context.mjs';

const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = value => typeof value === 'string' && value.trim().length > 0;
const own = (value, key) => object(value) && Object.hasOwn(value, key);
const types = new Set(['text', 'bool', 'resultId', 'factId']);

function requireThat(condition, message) {
  if (!condition) throw new Error(message);
}

function inspectFields(schema, contextRefs = false) {
  requireThat(object(schema), 'field schema must be an object');
  const names = new Set();
  for (const [declaration, type] of Object.entries(schema)) {
    const name = declaration.replace(/\?$/, '');
    requireThat(text(name) && !names.has(name) && (types.has(type) || contextRefs && type === 'ref'), 'invalid field ' + declaration);
    names.add(name);
  }
}

function inspectWhen(test) {
  requireThat(Array.isArray(test) && test.length === 3 && text(test[0]) && test[1] === 'eq',
    'expected [field, eq, value]');
}

function inspectDefinition(d) {
  requireThat(['1.0', '1.1'].includes(d.protocolVersion) && text(d.taskId) && text(d.goal), 'invalid definition header');
  const contextRefs = d.protocolVersion === '1.1' && own(d, 'sharedContext');
  requireThat(!own(d, 'dispatchBudget'), 'dispatchBudget requires a host with enforceable dispatch reservations');
  if (own(d, 'sharedContext')) inspectContext(d);
  for (const list of [d.roles, d.sources ?? []]) {
    requireThat(Array.isArray(list) && list.every(text) && list.length === new Set(list).size,
      'invalid role or source list');
  }
  if (own(d, 'distinctRoles')) {
    requireThat(Array.isArray(d.distinctRoles), 'INVALID_DEFINITION: distinctRoles must be a list');
    const seenPairs = new Set();
    for (const pair of d.distinctRoles) {
      requireThat(Array.isArray(pair) && pair.length === 2 && pair[0] !== pair[1] &&
        pair.every(role => d.roles.includes(role)), 'INVALID_DEFINITION: expected two distinct declared roles');
      const key = JSON.stringify([...pair].sort());
      requireThat(!seenPairs.has(key), 'INVALID_DEFINITION: duplicate distinctRoles pair');
      seenPairs.add(key);
    }
  }
  requireThat(object(d.activities) && own(d.activities, d.start?.activity), 'invalid entry activity');
  requireThat(!Object.keys(d.after ?? {}).length, 'after hooks require another profile');
  inspectFields(d.start.input);
  const waits = d.waits ?? {};
  function inspectExit(exit, resuming = false) {
    const options = ['next', 'return', 'wait', 'end'].filter(key => own(exit, key));
    requireThat(options.length === 1, 'an exit must specify one operation');
    const [kind] = options;
    if (resuming) requireThat(kind === 'next' || kind === 'end', 'invalid wait continuation');
    if (kind === 'next' || kind === 'return') {
      requireThat(own(d.activities, exit[kind]), 'unknown target ' + exit[kind]);
    }
    if (kind === 'return') {
      requireThat(text(exit.base) && exit.base.startsWith('in.') && text(exit.reason) &&
        Array.isArray(exit.edit) && exit.edit.every(text), 'invalid rework declaration');
      const output = d.activities[exit.return].output;
      const shapes = own(output, 'variants') ? Object.values(output.variants) : [output];
      for (const field of exit.edit) {
        requireThat(shapes.some(shape => own(shape, field) || own(shape, field + '?')) ||
          (own(output, 'variants') && field === 'kind'), 'unknown edit field ' + field);
      }
    }
    if (kind === 'wait') requireThat(own(waits, exit.wait), 'unknown wait ' + exit.wait);
    if (kind === 'end') requireThat(text(exit.end), 'expected final result binding');
  }
  for (const [name, a] of Object.entries(d.activities)) {
    requireThat(text(a.goal) && d.roles.includes(a.assignee) && a.execution?.kind === 'rule' &&
      !own(a.execution, 'executeWith') && (!own(a.execution, 'instructions') || text(a.execution.instructions)),
      'unsupported or invalid activity ' + name);
    requireThat((a.checks ?? []).length === 0 && (a.resourceUses ?? []).length === 0,
      'method checks and resource registration require another profile');
    inspectFields(a.input, contextRefs);
    if (own(a.output, 'variants')) {
      requireThat(object(a.output.variants) && Object.keys(a.output.variants).length, 'empty output variants');
      Object.values(a.output.variants).forEach(fields => inspectFields(fields, contextRefs));
    } else {
      inspectFields(a.output, contextRefs);
    }
    requireThat(Array.isArray(a.routes) && a.routes.length, 'missing routes for ' + name);
    a.routes.forEach((route, i) => {
      if (i === a.routes.length - 1) {
        requireThat(own(route, 'default') && !own(route, 'when'), 'missing final default for ' + name);
        inspectExit(route.default);
      } else {
        requireThat(!own(route, 'default'), 'a default route must be last');
        inspectWhen(route.when);
        inspectExit(route.exit);
      }
    });
  }
  for (const [name, w] of Object.entries(waits)) {
    requireThat(w.mode === 'observe' && w.semantics === 'state' && d.sources?.includes(w.source) &&
      text(w.subject) && !own(w, 'method') && !(w.resourceUses ?? []).length, 'unsupported or invalid wait ' + name);
    inspectFields(w.fact);
    inspectWhen(w.when);
    inspectExit(w.resume, true);
  }
}

function recordLiteral(value) {
  return object(value) && own(value, 'const') && Object.keys(value).length === 1;
}

function valueOf(expression, context) {
  if (recordLiteral(expression)) return expression.const;
  if (typeof expression === 'boolean') return expression;
  requireThat(text(expression), 'invalid binding expression');
  let value = context;
  for (const step of expression.split('.')) {
    if (!own(value, step)) return undefined;
    value = value[step];
  }
  return value;
}

function mappedInputs(withMap, context) {
  return Object.fromEntries(Object.entries(withMap ?? {}).map(([key, expr]) =>
    [key, valueOf(expr, context)]).filter(([, value]) => value !== undefined));
}

function matches(test, context) {
  const value = valueOf(test[0], context);
  return value !== undefined && equal(value, recordLiteral(test[2]) ? test[2].const : test[2]);
}

function validFields(schema, values, instance) {
  if (!object(values)) return false;
  const declared = new Set();
  for (const [declaration, type] of Object.entries(schema)) {
    const optional = declaration.endsWith('?');
    const key = optional ? declaration.slice(0, -1) : declaration;
    declared.add(key);
    if (!own(values, key)) {
      if (!optional) return false;
      continue;
    }
    const value = values[key];
    if (type === 'text' && !text(value)) return false;
    if (type === 'bool' && typeof value !== 'boolean') return false;
    if (type === 'resultId' && !instance.results.has(value)) return false;
    if (type === 'factId' && !instance.facts.has(value)) return false;
    if (type === 'ref' && !isEntryRef(value)) return false;
  }
  return Object.keys(values).every(key => declared.has(key));
}

function validOutput(schema, values, instance) {
  if (!own(schema, 'variants')) return validFields(schema, values, instance);
  if (!object(values) || !own(values, 'kind') || !own(schema.variants, values.kind)) return false;
  const { kind, ...fields } = values;
  return typeof kind === 'string' && validFields(schema.variants[kind], fields, instance);
}

class Instance {
  constructor(definition, start) {
    this.definition = definition;
    this.start = start;
    this.results = new Map();
    this.facts = new Map();
    this.rounds = new Map();
    this.waits = [];
    this.submitReceipts = new Map();
    this.registerReceipts = new Map();
    this.viewSeq = 1;
    this.final = null;
    for (const [declared, actual] of [
      [definition.roles, start.bindings], [definition.sources ?? [], start.sources ?? {}],
    ]) {
      requireThat(object(actual) && equal(Object.keys(actual).sort(), [...declared].sort()) &&
        Object.values(actual).every(text), 'invalid role or source bindings');
    }
    for (const [left, right] of definition.distinctRoles ?? []) {
      requireThat(start.bindings[left] !== start.bindings[right],
        'INVALID_BINDINGS: ' + left + ' and ' + right + ' require different actors');
    }
    requireThat(validFields(definition.start.input, start.input, this), 'invalid start input');
    if (definition.sharedContext) this.context = new ReplayContext(definition.sharedContext, start.input);
    this.open(definition.start.activity, mappedInputs(definition.start.with, {start: start.input}));
  }

  open(activity, input, rework) {
    requireThat(validFields(this.definition.activities[activity].input, input, this),
      'invalid mapped input for ' + activity);
    const round = (this.rounds.get(activity) ?? 0) + 1;
    this.rounds.set(activity, round);
    this.position = {kind: 'open', activity, round, input, rework};
    if (this.context) this.position.binding = this.bindingFor(activity, input);
  }

  bindingFor(activity, input) {
    const spec = this.definition.activities[activity];
    return this.context.bind(activity, input, this.start.bindings[spec.assignee], spec.input);
  }

  canUse(binding, type, value, pending, seen = new Set()) {
    if (type === 'ref') return this.context.canUse(binding, value);
    if (type !== 'resultId' && type !== 'factId') return true;
    const id = type + '/' + value;
    if (seen.has(id)) return true;
    seen.add(id);
    let row;
    if (pending?.type === type && pending.id === value) row = pending;
    else if (type === 'resultId') {
      const result = this.results.get(value);
      if (result) row = {fields: this.definition.activities[result.activity].output, values: result.output};
    } else row = this.facts.get(value);
    if (!row) return false;
    const fields = row.fields.variants?.[row.values.kind] ?? row.fields;
    return Object.entries(row.values).every(([field, v]) =>
      this.canUse(binding, fields[field] ?? fields[field + '?'], v, pending, seen));
  }

  prepareHandoff(exit, context, pending) {
    const target = exit.next ?? exit.return;
    if (!this.context || !target) return {};
    const base = exit.return ? this.results.get(valueOf(exit.base, context)) : null;
    const input = exit.return ? {...base.input} : mappedInputs(exit.with, context);
    const binding = this.bindingFor(target, input);
    if (exit.return && !this.canUse(binding, 'resultId', valueOf(exit.base, context), pending)) {
      return {failure: 'invalidated'};
    }
    let failure;
    for (const [declared, type] of Object.entries(this.definition.activities[target].input)) {
      const optional = declared.endsWith('?'), field = optional ? declared.slice(0, -1) : declared;
      if (own(input, field) && this.canUse(binding, type, input[field], pending)) continue;
      if (optional) {
        delete input[field];
        continue;
      }
      const source = exit.with?.[field];
      const candidate = pending?.type === 'resultId' && typeof source === 'string' &&
        (source.startsWith('out.') || source === 'result');
      if (candidate) return {failure: 'rejected'};
      failure = 'invalidated';
    }
    return {input, failure};
  }

  install(exit, context, prepared = {}) {
    if (own(exit, 'next')) {
      this.open(exit.next, prepared.input ?? mappedInputs(exit.with, context));
    } else if (own(exit, 'return')) {
      const base = this.results.get(valueOf(exit.base, context));
      const reason = valueOf(exit.reason, context);
      requireThat(base && base.activity === exit.return && text(reason), 'invalid result or reason for rework');
      this.open(exit.return, prepared.input ?? base.input, {base, edit: new Set(exit.edit), reason});
    } else if (own(exit, 'wait')) {
      const name = exit.wait;
      const spec = this.definition.waits[name];
      const subject = valueOf(spec.subject, context);
      requireThat(subject !== undefined, 'missing wait subject');
      const wait = {kind: 'wait', name, round: this.waits.filter(w => w.name === name).length + 1,
        source: this.start.sources[spec.source], subject, context, spec, receipts: new Map(), closed: false};
      this.waits.push(wait);
      this.position = wait;
    } else {
      const finalId = valueOf(exit.end, context);
      const final = this.results.get(finalId);
      requireThat(final, 'end must select an accepted result in this instance');
      this.position = {kind: 'done', finalId, decisionId: context.result};
      this.final = final.output;
    }
  }

  state() {
    const p = this.position;
    if (p.kind === 'open') return 'OPEN:' + p.activity + ':' + p.round;
    if (p.kind === 'wait') return 'WAIT:' + p.name;
    return 'DONE';
  }

  register(event) {
    requireThat(this.context, 'registerContext requires a shared-context definition');
    const p = this.position, actor = event.actor;
    if (!Object.values(this.start.bindings).includes(actor)) return {outcome: 'NOT_VISIBLE'};
    const key = JSON.stringify([actor, event.key]);
    const prior = this.registerReceipts.get(key);
    const {entry, businessKey, value} = event;
    const activity = event.activity ?? prior?.request.activity ?? p.activity;
    const round = event.round ?? prior?.request.round ?? p.round;
    const expectedViewSeq = own(event, 'expectedViewSeq') ? event.expectedViewSeq : prior?.request.expectedViewSeq ?? this.viewSeq;
    const request = {activity, round, expectedViewSeq, entry, key: businessKey, value};
    for (const field of ['basis', 'expectedVersion']) if (own(event, field)) request[field] = event[field];
    if (prior) {
      if (!this.context.canRead(prior.binding, prior.receipt.ref)) return {outcome: 'NOT_VISIBLE'};
      return equal(request, prior.request) ? prior.receipt : {outcome: 'KEY_CONFLICT'};
    }
    if (p.kind !== 'open' || p.activity !== activity || p.round !== round) return {outcome: 'STALE_WORK'};
    if (actor !== this.start.bindings[this.definition.activities[activity].assignee]) return {outcome: 'FORBIDDEN'};
    if (expectedViewSeq !== this.viewSeq) return {outcome: 'STALE_VIEW'};
    const ref = this.context.register(p, request, actor);
    if (typeof ref === 'string') return {outcome: ref};
    const receipt = {outcome: 'registered', ref, requestId: event.key};
    this.registerReceipts.set(key, {request, receipt, binding: p.binding});
    return receipt;
  }

  visibleInput(work) {
    if (!this.context) return work.input;
    const fields = this.definition.activities[work.activity].input;
    return Object.fromEntries(Object.entries(work.input).filter(([field, value]) =>
      this.canUse(work.binding, fields[field] ?? fields[field + '?'], value)));
  }

  getWork(actor, requestId) {
    if (!Object.values(this.start.bindings).includes(actor)) return {outcome: 'NOT_VISIBLE'};
    const p = this.position;
    const receipt = this.registerReceipts.get(JSON.stringify([actor, requestId]));
    const lookup = receipt && this.context.canRead(receipt.binding, receipt.receipt.ref)
      ? {contextReceipt: receipt.receipt} : {};
    if (p.kind !== 'open' || actor !== this.start.bindings[this.definition.activities[p.activity].assignee]) {
      return {outcome: 'progress', ...lookup};
    }
    const input = this.visibleInput(p);
    const inputSchema = this.definition.activities[p.activity].input;
    return {outcome: 'work', input, inputSchema, ...lookup, ...(this.context && this.context.projection(p.binding, input))};
  }

  submit(event) {
    const p = this.position;
    if (this.definition.protocolVersion === '1.1') {
      const fields = ['op', 'actor', 'key', 'output', 'activity', 'round', 'expectedViewSeq'];
      if (this.context) fields.push('basis');
      fixtureFields(event, fields);
    }
    if (!Object.values(this.start.bindings).includes(event.actor)) return 'NOT_VISIBLE';
    const key = JSON.stringify([event.actor, event.key]);
    const receipt = this.submitReceipts.get(key);
    // Short event notation keeps the original work target when the request is replayed.
    const activity = event.activity ?? receipt?.request.activity ?? p.activity;
    const round = event.round ?? receipt?.request.round ?? p.round;
    const request = {activity, round, output: event.output};
    if (this.definition.protocolVersion === '1.1') {
      request.expectedViewSeq = own(event, 'expectedViewSeq') ? event.expectedViewSeq : receipt?.request.expectedViewSeq ?? this.viewSeq;
    }
    if (own(event, 'basis')) {
      requireThat(this.context, 'basis requires shared-context support');
      request.basis = event.basis;
    }
    if (receipt) return equal(receipt.request, request) ? receipt.outcome : 'KEY_CONFLICT';
    const spec = own(this.definition.activities, activity) && this.definition.activities[activity];
    const stale = p.kind !== 'open' || activity !== p.activity || round !== p.round;
    if (this.definition.protocolVersion === '1.1' && stale) return 'STALE_WORK';
    if (spec && this.start.bindings[spec.assignee] !== event.actor) return 'FORBIDDEN';
    if (stale) return 'STALE_WORK';
    if (own(request, 'expectedViewSeq') && request.expectedViewSeq !== this.viewSeq) return 'STALE_VIEW';

    const finish = outcome => {
      if (this.definition.protocolVersion === '1.1') {
        if (!['accepted', 'rejected', 'invalidated'].includes(outcome)) return outcome;
        if (outcome !== 'accepted') this.viewSeq++;
      }
      this.submitReceipts.set(key, {request, outcome});
      return outcome;
    };
    let output = event.output;
    if (p.rework && object(output)) {
      const previous = p.rework.base.output;
      const permitted = Object.entries(output).every(([field, v]) =>
        p.rework.edit.has(field) || (own(previous, field) && equal(previous[field], v)));
      output = permitted ? {...previous, ...output} : undefined;
    }
    let outcome = 'rejected';
    if (this.context && own(event, 'basis') && (!Array.isArray(event.basis) || !event.basis.every(isEntryRef))) {
      return finish('rejected');
    }
    const input = this.visibleInput(p);
    if (this.context && Object.keys(spec.input).some(field => !field.endsWith('?') && !own(input, field))) {
      return finish('NOT_VISIBLE');
    }
    if (validOutput(spec.output, output, this)) {
      const fields = spec.output.variants?.[output.kind] ?? spec.output;
      if (this.context && (!Object.entries(output).every(([key, value]) =>
        this.canUse(p.binding, fields[key] ?? fields[key + '?'], value)) ||
        !(event.basis ?? []).every(ref => this.context.canUse(p.binding, ref)))) return finish('NOT_VISIBLE');
      const result = (this.definition.protocolVersion === '1.1' ? 'R' : 'result/') + (this.results.size + 1);
      const context = {start: this.start.input, in: input, out: output, result};
      const routeIndex = spec.routes.findIndex(route => own(route, 'default') || matches(route.when, context));
      const route = spec.routes[routeIndex];
      const exit = route.exit ?? route.default;
      if (this.context && own(exit, 'next')) {
        const target = this.definition.activities[exit.next];
        for (const [field, expr] of Object.entries(exit.with ?? {})) {
          if (own(target.input, field) && typeof expr === 'string' && expr.startsWith('in.') &&
              !own(input, expr.slice(3)) && (own(p.input, expr.slice(3)) || own(spec.input, expr.slice(3) + '?'))) {
            return finish('NOT_VISIBLE');
          }
        }
      }
      const item = this.context?.settlement(p, routeIndex, output);
      if (typeof item === 'string') return finish(item);
      const prepared = this.prepareHandoff(exit, context, {id: result, type: 'resultId', fields: spec.output, values: output});
      if (prepared.failure) return finish(prepared.failure);
      this.results.set(result, {activity, round, input, output, ...(event.basis && {basis: event.basis})});
      this.install(exit, context, prepared);
      if (item) this.context.close(item, result, event.actor);
      this.viewSeq++;
      outcome = 'accepted';
    }
    return finish(outcome);
  }

  signal(event) {
    if (this.definition.protocolVersion === '1.1') {
      fixtureFields(event, ['op', 'source', 'key', 'subject', 'version', 'fact', 'wait', 'round']);
    }
    const w = this.waits.findLast(w => (!own(event, 'wait') || w.name === event.wait) &&
      (!own(event, 'round') || w.round === event.round));
    if (!w || w.source !== event.source) return 'NOT_VISIBLE';
    const request = {subject: event.subject, version: event.version, fact: event.fact};
    const seen = w.receipts.get(event.key);
    if (seen) return equal(request, seen.request) ? seen.outcome : 'KEY_CONFLICT';
    if (!equal(event.subject, w.subject)) return 'NOT_VISIBLE';
    if (!Number.isSafeInteger(event.version) || (this.definition.protocolVersion === '1.1' && event.version < 0) ||
        !validFields(w.spec.fact, event.fact, this)) return 'INVALID_FACT';

    let outcome;
    if (w.closed) {
      outcome = 'already_resumed';
    } else if (w.latest && event.version < w.latest.version) {
      outcome = 'not_matched(stale)';
    } else if (w.latest && event.version === w.latest.version && !equal(event.fact, w.latest.fact)) {
      outcome = 'SOURCE_CONFLICT';
    } else {
      requireThat(this.position === w, 'only the current wait may advance');
      w.latest = {version: event.version, fact: event.fact};
      const factId = (this.definition.protocolVersion === '1.1' ? 'F' : 'fact/') + (this.facts.size + 1);
      this.facts.set(factId, {fields: w.spec.fact, values: event.fact});
      const context = {...w.context, fact: event.fact, factId};
      if (matches(w.spec.when, context)) {
        const prepared = this.prepareHandoff(w.spec.resume, context);
        if (prepared.failure) outcome = 'not_matched(invalidated)';
        else {
          this.install(w.spec.resume, context, prepared);
          w.closed = true;
          this.viewSeq++;
          outcome = 'resumed';
        }
      } else {
        outcome = 'not_matched(condition)';
      }
    }
    w.receipts.set(event.key, {request, outcome});
    return outcome;
  }
}

function fixtureFields(value, fields) {
  requireThat(object(value) && Object.keys(value).every(field => fields.includes(field)),
    'unsupported fixture field in ' + JSON.stringify(value));
}

function expandRefs(value, aliases) {
  if (Array.isArray(value)) return value.map(item => expandRefs(item, aliases));
  if (!object(value)) return value;
  if (own(value, '$context')) {
    fixtureFields(value, ['$context', 'version']);
    requireThat(aliases.has(value.$context), 'unknown fixture context alias ' + value.$context);
    const ref = aliases.get(value.$context);
    return own(value, 'version') ? {...ref, version: value.version} : ref;
  }
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, expandRefs(item, aliases)]));
}

// Each expected subset identifies one distinct row, including when two reports share a business key.
function matchRows(expected, actual) {
  if (!Array.isArray(expected) || expected.length !== actual.length) return false;
  const matches = (row, key, value) => value === null && (key === 'source' || key === 'settledBy')
    ? !own(row, key) : own(row, key) && equal(value, row[key]);
  const assigned = new Map();
  function assign(index, tried) {
    return actual.some((row, i) => {
      if (tried.has(i) || !Object.entries(expected[index]).every(([k, v]) => matches(row, k, v))) return false;
      tried.add(i);
      if (assigned.has(i) && !assign(assigned.get(i), tried)) return false;
      assigned.set(i, index);
      return true;
    });
  }
  return expected.every((pattern, i) => object(pattern) && assign(i, new Set()));
}

function checkWork(expected, view, label) {
  fixtureFields(expected, ['input', 'inputSchema', 'items', 'pinned', 'actions', 'contextReceipt']);
  for (const [key, value] of Object.entries(expected)) {
    let matches;
    if (key === 'input' || key === 'inputSchema') matches = equal(value, view[key] ?? {});
    else if (key === 'contextReceipt') matches = equal(value, view.contextReceipt ?? null);
    else if (key === 'actions') matches = Array.isArray(value) && equal([...value].sort(), [...(view.actions ?? [])].sort());
    else matches = matchRows(value, view[key] ?? []);
    requireThat(matches, label + ': getWork ' + key + ' differs: expected ' +
      JSON.stringify(value) + ', observed ' + JSON.stringify(view[key]));
  }
}

function replay(definition, {name, start, events}) {
  const instance = new Instance(definition, start);
  const states = [instance.state()];
  const outcomes = [];
  const aliases = new Map();
  for (const raw of events) {
    const event = instance.context ? expandRefs(raw, aliases) : raw;
    requireThat(text(event.key), 'missing request key');
    if (definition.protocolVersion === '1.1' && own(event, 'round')) {
      requireThat(Number.isSafeInteger(event.round) && event.round > 0, 'round must be a positive integer');
    }
    if (event.op === 'submit') outcomes.push(instance.submit(event));
    else if (event.op === 'signal') outcomes.push(instance.signal(event));
    else if (event.op === 'registerContext' && instance.context) {
      fixtureFields(event, ['op', 'key', 'actor', 'activity', 'round', 'expectedViewSeq',
        'entry', 'businessKey', 'value', 'basis', 'expectedVersion', 'as']);
      const {outcome, ref} = instance.register(event);
      if (ref && own(event, 'as')) {
        requireThat(text(event.as) && (!aliases.has(event.as) || equal(aliases.get(event.as), ref)),
          'fixture alias must identify one exact context revision');
        aliases.set(event.as, ref);
      }
      outcomes.push(outcome);
    } else if (event.op === 'getWork' && definition.protocolVersion === '1.1') {
      fixtureFields(event, ['op', 'actor', 'key', 'requestId', 'expectWork']);
      if (own(event, 'requestId')) requireThat(text(event.requestId), 'receipt lookup requires a nonempty requestId');
      const view = instance.getWork(event.actor, event.requestId);
      checkWork(event.expectWork ?? {}, view, name + '/' + event.key);
      outcomes.push(view.outcome);
    } else throw new Error('unknown event ' + event.op);
    states.push(instance.state());
  }
  return {name, states, outcomes, final: instance.final};
}

try {
  const [definitionPath, vectorsPath, ...extra] = process.argv.slice(2);
  requireThat(definitionPath && vectorsPath && !extra.length, 'usage: replay.mjs DEFINITION VECTORS');
  const definition = JSON.parse(readFileSync(definitionPath, 'utf8'));
  const vectors = JSON.parse(readFileSync(vectorsPath, 'utf8'));
  inspectDefinition(definition);
  requireThat(Array.isArray(vectors.cases), 'vectors must provide cases');
  const actual = vectors.cases.map(c => replay(definition, c));
  process.stdout.write(JSON.stringify(actual, null, 2) + '\n');
  for (const [i, c] of vectors.cases.entries()) {
    for (const [expectedField, actualField] of [['expect', 'states'], ['outcomes', 'outcomes'], ['final', 'final']]) {
      if (own(c, expectedField) && !equal(c[expectedField], actual[i][actualField])) {
        console.error(c.name + ': ' + actualField + ' differ from expectations');
        process.exitCode = 1;
      }
    }
  }
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
