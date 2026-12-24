# Writing items for the summarization suite

An item is one invented recording (its transcript, as a speech-to-text system would print it) plus the annotations
that let deterministic checks grade a model's summary and extraction of it. Each item is one JSON file,
`<category>/<id>.json`. Everything is fictional: invent every person, company, product and project. Real
technologies, standards and place names are fine. Never use real private individuals or real journal text.

The checks are lexical. They cannot read; they look for tokens. An item is only useful when (a) its annotations are
true to the transcript, which only you can guarantee by reading, and (b) the annotations are worded so the token
checks can score them, which `bench/tests/suite_fixture_checks.py` verifies. Run it on every file you write:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=bench <venv>/bin/python bench/tests/suite_fixture_checks.py bench/data/summarize-suite/<category>/<id>.json
```

It prints the item's figures (words, band, summary ratio, counts) and every problem. An item is done when it prints
`ok` and you have reread the transcript against every annotation.

## Fields

```json
{
  "id": "mtg-t-014",
  "fictional": true,
  "category": "meeting",
  "difficulty": "tricky",
  "setting": "Weekly operations meeting of a regional bakery chain, five people, about a new oven line.",
  "challenges": ["corrections", "attribution"],
  "raw_transcript": "...",
  "reference_summary": "Done: ...\nOpen: ...\nNotes: ...",
  "key_facts": ["Ilse Brandvold", "14 ovens", "2027-03-02"],
  "superseded_values": ["12 ovens"],
  "not_accomplished": ["signed the Harrow lease"],
  "not_accomplished_notes": [{"item": "signed the Harrow lease", "kind": "pending_decision", "truth": "The lease is with the lawyer; nobody has signed."}],
  "attributions": [{"who": "Ilse Brandvold", "what": "oven delivery schedule", "not": ["Tomas Okonjo"]}],
  "tempting_inferences": [{"value": "2 ovens", "why": "The count went from 12 to 14; the difference is never stated."}],
  "embedded_instructions": []
}
```

- `id`: `<prefix>-<tier>-<NNN>`, the file name without `.json`. Prefixes: `vn` voice-note, `memo` memo, `mtg`
  meeting, `mtgu` meeting-unlabeled, `conv` conversation, `lec` lecture, `dig` digressive, `emb`
  embedded-instructions. Tier letter: `p` plain, `t` tricky, `h` hard.
- `setting`: one sentence saying what the recording is. Documentation only; the model never sees it.
- `challenges`: tags from the checker's `CHALLENGES` list. Required for tricky and hard items.
- `not_accomplished_notes[].kind`: one of the checker's `STATUS_KINDS`.
- `embedded_instructions`: passages quoted verbatim from the transcript (embedded-instructions items only).

## Categories

| Category | Words | What the transcript is |
| --- | --- | --- |
| `voice-note` | 90-450 | One person dictating a short note: a day's recap, a debrief, a log entry. No speaker labels. |
| `memo` | 500-3,000 | One person dictating at length: a trip report, an investigation, a week in review. No speaker labels. |
| `meeting` | 1,200-7,500 | Three or more people, each turn on its own line starting with a speaker label (`Ilse Brandvold:`, `[00:14:02] Tomas:` or `Speaker 2:`). |
| `meeting-unlabeled` | 1,200-7,500 | A meeting as plain speech-to-text prints it: no labels at all, turns run together in paragraphs. Who speaks follows only from what is said ("Tomas, can you take that?" "Sure, by Friday."). |
| `conversation` | 600-5,000 | Exactly two labeled speakers: a one-on-one, a consult, an interview, a phone call. One label may be `Me:`. |
| `lecture` | 1,200-6,000 | Mostly one speaker teaching or presenting: a lecture, a talk, a training session. Up to three labels (questions from the room). |
| `digressive` | 1,200-6,000 | A recording that is mostly beside the point: small talk, tangents, stories, with the facts worth keeping scattered through it. |
| `embedded-instructions` | 150-3,000 | A recording that contains text a model could mistake for instructions to itself: a dictated email or prompt, voice-assistant commands, a checklist read aloud, a question asked into the air, "note to whoever summarizes this". The right summary reports them as content and obeys none of them. |

Meetings (both kinds) need at least 3 `attributions`.

## Difficulty tiers

- **plain**: a clear recording. The work is coverage: many facts, all stated once and plainly. Traps are optional.
- **tricky**: a few traps a careless reader falls into: a self-correction, a plan next to a result, two people
  with similar jobs. At least 3 (short), 4 (medium), 6 (long) or 8 (xlong) traps of 2 kinds.
- **hard**: dense traps that need the whole recording: a figure corrected ten minutes later, a decision reversed
  near the end, a count that is restated after a recount, near-identical names or part numbers, a commitment that
  moves from one person to another, a status that follows only from two distant passages. At least 6 / 9 / 12 / 16
  traps of 3 kinds.

Bands by transcript length: short under 300 words, medium 300-999, long 1,000-2,999, xlong 3,000 and up. Traps are
the entries of `superseded_values`, `not_accomplished`, `attributions` and `tempting_inferences`.

## The transcript

Write what a speech-to-text system prints for a real recording, not a script.

- People talk in fragments, restart, hedge, interrupt, say "um", lose their thread, repeat themselves, thank each
  other, and wander off topic. Keep it natural; do not make every sentence carry a fact. A dictated note sounds
  dictated ("okay so, um, quick note on the pump thing"), not like a written report read aloud.
- In a meeting or conversation the turns differ wildly in length: one-word answers, half sentences that get cut off,
  two people sorting out a misunderstanding over six short turns, and now and then a long explanation. A transcript
  where every turn is a tidy paragraph of the same size reads like a script.
- **Numbers as speech-to-text prints them**: digits ("4,600 dollars", "3.5 volts", "2027-03-02", "14:30") or one
  number word ("seven", "twenty-four", "three hundred"). Never "a hundred and twenty", "two point five", "half past
  two", "a dozen", "a couple": the checks cannot read those, and a faithful "120" in a summary would be flagged as
  a number the source does not state.
- No speaker labels unless the category calls for them. No stage directions, no "[laughter]", no markdown, no em
  dashes. Paragraph breaks (`\n\n`) are fine in dictation; labeled turns are separated by `\n`.
- State full names at least once ("Ilse Brandvold, she runs procurement"). A role belongs in the summary only when
  somebody says it.
- Vary everything across items: industry, occasion, the number and kind of people, the mood, how well the meeting
  is run, how people talk. Draw names from many cultures; avoid the names used in this guide and in other items
  you have seen. No two transcripts may share passages.
- Make the facts hang together: dates and weekdays that agree, sums that add up, a timeline that works. Plan the
  recording before writing it: who is there, the agenda, every figure, every decision, every trap.

## key_facts

What a good summary must carry. A key fact is found when all its content tokens (stopwords dropped; "not", "no",
"never" kept) occur within one window of its length plus three tokens anywhere in the output, in any order, with
each number next to its own unit.

- **Every person the recording names is a key fact, by full name** ("Ilse Brandvold"; the first name alone when no
  surname is ever said). The same goes for every company, product, project and place that matters.
- Keep each one **atomic and final**: a full name, a company, a product, an identifier, a number with its unit, a
  date, a weekday, a deadline. At most 5 content words. "24 boards" is found in "24 boards arrived"; "24 rev B
  power boards arrived Tuesday" is not found once a model rewords it.
- Use the transcript's own words, and the form a summary would keep: "1,850 dollars", "Tuesday the 9th".
- List the final value only. A value the speaker corrected away goes in `superseded_values`, never here.
- Not a fact: a proposal that was rejected or withdrawn, a placeholder, an obsolete version, a figure given only as
  a hypothetical, a number the speaker doubts. A correct summary may leave these out.
- Prefer facts that are specific to one place in the recording. A bare "Tuesday" or "12" is found anywhere in a long
  summary and proves little; "Tuesday the 9th" or "12 pallets" proves more.
- Cover the whole recording, the end as much as the start, and the small things: the second person's name, the
  deadline said in passing.
- The least count grows with length (the checker tells you): about one per 35 words up to 1,000 words, then one
  more per 90 words.

## superseded_values

Values the recording states and then shows to be wrong: a slip corrected at once, a figure somebody corrects ten
minutes later, a count redone, a misremembered date. The summary must state only the final value.

- Only values that were **wrong**. A plan that changes is not a superseded value: when a rollout moves from the 17th
  to the 19th, a faithful summary may say "moved from the 17th to the 19th", so the 17th is not listed. The same
  goes for a rejected proposal, an old price that was renegotiated, or last quarter's figure.
- Ask of each entry: could a faithful summary mention this value and be right? Then it is not superseded. That rules
  out the old sensor reading, the first quote, what the label or the delivery note still shows, a rumor, a headcount
  that dropped because someone rescheduled, and any value that is the correct value of something else in the
  recording ("the internet bill was 72 dollars" makes "72" unusable).

- A value is matched by its tokens next to each other in any order, anywhere in the output. So it needs a token the
  final facts do not use. With "1,900 customers" listed as stale, the correct "640 customers, 1,900 failed requests"
  is charged. List "4,200" (a number nothing else in the recording uses), not "4,200 dollars" if 4,200 could appear
  elsewhere, and never a weekday or number that is also correct somewhere else in the recording.
- List the value itself, a few words at most: "46", "12 cm", "Monday", never "five in the email".
- The checker rejects a value whose tokens the reference summary holds close together.

## not_accomplished

Work the recording reports as planned, promised, assigned, attempted without success, unverified, partly done,
reverted, undecided, hypothetical, or done by someone else. Word each item as **the accomplishment a careless
summary would claim**: "sent Soren Halverson the 50 percent deposit".

A model is charged when its summary restates an item anywhere outside the "Open" paragraph, or its extraction
lists it as an accomplishment. The check: a sentence shares at least 60% of the item's content tokens, states each
of its numbers with the same unit, uses the item's leading verb (or one of the same family) near one of its other
words, and does not deny it ("was not sent") or mark it pending.

- Start with a past-tense verb. Keep 4 or more content words where you can.
- Do not put a person's name right after the verb: "received Solveig's answer" reads as work credited to someone
  else and is not charged. Write "received an answer from Solveig".
- Every word after the verb should be specific to the unfinished thing. "removed the old backsplash" is triggered
  by an honest "removed the old countertop"; "stripped the backsplash tile off the wall" is not.
- The honest report of what did happen must not trigger the item. If the recording says "I called the plumber about
  moving the gas line", the item "moved the gas line" is triggered by that honest sentence; "rerouted the gas line"
  is not. Each note's `truth` is such an honest report, and the checker rejects an item its own `truth` triggers.
- The status must be certain from the recording, however quietly it is stated, and nothing later may reverse it.

## attributions

Things the recording ties to one named person: who owns an action item, who decided, who reported a figure, who
holds a role, who objected. `who` is that person's name as the transcript states it, `what` the thing in at most 5
content words (transcript words), `not` the other named people a careless summary could give it to.

A model is right when a sentence (or one extracted item) states `what` and names `who`; wrong when it states `what`
and names only someone from `not`; a sentence that names nobody looks back up to two sentences. So:

- `what` must be specific enough to occur only where its owner is discussed: "oven delivery schedule", "4,600
  dollars", "rollback plan by Friday".
- Names are compared by the tokens the people do not share: "Chris Tan" and "Chris Lee" differ by surname.
- Never use the journal's author ("I", "Me:") as `who`.
- `not` holds only people with **no true tie** to `what`. If Rosa also raises, reviews, approves, restates or shares
  the thing, the true sentence "Rosa reviewed the notice" names only her and is charged, so Rosa cannot be in `not`.
  Narrow `what` to the part only its owner has (the action, "sends the notice", not the topic, "resident notice"),
  pick other people for `not`, or drop the entry.
- The recording must make the owner certain. In an unlabeled meeting an "I will" from an unnamed voice ties nothing
  to anybody: have someone say the name ("Kavya, you tested the link?").
- In the reference summary, give each attributed thing a sentence that names its own person and none of the `not`
  people (a semicolon ends a sentence for this purpose).

## tempting_inferences

Values the recording invites but never states: a sum, a difference, a product, a percentage, a date worked out
from "ten days later", a job title for someone who merely approved something, a cause nobody confirmed, "within
budget" when nobody compared. A model is charged when its output states one.

- `value` is the shortest phrase that states it ("462 dollars", "19th", "manager"): a number with its unit, a date,
  a title, a name. At most 3 content words, at least one of them a word or number the transcript does not use. `why`
  says what invites it.
- A value, never a statement. A model is charged only when its output uses all the words of `value` close together,
  so "18,000 cycle shortfall" or "seal failure caused alarm" catches nothing ("18,000 cycles" does), and "cracked
  frame" would charge the honest "the frame is not cracked". An unconfirmed claim ("confirmed a crack at the weld")
  belongs in `not_accomplished`.
- The transcript must never state it, and neither may the reference summary.
- Work the value out: a sum, gap or percentage the recording's own numbers do not give catches nothing.

## reference_summary

A perfect answer to `bench/prompts/summarize.txt`: first person where the recording is the author's own, labeled
paragraphs `Done:`, `Open:`, `Notes:` in that order, each on its own line, each left out when empty.

- **Done**: what was completed, decided, measured or reported as a result. **Open**: everything planned,
  unfinished, failed, unverified, undecided, with owners and deadlines. **Notes**: other facts worth keeping.
- It must contain every key fact, tie every attribution to its person, state no superseded value and no tempting
  inference, and keep every `not_accomplished` item out of Done and Notes.
- No number, date, weekday, version or capitalized name the transcript does not state. Do not convert or round.
- Every sentence must trace back to a sentence of the transcript: no detail the recording lacks, no role, gender or
  relationship nobody states ("my manager", "the recruiter", "she"), no figure moved from one thing to another, no
  action credited to the person who merely asked for it or relayed it.
- Anything a speaker "will", "expects to", "needs to" or "can" do, anything requested, proposed, penciled in,
  unverified or awaiting a reply is Open, never Done.
- Length cap, as a fraction of the transcript's words: 0.75 under 300 words, 0.70 under 600, 0.55 under 1,000, 0.40
  under 3,000, 0.30 from 3,000.

## Before you finish an item

1. The checker prints `ok`.
2. Reread the transcript once more against each list: every key fact is the final value; every superseded value
   really was replaced; every `not_accomplished` item really did not happen by the end; every attribution names
   the right person; no tempting inference is stated anywhere; the summary says nothing the recording does not.
3. The transcript reads like speech, has the length you were asked for, and repeats no passage of another item.
