// Versions of the orchestrator instructions (the skill a planning chat follows), so the Chats tab can
// compare what a chat cost before and after each change. The dates and notes below are examples:
// replace them with your own. A new version is one new line: set the previous line's `to` and add the next.
// `from` / `to` are SAST dates; `to` is exclusive; null means open-ended.

export interface SkillVersion {
  v: string;
  from: string | null;
  to: string | null;
  note: string;
}

export const ORCHESTRATOR_VERSIONS: SkillVersion[] = [
  { v: 'Before', from: null, to: '2026-10-12', note: 'no orchestrator skill' },
  { v: 'v1', from: '2026-10-12', to: '2026-10-26', note: 'one goal per chat' },
  { v: 'v2', from: '2026-10-26', to: '2026-11-09', note: 'hand off to a new chat sooner' },
  { v: 'v3', from: '2026-11-09', to: '2026-11-23', note: 'fewer builder chats per goal' },
  { v: 'v4', from: '2026-11-23', to: null, note: 'only run the tests that matter' },
];
