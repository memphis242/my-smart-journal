import { expect, it } from 'vitest';
import { entryDetail } from '../api/guards';
import { stepWarnings } from './stepWarnings';

it('keeps earlier findings on their review turn after acceptance and separates retries from failures', () => {
  const common = { revision: 2, created_at: '2026-12-19T10:00:00Z', kind: 'review', target: 'cleanup' };
  const review = { ...common, status: 'done', attempts: 1 };
  const detail = entryDetail({
    id: 'entry', entry_date: '2026-12-19', created_at: common.created_at, revision: 2,
    source: 'text', text: 'Walked the trail.', status: 'done', tags: [], projects: [], skills: [],
    jobs: [
      { ...review, id: 'initial', turn: 1 },
      { ...review, id: 'final', turn: 2 },
      { ...review, id: 'other', target: 'extract', turn: 1 },
      { ...review, id: 'recovered', kind: 'summarize', attempts: 2 },
      { ...review, id: 'failed', kind: 'embed', status: 'failed', last_error: 'Unavailable' },
    ],
    review_sessions: {
      cleanup: {
        status: 'accepted', turns_used: 2, remaining_claims: [],
        history: [
          { ...common, id: 'old', revision: 1, turn: 1, content: '{"unsupported_claims":["Old revision"]}' },
          { ...common, id: 'first', turn: 1, content: '{"unsupported_claims":["Distance not stated"]}' },
          { ...common, id: 'second', turn: 2, content: '{"unsupported_claims":[]}' },
        ],
      },
    },
  }, '');
  const warnings = stepWarnings(detail);
  expect(warnings.get('initial')).toEqual(['Distance not stated']);
  expect(warnings.get('recovered')).toHaveLength(1);
  expect(warnings.size).toBe(2);
});
