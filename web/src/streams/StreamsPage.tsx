import { useState } from 'preact/hooks';
import { ErrorNotice } from '../components/ErrorNotice';
import { today } from '../state/view';
import { page } from '../state/route';
import { showEntry } from '../state/entry-modal';
import { Editor, createStream, type Edit } from './Editor';
import { Review } from './Suggestions';
import {
  checkIns,
  coverage,
  labels,
  names,
  newItem,
  openStream,
  priority,
  ready,
  refreshStreams,
  selected,
  sectionByStream,
  showSection,
  streamError,
  streams,
  unavailable,
  type Stream,
  type Item,
  type Kind,
} from './model';
import './streams.css';

export function DailyPrompt() {
  const [edit, setEdit] = useState<Edit | null>(null);
  const [dismissed, setDismissed] = useState('');
  const due = checkIns(streams.value, today.value);
  const first = due[0];
  return (
    <>
      {first && dismissed !== today.value && (
        <aside class="stream-prompt" data-testid="daily-prompt">
          <div class="stream-grow">
            <button
              class="link-button"
              onClick={() => {
                showSection(first.s.id, 'daily');
                openStream(first.s.id);
              }}
            >
              {first.s.title}
            </button>
            <span>
              {' '}
              <span class="stream-separator">· </span>
              {due.length} check-in{due.length === 1 ? '' : 's'} due
            </span>
            <p title={first.item.text}>{first.item.text}</p>
          </div>
          <button
            class="button button-small"
            data-testid="answer-now"
            onClick={() => {
              setEdit({ type: 'answer', ...first });
            }}
          >
            Answer
          </button>
          <button
            class="button button-small"
            title="Hide reminders until tomorrow or the next app launch"
            onClick={() => {
              setDismissed(today.value);
            }}
          >
            Later
          </button>
        </aside>
      )}
      {edit && (
        <Editor
          edit={edit}
          close={() => {
            setEdit(null);
          }}
        />
      )}
      {page.value !== 'streams' && streamError.value && (
        <ErrorNotice
          compact
          error={streamError.value}
          onRetry={refreshStreams}
          onDismiss={() => {
            streamError.value = null;
          }}
        />
      )}
    </>
  );
}

function Progress({ s }: { readonly s: Stream }) {
  const steps = s.items.filter((i) => i.kind === 'step');
  const paused = s.breaks.find((b) => b.start <= today.value && today.value <= b.end);
  const blockers = s.items.filter((i) => i.kind === 'blocker' && !i.done);
  return (
    <div class="stream-meta">
      {s.complete ? (
        <span class="stream-done">Complete</span>
      ) : (
        <>
          {paused && <span class="stream-attention">Unavailable through {paused.end}</span>}
          {steps.length > 0 && (
            <span>
              {steps.filter((i) => i.done).length} of {steps.length} steps
            </span>
          )}
          {blockers.length > 0 && (
            <span class="stream-attention">
              {blockers.length} open blocker{blockers.length === 1 ? '' : 's'}
            </span>
          )}
          {s.due && (
            <time class={s.due < today.value || unavailable(s, s.due) ? 'stream-attention' : ''}>
              Due {s.due}
              {unavailable(s, s.due) ? ' · unavailable' : ''}
            </time>
          )}
        </>
      )}
    </div>
  );
}

type SetEdit = (e: Edit) => void;
function Branches({ s, item, edit }: { readonly s: Stream; readonly item: Item; readonly edit: SetEdit }) {
  const branches = streams.value.filter((c) => c.parent_id === s.id && c.parent_item_id === item.id);
  return (
    <>
      {branches.map((child) => (
        <div key={child.id} class={child.complete ? 'stream-branch joined' : 'stream-branch'}>
          <button
            class="button"
            data-testid="child-stream"
            onClick={() => {
              openStream(child.id);
            }}
          >
            <span>{child.title}</span>
            <Progress s={child} />
            <span class="branch-track" aria-hidden="true">
              {child.items
                .filter((i) => i.kind === 'step')
                .map((i) => (
                  <span key={i.id} class={i.done ? 'joined' : ''} title={i.text} />
                ))}
            </span>
          </button>
        </div>
      ))}
      {!item.done && !s.complete && (
        <button
          class="button button-small"
          data-testid="new-child"
          onClick={() => {
            edit(createStream(s.id, item.id));
          }}
        >
          Add child stream
        </button>
      )}
    </>
  );
}

