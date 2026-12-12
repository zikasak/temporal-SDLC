import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import Settings from '@part/src/Settings';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { root: Root; host: HTMLElement }[] = [];

const TYPES = [
  'chat',
  'requirements',
  'requirements_review',
  'api_design',
  'implementation',
  'test_generation',
  'diagnosis',
  'documentation',
  'review',
  'routing',
];

const LABELS: Record<string, string> = {
  chat: 'Chat assistant',
  requirements: 'Requirements interviewer',
  requirements_review: 'Requirements reviewer',
  api_design: 'API designer',
  implementation: 'Implementation agent',
  test_generation: 'Test generation agent',
  diagnosis: 'Diagnosis agent',
  documentation: 'Documentation agent',
  review: 'Code reviewer',
  routing: 'Routing agent',
};

interface Model {
  id: string;
  label: string;
  thinking_levels: string[];
  context_window: number | null;
}

interface ProviderBody {
  label: string;
  models: Model[];
  error: string | null;
  hint: string | null;
  refreshed_at: string | null;
}

function model(id: string, label: string, levels: string[] = ['default', 'low', 'high']): Model {
  return { id, label, thinking_levels: levels, context_window: null };
}

const PI_ALPHA = model('pi-alpha', 'Pi Alpha');
const PI_BETA = model('pi-beta', 'Pi Beta');
const PI_GAMMA = model('pi-gamma', 'Pi Gamma');
const PI_DELTA = model('pi-delta', 'Pi Delta');
const CLAUDE_SONNET = model('claude-sonnet', 'Claude Sonnet', ['default', 'high']);
const CLAUDE_OPUS = model('claude-opus', 'Claude Opus', ['default', 'high']);

function minutesAgo(minutes: number): string {
  return new Date(Date.now() - minutes * 60_000).toISOString();
}

function piList(models: Model[], refreshedAt: string | null): ProviderBody {
  return { label: 'Pi Agent', models, error: null, hint: null, refreshed_at: refreshedAt };
}

function claudeList(models: Model[], refreshedAt: string | null): ProviderBody {
  return { label: 'Claude Code', models, error: null, hint: null, refreshed_at: refreshedAt };
}

interface Selection {
  adapter: string;
  model: string;
  thinking_level: string;
}

