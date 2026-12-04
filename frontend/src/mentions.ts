import uFuzzy from "@leeoniya/ufuzzy";
import { useCallback, useEffect, useSyncExternalStore } from "react";
import { isObject, readBody, errorMessage } from "./api";

/** What a mention can name: a file or folder of the session's repository checkout, or a
 * skill its model gets. A folder's `value` ends in "/". */
export type MentionTarget =
  | { kind: "file"; value: string }
  | { kind: "folder"; value: string }
  | { kind: "skill"; value: string; description?: string; source?: string };

export type MentionSkill = { name: string; description: string; source: string };

/** The session's mention index, as GET /mentions/{session_id} lists it, with the
 * folders its files are in. */
export type MentionIndex = {
  commit: string;
  files: string[];
  truncated: boolean;
  skills: MentionSkill[];
  folders: string[];
  /** Every file and folder path, and every skill name, for resolving tokens. */
  fileSet: Set<string>;
  folderSet: Set<string>;
  skillMap: Map<string, MentionSkill>;
};

export type MentionIndexState =
  | { status: "idle" | "loading" }
  | { status: "ready"; index: MentionIndex }
  /** No checkout on the server yet: asked again the next time it is needed. */
  | { status: "not-ready" }
  | { status: "error"; message: string };

const SKILL_PREFIX = "skill:";
// The characters a sentence puts after a word, which an unquoted token drops when the
// rest of it names something.
const TRAILING = /[.,;:!?)]$/;
// A token: "@", then a quoted or unquoted target; it starts the text or follows
// whitespace or "(", so an e-mail address is no mention.
const TOKEN = /(^|[\s(])@((?:skill:)?(?:`[^`\n]+`|[^\s`]+))/g;
/** How long a ready index is used before the next need fetches it again: a session's
 * checkout can be updated to a later commit. */
const MAX_AGE_MS = 60_000;
export const MAX_RESULTS = 50;

/** The token that mentions `target`, quoted in backticks when it holds whitespace. */
export function formatMention(target: Pick<MentionTarget, "kind" | "value">): string {
  const quote = (text: string) => (/\s/.test(text) ? `\`${text}\`` : text);
  return target.kind === "skill"
    ? `@${SKILL_PREFIX}${quote(target.value)}`
    : `@${quote(target.value)}`;
}

/** Whether `target` can be written as a token at all: a backtick cannot be quoted. */
export function mentionable(value: string): boolean {
  return !value.includes("`") && !value.includes("\n");
}

function unquote(text: string): { value: string; quoted: boolean } {
  return text.length > 1 && text.startsWith("`") && text.endsWith("`")
    ? { value: text.slice(1, -1), quoted: true }
    : { value: text, quoted: false };
}

/** The target a token's text (after its "@") names in `index`; null for none. */
function resolveToken(raw: string, index: MentionIndex): MentionTarget | null {
  if (raw.startsWith(SKILL_PREFIX)) {
    const skill = index.skillMap.get(unquote(raw.slice(SKILL_PREFIX.length)).value);
    return skill
      ? { kind: "skill", value: skill.name, description: skill.description, source: skill.source }
      : null;
  }
  const { value } = unquote(raw);
  if (value.endsWith("/")) return index.folderSet.has(value) ? { kind: "folder", value } : null;
  return index.fileSet.has(value) ? { kind: "file", value } : null;
}

export type MentionSegment = { text: string; target?: MentionTarget };

/** `text` cut into plain text and the mentions in it that name something in `index`. A
 * token that names nothing, such as a file a later checkout removed, stays plain text. */
export function parseMentions(text: string, index: MentionIndex | null): MentionSegment[] {
  if (!index || !text.includes("@")) return [{ text }];
  const segments: MentionSegment[] = [];
  let last = 0;
  for (const match of text.matchAll(TOKEN)) {
    const start = match.index + match[1].length;
    let raw = match[2];
    let target = resolveToken(raw, index);
    // An unquoted token followed by punctuation: drop it while the rest names nothing.
    while (!target && !raw.endsWith("`") && TRAILING.test(raw) && raw.length > 1) {
      raw = raw.slice(0, -1);
      target = resolveToken(raw, index);
    }
    if (!target) continue;
    if (start > last) segments.push({ text: text.slice(last, start) });
    segments.push({ text: text.slice(start, start + 1 + raw.length), target });
    last = start + 1 + raw.length;
  }
  if (last < text.length) segments.push({ text: text.slice(last) });
  return segments.length ? segments : [{ text }];
}

function buildIndex(body: unknown): MentionIndex {
  if (!isObject(body) || !Array.isArray(body.files) || !Array.isArray(body.skills))
    throw new Error("The backend returned an unexpected mention index.");
  const files = body.files.filter((item): item is string => typeof item === "string");
  const skills = body.skills.filter((item): item is MentionSkill => (
    isObject(item) && typeof item.name === "string" && typeof item.description === "string" &&
    typeof item.source === "string"));
  const folderSet = new Set<string>();
  for (const path of files) {
    for (let cut = path.indexOf("/"); cut !== -1; cut = path.indexOf("/", cut + 1)) {
      folderSet.add(path.slice(0, cut + 1));
    }
  }
  return {
    commit: typeof body.commit === "string" ? body.commit : "",
    files,
    truncated: body.truncated === true,
    skills,
    folders: [...folderSet].sort(),
    fileSet: new Set(files),
    folderSet,
    skillMap: new Map(skills.map((skill) => [skill.name, skill])),
  };
}

