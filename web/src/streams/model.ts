import { signal } from '@preact/signals';
import { api, auth } from '../state/app';
import { navigate } from '../state/route';
import { today } from '../state/view';
import { toAppError, type AppError } from '../api/errors';
import type { Stream, Item, Kind, EntryLabel } from './contract';
export type { Stream, Item, Kind } from './contract';

export const streams = signal<readonly Stream[]>([]);
export const labels = signal<ReadonlyMap<string, EntryLabel>>(new Map());
export const selected = signal('');
export const sectionByStream = signal<ReadonlyMap<string, Kind | 'journal'>>(new Map());

export function showSection(id: string, kind: Kind | 'journal'): void {
  sectionByStream.value = new Map(sectionByStream.value).set(id, kind);
}
export const streamError = signal<AppError | null>(null);
export const ready = signal(false);
let revision = 0;
let session = 0;

export function resetStreams(): void {
  revision++;
  session++;
  streams.value = [];
  labels.value = new Map();
  selected.value = '';
  sectionByStream.value = new Map();
  streamError.value = null;
  ready.value = false;
}

export function openStream(id: string): void {
  selected.value = id;
  navigate('streams');
}

export async function loadStreams(): Promise<void> {
  const request = ++revision;
  try {
    const data = await api().listStreams();
    if (request === revision && auth.value === 'signed-in') {
      labels.value = new Map(data.entries.map((e) => [e.id, e]));
      streams.value = data.streams;
      streamError.value = null;
      ready.value = true;
    }
  } catch (error) {
    if (request === revision) streamError.value = toAppError(error, 'Load streams');
    throw error;
  }
}

export function refreshStreams(): void {
  // loadStreams publishes failures to the signed-in error notice.
  void loadStreams().catch(() => undefined);
}

export async function saveStream(next: Stream): Promise<Stream> {
  const owner = session;
  const saved = await api().putStream(next);
  if (session === owner && auth.value === 'signed-in') {
    revision++;
    if (saved.links.some((link) => !labels.value.has(link.entry_id))) refreshStreams();
    const all = streams.value;
    const current = all.find((s) => s.id === saved.id);
    if (current === undefined) streams.value = [saved, ...all];
    else if (current.version < saved.version) streams.value = all.map((s) => (s.id === saved.id ? saved : s));
  }
  return saved;
}

export async function deleteStream(s: Stream): Promise<void> {
  const owner = session;
  await api().deleteStream(s);
  if (session === owner) {
    revision++;
    streams.value = streams.value.filter((v) => v.id !== s.id);
    selected.value = s.parent_id;
  }
}

export const names = {
  step: 'Step',
  todo: 'To-do',
  question: 'Open question',
  highlight: 'Daily highlight',
  daily: 'Daily check-in',
  blocker: 'Blocker',
  risk: 'Risk',
} as const;
export function newItem(kind: Kind): Item {
  return {
    id: crypto.randomUUID(),
    kind,
    text: '',
    done: false,
    date: kind === 'highlight' ? today.value : '',
    mitigation: '',
    severity: 3,
    likelihood: 3,
    urgency: 3,
    effectiveness: 3,
    feasibility: 3,
    answers: [],
  };
}

export function unavailable(s: Stream, day: string): boolean {
  return s.breaks.some((b) => b.start <= day && day <= b.end);
}

export function checkIns(all: readonly Stream[], day: string) {
  return all.flatMap((s) =>
    s.complete || unavailable(s, day)
      ? []
      : s.items
          .filter((i) => i.kind === 'daily' && !i.done && !i.answers.some((a) => a.date === day))
          .map((item) => ({ s, item })),
  );
}

export function priority(i: Item): number {
  return i.severity * i.likelihood * i.urgency;
}
export function coverage(i: Item): number {
  // A measure cannot outperform its weakest dimension, especially under time pressure.
  return i.mitigation.trim() === '' ? 0 : Math.min(i.effectiveness, i.feasibility);
}
