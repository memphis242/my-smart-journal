import type { ComponentChildren, JSX } from 'preact';
import { useState } from 'preact/hooks';
import { Dialog } from '../components/Dialog';
import { ErrorNotice } from '../components/ErrorNotice';
import { toAppError, type AppError } from '../api/errors';
import { today } from '../state/view';
import { kinds } from './contract';
import {
  coverage,
  deleteStream,
  names,
  newItem,
  openStream,
  priority,
  saveStream,
  showSection,
  streams,
  type Item,
  type Stream,
} from './model';

export type Edit = { type: 'stream'; s: Stream } | { type: 'item' | 'answer'; s: Stream; item: Item };

export function createStream(parent_id = '', parent_item_id = ''): Edit {
  return {
    type: 'stream',
    s: {
      id: crypto.randomUUID(),
      title: '',
      objective: '',
      due: '',
      complete: false,
      version: 0,
      parent_id,
      parent_item_id,
      items: [],
      links: [],
      breaks: [],
    },
  };
}

interface FormProps {
  readonly title: string;
  readonly save: () => Promise<void>;
  readonly remove?: (() => Promise<void>) | undefined;
  readonly close: () => void;
  readonly children: ComponentChildren;
  readonly canSave: boolean;
  readonly warning?: string;
}

function Form({ title, save, remove, close, children, canSave, warning }: FormProps): JSX.Element {
  const [error, setError] = useState<AppError | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const submit = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      if (confirm && remove) await remove();
      else await save();
      close();
    } catch (e) {
      setError(toAppError(e, confirm ? 'Delete' : 'Save'));
      setBusy(false);
    }
  };
  return (
    <Dialog label={title} onClose={() => undefined} testId="stream-dialog">
      <form
        class="dialog-panel stream-form"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <header class="dialog-head">
          <h2 class="dialog-title">{confirm ? 'Confirm deletion' : title}</h2>
        </header>
        <div class="dialog-body">
          {confirm ? <p>{warning}</p> : children}
          {error && <ErrorNotice error={error} />}
        </div>
        <footer class="dialog-foot">
          {remove && !confirm && (
            <button
              class="button button-danger"
              type="button"
              disabled={busy}
              onClick={() => {
                setError(null);
                setConfirm(true);
              }}
            >
              Delete
            </button>
          )}
          <button
            class="button"
            type="button"
            disabled={busy}
            onClick={() => {
              if (confirm) {
                setError(null);
                setConfirm(false);
              } else close();
            }}
          >
            Cancel
          </button>
          <button
            type="submit"
            data-testid="stream-save"
            class={confirm ? 'button button-danger' : 'button button-primary'}
            disabled={busy || (!confirm && !canSave)}
          >
            {busy ? 'Working…' : confirm ? 'Delete permanently' : 'Save'}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}

function Dates({
  value,
  label,
  set,
  required = false,
  min,
}: {
  readonly value: string;
  readonly label: string;
  readonly set: (v: string) => void;
  readonly required?: boolean;
  readonly min?: string;
}) {
  return (
    <label class="field">
      <span class="field-label">{label}</span>
      <input
        class="input input-mono"
        type="date"
        min={min}
        required={required}
        value={value}
        onInput={(e) => {
          set(e.currentTarget.value);
        }}
      />
    </label>
  );
}