function settingsBody(
  providers: Record<string, ProviderBody>,
  options: { maxAge?: number; chat?: Partial<Selection> } = {},
): Record<string, unknown> {
  const workflows: Record<string, unknown> = {};
  for (const type of TYPES) {
    let selection: Selection = { adapter: 'pi', model: 'pi-beta', thinking_level: 'default' };
    if (type === 'chat') {
      selection = { adapter: 'pi', model: 'pi-alpha', thinking_level: 'high', ...options.chat };
    }
    if (type === 'requirements') {
      selection = { adapter: 'claude', model: 'claude-sonnet', thinking_level: 'default' };
    }
    workflows[type] = { ...selection, compaction_tokens: 48000 };
  }
  return {
    workflows,
    agent: { contract_embed_chars: 32000, agents_md_chars: 32000 },
    workflow_labels: LABELS,
    providers,
    openai_endpoint: { display_name: null },
    provider_max_age_seconds: options.maxAge ?? 3600,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const PLAIN_SETTINGS = '/api/settings';
const REFRESH_SETTINGS = '/api/settings?refresh=true';
const REFRESH_PROVIDERS = '/api/settings/providers';

interface Deferred {
  /** Answers the call: the providers object, or the whole settings body for a settings refresh. */
  resolve: (providers: Record<string, ProviderBody>) => void;
}

interface FakeApi {
  /** Every request made, in order: '/api/settings', '/api/settings?refresh=true', ... */
  paths: string[];
  /**
   * How many background/manual refresh requests were made: GET /api/settings/providers or
   * GET /api/settings?refresh=true (either way of asking for a refresh counts).
   */
  refreshCalls: () => number;
  /** Answers the n-th (0-based) refresh request, whichever form it took. */
  answerProviders: (n: number, providers: Record<string, ProviderBody>) => void;
}

function isStale(providers: Record<string, ProviderBody>, maxAgeSeconds: number): boolean {
  return Object.values(providers).some(
    (p) => p.refreshed_at === null || Date.now() - Date.parse(p.refreshed_at) > maxAgeSeconds * 1000,
  );
}

/**
 * Fakes fetch: GET /api/settings answers the stored settings (with a `stale` flag consistent with
 * refreshed_at and provider_max_age_seconds, at the top level and on each provider); a refresh,
 * asked either as GET /api/settings/providers or as GET /api/settings?refresh=true, waits until
 * the test answers it; GET /api/skills answers [].
 */
function stubApi(initial: Record<string, unknown>): FakeApi {
  const paths: string[] = [];
  const pending: Deferred[] = [];
  let current = initial;

  const body = (): Record<string, unknown> => {
    const providers = current.providers as Record<string, ProviderBody>;
    const maxAge = current.provider_max_age_seconds as number;
    const withFlags: Record<string, unknown> = {};
    for (const [name, p] of Object.entries(providers)) {
      withFlags[name] = { ...p, stale: isStale({ [name]: p }, maxAge) };
    }
    return { ...current, providers: withFlags, stale: isStale(providers, maxAge) };
  };

  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const url = new URL(raw, 'http://localhost');
      const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
      const refresh = ['true', '1'].includes(url.searchParams.get('refresh') ?? '');
      if (url.pathname === '/api/settings' && method === 'GET') {
        paths.push(refresh ? REFRESH_SETTINGS : PLAIN_SETTINGS);
        if (!refresh) return Promise.resolve(jsonResponse(body()));
        return new Promise<Response>((resolve) => {
          pending.push({
            resolve: (providers) => {
              current = { ...current, providers };
              resolve(jsonResponse(body()));
            },
          });
        });
      }
      paths.push(url.pathname);
      if (url.pathname === REFRESH_PROVIDERS) {
        return new Promise<Response>((resolve) => {
          pending.push({
            resolve: (providers) => {
              current = { ...current, providers };
              resolve(jsonResponse(providers));
            },
          });
        });
      }
      if (url.pathname === '/api/skills') return Promise.resolve(jsonResponse([]));
      return Promise.resolve(jsonResponse({ detail: 'not found' }, 404));
    }),
  );
  return {
    paths,
    refreshCalls: () => paths.filter((p) => p === REFRESH_SETTINGS || p === REFRESH_PROVIDERS).length,
    answerProviders: (n, providers) => {
      const call = pending[n];
      if (!call) throw new Error(`no refresh request ${n} is waiting`);
      call.resolve(providers);
    },
  };
}

async function renderSettings(): Promise<HTMLElement> {
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  mounted.push({ root, host });
  await act(async () => {
    root.render(createElement(Settings));
  });
  return host;
}

async function unmountAll(): Promise<void> {
  for (const { root, host } of mounted.splice(0)) {
    await act(async () => root.unmount());
    host.remove();
  }
}

async function tick(ms = 25): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
}

/** Polls (bounded) until `condition` holds; fails the test saying what did not happen. */
async function waitFor(condition: () => boolean, what: string, timeoutMs = 2500): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`timed out: ${what}`);
    await tick();
  }
}

function selectsOf(host: HTMLElement): HTMLSelectElement[] {
  return Array.from(host.querySelectorAll('select'));
}

function selectedInfo(select: HTMLSelectElement): string {
  const option = select.selectedOptions[0];
  return `${select.value}|${option?.textContent ?? ''}`;
}

function optionTexts(host: HTMLElement): string[] {
  return Array.from(host.querySelectorAll('option')).map((o) => o.textContent ?? '');
}

function offers(host: HTMLElement, label: string): boolean {
  return optionTexts(host).some((t) => t.includes(label));
}

function selectionsInclude(host: HTMLElement, ...needles: string[]): boolean {
  return selectsOf(host).some((s) => {
    const info = selectedInfo(s);
    return needles.some((n) => info.includes(n));
  });
}

/** An option whose value equals `needle`, or whose text contains it (case-insensitively). */
function matchesOption(o: HTMLOptionElement, needle: string): boolean {
  return o.value === needle || (o.textContent ?? '').toLowerCase().includes(needle.toLowerCase());
}

