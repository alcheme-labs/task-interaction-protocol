#!/usr/bin/env node
// Independent in-memory consumer of the portable rule / observe-state profile.
import { readFileSync } from 'node:fs';
import { isDeepStrictEqual as equal } from 'node:util';
import { inspectContext, isEntryRef, ReplayContext } from './replay-context.mjs';

const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = value => typeof value === 'string' && value.trim().length > 0;
const own = (value, key) => object(value) && Object.hasOwn(value, key);
const types = new Set(['text', 'bool', 'resultId', 'factId']);
const issueEvidenceMethod = 'checkIssueEvidence@1';
const outputBinding = /^out\.[A-Za-z_\u3400-\u9fff][A-Za-z0-9_\u3400-\u9fff-]*$/;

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

function inspectEvidenceChecks(definition, name, activity, outputs) {
  const checks = own(activity, 'checks') ? activity.checks : [];
  requireThat(Array.isArray(checks), 'invalid activity checks');
  if (!checks.length) return;
  requireThat(definition.protocolVersion === '1.1' && definition.sharedContext,
    'issue evidence checks require protocol 1.1 sharedContext');
  const {entries, activities} = definition.sharedContext;
  const grant = activities[name];
  const ids = new Set();
  for (const check of checks) {
    requireThat(object(check) && text(check.id) && !ids.has(check.id) &&
      check.method === issueEvidenceMethod && check.mode === 'sync' &&
      (!own(check, 'criterion') || text(check.criterion)) &&
      Object.keys(check).every(key => ['id', 'method', 'mode', 'with', 'criterion'].includes(key)),
      'unsupported or invalid issue evidence check');
    ids.add(check.id);
    const args = check.with;
    requireThat(object(args) && Object.keys(args).length === 3 &&
      typeof args.evidence === 'string' && outputBinding.test(args.evidence) &&
      typeof args.issue === 'string' && outputBinding.test(args.issue) && args.evidence !== args.issue &&
      recordLiteral(args.entry) && typeof args.entry.const === 'string', 'invalid issue evidence check bindings');
    const entry = args.entry.const;
    requireThat(own(entries, entry) && entries[entry].kind === 'evidence' &&
      grant?.read?.includes(entry) && grant?.register?.includes(entry), 'issue evidence check requires a registered evidence entry');
    requireThat(outputs.every(output => output[args.evidence.slice(4)] === 'ref' && output[args.issue.slice(4)] === 'ref'),
      'issue evidence check requires distinct mandatory output refs');
    requireThat(activity.routes.every(({settle}) => !settle || (settle.versionFrom ?? settle.from) === args.issue),
      'issue evidence check must use the same issue version as settlement');
    requireThat(activity.routes.every(({settle}) => !settle || entries[settle.entry].scope === entries[entry].scope),
      'issue evidence and settlement must use the same scope');
  }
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
    requireThat((a.resourceUses ?? []).length === 0, 'resource registration requires another profile');
    inspectFields(a.input, contextRefs);
    if (own(a.output, 'variants')) {
      requireThat(object(a.output.variants) && Object.keys(a.output.variants).length, 'empty output variants');
    }
    const outputs = own(a.output, 'variants') ? Object.values(a.output.variants) : [a.output];
    outputs.forEach(fields => inspectFields(fields, contextRefs));
    requireThat(Array.isArray(a.routes) && a.routes.length, 'missing routes for ' + name);
    a.routes.forEach((route, i) => {
      requireThat(!own(route, 'settle') || contextRefs, 'settlement requires sharedContext in protocol 1.1');
      if (i === a.routes.length - 1) {
        requireThat(own(route, 'default') && !own(route, 'when'), 'missing final default for ' + name);
        inspectExit(route.default);
      } else {
        requireThat(!own(route, 'default'), 'a default route must be last');
        inspectWhen(route.when);
        inspectExit(route.exit);
      }
    });
    inspectEvidenceChecks(d, name, a, outputs);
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

function fieldType(schema, field) {
  if (own(schema, field)) return schema[field];
  const optional = field + '?';
  return own(schema, optional) ? schema[optional] : undefined;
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

function workChecks(activity) {
  const anchor = activity.routes[0].settle?.from;
  const fixedIssue = anchor?.startsWith('in.') && activity.routes.every(({settle}) => settle?.from === anchor);
  return activity.checks.map(({id, method, criterion, with: {evidence, issue, entry}}) => {
    let instruction = `${evidence} must reference ${entry.const} registered this round with ${issue} in its basis. ` +
      `Include ${evidence} in the submission basis.`;
    if (fixedIssue) instruction += ` ${issue} must identify the same issue as ${anchor}.`;
    return {id, method, criterion: criterion ? `${criterion} ${instruction}` : instruction};
  });
}

function emptyMaterials() {
  return {refs: [], results: new Map(), facts: new Map()};
}

function addMaterials(target, source) {
  for (const ref of source.refs) target.refs.push(ref);
  for (const kind of ['results', 'facts']) {
    for (const [id, value] of source[kind]) target[kind].set(id, value);
  }
}

function materialView({results, facts}) {
  if (!results.size && !facts.size) return {};
  return {materials: {results: Object.fromEntries(results), facts: Object.fromEntries(facts), resources: []}};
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
    return this.context.bind(activity, input, this.start.bindings[spec.assignee]);
  }

  material(binding, type, value, pending) {
    const found = emptyMaterials();
    const stack = [[type, value]];
    while (stack.length) {
      const [kind, current] = stack.pop();
      if (kind === 'ref') {
        if (!this.context.canUse(binding, current)) return null;
        found.refs.push(current);
        continue;
      }
      if (kind !== 'resultId' && kind !== 'factId') continue;
      const rows = kind === 'resultId' ? found.results : found.facts;
      if (rows.has(current)) continue;
      let row;
      if (pending?.type === kind && pending.id === current) {
        row = pending;
      } else if (kind === 'resultId') {
        const result = this.results.get(current);
        if (result) row = {fields: this.definition.activities[result.activity].output, values: result.output};
      } else {
        row = this.facts.get(current);
      }
      if (!row) return null;
      rows.set(current, row.values);
      const fields = row.fields.variants?.[row.values.kind] ?? row.fields;
      for (const [field, child] of Object.entries(row.values)) {
        stack.push([fieldType(fields, field), child]);
      }
    }
    return found;
  }

  terminalMaterials(binding, resultIds) {
    const material = emptyMaterials();
    for (const id of new Set(resultIds)) {
      const result = this.results.get(id);
      if (!result) continue;
      const declaration = this.definition.activities[result.activity].output;
      const fields = declaration.variants?.[result.output.kind] ?? declaration;
      const visible = Object.entries(result.output).filter(([field, value]) => {
        const selected = this.material(binding, fieldType(fields, field), value);
        if (!selected) return false;
        addMaterials(material, selected);
        return true;
      });
      material.results.set(id, Object.fromEntries(visible));
    }
    return material;
  }

  prepareHandoff(exit, context, pending) {
    const target = exit.next ?? exit.return;
    if (!this.context || !target) return {};
    const baseId = exit.return ? valueOf(exit.base, context) : null;
    const base = exit.return ? this.results.get(baseId) : null;
    if (exit.return && (!base || base.activity !== target || !text(valueOf(exit.reason, context)))) {
      const source = !base || base.activity !== target ? exit.base : exit.reason;
      const candidate = pending?.type === 'resultId' && (source === 'result' || source.startsWith('out.'));
      if (!candidate) return {failure: 'invalidated'};
      return {failure: 'rejected', fields: source.startsWith('out.') ? [source.slice(4)] : []};
    }
    const input = exit.return ? {...base.input} : mappedInputs(exit.with, context);
    const binding = this.bindingFor(target, input);
    if (exit.return && !this.material(binding, 'resultId', baseId, pending)) {
      return {failure: 'invalidated'};
    }
    const activity = this.definition.activities[target];
    const issueInputs = this.context.issueInputs(this.definition, target);
    let rejected = false;
    const fields = [];
    for (const [declared, type] of Object.entries(activity.input)) {
      const optional = declared.endsWith('?'), field = optional ? declared.slice(0, -1) : declared;
      const issueEntries = issueInputs.get(field);
      if (own(input, field) && this.material(binding, type, input[field], pending) &&
          (!issueEntries || this.context.matchesIssue(input[field], issueEntries))) continue;
      if (optional) {
        delete input[field];
        continue;
      }
      const source = exit.with?.[field];
      const candidate = pending?.type === 'resultId' && typeof source === 'string' &&
        (source.startsWith('out.') || source === 'result');
      if (!candidate) return {failure: 'invalidated'};
      rejected = true;
      if (source === 'result') {
        const schema = pending.fields.variants?.[pending.values.kind] ?? pending.fields;
        for (const [name, value] of Object.entries(pending.values)) {
          if (!this.material(binding, fieldType(schema, name), value, pending)) fields.push(name);
        }
      } else {
        fields.push(source.slice(4));
      }
    }
    return rejected ? {failure: 'rejected', fields} : {input};
  }

  install(exit, context, prepared = {}) {
    if (own(exit, 'next')) {
      this.open(exit.next, prepared.input ?? mappedInputs(exit.with, context));
    } else if (own(exit, 'return')) {
      const base = valueOf(exit.base, context);
      const original = this.results.get(base);
      const reason = valueOf(exit.reason, context);
      requireThat(original && original.activity === exit.return && text(reason), 'invalid result or reason for rework');
      this.open(exit.return, prepared.input ?? original.input, {base, edit: new Set(exit.edit), reason});
    } else if (own(exit, 'wait')) {
      const name = exit.wait;
      const spec = this.definition.waits[name];
      const subject = valueOf(spec.subject, context);
      requireThat(subject !== undefined, 'missing wait subject');
      const wait = {kind: 'wait', name, round: this.waits.filter(w => w.name === name).length + 1,
        source: this.start.sources[spec.source], subject, context, spec, receipts: new Map(), closed: false};
      if (this.context) wait.binding = this.position.binding;
      this.waits.push(wait);
      this.position = wait;
    } else {
      const finalId = valueOf(exit.end, context);
      const final = this.results.get(finalId);
      requireThat(final, 'end must select an accepted result in this instance');
      const binding = this.position.binding;
      this.position = {kind: 'done', finalId, decisionId: context.result, binding};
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

  readInput(work) {
    if (this.definition.protocolVersion === '1.0') return {input: work.input};
    const fields = this.definition.activities[work.activity].input;
    const material = emptyMaterials();
    const visible = Object.entries(work.input).filter(([field, value]) => {
      const selected = this.material(work.binding, fieldType(fields, field), value);
      if (!selected) return false;
      addMaterials(material, selected);
      return true;
    });
    return {input: Object.fromEntries(visible), material};
  }

  getWork(actor, requestId) {
    if (!Object.values(this.start.bindings).includes(actor)) return {outcome: 'NOT_VISIBLE'};
    const p = this.position;
    const key = JSON.stringify([actor, requestId]);
    const registration = this.registerReceipts.get(key);
    const submission = this.submitReceipts.get(key);
    const lookup = {};
    if (registration && this.context.canRead(registration.binding, registration.receipt.ref)) {
      lookup.contextReceipt = registration.receipt;
    }
    if (submission?.receipt) lookup.receipt = submission.receipt;
    if (p.kind === 'done') {
      const decision = this.results.get(p.decisionId);
      if (actor === this.start.bindings[this.definition.activities[decision.activity].assignee]) {
        const material = this.terminalMaterials(p.binding, [p.finalId, p.decisionId]);
        return {outcome: 'progress', ...lookup, ...materialView(material),
          ...(this.context && material.refs.length && this.context.projection(p.binding, material, true))};
      }
    }
    if (p.kind !== 'open' || actor !== this.start.bindings[this.definition.activities[p.activity].assignee]) {
      return {outcome: 'progress', ...lookup};
    }
    const {input, material = emptyMaterials()} = this.readInput(p);
    const baseline = p.rework && this.material(p.binding, 'resultId', p.rework.base);
    if (baseline) addMaterials(material, baseline);
    const activity = this.definition.activities[p.activity];
    const {goal, input: inputSchema} = activity;
    return {outcome: 'work', goal, input, inputSchema, ...lookup,
      ...(activity.checks?.length && {checks: workChecks(activity)}),
      ...(baseline && {rework: {base: p.rework.base, edit: [...p.rework.edit], reason: p.rework.reason}}),
      ...materialView(material), ...(this.context && this.context.projection(p.binding, material))};
  }

  submit(event) {
    const p = this.position;
    const version11 = this.definition.protocolVersion === '1.1';
    if (version11) {
      const fields = ['op', 'actor', 'key', 'output', 'activity', 'round', 'expectedViewSeq'];
      if (this.context) fields.push('basis');
      fixtureFields(event, fields);
    }
    if (!Object.values(this.start.bindings).includes(event.actor)) return 'NOT_VISIBLE';
    const key = JSON.stringify([event.actor, event.key]);
    const prior = this.submitReceipts.get(key);
    // Short event notation keeps the original work target when the request is replayed.
    const activity = event.activity ?? prior?.request.activity ?? p.activity;
    const round = event.round ?? prior?.request.round ?? p.round;
    const request = {activity, round, output: event.output};
    if (version11) {
      request.expectedViewSeq = own(event, 'expectedViewSeq') ? event.expectedViewSeq : prior?.request.expectedViewSeq ?? this.viewSeq;
    }
    if (own(event, 'basis')) {
      requireThat(this.context, 'basis requires shared-context support');
      request.basis = event.basis;
    }
    if (prior) return equal(prior.request, request) ? prior.outcome : 'KEY_CONFLICT';
    const spec = own(this.definition.activities, activity) && this.definition.activities[activity];
    const stale = p.kind !== 'open' || activity !== p.activity || round !== p.round;
    if (version11 && stale) return 'STALE_WORK';
    if (spec && this.start.bindings[spec.assignee] !== event.actor) return 'FORBIDDEN';
    if (stale) return 'STALE_WORK';
    if (own(request, 'expectedViewSeq') && request.expectedViewSeq !== this.viewSeq) return 'STALE_VIEW';

    const finish = (outcome, resultId, correction) => {
      if (version11 && !['accepted', 'rejected', 'invalidated'].includes(outcome)) return outcome;
      if (version11 || outcome === 'accepted') this.viewSeq++;
      const row = {request, outcome};
      if (version11) {
        let details = {kind: outcome};
        if (outcome === 'accepted') {
          details = {...details, resultId, transitionId: 'T' + this.viewSeq, appliedSeq: this.viewSeq};
        } else if (outcome === 'rejected') {
          const paths = (correction?.fields ?? [])
            .filter(field => !p.rework || p.rework.edit.has(field))
            .map(field => '/output/' + field.replaceAll('~', '~0').replaceAll('/', '~1'));
          details = {...details, reason: correction?.reason ?? 'The candidate does not satisfy the activity or handoff contract.',
            paths: [...new Set([...paths, ...(correction?.paths ?? [])])].sort()};
        } else {
          details = {...details, reason: 'The required handoff cannot be installed.'};
        }
        row.receipt = {requestId: event.key, attemptId: 'A' + (this.submitReceipts.size + 1), outcome: details};
      }
      this.submitReceipts.set(key, row);
      return outcome;
    };
    let output = event.output;
    if (p.rework && object(output)) {
      const previous = this.results.get(p.rework.base).output;
      const permitted = Object.entries(output).every(([field, v]) =>
        p.rework.edit.has(field) || (own(previous, field) && equal(previous[field], v)));
      output = permitted ? {...previous, ...output} : undefined;
    }
    if (this.context && own(event, 'basis') && (!Array.isArray(event.basis) || !event.basis.every(isEntryRef))) {
      return finish('rejected');
    }
    const {input, material} = this.readInput(p);
    if (this.context && Object.keys(spec.input).some(field => !field.endsWith('?') && !own(input, field))) {
      return finish('NOT_VISIBLE');
    }
    const checks = spec.checks ?? [];
    const rejectedEvidence = fields => finish('rejected', undefined, {
      reason: 'Supply evidence registered in this round for the exact issue version.', fields,
    });
    if (object(output)) {
      const invalidEvidence = checks.map(check => check.with.evidence.slice(4))
        .filter(field => !own(output, field) || !isEntryRef(output[field]));
      if (invalidEvidence.length) return rejectedEvidence(invalidEvidence);
    }
    if (validOutput(spec.output, output, this)) {
      const fields = spec.output.variants?.[output.kind] ?? spec.output;
      if (this.context && (!Object.entries(output).every(([key, value]) =>
        this.material(p.binding, fieldType(fields, key), value)) ||
        !(event.basis ?? []).every(ref => this.context.canUse(p.binding, ref)))) return finish('NOT_VISIBLE');
      const result = (version11 ? 'R' : 'result/') + (this.results.size + 1);
      const context = {start: this.start.input, in: input, out: output, result};
      const route = spec.routes.find(route => own(route, 'default') || matches(route.when, context));
      const exit = route.exit ?? route.default;
      const {item, failure: settlementFailure, fields: settlementFields = []} =
        this.context?.settlement(p.binding, route.settle, context, material.refs) ?? {};
      // A permanent delivery failure takes priority over a correctable settlement rejection.
      if (settlementFailure && settlementFailure !== 'rejected') return finish(settlementFailure);
      const prepared = this.prepareHandoff(exit, context, {id: result, type: 'resultId', fields: spec.output, values: output});
      if (prepared.failure === 'invalidated') return finish('invalidated');
      if (prepared.failure || settlementFailure) {
        const reason = prepared.failure ? 'Supply references permitted for this handoff.' :
          'Check the issue required by the selected settlement rule.';
        return finish('rejected', undefined, {reason, fields: [...(prepared.fields ?? []), ...settlementFields]});
      }
      const rejectedFields = [];
      let missingBasis = false;
      for (const {with: args} of checks) {
        const evidence = valueOf(args.evidence, context), issue = valueOf(args.issue, context);
        if (!this.context.checkIssueEvidence(p, args.entry.const, evidence, issue)) {
          rejectedFields.push(args.evidence.slice(4));
        } else if (!(event.basis ?? []).some(ref => ref.id === evidence.id && ref.version === evidence.version)) {
          missingBasis = true;
        }
      }
      if (rejectedFields.length) return rejectedEvidence(rejectedFields);
      if (missingBasis) return finish('rejected', undefined, {
        reason: 'Include the submitted evidence reference in basis.', paths: ['/basis'],
      });
      this.results.set(result, {activity, round, input, output, ...(event.basis && {basis: event.basis})});
      this.install(exit, context, prepared);
      if (item) this.context.close(item, result);
      return finish('accepted', result);
    }
    return finish('rejected');
  }

  signal(event) {
    const version11 = this.definition.protocolVersion === '1.1';
    if (version11) {
      fixtureFields(event, ['op', 'source', 'key', 'subject', 'version', 'fact', 'wait', 'round']);
    }
    const w = this.waits.findLast(w => (!own(event, 'wait') || w.name === event.wait) &&
      (!own(event, 'round') || w.round === event.round));
    if (!w || w.source !== event.source) return 'NOT_VISIBLE';
    // Both JSON zero spellings identify the same 1.1 source version.
    const version = version11 && event.version === 0 ? 0 : event.version;
    const request = {subject: event.subject, version, fact: event.fact};
    const seen = w.receipts.get(event.key);
    if (seen) return equal(request, seen.request) ? seen.outcome : 'KEY_CONFLICT';
    if (!equal(event.subject, w.subject)) return 'NOT_VISIBLE';
    if (!Number.isSafeInteger(version) || (version11 && version < 0) ||
        !validFields(w.spec.fact, event.fact, this)) return 'INVALID_FACT';

    let outcome;
    if (w.closed) {
      outcome = 'already_resumed';
    } else if (w.latest && version < w.latest.version) {
      outcome = 'not_matched(stale)';
    } else if (w.latest && version === w.latest.version && !equal(event.fact, w.latest.fact)) {
      outcome = 'SOURCE_CONFLICT';
    } else {
      requireThat(this.position === w, 'only the current wait may advance');
      w.latest = {version, fact: event.fact};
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
  const matches = (row, key, value) => value === null && ['basis', 'source', 'settledBy'].includes(key)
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
  fixtureFields(expected, ['goal', 'input', 'inputSchema', 'items', 'pinned', 'actions', 'actionInputs',
    'contextReceipt', 'receipt', 'materials', 'rework', 'checks']);
  for (const [key, value] of Object.entries(expected)) {
    let matches;
    if (key === 'input' || key === 'inputSchema') matches = equal(value, view[key] ?? {});
    else if (['goal', 'actionInputs', 'contextReceipt', 'receipt', 'materials', 'rework', 'checks'].includes(key)) {
      matches = equal(value, view[key] ?? null);
    } else if (key === 'actions') matches = Array.isArray(value) && equal([...value].sort(), [...(view.actions ?? [])].sort());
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