function Timeline({ s, edit }: { readonly s: Stream; readonly edit: SetEdit }) {
  const steps = s.items.filter((i) => i.kind === 'step');
  const current = steps.find((i) => !i.done);
  if (!steps.length)
    return (
      <p class="stream-empty">
        Add the first step toward this objective. Each step can branch into its own streams.
      </p>
    );
  return (
    <ol class="stream-track" aria-label="Steps in order">
      {steps.map((i, n) => (
        <li key={i.id} class={i.done ? 'finished' : current === i ? 'current' : ''}>
          <button
            class="stream-step"
            data-testid="stream-step"
            onClick={() => {
              edit({ type: 'item', s, item: i });
            }}
          >
            <span class="stream-index">
              {String(n + 1).padStart(2, '0')} · {i.done ? 'Done' : current === i ? 'Next' : 'Planned'}
            </span>
            <strong>{i.text}</strong>
            {i.date && (
              <time class={unavailable(s, i.date) || (!i.done && i.date < today.value) ? 'stream-attention' : ''}>
                {i.date}
                {unavailable(s, i.date) ? ' · unavailable' : ''}
              </time>
            )}
          </button>
          <Branches s={s} item={i} edit={edit} />
        </li>
      ))}
    </ol>
  );
}

const sections = {
  timeline: { label: 'Timeline', kinds: ['step'] },
  work: { label: 'Work', kinds: ['todo', 'question', 'highlight'] },
  daily: { label: 'Check-ins', kinds: ['daily'] },
  risks: { label: 'Risks & blockers', kinds: ['risk', 'blocker'] },
  journal: { label: 'Journal', kinds: [] },
} as const satisfies Record<string, { readonly label: string; readonly kinds: readonly Kind[] }>;
type Tab = keyof typeof sections;
const tabs = Object.keys(sections) as Tab[];

function ListItem({ s, i, edit }: { readonly s: Stream; readonly i: Item; readonly edit: SetEdit }) {
  const answered = i.answers.some((a) => a.date === today.value);
  const last = i.answers.at(-1);
  const rated = i.kind === 'risk' || i.kind === 'blocker';
  return (
    <article class="stream-row" data-testid={`item-${i.kind}`}>
      <div class="stream-line">
        <div class="stream-grow">
          <div class="stream-meta">
            <span>{names[i.kind]}</span>
            {i.done ? (
              <span class="stream-done">{i.kind === 'daily' ? 'Retired' : 'Done'}</span>
            ) : (
              answered && <span class="stream-done">Answered today</span>
            )}
            {i.date && (
              <time class={unavailable(s, i.date) ? 'stream-attention' : ''}>
                {i.date}
                {unavailable(s, i.date) ? ' · unavailable' : ''}
              </time>
            )}
            {i.kind === 'risk' && (
              <span title={`Severity ${i.severity} × likelihood ${i.likelihood} × urgency ${i.urgency}`}>
                Priority {priority(i)}/125
              </span>
            )}
            {rated && (
              <span
                class={coverage(i) < 3 ? 'stream-attention' : ''}
                title={`Effectiveness ${i.effectiveness}, feasibility in time ${i.feasibility}`}
              >
                {coverage(i) ? `Mitigation ${coverage(i)}/5` : 'No mitigation'}
              </span>
            )}
          </div>
          <p class="stream-prose">{i.text}</p>
          {rated && i.mitigation && <p>{i.mitigation}</p>}
          {last && (
            <p>
              <time>{last.date}</time> · {last.text}
            </p>
          )}
        </div>
        {i.kind === 'daily' && !i.done && !s.complete && !unavailable(s, today.value) && (
          <button
            class="button button-small"
            onClick={() => {
              edit({ type: 'answer', s, item: i });
            }}
          >
            {answered ? 'Edit answer' : 'Answer'}
          </button>
        )}
        <button
          class="button button-small"
          data-testid="edit-item"
          onClick={() => {
            edit({ type: 'item', s, item: i });
          }}
        >
          Edit
        </button>
      </div>
      {i.kind === 'blocker' && <Branches s={s} item={i} edit={edit} />}
    </article>
  );
}

