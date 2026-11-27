import './activity-map-fixture.js';
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmdirSync, unlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { createStore } from '../src/store.js';
import { activityPlaces, migrateActivityPlaces } from '../src/activity-places.js';

const fixtures = [
  { id: 'zine', name: '独立刊物夜', startsAt: '2026-11-13T19:30', endsAt: '2026-11-13T21:00', capacity: 1 },
  { id: 'film', name: '旧城胶片漫步', startsAt: '2026-11-14T14:00', endsAt: '2026-11-14T16:30', capacity: 2 },
];
const fixtureClock = { now: () => Date.parse('2026-11-01T00:00:00+08:00') };

test('活动地点迁移覆盖当前和历史报名，重复运行保持结果一致', t => {
  const directory = mkdtempSync(join(tmpdir(), 'club-places-'));
  const database = join(directory, 'club.sqlite3');
  const options = { database, ...fixtureClock };
  const fixtures = [{ id: 'fixture-editing', name: '测试剪辑交流', location: 'xinzhi', description: '测试活动',
    startsAt: '2026-11-26T09:20:00+08:00', endsAt: '2026-11-26T10:45:00+08:00', capacity: 2 }];
  let store = createStore(fixtures, options);
  const venues = new Map(activityPlaces.map(({ id, name }) => [id, name]));
  assert.ok(store.listActivities().every(item => venues.get(item.placeId) === item.location));
  const original = store.registerActivity({ activityId: 'fixture-editing', participantName: 'member' });
  store.close();
  const db = new DatabaseSync(database);
  db.prepare("UPDATE activities SET location='实验楼 C305' WHERE id='fixture-editing'").run();
  db.prepare('INSERT INTO completed_activities VALUES (?,?)').run('old', JSON.stringify({
    id: 'old', name: '算法实训', location: '48教301', description: '自定义简介', points: 3,
  }));
  migrateActivityPlaces(db);
  const historical = JSON.parse(db.prepare("SELECT details FROM completed_activities WHERE id='old'").get().details);
  assert.deepEqual([historical.location, historical.place_id, historical.points], ['教学楼', 'boxue', 3]);
  const writes = db.prepare('SELECT total_changes() AS n').get().n;
  migrateActivityPlaces(db);
  assert.equal(db.prepare('SELECT total_changes() AS n').get().n, writes);
  db.close();
  store = createStore(fixtures, options);
  t.after(() => { store.close(); unlinkSync(database); rmdirSync(directory); });
  assert.equal(store.registrationsFor(['member'])[0].id, original.id);
  assert.equal(store.listActivities().find(a => a.id === 'fixture-editing').placeId, 'xinzhi');
});

test('北京时间到达结束边界才清理，报名历史私有且重启不恢复过期活动', t => {
  const directory = mkdtempSync(join(tmpdir(), 'club-expiry-'));
  const database = join(directory, 'club.sqlite3');
  let now = Date.parse('2026-11-13T13:00:00Z') - 1;
  const options = { database, now: () => now };
  const events = [fixtures[0], { ...fixtures[1], endsAt: '2026-11-14T08:30:00Z' }];
  let store = createStore(events, options);
  t.after(() => { store.close(); unlinkSync(database); rmdirSync(directory); });
  const canceled = store.registerActivity({ activityId: 'zine', participantName: 'former' });
  store.cancelRegistration({ registrationId: canceled.id });
  const registration = store.registerActivity({ activityId: 'zine', participantName: 'member' });
  assert.equal(store.adminActivities(0).items.length, 2);
  now++;
  assert.throws(() => store.registerActivity({ activityId: 'zine', participantName: 'late' }), { code: 'CONFLICT' });
  assert.deepEqual(store.listActivities().map(item => item.id), ['film']);
  assert.deepEqual(store.registrationsFor(['former', 'other']), []);
  const [receipt] = store.registrationsFor(['member']);
  assert.equal(receipt.id, registration.id);
  assert.equal(receipt.completed_activity.ends_at, fixtures[0].endsAt);
  assert.equal(receipt.points, receipt.completed_activity.points);
  assert.equal(store.listRegistrations().length, 0);
  assert.equal(store.expireActivities(), 0);
  store.close();
  store = createStore(events, options);
  assert.deepEqual(store.adminActivities(0).items.map(item => item.id), ['film']);
  assert.deepEqual(store.registrationsFor(['member']), [receipt]);
  now = Date.parse(events[1].endsAt);
  assert.equal(store.expireActivities(), 1);
});

