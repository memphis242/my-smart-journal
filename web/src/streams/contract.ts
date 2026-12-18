import { arrayOf, bool, int, isoDate, nullable, object, oneOf, str, type Infer } from '../api/guards';

export const kinds = ['step', 'todo', 'question', 'highlight', 'daily', 'blocker', 'risk'] as const;
const rating = oneOf([1, 2, 3, 4, 5]);
const item = object({
  id: str,
  kind: oneOf(kinds),
  text: str,
  done: bool,
  date: str,
  mitigation: str,
  severity: rating,
  likelihood: rating,
  urgency: rating,
  effectiveness: rating,
  feasibility: rating,
  answers: arrayOf(object({ date: isoDate, text: str })),
});
export const stream = object({
  id: str,
  version: int,
  title: str,
  objective: str,
  due: str,
  complete: bool,
  parent_id: str,
  parent_item_id: str,
  items: arrayOf(item),
  breaks: arrayOf(object({ start: isoDate, end: isoDate })),
  links: arrayOf(object({ entry_id: str, note: str })),
});
const entryLabel = object({ id: str, title: nullable(str), entry_date: isoDate });
export type EntryLabel = Infer<typeof entryLabel>;
export const streamList = object({ streams: arrayOf(stream), entries: arrayOf(entryLabel) });
export type StreamList = Infer<typeof streamList>;
export const suggestions = object({
  cached: bool,
  questions: arrayOf(str),
  risks: arrayOf(object({ text: str, mitigation: str })),
});
export type Stream = Infer<typeof stream>;
export type Item = Infer<typeof item>;
export type Kind = Item['kind'];
export type Suggestions = Infer<typeof suggestions>;
