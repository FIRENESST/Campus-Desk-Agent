import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const mapRoot = process.env.CAMPUS_STREET_VIEW_DIR || process.env.CAMPUS_NAVIGATION_DIR ||
  fileURLToPath(new URL('../../../DataBase/CampusNavigation/local/', import.meta.url));
function readPlaces() {
  try {
    return JSON.parse(readFileSync(join(mapRoot, 'walking_routes.json'), 'utf8')).places;
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return [];
  }
}
const places = readPlaces();
export const activityPlaces = places.map(({ id, name }) => ({ id, name }));
const key = text => String(text ?? '').normalize('NFKC').replace(/\s+/g, '').toLowerCase();
const byName = new Map(places.flatMap(place =>
  [place.id, place.name, ...(place.aliases ?? [])].map(name => [key(name), place])));
const legacyVenues = [
  [/算法|编程|ACM|音视频剪辑|实验楼/i, 'xinzhi'],
  [/球|田径|体育|运动/, 'sports-field'],
  [/阅读|读书|刊物|编辑室/, 'library'],
  [/影展|展映|作品导览/, 'media-museum'],
  [/排练|喜剧/, 'student-center'],
  [/讲座|研讨|实验|剪辑|教学楼/, 'boxue'],
];

export function campusPlace(value) {
  return byName.get(key(value));
}

// Only previously saved free-text venues need a replacement. New writes must resolve exactly.
export function legacyActivityPlace(location, title) {
  const exact = campusPlace(location);
  if (exact) return exact;
  const named = places.find(place => [place.name, ...(place.aliases ?? [])].some(alias => key(location).includes(key(alias))));
  if (named) return named;
  const text = `${location} ${title}`;
  const assignment = legacyVenues.find(([pattern]) => pattern.test(text));
  return campusPlace(assignment?.[1] ?? 'student-center') ?? { id: null, name: location };
}

// Caller owns the transaction. Keep the existing activity IDs, versions and enrollment receipts.
export function migrateActivityPlaces(db) {
  if (!places.length) return;
  const update = db.prepare('UPDATE activities SET location=? WHERE id=?');
  for (const row of db.prepare('SELECT id,name,location FROM activities').all()) {
    const place = legacyActivityPlace(row.location, row.name);
    if (row.location !== place.name) update.run(place.name, row.id);
  }
  const save = db.prepare('UPDATE completed_activities SET details=? WHERE id=?');
  for (const row of db.prepare('SELECT id,details FROM completed_activities').all()) {
    const detail = JSON.parse(row.details);
    const place = legacyActivityPlace(detail.location, detail.name);
    if (detail.location !== place.name || detail.place_id !== place.id) {
      save.run(JSON.stringify({ ...detail, location: place.name, place_id: place.id }), row.id);
    }
  }
}