function StreamForm({ s, close }: { readonly s: Stream; readonly close: () => void }) {
  const [draft, set] = useState(s);
  const parent = streams.value.find((p) => p.id === s.parent_id);
  const nested = streams.value.some((child) => child.parent_id === s.id);
  const required = s.items.filter((i) => !i.done && (i.kind === 'step' || i.kind === 'blocker'));
  const update = (index: number, patch: Partial<Stream['breaks'][number]>) => {
    set({ ...draft, breaks: draft.breaks.map((b, n) => (n === index ? { ...b, ...patch } : b)) });
  };
  return (
    <Form
      title={s.version ? 'Edit stream' : parent ? 'New child stream' : 'New stream'}
      close={close}
      canSave={!!draft.title.trim() && !!draft.objective.trim()}
      save={async () => {
        const result = await saveStream({
          ...draft,
          title: draft.title.trim(),
          objective: draft.objective.trim(),
        });
        openStream(result.id);
      }}
      remove={s.version && !nested ? () => deleteStream(s) : undefined}
      warning={`Delete “${s.title}”, its items, answers and links? Journal entries will remain.`}
    >
      {parent && (
        <p>
          Required for <strong>{parent.title}</strong> ·{' '}
          {parent.items.find((i) => i.id === s.parent_item_id)?.text}
        </p>
      )}
      <label class="field">
        <span class="field-label">Stream name</span>
        <input
          class="input"
          required
          maxLength={500}
          data-testid="stream-name"
          value={draft.title}
          onInput={(e) => {
            set({ ...draft, title: e.currentTarget.value });
          }}
        />
      </label>
      <label class="field">
        <span class="field-label">Objective</span>
        <textarea
          class="textarea"
          rows={3}
          required
          maxLength={10000}
          data-testid="stream-objective"
          value={draft.objective}
          placeholder="What will be true when this is complete?"
          onInput={(e) => {
            set({ ...draft, objective: e.currentTarget.value });
          }}
        />
      </label>
      <Dates
        label="Target date (optional)"
        value={draft.due}
        set={(due) => {
          set({ ...draft, due });
        }}
      />
      {s.version > 0 && (
        <label class="check">
          <input
            type="checkbox"
            data-testid="stream-complete"
            checked={draft.complete}
            disabled={required.length > 0}
            onChange={(e) => {
              set({ ...draft, complete: e.currentTarget.checked });
            }}
          />
          Objective complete
        </label>
      )}
      {required.length > 0 && (
        <p class="field-hint">Finish the remaining steps and resolve blockers before closing this stream.</p>
      )}
      <div class="stream-line">
        <strong>Unavailable dates</strong>
        <button
          class="button button-small"
          type="button"
          data-testid="add-break"
          onClick={() => {
            set({ ...draft, breaks: [...draft.breaks, { start: today.value, end: today.value }] });
          }}
        >
          Add period
        </button>
      </div>
      {draft.breaks.length > 0 && (
        <p class="field-hint">
          Daily check-ins pause for this stream through the end date. You can still change the plan.
        </p>
      )}
      {draft.breaks.map((b, n) => (
        <div class="stream-dates" key={n}>
          <Dates
            label="From"
            required
            value={b.start}
            set={(start) => {
              update(n, { start });
            }}
          />
          <Dates
            label="Through"
            required
            min={b.start}
            value={b.end}
            set={(end) => {
              update(n, { end });
            }}
          />
          <button
            class="button button-small"
            type="button"
            onClick={() => {
              set({ ...draft, breaks: draft.breaks.filter((_, idx) => idx !== n) });
            }}
          >
            Remove
          </button>
        </div>
      ))}
    </Form>
  );
}

const scales = {
  severity: 'Severity',
  likelihood: 'Likelihood',
  urgency: 'Urgency',
  effectiveness: 'Effectiveness',
  feasibility: 'Feasibility in time',
} as const;
type Scale = keyof typeof scales;
function Ratings({
  item,
  fields,
  set,
}: {
  readonly item: Item;
  readonly fields: readonly Scale[];
  readonly set: (i: Item) => void;
}) {
  return (
    <div class="stream-line">
      {fields.map((key) => (
        <label class="field" key={key}>
          <span class="field-label">{scales[key]}</span>
          <select
            class="input"
            value={item[key]}
            data-testid={key}
            onChange={(e) => {
              set({ ...item, [key]: Number(e.currentTarget.value) });
            }}
          >
            {[1, 2, 3, 4, 5].map((v) => (
              <option key={v} value={v}>
                {v}
                {v === 1 ? ' · Low' : v === 5 ? ' · High' : ''}
              </option>
            ))}
          </select>
        </label>
      ))}
    </div>
  );
}