test('旧活动使用新版简介并保留已有报名和手工填写的简介', (t) => {
  const directory = mkdtempSync(join(tmpdir(), 'club-introductions-'));
  const database = join(directory, 'club.sqlite3');
  t.after(() => {
    unlinkSync(database);
    rmdirSync(directory);
  });

  const legacyFixtures = [0, 1, 2].map(i => ({
    id: `fixture-legacy-${i}`, name: `测试活动 ${i}`, previousDescription: '旧测试简介',
    description: `新版测试简介 ${i}`, startsAt: '2026-11-03T12:00:00+08:00',
    endsAt: '2026-11-03T13:00:00+08:00', capacity: 4,
  }));
  const oldStore = createStore(legacyFixtures, { database, ...fixtureClock });
  oldStore.registerActivity({ activityId: 'fixture-legacy-0', participantName: '测试报名' });
  oldStore.close();

  const db = new DatabaseSync(database);
  const changeDescription = db.prepare('UPDATE activities SET description=? WHERE id=?');
  changeDescription.run('旧测试简介', 'fixture-legacy-0');
  changeDescription.run('  ', 'fixture-legacy-1');
  changeDescription.run('组织者自行填写的活动简介。', 'fixture-legacy-2');
  db.close();

  const store = createStore(legacyFixtures, { database, ...fixtureClock });
  try {
    const activities = new Map(store.listActivities().map(activity => [activity.id, activity]));
    assert.match(activities.get('fixture-legacy-0').description, /新版测试简介 0/);
    assert.match(activities.get('fixture-legacy-1').description, /新版测试简介 1/);
    assert.equal(activities.get('fixture-legacy-2').description, '组织者自行填写的活动简介。');
    assert.equal(activities.get('fixture-legacy-0').remaining, 3);
  } finally {
    store.close();
  }
});

test('报名会原子地占用名额，取消会释放名额', () => {
  const store = createStore(fixtures, fixtureClock);

  const registration = store.registerActivity({ activityId: 'zine', participantName: ' 阿禾 ' });
  assert.equal(registration.participantName, '阿禾');
  assert.equal(store.listActivities().find((activity) => activity.id === 'zine').remaining, 0);
  assert.equal(store.listRegistrations().length, 1);

  const cancelled = store.cancelRegistration({ registrationId: registration.id });
  assert.equal(cancelled.id, registration.id);
  assert.equal(store.listRegistrations().length, 0);
  assert.equal(store.listActivities().find((activity) => activity.id === 'zine').remaining, 1);
});

test('同人在同活动重复报名返回 CONFLICT 且不产生额外记录', () => {
  const store = createStore(fixtures, fixtureClock);
  store.registerActivity({ activityId: 'film', participantName: '阿禾' });

  assert.throws(
    () => store.registerActivity({ activityId: 'film', participantName: '阿禾' }),
    { code: 'CONFLICT', retryable: false },
  );
  assert.equal(store.listRegistrations().length, 1);
  assert.equal(store.listActivities().find((activity) => activity.id === 'film').remaining, 1);
});

test('容量满返回 CAPACITY_FULL，连续写入也不会超卖', async () => {
  const store = createStore(fixtures, fixtureClock);
  const results = await Promise.allSettled([
    Promise.resolve().then(() => store.registerActivity({ activityId: 'zine', participantName: '阿禾' })),
    Promise.resolve().then(() => store.registerActivity({ activityId: 'zine', participantName: '小满' })),
  ]);

  assert.deepEqual(results.map((result) => result.status), ['fulfilled', 'rejected']);
  assert.equal(results[1].reason.code, 'CAPACITY_FULL');
  assert.equal(store.listRegistrations().length, 1);
  assert.equal(store.listActivities().find((activity) => activity.id === 'zine').remaining, 0);
  assert.throws(
    () => store.registerActivity({ activityId: 'zine', participantName: '小满' }),
    { code: 'CAPACITY_FULL', retryable: false },
  );
});

test('未知活动或报名 ID 返回 NOT_FOUND', () => {
  const store = createStore(fixtures, fixtureClock);

  assert.throws(
    () => store.registerActivity({ activityId: 'missing', participantName: '阿禾' }),
    { code: 'NOT_FOUND', retryable: false },
  );
  assert.throws(
    () => store.cancelRegistration({ registrationId: 'missing' }),
    { code: 'NOT_FOUND', retryable: false },
  );
});

test('空标识和空白参与人返回 INVALID_ARGUMENT', () => {
  const store = createStore(fixtures, fixtureClock);

  for (const input of [
    { activityId: '', participantName: '阿禾' },
    { activityId: 'zine', participantName: '   ' },
    { activityId: 'zine', participantName: 7 },
  ]) {
    assert.throws(() => store.registerActivity(input), { code: 'INVALID_ARGUMENT', retryable: false });
  }
  assert.throws(() => store.cancelRegistration({ registrationId: ' ' }), { code: 'INVALID_ARGUMENT' });
  assert.equal(store.listRegistrations().length, 0);
});
