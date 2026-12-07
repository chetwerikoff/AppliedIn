// Offline VM regressions for the real applications loading and view functions.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../web/app.js'), 'utf8')
  .replace("import { showSteering } from './steering.js';", 'const showSteering = () => {};')
  .replace('import { auth } from "./auth.js";', 'const auth = { header: () => ({}) };')
  .replace(/\nboot\(\);\s*$/, '');

function row(id, status = 'found', fields = {}) {
  return {pk: 'example-co#' + id, company: 'example-co', title: 'Test Role ' + id,
    status, submit_hold_state: 'clear', updated_at: '2026-01-01T00:00:00Z',
    ...fields};
}
const ready = row('ready', 'tailored');
const held = row('held', 'skipped', {submit_hold_state: 'blocked'});
const history = row('history', 'skipped', {skip_reason: 'low_score'});
const applied = row('applied', 'applied', {applied_at: '2026-01-01T00:00:00Z',
  replies: [{record_id: 'test-reply', label: 'assessment', subject: 'Test reply'}]});
const partial = {items: [ready, held, applied], partial: true, omitted_skipped: 1};
const full = {items: [ready, held, applied, history], partial: false, omitted_skipped: 0};

function harness() {
  const nodes = new Map(), requests = [], pending = [], reviewPosts = [];
  const node = selector => {
    if (!nodes.has(selector)) nodes.set(selector, {hidden: true, textContent: '',
      innerHTML: '', classList: {add() {}, remove() {}, toggle() {}}, dataset: {},
      value: '', setAttribute() {}});
    return nodes.get(selector);
  };
  const context = vm.createContext({
    window: {APPLIEDIN_CONFIG: {}, addEventListener() {}},
    document: {querySelector: node, querySelectorAll: () => [], body: {},
      documentElement: {dataset: {}}},
    location: {hash: '', search: ''}, URLSearchParams, CSS: {escape: s => s},
    localStorage: {getItem: () => null, setItem() {}},
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    console, confirm: () => true, fetch(url, options = {}) {
      requests.push(url);
      if (url === '/actions/review-decision') {
        assert.equal(options.method, 'POST');
        const body = JSON.parse(options.body);
        reviewPosts.push(body);
        return Promise.resolve({ok: true, json: async () => ({ok: true,
          results: body.pks.map(pk => ({pk, ok: true}))})});
      }
      if (url === '/stats') return Promise.resolve({json: async () => ({})});
      if (url === '/replies/unassigned') return Promise.resolve({json: async () => ({replies: []})});
      if (url !== '/applications' && url !== '/applications?include_skipped=true') {
        throw Error('Unexpected request: ' + url);
      }
      return new Promise((resolve, reject) => pending.push({
        url, resolve: payload => resolve({ok: true, json: async () => payload}), reject,
      }));
    },
  });
  vm.runInContext(source, context, {filename: 'web/app.js'});
  vm.runInContext([
    'renderAll = () => renderFooter();', 'renderTabs = () => {};', 'refreshPane = () => {};',
    'scheduleFeed = () => {};', 'migrateReviewSkips = async () => {};',
    'loadTracker = () => {};', 'appliedProfHtml = () => "";', 'againHtml = () => "";',
  ].join('\n'), context);
  const state = vm.runInContext('state', context);
  state.tab = 'apps';
  return {state, node, requests, pending, reviewPosts, run: code => vm.runInContext(code, context),
    keys: () => Array.from(state.apps, a => a.pk)};
}

