import type { JSX } from 'preact';
import { useId } from 'preact/hooks';

const PINES: readonly (readonly [number, number, number])[] = [
  [329, 112, 12], [346, 110, 18], [359, 112, 11],
  [687, 105, 19], [702, 104, 26], [718, 106, 17],
  [756, 105, 31], [775, 107, 22], [791, 108, 14],
  [831, 116, 25], [851, 118, 36], [873, 119, 22],
];

/** A miniature landscape printed across the journal's cover. */
export function JournalLandscape(): JSX.Element {
  const id = useId();
  const fade = `${id}-fade`;
  const edge = `${id}-edge`;
  return (
    <svg class="journal-landscape" viewBox="0 0 900 120" preserveAspectRatio="xMidYMax meet" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient id={fade}>
          <stop offset="0" stop-color="white" stop-opacity="0" />
          <stop offset="0.3" stop-color="white" />
          <stop offset="1" stop-color="white" />
        </linearGradient>
        <mask id={edge}>
          <rect width="900" height="120" fill={`url(#${fade})`} />
        </mask>
      </defs>
      <g mask={`url(#${edge})`}>
        <g class="day-only">
          <circle cx="603" cy="35" r="23" fill="var(--sky-disc)" />
          <g fill="none" stroke="var(--sky-detail)" stroke-width="0.8" stroke-linecap="round">
            <path d="M350 25h44m9 0h17M386 30h55m-7 5h20M673 16h31m8 0h17M697 21h55" />
            <path d="M459 21q5-5 10 0 5-5 10 0M492 30q4-4 8 0 4-4 8 0" />
          </g>
        </g>
        <g class="night-only" fill="var(--sky-detail)">
          <path d="M613 12a22 22 0 1 0 17 34 20 20 0 0 1-17-34Z" fill="var(--sky-disc)" />
          <circle cx="343" cy="31" r="0.8" /><circle cx="390" cy="13" r="1" />
          <circle cx="446" cy="24" r="0.7" /><circle cx="477" cy="10" r="0.9" />
          <circle cx="532" cy="15" r="0.65" /><circle cx="566" cy="7" r="0.8" />
          <circle cx="656" cy="18" r="0.8" /><circle cx="689" cy="33" r="0.7" />
          <circle cx="730" cy="11" r="0.9" /><circle cx="774" cy="22" r="0.65" />
          <circle cx="815" cy="12" r="0.8" /><circle cx="861" cy="31" r="0.7" />
        </g>
        <path d="M102 119 184 96 214 99 270 76 299 87 332 65 356 72 393 39 408 45 435 28 461 45 480 39 521 65 546 56 576 71 608 51 624 59 651 41 685 64 714 58 746 76 782 60 815 78 848 66 900 86V120Z" fill="var(--ridge-far)" />
        <g fill="none" stroke="var(--sky)" stroke-width="0.7" opacity="0.6" stroke-linecap="round">
          <path d="m435 30-8 22-17 18m24-30-4 21-11 14m19-33 5 14 19 15m-65-29-7 18-16 12m29-23-2 13-13 14m262-34-8 20-19 16m28-27 3 15 14 15" />
          <path d="m339 71 9 8 19 4m115-37 10 13 22 14m100-16-7 13-13 12m-312 1-14 12m526-28-9 16-16 11" />
        </g>
        <path d="M0 120 85 113 143 116 201 101 232 107 276 94 299 99 325 85 348 92 384 81 413 88 447 65 459 70 488 48 504 57 525 52 555 78 572 75 609 96 639 92 675 100 714 89 746 97 779 88 814 100 856 94 900 108V120Z" fill="var(--ridge-mid)" />
        <g fill="none" stroke="var(--ridge-far)" stroke-width="0.8" stroke-linecap="round">
          <path d="m488 50-11 27-25 19m36-37-7 24-18 14m30-33-3 21-13 14m19-33 7 21 26 18m-23-37 4 15 15 12m-77-23-8 19-20 13m-59-21 15 8 17 1m125-15 13 14 20 9" />
          <path d="m346 97 35-6 25 8m-74 5 48-7 17 5m218 4 26-6 27 8m39-7 17-5 21 6m52 4 20-9 25 8" />
        </g>
        <path d="M0 120 104 117 184 119 238 114 290 117 342 106 381 110 425 103 467 107 509 100 552 110 595 106 632 112 670 102 708 103 744 96 781 104 817 107 855 112 900 110V120Z" fill="var(--ridge-near)" />
        <g fill="var(--ridge-ink)">
          {PINES.map(([x, y, height]) => (
            <path key={x} d={`M${x} ${y - height}l${-height * 0.16} ${height * 0.3}h${height * 0.08}l${-height * 0.18} ${height * 0.26}h${height * 0.1}l${-height * 0.23} ${height * 0.3}h${height * 0.35}V${y}h${height * 0.08}v${-height * 0.14}h${height * 0.35}l${-height * 0.23} ${-height * 0.3}h${height * 0.1}l${-height * 0.18} ${-height * 0.26}h${height * 0.08}Z`} />
          ))}
        </g>
        <g fill="none" stroke="var(--ridge-ink)" stroke-width="0.7" stroke-linecap="round" opacity="0.55">
          <path d="m279 119 48-5m-6 4 37-3m33-2 22-2m15 6 33-3m23-7 23-2m30 9 31 1m22 1 21-3m36 7 24-3m33-5 30-3m5 6 19-2m47 3 25 2" />
        </g>
      </g>
    </svg>
  );
}
