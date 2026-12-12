import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import Settings from '@part/src/Settings';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { root: Root; host: HTMLElement }[] = [];

const HOUR_MS = 60 * 60 * 1000;

function ago(ms: number): string {
  return new Date(Date.now() - ms).toISOString();
}

function providerList(
  label: string,
  modelIds: string[],
  refreshedAt: string | null,
  thinkingLevels: string[] = ['default', 'high'],
): Record<string, unknown> {
  return {
    label,
    models: modelIds.map((id) => ({
      id,
      label: id,
      thinking_levels: thinkingLevels,
      context_window: null,
    })),
    error: null,
    hint: null,
    refreshed_at: refreshedAt,
    // the stale flag agrees with refreshed_at and provider_max_age_seconds (3600) of settingsBody
    stale: refreshedAt === null || Date.now() - new Date(refreshedAt).getTime() > HOUR_MS,
  };
}

type Workflow = { adapter: string; model: string; thinking_level: string };

function settingsBody(
  providers: Record<string, unknown>,
  workflows: Record<string, Workflow>,
): Record<string, unknown> {
  const labels: Record<string, string> = {};
  const full: Record<string, unknown> = {};
  for (const [type, workflow] of Object.entries(workflows)) {
    labels[type] = type === 'chat' ? 'Chat' : 'Requirements';
    full[type] = { ...workflow, compaction_tokens: 48000 };
  }
  return {
    workflows: full,
    agent: { contract_embed_chars: 32000, agents_md_chars: 32000 },
    workflow_labels: labels,
    providers,
    openai_endpoint: { display_name: null },
    provider_max_age_seconds: 3600,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

type Backend = {
  /** Every refresh the tab made: a GET /api/settings/providers or a GET /api/settings?refresh=true. */
  providerCalls: () => number;
  /** Answers the pending refresh calls with the refreshed provider lists. */
  answerProviders: (providers: Record<string, unknown>) => Promise<void>;
};

/**
 * Fakes fetch: a plain GET /api/settings answers `settings` at once. A refresh, either form of
 * it (GET /api/settings/providers, answered with the providers object, or GET /api/settings with
 * refresh=true, answered with the whole settings body), waits until the test answers it
 * (`answerProviders`). The global skills section gets an empty list.
 */
function stubBackend(settings: Record<string, unknown>): Backend {
  let calls = 0;
  const waiting: ((providers: Record<string, unknown>) => Response)[] = [];
  const holdRefresh = (answer: (providers: Record<string, unknown>) => Response) => {
    calls += 1;
    return new Promise<Response>((resolve) => {
      waiting.push((providers) => {
        const response = answer(providers);
        resolve(response);
        return response;
      });
    });
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const href = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const url = new URL(href, 'http://localhost');
      if (url.pathname === '/api/settings/providers') {
        return holdRefresh((providers) => jsonResponse(providers));
      }
      if (url.pathname === '/api/settings') {
        const flag = url.searchParams.get('refresh');
        if (flag === 'true' || flag === '1') {
          return holdRefresh((providers) => jsonResponse({ ...settings, providers }));
        }
        return jsonResponse(settings);
      }
      if (url.pathname === '/api/skills') return jsonResponse([]);
      return jsonResponse({ detail: 'not found' }, 404);
    }),
  );
  return {
    providerCalls: () => calls,
    answerProviders: async (providers) => {
      await act(async () => {
        for (const answer of waiting.splice(0)) answer(providers);
        await new Promise((r) => setTimeout(r, 20));
      });
    },
  };
}

async function until(condition: () => boolean, what: string, timeoutMs = 3000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`timed out: ${what}`);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
  }
}

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 150));
  });
}

async function renderSettings(): Promise<HTMLElement> {
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  mounted.push({ root, host });
  await act(async () => {
    root.render(createElement(Settings));
  });
  await until(() => host.querySelectorAll('select').length > 0, 'the Settings tab was not shown');
  return host;
}

function unmountAll(): Promise<void> {
  return act(async () => {
    for (const { root, host } of mounted.splice(0)) {
      root.unmount();
      host.remove();
    }
  });
}

function selects(host: HTMLElement): HTMLSelectElement[] {
  return Array.from(host.querySelectorAll('select'));
}

function selectedValues(host: HTMLElement): string[] {
  return selects(host).map((s) => s.value);
}

function optionValues(host: HTMLElement): string[] {
  return selects(host).flatMap((s) => Array.from(s.options).map((o) => o.value));
}

function selectOffering(host: HTMLElement, optionValue: string): HTMLSelectElement {
  const found = selects(host).find((s) => Array.from(s.options).some((o) => o.value === optionValue));
  if (!found) throw new Error(`no selection offers ${optionValue}`);
  return found;
}

async function choose(select: HTMLSelectElement, value: string): Promise<void> {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!;
    setter.call(select, value);
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

function buttonWithText(host: HTMLElement, text: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button')).find((b) =>
    (b.textContent ?? '').includes(text),
  );
  if (!found) throw new Error(`no "${text}" button`);
  return found;
}