test('initial and normal refresh are compact; explicit history preserves filters, identity and actions', async () => {
  const h = harness();
  const initial = h.run('load()');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve(partial);
  await initial;
  assert.equal(h.state.appsPartial, true);
  assert.equal(h.node('#apps-history').hidden, false);
  assert.match(h.node('#foot-count').textContent, /3 applications loaded.*1 skipped hidden/);
  assert.equal(h.run('routeOf(state.apps[1])'), 'portal_check');
  assert.equal(h.run('companyActionAllowed("example-co")'), false);
  assert.equal(h.run('rowActionAllowed("example-co#history", "force-apply")'), false);
  h.state.filter = 'closed';
  h.state.query = 'history';
  h.state.appsSort = {key: 'company', direction: 'asc'};
  assert.match(h.run('viewApps()'), /Counts and search cover loaded rows only/);
  assert.doesNotMatch(h.run('viewApps()'), /data-pk="example-co#history"/);

  const normal = h.run('loadApps()');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve(partial);
  await normal;

  const onDemand = h.run('setAppsHistory(true)');
  assert.equal(h.pending[0].url, '/applications?include_skipped=true');
  h.pending.shift().resolve({...full, items: [...full.items, history]});
  await onDemand;
  assert.equal(h.state.appsPartial, false);
  assert.equal(h.keys().length, 4);
  assert.match(h.run('viewApps()'), /data-pk="example-co#history"/);
  assert.doesNotMatch(h.run('viewApps()'), /Counts and search cover loaded rows only/);
  assert.equal(h.state.filter, 'closed');
  assert.equal(h.state.appsSort.key, 'company');
  assert.equal(h.run('rowActionAllowed("example-co#history", "force-apply")'), true);
  assert.equal(h.run('companyActionAllowed("example-co")'), false);
  assert.equal(h.node('#apps-history').textContent, 'Return to default view');

  const refreshHistory = h.run('loadApps()');
  assert.equal(h.pending[0].url, '/applications?include_skipped=true');
  h.pending.shift().resolve(full);
  await refreshHistory;

  const back = h.run('setAppsHistory(false)');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve({items: [held, applied, {...history, status: 'found'}],
    partial: true, omitted_skipped: 1});
  await back;
  assert.deepEqual(h.keys(), [held.pk, applied.pk, history.pk]);
  assert.equal(h.run('rowActionAllowed("example-co#ready", "apply-now")'), false);
  assert.equal(h.run('rowActionAllowed("example-co#history", "run-now")'), true);
  assert.equal(h.node('#apps-history').textContent, 'Show skipped history');
});

test('late full or initial payload and late failure cannot overwrite the current view', async () => {
  const h = harness();
  const initial = h.run('load()');
  const newer = h.run('loadApps()');
  const oldInitial = h.pending.shift(), newDefault = h.pending.shift();
  newDefault.resolve(partial);
  await newer;
  oldInitial.resolve(full);
  await initial;
  assert.equal(h.state.appsPartial, true);

  const expand = h.run('setAppsHistory(true)');
  const shrink = h.run('setAppsHistory(false)');
  const oldFull = h.pending.shift(), latest = h.pending.shift();
  latest.resolve(partial);
  await shrink;
  oldFull.resolve(full);
  await expand;
  assert.deepEqual(h.keys(), partial.items.map(a => a.pk));
  assert.equal(h.state.appsPartial, true);

  const olderFailure = h.run('loadApps()');
  const newest = h.run('loadApps()');
  const failure = h.pending.shift(), success = h.pending.shift();
  success.resolve(partial);
  await newest;
  failure.reject(Error('old request failed'));
  await olderFailure;
  assert.equal(h.state.appsReadError, false);
  assert.equal(h.state.apps[0].submit_hold_state, 'clear');
});

test('legacy complete lists remain complete and failed partial refresh stays fail-closed', async () => {
  const h = harness();
  const legacy = h.run('load()');
  h.pending.shift().resolve({items: full.items});
  await legacy;
  assert.equal(h.state.appsPartial, false);
  assert.equal(h.node('#apps-history').hidden, true);
  assert.equal(h.keys().length, 4);

  const compact = h.run('loadApps()');
  h.pending.shift().resolve(partial);
  await compact;
  const fail = h.run('loadApps()');
  h.pending.shift().reject(Error('synthetic outage'));
  await fail;
  assert.equal(h.state.appsReadError, true);
  assert.equal(h.run('companyActionAllowed("example-co-omitted")'), false);
  assert.equal(h.run('rowActionAllowed("example-co#ready", "apply-now")'), false);
  assert.match(h.node('#foot-count').textContent, /refresh failed/);
});