function findSelect(
  host: HTMLElement,
  selected: (s: HTMLSelectElement) => boolean,
  offeredLabel: string,
): HTMLSelectElement | undefined {
  return selectsOf(host).find(
    (s) => selected(s) && Array.from(s.options).some((o) => matchesOption(o, offeredLabel)),
  );
}

async function choose(select: HTMLSelectElement, optionLabel: string): Promise<void> {
  const option = Array.from(select.options).find((o) => matchesOption(o, optionLabel));
  if (!option) throw new Error(`the select has no option "${optionLabel}"`);
  await act(async () => {
    select.value = option.value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

function buttonNamed(host: HTMLElement, text: string): HTMLButtonElement {
  const button = Array.from(host.querySelectorAll('button')).find((b) =>
    (b.textContent ?? '').includes(text),
  );
  if (!button) throw new Error(`no button "${text}"`);
  return button;
}

function loadingIndicators(host: HTMLElement): HTMLElement[] {
  return Array.from(host.querySelectorAll<HTMLElement>('[role="status"]')).filter((e) =>
    (e.textContent ?? '').includes('Loading'),
  );
}

beforeEach(() => {
  vi.useRealTimers();
});

afterEach(async () => {
  await unmountAll();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const SLOW = 15_000;

describe('Settings tab: refresh of stale stored provider lists', () => {
  test(
    'shows the stored lists, then asks for the providers in the background and replaces the displayed lists with the answer',
    async () => {
      // requirement: FR-304
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(180)),
          claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(180)),
        }),
      );
      const host = await renderSettings();

      await waitFor(() => offers(host, 'Pi Alpha'), 'the stored lists were not displayed');
      await waitFor(
        () => api.refreshCalls() === 1,
        'no background refresh call (GET /api/settings/providers or GET /api/settings?refresh=true)',
      );
      // The stored lists were fetched (and shown) before the refresh was asked for.
      const firstRefresh = api.paths.findIndex((p) => p !== PLAIN_SETTINGS && p !== '/api/skills');
      expect(api.paths.indexOf(PLAIN_SETTINGS)).toBeLessThan(firstRefresh);
      // The refresh has not answered yet: the stored lists are still what is displayed.
      expect(offers(host, 'Pi Gamma')).toBe(false);

      api.answerProviders(0, {
        pi: piList([PI_ALPHA, PI_BETA, PI_GAMMA], minutesAgo(0)),
        claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(0)),
      });
      await waitFor(() => offers(host, 'Pi Gamma'), 'the displayed lists were not replaced by the refresh');
      expect(api.refreshCalls()).toBe(1);
    },
    SLOW,
  );

  test(
    'refreshes when only one of the stored lists is older than the maximum age',
    async () => {
      // requirement: FR-304
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(1)),
          claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(180)),
        }),
      );
      const host = await renderSettings();

      await waitFor(() => offers(host, 'Pi Alpha'), 'the stored lists were not displayed');
      await waitFor(
        () => api.refreshCalls() === 1,
        'no background call although the Claude list is older than the maximum age',
      );
    },
    SLOW,
  );

  test(
    'follows the maximum age the answer carries: no refresh while the lists are younger, a refresh once they are older',
    async () => {
      // requirement: FR-304
      // Lists 5 minutes old against a maximum age of 10 minutes: no call.
      const fresh = stubApi(
        settingsBody(
          {
            pi: piList([PI_ALPHA, PI_BETA], minutesAgo(5)),
            claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(5)),
          },
          { maxAge: 600 },
        ),
      );
      const freshHost = await renderSettings();
      await waitFor(() => offers(freshHost, 'Pi Alpha'), 'the stored lists were not displayed');
      await tick(300);
      expect(fresh.refreshCalls()).toBe(0);
      await unmountAll();
      vi.unstubAllGlobals();

      // Lists 20 minutes old against the same maximum age (younger than the default hour): a call.
      const stale = stubApi(
        settingsBody(
          {
            pi: piList([PI_ALPHA, PI_BETA], minutesAgo(20)),
            claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(20)),
          },
          { maxAge: 600 },
        ),
      );
      const staleHost = await renderSettings();
      await waitFor(() => offers(staleHost, 'Pi Alpha'), 'the stored lists were not displayed');
      await waitFor(
        () => stale.refreshCalls() === 1,
        'no background call for lists older than the maximum age',
      );
    },
    SLOW,
  );

  test(
    'displays every workflow\'s saved adapter, model and thinking level from the stored lists while the background refresh has not finished',
    async () => {
      // requirement: TR-23, FR-304
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(180)),
          claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(180)),
        }),
      );
      const host = await renderSettings();

      await waitFor(() => api.refreshCalls() === 1, 'the background refresh was not started');
      // The refresh is still pending (never answered): everything below comes from the stored lists.
      for (const label of Object.values(LABELS)) {
        expect(host.textContent ?? '').toContain(label);
      }
      expect(selectionsInclude(host, 'pi-alpha', 'Pi Alpha')).toBe(true);
      expect(selectionsInclude(host, 'pi-beta', 'Pi Beta')).toBe(true);
      expect(selectionsInclude(host, 'claude-sonnet', 'Claude Sonnet')).toBe(true);
      expect(selectsOf(host).some((s) => s.value === 'pi' || selectedInfo(s).includes('Pi Agent'))).toBe(true);
      expect(
        selectsOf(host).some((s) => s.value === 'claude' || selectedInfo(s).includes('Claude Code')),
      ).toBe(true);
      expect(selectsOf(host).some((s) => s.value === 'high')).toBe(true);
      expect(host.textContent ?? '').not.toContain('Not Available');
    },
    SLOW,
  );
});