type Entry = { state: MentionIndexState; fetchedAt: number; request?: Promise<void> };
const entries = new Map<string, Entry>();
const listeners = new Set<() => void>();
const IDLE: MentionIndexState = { status: "idle" };

function setEntry(session: string, entry: Entry) {
  entries.set(session, entry);
  for (const listener of listeners) listener();
}

/** Fetch the session's index unless a recent one is held or a request is under way. */
export function loadMentionIndex(session: string): Promise<void> {
  const entry = entries.get(session);
  if (entry?.request) return entry.request;
  if (entry?.state.status === "ready" && Date.now() - entry.fetchedAt < MAX_AGE_MS)
    return Promise.resolve();
  const request = (async () => {
    let state: MentionIndexState;
    try {
      const response = await fetch(`/api/mentions/${encodeURIComponent(session)}`);
      const body = await readBody(response);
      if (response.status === 409) state = { status: "not-ready" };
      else if (!response.ok) state = { status: "error", message: errorMessage(body, response.status) };
      else state = { status: "ready", index: buildIndex(body) };
    } catch (caught) {
      state = { status: "error", message: caught instanceof Error ? caught.message : "Could not list the files." };
    }
    // A failed refresh keeps the index already held, so chips stay chips.
    const previous = entries.get(session)?.state;
    if (state.status !== "ready" && previous?.status === "ready") state = previous;
    setEntry(session, { state, fetchedAt: Date.now() });
  })();
  const previous = entries.get(session);
  setEntry(session, {
    state: previous?.state.status === "ready" ? previous.state : { status: "loading" },
    fetchedAt: previous?.fetchedAt ?? 0,
    request,
  });
  return request;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The session's mention index (none for an empty `session`) and `load`, which fetches
 * it when it is not held or has aged. With `eager` it is loaded as soon as it is used. */
export function useMentionIndex(session: string | undefined, eager = false) {
  const state = useSyncExternalStore(
    subscribe, () => (session ? entries.get(session)?.state ?? IDLE : IDLE));
  const load = useCallback(() => {
    if (session) void loadMentionIndex(session);
  }, [session]);
  useEffect(() => {
    if (eager) load();
  }, [eager, load]);
  return { state, load };
}

const fuzzy = new uFuzzy({ intraIns: Infinity, interIns: Infinity });

function basename(path: string) {
  const trimmed = path.endsWith("/") ? path.slice(0, -1) : path;
  return trimmed.slice(trimmed.lastIndexOf("/") + 1);
}

function rank(haystack: string[], query: string): number[] {
  const [idxs, info, order] = fuzzy.search(haystack, query, 0, 1000);
  if (!idxs) return [];
  const ranked = info && order ? order.map((at) => info.idx[at]) : idxs;
  const needle = query.toLowerCase();
  // A match in the name comes before one only elsewhere in the path; ties keep the
  // fuzzy order, then the shorter path.
  const score = (path: string) => (basename(path).toLowerCase().includes(needle) ? 0 : 1);
  return ranked
    .map((idx, position) => ({ idx, position, score: score(haystack[idx]) }))
    .sort((a, b) => a.score - b.score || (info ? a.position - b.position
      : haystack[a.idx].length - haystack[b.idx].length))
    .map((item) => item.idx);
}

/** The targets `query` (the text typed after "@") matches, at most MAX_RESULTS, grouped
 * as skills, folders, files. An empty query lists the skills and the top level. */
export function searchMentions(index: MentionIndex, query: string): MentionTarget[] {
  const skills = index.skills.filter((skill) => mentionable(skill.name));
  const folders = index.folders.filter(mentionable);
  const files = index.files.filter(mentionable);
  const skillTarget = (skill: MentionSkill): MentionTarget => ({
    kind: "skill", value: skill.name, description: skill.description, source: skill.source,
  });
  let found: MentionTarget[];
  const text = query.trim();
  if (!text) {
    const top = (path: string) => !path.slice(0, -1).includes("/");
    found = [
      ...skills.map(skillTarget),
      ...folders.filter(top).map((value): MentionTarget => ({ kind: "folder", value })),
      ...files.filter((path) => !path.includes("/")).map((value): MentionTarget => ({ kind: "file", value })),
    ];
  } else {
    const skillQuery = text.startsWith(SKILL_PREFIX) ? text.slice(SKILL_PREFIX.length) : text;
    const matchedSkills = skillQuery
      ? rank(skills.map((skill) => skill.name), skillQuery).map((idx) => skillTarget(skills[idx]))
      : skills.map(skillTarget);
    if (text.startsWith(SKILL_PREFIX)) return matchedSkills.slice(0, MAX_RESULTS);
    found = [
      ...matchedSkills.slice(0, 10),
      ...rank(folders, text).slice(0, 15).map((idx): MentionTarget => ({ kind: "folder", value: folders[idx] })),
      ...rank(files, text).slice(0, MAX_RESULTS).map((idx): MentionTarget => ({ kind: "file", value: files[idx] })),
    ];
  }
  return found.slice(0, MAX_RESULTS);
}

/** The "@" token being typed at `caret` in `text`: where it starts and what follows the
 * "@" so far; null when the caret is not in one. A quoted token is done once closed. */
export function activeMention(text: string, caret: number): { start: number; query: string } | null {
  const before = text.slice(0, caret);
  const at = before.lastIndexOf("@");
  if (at === -1) return null;
  if (at > 0 && !/[\s(]/.test(before[at - 1])) return null;
  const typed = before.slice(at + 1);
  if (/[\s`]/.test(typed.replace(/^(skill:)?`[^`\n]*$/, ""))) return null;
  return { start: at, query: typed.replace(/`/g, "") };
}