test('explicit detail lookup for an omitted row requests history rather than silently failing', async () => {
  const h = harness();
  const initial = h.run('load()');
  h.pending.shift().resolve(partial);
  await initial;
  h.run('openDrawer("example-co#history")');
  assert.equal(h.pending[0].url, '/applications?include_skipped=true');
  // Isolate the existing drawer rendering from the data loading contract.
  h.run('openDrawer = pk => { state.openPk = pk; };');
  h.pending.shift().resolve(full);
  for (let i = 0; i < 20; i++) await Promise.resolve();
  assert.equal(h.state.openPk, history.pk);
  assert.equal(h.state.appsPartial, false);
});


// Use real reviewAction, post, versioned history loading and rejection notice.
// Only rendering side effects and the synthetic server transport are stubbed.
async function rejectedReview() {
  const h = harness();
  h.state.tab = 'pipeline';
  h.run('renderPane = () => {}; loadQueue = async () => {}; scheduleReload = () => {}; toast = () => {};');
  const first = row('undo-first', 'tailored');
  const second = row('undo-second', 'tailored');
  const unrelated = row('unrelated', 'tailored');
  const initial = h.run('load()');
  h.pending.shift().resolve({items: [first, second, unrelated], partial: true, omitted_skipped: 1});
  await initial;
  h.state.reviewPicked.add(first.pk);
  h.state.reviewPicked.add(second.pk);
  await h.run('reviewAction("reject", "example-co")');
  const ids = [first.pk, second.pk];
  assert.deepEqual(h.reviewPosts, [{company: 'example-co', pks: ids, action: 'reject'}]);
  assert.deepEqual(Array.from(h.state.reviewNotices['example-co'].undo), ids);
  assert.match(h.run('reviewNotice("example-co")'), /Undo rejection/);
  const rejected = [first, second].map(r => ({...r}));
  return {h, ids, rejected, unrelated};
}

const clickUndo = h => h.run('reviewAction("undo", "example-co", state.reviewNotices["example-co"].undo)');

test('reject then compact refresh then Undo retrieves and restores every rejected identity', async () => {
  const {h, ids, rejected, unrelated} = await rejectedReview();
  const compact = h.run('loadApps()');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve({items: [unrelated], partial: true, omitted_skipped: 3});
  await compact;
  assert.deepEqual(h.keys(), [unrelated.pk]);
  assert.match(h.run('reviewNotice("example-co")'), /Undo rejection/);

  const undo = clickUndo(h);
  assert.equal(h.pending[0]?.url, '/applications?include_skipped=true',
    'the existing notice must fetch omitted rejection IDs before posting');
  assert.equal(h.reviewPosts.length, 1);
  h.pending.shift().resolve({items: [...rejected, unrelated], partial: false, omitted_skipped: 0});
  await undo;
  assert.deepEqual(h.reviewPosts[1], {company: 'example-co', pks: ids, action: 'undo'});
  assert.equal(h.reviewPosts.length, 2);
  assert.equal(h.state.apps.find(r => r.pk === ids[0]).status, 'tailored');
  assert.equal(h.state.apps.find(r => r.pk === ids[1]).status, 'tailored');
  assert.match(h.state.reviewNotices['example-co'].message, /2 restored to review/);
});

test('mixed loaded and omitted undo IDs are validated as a complete batch', async () => {
  const {h, ids, rejected, unrelated} = await rejectedReview();
  const compact = h.run('loadApps()');
  h.pending.shift().resolve({items: [rejected[0], unrelated], partial: true, omitted_skipped: 2});
  await compact;
  const undo = clickUndo(h);
  assert.equal(h.pending[0]?.url, '/applications?include_skipped=true');
  assert.equal(h.reviewPosts.length, 1, 'must not send only the loaded subset');
  h.pending.shift().resolve({items: [...rejected, unrelated], partial: false});
  await undo;
  assert.deepEqual(h.reviewPosts[1], {company: 'example-co', pks: ids, action: 'undo'});
});