describe('Settings tab: entries that are not offered', () => {
  test(
    'shows "Not Available" and never "(unavailable)" for a model the lists do not offer',
    async () => {
      // requirement: FR-305
      stubApi(
        settingsBody(
          {
            pi: piList([PI_ALPHA, PI_BETA], minutesAgo(1)),
            claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(1)),
          },
          { chat: { model: 'pi-removed' } },
        ),
      );
      const host = await renderSettings();

      await waitFor(
        () => (host.textContent ?? '').includes('Not Available'),
        'the missing model was not shown as "Not Available"',
      );
      expect(host.textContent ?? '').not.toContain('(unavailable)');
      expect(host.innerHTML).not.toContain('(unavailable)');
    },
    SLOW,
  );

  test(
    'shows "Not Available" and never "(unavailable)" for a thinking level the model does not offer',
    async () => {
      // requirement: FR-305
      stubApi(
        settingsBody(
          {
            pi: piList([PI_ALPHA, PI_BETA], minutesAgo(1)),
            claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(1)),
          },
          { chat: { thinking_level: 'ultra' } },
        ),
      );
      const host = await renderSettings();

      await waitFor(
        () => (host.textContent ?? '').includes('Not Available'),
        'the missing thinking level was not shown as "Not Available"',
      );
      expect(host.textContent ?? '').not.toContain('(unavailable)');
      expect(host.innerHTML).not.toContain('(unavailable)');
    },
    SLOW,
  );
});