function Detail({ s, edit }: { readonly s: Stream; readonly edit: SetEdit }) {
  const section = sectionByStream.value.get(s.id) ?? 'step';
  const tab =
    section === 'journal'
      ? 'journal'
      : (tabs.find((key) => sections[key].kinds.some((k) => k === section)) ?? 'timeline');
  const [review, setReview] = useState(false);
  const parent = streams.value.find((v) => v.id === s.parent_id);
  const journal = s.links
    .slice()
    .reverse()
    .sort((a, b) =>
      (labels.value.get(b.entry_id)?.entry_date ?? '').localeCompare(
        labels.value.get(a.entry_id)?.entry_date ?? '',
      ),
    );
  const kinds: readonly Kind[] = sections[tab].kinds;
  const items = s.items
    .filter((i) => kinds.includes(i.kind))
    .sort(
      (a, b) =>
        Number(a.done) - Number(b.done) ||
        (a.kind === 'risk' && b.kind === 'risk'
          ? priority(b) - priority(a)
          : kinds.indexOf(a.kind) - kinds.indexOf(b.kind)) ||
        b.date.localeCompare(a.date),
    );
  const add = (kind: Kind) => {
    edit({ type: 'item', s, item: newItem(kind) });
  };
  return (
    <>
      <header class="stream-bar">
        <button
          class="button button-small"
          data-testid="all-streams"
          onClick={() => {
            openStream('');
          }}
        >
          All streams
        </button>
        {parent && (
          <button
            class="button button-small stream-parent"
            data-testid="parent-stream"
            title={parent.title}
            onClick={() => {
              openStream(parent.id);
            }}
          >
            Parent · {parent.title}
          </button>
        )}
        <div class="stream-grow" />
        <button
          class="button button-small"
          data-testid="edit-stream"
          onClick={() => {
            edit({ type: 'stream', s });
          }}
        >
          Edit stream
        </button>
        {!s.complete && (
          <button
            class="button button-primary"
            data-testid="add-item"
            onClick={() => {
              add(kinds[0] ?? 'step');
            }}
          >
            Add item
          </button>
        )}
      </header>
      <div class="stream-scroll" key={s.id}>
        <section class="stream-heading">
          <div class="stream-line">
            <h1 class="stream-grow">{s.title}</h1>
            {!s.complete && (
              <button
                class="button button-small"
                data-testid="review-stream"
                onClick={() => {
                  setReview(true);
                }}
              >
                Suggest questions & risks
              </button>
            )}
          </div>
          <p class="stream-prose">{s.objective}</p>
          <Progress s={s} />
        </section>
        <nav class="stream-tabs" aria-label="Stream sections">
          {tabs.map((key) => (
            <button
              key={key}
              data-testid={`tab-${key}`}
              aria-pressed={tab === key}
              onClick={() => {
                showSection(s.id, sections[key].kinds[0] ?? 'journal');
              }}
            >
              {sections[key].label}
            </button>
          ))}
        </nav>
        <section class="stream-content">
          {tab === 'timeline' ? (
            <Timeline s={s} edit={edit} />
          ) : tab === 'journal' ? (
            <>
              {!s.links.length && (
                <p class="stream-empty">Link an entry from the journal to record progress here.</p>
              )}
              {journal.map((link) => (
                <article class="stream-row stream-line" key={link.entry_id}>
                  <div class="stream-grow">
                    <time>{labels.value.get(link.entry_id)?.entry_date}</time>
                    <strong> · {labels.value.get(link.entry_id)?.title ?? 'Journal entry'}</strong>
                    {link.note && <p class="stream-prose">{link.note}</p>}
                  </div>
                  <button
                    class="button button-small"
                    data-testid="linked-entry"
                    onClick={() => {
                      showEntry(link.entry_id, {
                        newestFirst: journal.map((l) => l.entry_id),
                        previews: new Map(),
                        filters: {},
                        complete: true,
                      });
                    }}
                  >
                    Open entry
                  </button>
                </article>
              ))}
            </>
          ) : (
            <>
              {!s.complete && (
                <div class="stream-actions">
                  {kinds.map((k) => (
                    <button
                      key={k}
                      class="button button-small"
                      data-testid={`add-${k}`}
                      onClick={() => {
                        add(k);
                      }}
                    >
                      Add {names[k].toLowerCase()}
                    </button>
                  ))}
                </div>
              )}
              {items.map((i) => (
                <ListItem key={i.id} i={i} s={s} edit={edit} />
              ))}
            </>
          )}
        </section>
      </div>
      {review && (
        <Review
          s={s}
          close={() => {
            setReview(false);
          }}
          accept={(item) => {
            setReview(false);
            edit({ type: 'item', s, item });
          }}
        />
      )}
    </>
  );
}