for (const [reason, changed] of [
  ['missing', () => null],
  ['wrong company', r => ({...r, company: 'other-example-co'})],
  ['no longer rejected', r => ({...r, status: 'tailored', review_rejected: false, skip_reason: ''})],
  ['blocked hold', r => ({...r, submit_hold_state: 'blocked'})],
  ['unknown hold', r => ({...r, submit_hold_state: 'unknown'})],
  ['possible submission', r => ({...r, possible_submission: true})],
]) {
  test('Undo reports ' + reason + ' without sending a smaller batch', async () => {
    const {h, ids, rejected, unrelated} = await rejectedReview();
    const compact = h.run('loadApps()');
    h.pending.shift().resolve({items: [rejected[0], unrelated], partial: true, omitted_skipped: 2});
    await compact;
    const undo = clickUndo(h);
    assert.equal(h.pending[0]?.url, '/applications?include_skipped=true');
    const current = changed(rejected[1]);
    h.pending.shift().resolve({items: [rejected[0], unrelated, ...(current ? [current] : [])], partial: false});
    await undo;
    assert.equal(h.reviewPosts.length, 1, 'no undo POST for an invalid batch');
    const notice = h.state.reviewNotices['example-co'];
    assert.match(notice.message, /Undo not sent/);
    assert.ok(notice.errors.some(error => error.includes(ids[1])));
    assert.deepEqual(Array.from(notice.undo), ids, 'preserve the original notice for a deliberate retry');
  });
}

test('failed or superseded full-history read cannot authorize Undo', async () => {
  for (const supersede of [false, true]) {
    const {h, ids, rejected, unrelated} = await rejectedReview();
    const compact = h.run('loadApps()');
    h.pending.shift().resolve({items: [rejected[0], unrelated], partial: true, omitted_skipped: 2});
    await compact;
    const undo = clickUndo(h);
    const historyRead = h.pending.shift();
    assert.equal(historyRead?.url, '/applications?include_skipped=true');
    if (supersede) {
      const back = h.run('setAppsHistory(false)');
      h.pending.shift().resolve({items: [rejected[0], unrelated], partial: true, omitted_skipped: 2});
      await back;
      historyRead.resolve({items: [...rejected, unrelated], partial: false});
    } else {
      historyRead.reject(Error('synthetic read failure'));
    }
    await undo;
    assert.equal(h.reviewPosts.length, 1);
    const notice = h.state.reviewNotices['example-co'];
    assert.match(notice.message, /Undo not sent/);
    assert.ok(ids.every(pk => notice.errors.some(error => error.includes(pk))));
    assert.equal(h.state.approvingAll, false);
  }
});


test('Pipeline Closed counts qualify compact rows and keep complete counts unchanged', async () => {
  const h = harness();
  h.state.tab = 'pipeline';
  const retained = row('retained-skipped', 'skipped');
  const failed = row('failed', 'failed');
  const omitted = row('omitted-skipped', 'skipped');
  const compact = {items: [retained, failed], partial: true, omitted_skipped: 1};
  const complete = {items: [retained, failed, omitted], partial: false, omitted_skipped: 0};
  const closed = () => {
    const html = h.run('viewPipeline()');
    const section = html.match(/<section class="psec ps-closed">[\s\S]*?<\/section>/);
    assert.ok(section, 'Pipeline renders its Closed section');
    return section[0];
  };

  const initial = h.run('load()');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve(compact);
  await initial;
  assert.match(closed(), /class="ps-n mono">2 loaded<\/span>/);
  assert.match(closed(), /class="ps-chip">1 skipped loaded<\/span>/);
  assert.match(closed(), /class="ps-chip bad">1 failed<\/span>/);
  assert.match(closed(), /Show skipped history to see omitted rows/);
  assert.deepEqual(h.requests.filter(url => url.startsWith('/applications')), ['/applications']);

  const expand = h.run('setAppsHistory(true)');
  assert.equal(h.pending[0].url, '/applications?include_skipped=true');
  h.pending.shift().resolve(complete);
  await expand;
  const fullSection = closed();
  assert.match(fullSection, /class="ps-n mono">3<\/span>/);
  assert.match(fullSection, /class="ps-chip">2 skipped<\/span>/);
  assert.match(fullSection, /class="ps-chip bad">1 failed<\/span>/);
  assert.doesNotMatch(fullSection, /loaded|Show skipped history/);

  const back = h.run('setAppsHistory(false)');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve(compact);
  await back;
  assert.match(closed(), /class="ps-n mono">2 loaded<\/span>/);

  const legacy = h.run('loadApps()');
  assert.equal(h.pending[0].url, '/applications');
  h.pending.shift().resolve({items: complete.items});
  await legacy;
  assert.equal(closed(), fullSection);
});