describe('Settings tab: a refresh that drops a selection', () => {
  test(
    'a refresh without the selected model shows "Not Available", blocks saving until an offered model is chosen',
    async () => {
      // requirement: FR-306, TR-24
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(180)),
          claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(180)),
        }),
      );
      const host = await renderSettings();
      await waitFor(() => api.refreshCalls() === 1, 'the background refresh was not started');

      // An edit of the chat's thinking level makes the form dirty; the stored lists offer everything.
      const thinking = findSelect(host, (s) => s.value === 'high', 'low');
      if (!thinking) throw new Error('no thinking level select showing "high"');
      await choose(thinking, 'low');
      expect(host.textContent ?? '').not.toContain('Not Available');
      expect(buttonNamed(host, 'Save settings').disabled).toBe(false);

      // The refresh answers a Pi list without the chat's model pi-alpha.
      api.answerProviders(0, {
        pi: piList([PI_BETA, PI_GAMMA], minutesAgo(0)),
        claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(0)),
      });
      await waitFor(() => offers(host, 'Pi Gamma'), 'the refreshed lists were not displayed');
      await waitFor(
        () => (host.textContent ?? '').includes('Not Available'),
        'the dropped model was not shown as "Not Available"',
      );
      expect(host.textContent ?? '').not.toContain('(unavailable)');
      expect(buttonNamed(host, 'Save settings').disabled).toBe(true);

      // Choosing a model the refreshed list offers enables saving again.
      const model = findSelect(host, (s) => selectedInfo(s).includes('Not Available'), 'Pi Gamma');
      if (!model) throw new Error('no model select showing "Not Available"');
      await choose(model, 'Pi Gamma');
      await waitFor(
        () => !buttonNamed(host, 'Save settings').disabled,
        '"Save settings" stayed disabled after choosing an offered model',
      );
      expect(host.textContent ?? '').not.toContain('Not Available');
    },
    SLOW,
  );
});

describe('Settings tab: no stored list yet', () => {
  test(
    'opens at once with a loading indicator and "Not Available" for the provider without a list, blocks saving until a list is stored',
    async () => {
      // requirement: FR-308
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(1)),
          claude: claudeList([], null),
        }),
      );
      const host = await renderSettings();

      // The tab is shown while the refresh runs.
      await waitFor(() => api.refreshCalls() === 1, 'the refresh of the missing list was not started');
      expect(host.textContent ?? '').toContain(LABELS.chat);
      expect(loadingIndicators(host).length).toBeGreaterThan(0);
      expect(host.textContent ?? '').toContain('Not Available');
      expect(host.textContent ?? '').not.toContain('(unavailable)');

      // An edit elsewhere makes the form dirty, yet saving stays blocked.
      const thinking = findSelect(host, (s) => s.value === 'high', 'low');
      if (!thinking) throw new Error('no thinking level select showing "high"');
      await choose(thinking, 'low');
      expect(buttonNamed(host, 'Save settings').disabled).toBe(true);

      // Once a list is stored (the refresh answers), the loading indicator and the blocks go.
      api.answerProviders(0, {
        pi: piList([PI_ALPHA, PI_BETA], minutesAgo(0)),
        claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(0)),
      });
      await waitFor(
        () => !(host.textContent ?? '').includes('Not Available'),
        '"Not Available" stayed after the list was stored',
      );
      expect(loadingIndicators(host).length).toBe(0);
      await waitFor(
        () => !buttonNamed(host, 'Save settings').disabled,
        '"Save settings" stayed disabled after the list was stored',
      );
    },
    SLOW,
  );
});

describe('Settings tab: Refresh provider options button', () => {
  test(
    'discovers at once whatever the age of the lists and shows the answer',
    async () => {
      // requirement: FR-310
      const api = stubApi(
        settingsBody({
          pi: piList([PI_ALPHA, PI_BETA], minutesAgo(180)),
          claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(180)),
        }),
      );
      const host = await renderSettings();

      // The background refresh answers; every list is now as young as can be.
      await waitFor(() => api.refreshCalls() === 1, 'the background refresh was not started');
      api.answerProviders(0, {
        pi: piList([PI_ALPHA, PI_BETA, PI_GAMMA], minutesAgo(0)),
        claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(0)),
      });
      await waitFor(() => offers(host, 'Pi Gamma'), 'the background refresh answer was not displayed');

      // The button still asks for the providers at once.
      await act(async () => {
        buttonNamed(host, 'Refresh provider options').click();
      });
      await waitFor(
        () => api.refreshCalls() === 2,
        'the button did not ask for a refresh (GET /api/settings?refresh=true) although the lists are young',
      );
      api.answerProviders(1, {
        pi: piList([PI_ALPHA, PI_BETA, PI_GAMMA, PI_DELTA], minutesAgo(0)),
        claude: claudeList([CLAUDE_SONNET, CLAUDE_OPUS], minutesAgo(0)),
      });
      await waitFor(() => offers(host, 'Pi Delta'), 'the answer of the button was not displayed');
    },
    SLOW,
  );
});