function selectionText(select: HTMLSelectElement): string {
  return Array.from(select.selectedOptions)
    .map((o) => o.textContent ?? '')
    .join(' ');
}

/**
 * The largest element that holds `inside` but not `outside`: the part of the tab that belongs to
 * the workflow of `inside` alone (its row), whatever the markup around the selections is.
 */
function workflowRegion(inside: HTMLElement, outside: HTMLElement): HTMLElement {
  let region = inside;
  while (region.parentElement && !region.parentElement.contains(outside)) {
    region = region.parentElement;
  }
  return region;
}

function loadingIndicators(host: HTMLElement): Element[] {
  return Array.from(host.querySelectorAll('[role="status"]')).filter((el) =>
    (el.textContent ?? '').includes('Loading'),
  );
}

const CHAT_ON_PI: Record<string, Workflow> = {
  chat: { adapter: 'pi', model: 'pi-a', thinking_level: 'high' },
};

beforeEach(() => {
  vi.useRealTimers();
});

afterEach(async () => {
  await unmountAll();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Settings tab refreshes stale stored provider lists in the background', () => {
  test('shows the stored lists first, then replaces them with the refresh answer', async () => {
    // requirement: FR-304
    const backend = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a', 'pi-old'], ago(2 * HOUR_MS)),
          claude: providerList('Claude', ['sonnet'], ago(2 * HOUR_MS)),
        },
        CHAT_ON_PI,
      ),
    );

    const host = await renderSettings();
    await until(() => backend.providerCalls() === 1, 'the stale lists were not refreshed');

    // the tab is up with the stored lists while the refresh is still running
    expect(optionValues(host)).toContain('pi-old');
    expect(optionValues(host)).not.toContain('pi-new');

    await backend.answerProviders({
      pi: providerList('Pi', ['pi-a', 'pi-new'], ago(0)),
      claude: providerList('Claude', ['sonnet'], ago(0)),
    });

    await until(() => optionValues(host).includes('pi-new'), 'the refreshed list was not displayed');
    expect(optionValues(host)).not.toContain('pi-old');
    expect(backend.providerCalls()).toBe(1);
  });

  test('refreshes only when a stored list is older than the maximum age', async () => {
    // requirement: FR-304
    const fresh = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a'], ago(5 * 60 * 1000)),
          claude: providerList('Claude', ['sonnet'], ago(5 * 60 * 1000)),
        },
        CHAT_ON_PI,
      ),
    );
    await renderSettings();
    await settle();
    expect(fresh.providerCalls()).toBe(0);
    await unmountAll();
    vi.unstubAllGlobals();

    const stale = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a'], ago(5 * 60 * 1000)),
          claude: providerList('Claude', ['sonnet'], ago(HOUR_MS + 5 * 60 * 1000)),
        },
        CHAT_ON_PI,
      ),
    );
    await renderSettings();
    await until(() => stale.providerCalls() === 1, 'a list older than the maximum age was not refreshed');
  });

  test('shows every workflow\'s saved adapter, model and thinking level while the refresh has not finished', async () => {
    // requirement: TR-23
    const backend = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a', 'pi-b'], ago(3 * HOUR_MS)),
          claude: providerList('Claude', ['sonnet'], ago(3 * HOUR_MS), ['default', 'low']),
        },
        {
          chat: { adapter: 'pi', model: 'pi-b', thinking_level: 'high' },
          requirements: { adapter: 'claude', model: 'sonnet', thinking_level: 'low' },
        },
      ),
    );

    const host = await renderSettings();
    await until(() => backend.providerCalls() === 1, 'the stale lists were not refreshed');

    // the refresh never answers: what the tab shows comes from the stored lists
    const values = selectedValues(host);
    for (const expected of ['pi', 'pi-b', 'high', 'claude', 'sonnet', 'low']) {
      expect(values).toContain(expected);
    }
    expect(host.textContent ?? '').not.toContain('Not Available');
  });
});

describe('Settings tab wording for selections that are not offered', () => {
  test('shows Not Available, never (unavailable), for a model that is not offered', async () => {
    // requirement: FR-305
    stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a'], ago(60 * 1000)),
          claude: providerList('Claude', ['sonnet'], ago(60 * 1000)),
        },
        { chat: { adapter: 'pi', model: 'pi-gone', thinking_level: 'high' } },
      ),
    );

    const host = await renderSettings();
    await settle();

    const text = host.textContent ?? '';
    expect(text).toContain('Not Available');
    expect(text).not.toContain('(unavailable)');
  });

  test('shows Not Available, never (unavailable), for a thinking level that is not offered', async () => {
    // requirement: FR-305
    stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a'], ago(60 * 1000)),
          claude: providerList('Claude', ['sonnet'], ago(60 * 1000)),
        },
        { chat: { adapter: 'pi', model: 'pi-a', thinking_level: 'ultra' } },
      ),
    );

    const host = await renderSettings();
    await settle();

    const text = host.textContent ?? '';
    expect(text).toContain('Not Available');
    expect(text).not.toContain('(unavailable)');
  });
});