function ItemForm({ edit, close }: { readonly edit: Extract<Edit, { item: Item }>; readonly close: () => void }) {
  const { s, item } = edit;
  const [draft, set] = useState(item);
  const [day] = useState(today.value);
  const [answer, setAnswer] = useState(item.answers.find((a) => a.date === day)?.text ?? '');
  const exists = s.items.some((i) => i.id === item.id);
  const answering = edit.type === 'answer';
  const children = streams.value.filter((c) => c.parent_id === s.id && c.parent_item_id === item.id);
  const blocked = children.some((c) => !c.complete);
  const [position, setPosition] = useState(
    s.items.filter((i) => i.kind === 'step').findIndex((i) => i.id === item.id),
  );
  const save = async () => {
    const next = answering
      ? { ...item, answers: [...item.answers.filter((a) => a.date !== day), { date: day, text: answer.trim() }] }
      : { ...draft, text: draft.text.trim() };
    const items = exists ? s.items.map((i) => (i.id === item.id ? next : i)) : [...s.items, next];
    if (next.kind === 'step' && position >= 0) {
      const steps = items.filter((i) => i.kind === 'step' && i.id !== next.id);
      steps.splice(position, 0, next);
      let n = 0;
      await saveStream({ ...s, items: items.map((i) => (i.kind === 'step' ? (steps[n++] ?? i) : i)) });
    } else await saveStream({ ...s, items });
    if (!answering) showSection(s.id, next.kind);
  };
  const rated = draft.kind === 'risk' || draft.kind === 'blocker';
  return (
    <Form
      title={answering ? 'Daily check-in' : exists ? 'Edit item' : 'Add item'}
      close={close}
      save={save}
      canSave={answering ? !!answer.trim() : !!draft.text.trim()}
      remove={
        !answering && exists && !children.length
          ? async () => {
              await saveStream({ ...s, items: s.items.filter((i) => i.id !== item.id) });
            }
          : undefined
      }
      warning={`Remove “${item.text}” and its answer history from ${s.title}?`}
    >
      {answering ? (
        <>
          <strong>
            {s.title} · {day}
          </strong>
          <p class="stream-prose">{item.text}</p>
          <label class="field">
            <span class="field-label">Your answer</span>
            <textarea
              class="textarea"
              rows={4}
              required
              maxLength={10000}
              value={answer}
              data-testid="daily-answer"
              onInput={(e) => {
                setAnswer(e.currentTarget.value);
              }}
            />
          </label>
        </>
      ) : (
        <>
          {!exists && (
            <label class="field">
              <span class="field-label">Item type</span>
              <select
                class="input"
                value={draft.kind}
                data-testid="stream-kind"
                onChange={(e) => {
                  const kind = kinds.find((k) => k === e.currentTarget.value);
                  if (kind) set({ ...newItem(kind), text: draft.text });
                }}
              >
                {kinds.map((k) => (
                  <option key={k} value={k}>
                    {names[k]}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label class="field">
            <span class="field-label">{names[draft.kind]}</span>
            <textarea
              class="textarea"
              rows={2}
              data-testid="item-text"
              required
              maxLength={10000}
              value={draft.text}
              onInput={(e) => {
                set({ ...draft, text: e.currentTarget.value });
              }}
            />
          </label>
          {draft.kind !== 'daily' && (
            <Dates
              label={draft.kind === 'highlight' ? 'Date' : 'Target date (optional)'}
              required={draft.kind === 'highlight'}
              value={draft.date}
              set={(date) => {
                set({ ...draft, date });
              }}
            />
          )}
          {draft.kind === 'step' && exists && (
            <label class="field">
              <span class="field-label">Timeline position</span>
              <select
                class="input"
                value={position}
                onChange={(e) => {
                  setPosition(Number(e.currentTarget.value));
                }}
              >
                {s.items
                  .filter((i) => i.kind === 'step')
                  .map((i, n) => (
                    <option key={i.id} value={n}>
                      {n + 1}
                    </option>
                  ))}
              </select>
            </label>
          )}
          {draft.kind === 'risk' && (
            <Ratings item={draft} set={set} fields={['severity', 'likelihood', 'urgency']} />
          )}
          {rated && (
            <>
              <label class="field">
                <span class="field-label">Mitigation</span>
                <textarea
                  class="textarea"
                  rows={2}
                  maxLength={10000}
                  value={draft.mitigation}
                  data-testid="mitigation"
                  onInput={(e) => {
                    set({ ...draft, mitigation: e.currentTarget.value });
                  }}
                />
              </label>
              {draft.mitigation.trim() && (
                <Ratings item={draft} set={set} fields={['effectiveness', 'feasibility']} />
              )}
              <p class="field-hint">
                {draft.kind === 'risk' && `Priority ${priority(draft)} of 125. `}
                {coverage(draft)
                  ? `Mitigation ${coverage(draft)} of 5, the lower of effectiveness and feasibility within the available time.`
                  : draft.kind === 'blocker'
                    ? 'You can also add a child stream after saving.'
                    : 'No mitigation yet.'}
              </p>
            </>
          )}
          {exists && draft.kind !== 'highlight' && (
            <label class="check">
              <input
                type="checkbox"
                disabled={blocked}
                data-testid="item-done"
                checked={draft.done}
                onChange={(e) => {
                  set({ ...draft, done: e.currentTarget.checked });
                }}
              />
              {draft.kind === 'daily' ? 'Stop asking this question' : 'Done'}
            </label>
          )}
          {blocked && <p>Finish the child streams first.</p>}
        </>
      )}
      {item.answers.length > 0 && (
        <details>
          <summary>Answer history</summary>
          {item.answers
            .slice()
            .reverse()
            .map((a) => (
              <p key={a.date}>
                <time>{a.date}</time> · {a.text}
              </p>
            ))}
        </details>
      )}
    </Form>
  );
}

export function Editor({ edit, close }: { readonly edit: Edit; readonly close: () => void }) {
  return edit.type === 'stream' ? <StreamForm s={edit.s} close={close} /> : <ItemForm edit={edit} close={close} />;
}
