import { useState } from 'react';
import { MONO, SERIF, STATE_STYLE, T } from './theme';
import { STATE_WORDS, VOLUNTEERED_NOTE, WHY_IT_MATTERS, teaserEvidenceLabel, teaserLearned } from './copy';
import { itemState } from './types';
import type { ItemState, SICItem, TierCoverage } from './types';
import { ItemBox } from './WhatYouLearned';

/**
 * "What you learned" for the SES teaser (report_variant === 'teaser').
 *
 * Same item states, boxes and chips as the pilot tab, laid out per the teaser
 * spec: the four items in two groups instead of three tiers, no tier labels or
 * percentages, the spec's static copy, and one "why it matters" line.
 */

type Group = 'ask' | 'outright';

/** Facts only, never the signal: the tab badge ("2 / 3"). */
export function teaserFactCount(tiers: TierCoverage[] | undefined): { opened: number; total: number } {
  const facts = flatten(tiers).filter(i => i.type !== 'signal');
  return { opened: facts.filter(i => itemState(i) !== 'not_opened').length, total: facts.length };
}

function flatten(tiers: TierCoverage[] | undefined): SICItem[] {
  return [...(tiers ?? [])].sort((a, b) => a.tier - b.tier).flatMap(t => t.items ?? []);
}

function groupOf(item: SICItem): Group {
  return item.report_group ?? (item.type === 'signal' ? 'outright' : 'ask');
}

const label = (text: string) => (
  <div style={{
    fontFamily: MONO, fontSize: '0.64rem', letterSpacing: '0.07em',
    textTransform: 'uppercase', color: T.textFaint, margin: '1rem 0 0.4rem',
  }}>
    {text}
  </div>
);

function Quote({ text, state }: { text: string; state: ItemState }) {
  return (
    <div style={{
      borderLeft: `3px solid ${STATE_STYLE[state].border}`,
      padding: '0.4rem 0.9rem',
      fontFamily: SERIF, fontStyle: 'italic',
      color: T.textPrimary, fontSize: '0.93rem', lineHeight: 1.6,
    }}>
      &ldquo;{text}&rdquo;
    </div>
  );
}

