import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const directory = mkdtempSync(join(tmpdir(), 'club-test-map-'));
const places = [
  { id: 'library', name: '图书馆', aliases: ['编辑室'] },
  { id: 'south-gate', name: '南门', aliases: ['南门集合'] },
  { id: 'boxue', name: '教学楼', aliases: ['48教301'] },
  { id: 'xinzhi', name: '实验楼' },
  { id: 'student-center', name: '活动中心' },
];
writeFileSync(join(directory, 'walking_routes.json'), JSON.stringify({ places }));
process.env.CAMPUS_STREET_VIEW_DIR = directory;
process.on('exit', () => rmSync(directory, { recursive: true, force: true }));