describe('Settings tab when a refresh drops the selected model', () => {
  test('shows Not Available and blocks saving until an offered model is chosen', async () => {
    // requirement: FR-306, TR-24
    const backend = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a', 'pi-b'], ago(2 * HOUR_MS)),
          claude: providerList('Claude', ['sonnet'], ago(5 * 60 * 1000)),
        },
        CHAT_ON_PI,
      ),
    );

    const host = await renderSettings();
    await until(() => backend.providerCalls() === 1, 'the stale list was not refreshed');
    expect(host.textContent ?? '').not.toContain('Not Available');

    await backend.answerProviders({
      pi: providerList('Pi', ['pi-b', 'pi-c'], ago(0)),
      claude: providerList('Claude', ['sonnet'], ago(5 * 60 * 1000)),
    });

    await until(
      () => (host.textContent ?? '').includes('Not Available'),
      'the model that the refreshed list dropped was not shown as Not Available',
    );
    expect(host.textContent ?? '').not.toContain('(unavailable)');
    expect(buttonWithText(host, 'Save settings').disabled).toBe(true);

    await choose(selectOffering(host, 'pi-b'), 'pi-b');

    await until(
      () => !buttonWithText(host, 'Save settings').disabled,
      'Save settings stayed disabled after choosing a model the refreshed list offers',
    );
    expect(host.textContent ?? '').not.toContain('Not Available');
  });
});

describe('Settings tab while no list is stored for a provider', () => {
  test('opens at once with a loading indicator, Not Available and saving blocked until the list arrives', async () => {
    // requirement: FR-308
    const backend = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', [], null),
          claude: providerList('Claude', ['sonnet'], ago(60 * 1000)),
        },
        {
          chat: { adapter: 'pi', model: 'pi-a', thinking_level: 'high' },
          requirements: { adapter: 'claude', model: 'sonnet', thinking_level: 'default' },
        },
      ),
    );

    // the refresh has not answered, yet the tab is shown
    const host = await renderSettings();
    await until(() => backend.providerCalls() === 1, 'the missing list was not fetched');

    // the workflow on the provider with no stored list: its model selection and its
    // thinking-level selection both show Not Available
    const unavailable = selects(host).filter((s) => selectionText(s).includes('Not Available'));
    expect(unavailable.length, 'the model and the thinking level of the workflow must both show Not Available').toBe(2);
    expect(host.textContent ?? '').not.toContain('(unavailable)');

    // the workflow on the provider whose list is stored keeps its selections
    const storedModel = selects(host).find((s) => s.value === 'sonnet');
    expect(storedModel, 'the workflow on the stored list keeps its model').toBeDefined();
    expect(selectionText(storedModel!)).not.toContain('Not Available');

    // the loading indicator is on that provider's workflow, together with its two selections
    const region = workflowRegion(unavailable[0], storedModel!);
    expect(unavailable.every((s) => region.contains(s))).toBe(true);
    expect(loadingIndicators(region).length).toBeGreaterThan(0);
    expect(buttonWithText(host, 'Save settings').disabled).toBe(true);

    await backend.answerProviders({
      pi: providerList('Pi', ['pi-a'], ago(0)),
      claude: providerList('Claude', ['sonnet'], ago(60 * 1000)),
    });

    await until(() => loadingIndicators(host).length === 0, 'the loading indicator stayed');
    expect(host.textContent ?? '').not.toContain('Not Available');
    expect(optionValues(host)).toContain('pi-a');
  });
});

describe('Refresh provider options button', () => {
  test('discovers at once whatever the age of the lists and shows the answer', async () => {
    // requirement: FR-310, FR-305
    const backend = stubBackend(
      settingsBody(
        {
          pi: providerList('Pi', ['pi-a'], ago(60 * 1000)),
          claude: providerList('Claude', ['sonnet'], ago(60 * 1000)),
        },
        CHAT_ON_PI,
      ),
    );

    const host = await renderSettings();
    await settle();
    expect(backend.providerCalls()).toBe(0);

    await act(async () => {
      buttonWithText(host, 'Refresh provider options').click();
    });
    await until(() => backend.providerCalls() === 1, 'the button did not refresh at once');

    await backend.answerProviders({
      pi: providerList('Pi', ['pi-z'], ago(0)),
      claude: providerList('Claude', ['sonnet'], ago(0)),
    });

    await until(() => optionValues(host).includes('pi-z'), 'the answer\'s list was not displayed');
    // the saved model is not in the answer's list
    expect(host.textContent ?? '').toContain('Not Available');
    expect(host.textContent ?? '').not.toContain('(unavailable)');
    expect(buttonWithText(host, 'Save settings').disabled).toBe(true);
  });
});