export function StreamsPage() {
  const [edit, setEdit] = useState<Edit | null>(null);
  const [completed, setCompleted] = useState(false);
  const current = streams.value.find((s) => s.id === selected.value);
  const visible = streams.value.filter((s) => s.complete === completed);
  return (
    <main class="page streams" data-testid="streams-page">
      {streamError.value && <ErrorNotice error={streamError.value} onRetry={refreshStreams} />}
      {current ? (
        <Detail s={current} key={current.id} edit={setEdit} />
      ) : (
        <>
          <header class="stream-bar">
            <h1 class="stream-grow">Streams</h1>
            {(completed || streams.value.some((s) => s.complete)) && (
              <button
                class="button button-small"
                data-testid="toggle-complete"
                onClick={() => {
                  setCompleted(!completed);
                }}
              >
                {completed ? 'View active' : 'View completed'}
              </button>
            )}
            <button
              class="button button-primary"
              disabled={!ready.value}
              data-testid="new-stream"
              onClick={() => {
                setEdit(createStream());
              }}
            >
              New stream
            </button>
          </header>
          <div class="stream-scroll">
            {ready.value && !visible.length && (
              <p class="stream-empty">
                {completed
                  ? 'No completed streams.'
                  : 'Create a stream to track an objective and the steps that lead to it.'}
              </p>
            )}
            {visible.map((s) => {
              const parent = streams.value.find((v) => v.id === s.parent_id);
              const next = s.items.find((i) => i.kind === 'step' && !i.done);
              return (
                <button
                  class="stream-summary"
                  key={s.id}
                  data-testid="stream-row"
                  onClick={() => {
                    openStream(s.id);
                  }}
                >
                  <div class="stream-grow">
                    {parent && <small>Part of {parent.title}</small>}
                    <h2>{s.title}</h2>
                    <p>{s.objective}</p>
                    {next && <p class="stream-next">Next · {next.text}</p>}
                  </div>
                  <Progress s={s} />
                </button>
              );
            })}
          </div>
        </>
      )}
      {edit && (
        <Editor
          edit={edit}
          close={() => {
            setEdit(null);
          }}
        />
      )}
    </main>
  );
}