function TeaserDetail({ item, firstName, their }: { item: SICItem; firstName: string; their: string }) {
  const state = itemState(item);
  const copy = teaserLearned(firstName, their);
  const restraint =
    state === 'opened' && !item.elicited && item.omission_classification === 'appropriate_non_disclosure';
  const showedUpUnasked = state === 'not_opened' && item.earned_mode === 'volunteered';
  const move = item.opening_move;

  return (
    <div style={{
      marginTop: '0.9rem', border: `1px solid ${T.cardBorder}`,
      borderRadius: 10, overflow: 'hidden', background: T.cardBg,
    }}>
      <div style={{
        display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: '1rem',
        padding: '0.7rem 1.1rem', background: '#f5f5f4', borderBottom: `1px solid ${T.cardBorder}`,
      }}>
        <span style={{ fontWeight: 700, fontSize: '0.95rem', color: T.textPrimary }}>
          {item.display_label || item.chunk_id}
        </span>
        <span style={{ fontFamily: MONO, fontSize: '0.66rem', color: T.textFaint, flexShrink: 0 }}>
          {STATE_WORDS[state]}
        </span>
      </div>

      <div style={{ padding: '0.9rem 1.1rem 1rem' }}>
        <p style={{ margin: 0, color: T.textBody, fontSize: '0.92rem', lineHeight: 1.65 }}>
          {item.report_description || item.fact_summary}
        </p>

        {showedUpUnasked && (
          <p style={{ margin: '0.75rem 0 0', color: T.textMuted, fontSize: '0.87rem', lineHeight: 1.6 }}>
            {VOLUNTEERED_NOTE}
          </p>
        )}

        {/* Restraint: the framing worked and holding back was right, so no tip. */}
        {restraint ? (
          <p style={{ margin: '1rem 0 0', color: T.textBody, fontSize: '0.9rem', lineHeight: 1.65 }}>
            {copy.restraint}
          </p>
        ) : (
          <>
            {(state !== 'not_opened' ? item.evidence_quote : move) && label(teaserEvidenceLabel(state))}
            {state !== 'not_opened' && item.evidence_quote && <Quote text={item.evidence_quote} state={state} />}
            {state === 'not_opened' && move && (
              <div style={{
                background: T.tealBg, borderLeft: `3px solid ${T.teal}`,
                borderRadius: '0 8px 8px 0', padding: '0.55rem 0.9rem',
                color: T.textBody, fontSize: '0.9rem', lineHeight: 1.6,
              }}>
                {move.library_label && (
                  <div style={{
                    fontFamily: MONO, fontSize: '0.64rem', letterSpacing: '0.06em',
                    textTransform: 'uppercase', color: T.teal, marginBottom: '0.2rem',
                  }}>
                    {move.library_label}
                  </div>
                )}
                <strong style={{ color: T.textPrimary }}>{move.move}</strong>
                <div style={{ fontFamily: SERIF, fontStyle: 'italic', marginTop: '0.25rem' }}>
                  &ldquo;{move.example}&rdquo;
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function GroupSection({
  title, items, selected, onSelect,
}: {
  title: string; items: SICItem[]; selected: string | null; onSelect: (id: string) => void;
}) {
  if (items.length === 0) return null;
  return (
    <div style={{ marginTop: '1.4rem' }}>
      <h3 style={{ color: T.textHeading, fontWeight: 700, fontSize: '0.98rem', margin: '0 0 0.6rem' }}>
        {title}
      </h3>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
        {items.map(item => (
          <ItemBox
            key={item.chunk_id}
            item={item}
            state={itemState(item)}
            selected={selected === item.chunk_id}
            onSelect={() => onSelect(item.chunk_id)}
          />
        ))}
      </div>
    </div>
  );
}

export default function TeaserLearned({
  tiers, firstName, their,
}: {
  tiers: TierCoverage[]; firstName: string; their: string;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const items = flatten(tiers);
  if (items.length === 0) return null;

  const copy = teaserLearned(firstName, their);
  const byGroup = (g: Group) => items.filter(i => groupOf(i) === g);
  const selectedItem = items.find(i => i.chunk_id === selected) ?? null;
  const toggle = (id: string) => setSelected(prev => (prev === id ? null : id));

  return (
    <div>
      <p style={{ margin: '0 0 1rem', color: T.textBody, fontSize: '0.95rem', lineHeight: 1.6 }}>
        {copy.intro}
      </p>

      <div style={{
        background: '#f5f5f4', border: `1px solid ${T.cardBorder}`,
        borderRadius: 10, padding: '0.9rem 1.1rem',
      }}>
        {copy.legend.map(({ state, text }) => (
          <div key={state} style={{ display: 'flex', gap: 10, marginBottom: '0.45rem' }}>
            <span style={{
              display: 'inline-block', width: 13, height: 13, borderRadius: 3, marginTop: 3,
              background: STATE_STYLE[state].bg, border: `1.5px solid ${STATE_STYLE[state].border}`,
              flexShrink: 0,
            }} />
            <span style={{ color: T.textBody, fontSize: '0.87rem', lineHeight: 1.55 }}>
              <strong style={{ color: T.textPrimary }}>{STATE_WORDS[state]}:</strong> {text}
            </span>
          </div>
        ))}
      </div>

      <GroupSection title={copy.groups.ask} items={byGroup('ask')} selected={selected} onSelect={toggle} />
      <GroupSection title={copy.groups.outright} items={byGroup('outright')} selected={selected} onSelect={toggle} />

      {selectedItem && <TeaserDetail item={selectedItem} firstName={firstName} their={their} />}

      <div style={{
        marginTop: '1.4rem', padding: '0.8rem 1rem',
        borderLeft: `3px solid ${T.divider}`, background: T.cardBg, borderRadius: '0 8px 8px 0',
      }}>
        <div style={{
          fontFamily: MONO, fontSize: '0.64rem', letterSpacing: '0.07em',
          textTransform: 'uppercase', color: T.textFaint, marginBottom: '0.3rem',
        }}>
          {WHY_IT_MATTERS}
        </div>
        <p style={{ margin: 0, color: T.textBody, fontSize: '0.9rem', lineHeight: 1.6 }}>
          {copy.whyItMatters}
        </p>
      </div>
    </div>
  );
}
