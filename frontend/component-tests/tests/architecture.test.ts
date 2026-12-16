import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import Architecture from '@part/src/Architecture';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { root: Root; host: HTMLElement }[] = [];
const SESSION_ID = 'arch-1';
const SESSION_PATH = `/api/architecture/sessions/${SESSION_ID}`;
const WAIT_TEXT = 'Starting the API design…';

function architectureSession(overrides: Record<string, unknown>): Record<string, unknown> {
  return {
    session_id: SESSION_ID,
    source_session_id: 'req-1',
    status: 'completed',
    kind: 'new_service',
    messages: [
      { role: 'user', content: 'Draft the architecture.' },
      { role: 'assistant', content: 'Here is the architecture.' },
    ],
    requirements: [],
    lookup_requirements: [],
    architecture: null,
    structure: null,
    skip_declined: false,
    document: { document_id: 'doc-1', filename: 'architecture.md', revision: 1 },
    error: null,
    task_flow_id: 'task-flow-1',
    problems: [],
    api_design_session_id: null,
    http_surface: false,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Fakes fetch: the architecture session answers `session`, every other call is an error. */
function stubFetch(session: Record<string, unknown>): string[] {
  const urls: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const method = (init?.method ?? (typeof input === 'object' && 'method' in input ? input.method : 'GET')).toUpperCase();
      if (method === 'GET' && url.includes(SESSION_PATH)) {
        urls.push(url);
        return jsonResponse(session);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    }),
  );
  return urls;
}

async function flush(): Promise<void> {
  for (let i = 0; i < 5; i += 1) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
  }
}

async function renderPanel(): Promise<HTMLElement> {
  window.history.replaceState(null, '', `/?mode=architecture&session_id=${SESSION_ID}`);
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  mounted.push({ root, host });
  await act(async () => {
    root.render(createElement(Architecture));
  });
  await flush();
  return host;
}

function taskFlowLink(host: HTMLElement, href: string): HTMLAnchorElement | undefined {
  return Array.from(host.querySelectorAll('a')).find((a) => a.getAttribute('href') === href);
}

/**
 * The panel's session details already hold a link to the task flow, so a link anywhere in the
 * panel proves nothing: the link onward has to sit together with the "no HTTP surface" explanation
 * (inside the deepest element stating it, or within two ancestors of it) and be an additional anchor.
 */
function expectLinkWithExplanation(host: HTMLElement, href: string): void {
  const matching = Array.from(host.querySelectorAll('*')).filter((el) => /no http surface/i.test(el.textContent ?? ''));
  const explanation = matching.find((el) => !Array.from(el.children).some((c) => matching.includes(c)));
  expect(explanation).toBeDefined();
  let container: Element | null = explanation ?? null;
  let found = false;
  for (let depth = 0; container && depth <= 2 && !found; depth += 1) {
    found = Array.from(container.querySelectorAll('a')).some((a) => a.getAttribute('href') === href);
    container = container.parentElement;
  }
  expect(found).toBe(true);
  const all = Array.from(host.querySelectorAll('a')).filter((a) => a.getAttribute('href') === href);
  expect(all.length).toBeGreaterThanOrEqual(2);
}

const SKIPPED_API_DESIGN = /api design[^.]*skipped|skipped[^.]*api design/i;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  // jsdom lacks window.matchMedia, which the panel calls while rendering.
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    addListener: () => undefined,
    removeListener: () => undefined,
    dispatchEvent: () => false,
  }));
});

afterEach(async () => {
  for (const { root, host } of mounted.splice(0)) {
    await act(async () => root.unmount());
    host.remove();
  }
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.history.replaceState(null, '', '/');
});

describe('Architecture panel of a project without an HTTP surface', () => {
  test('a completed session with http_surface false neither shows the API design wait nor polls again', async () => {
    // requirement: FR-354, FR-355, FR-362
    const urls = stubFetch(architectureSession({ status: 'completed', http_surface: false }));

    const host = await renderPanel();
    expect(urls.length).toBeGreaterThanOrEqual(1);
    expect(host.textContent).not.toContain(WAIT_TEXT);

    const callsAfterAnswer = urls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_000);
    });
    await flush();

    expect(urls.length).toBe(callsAfterAnswer);
    expect(host.textContent).not.toContain(WAIT_TEXT);
  });

  test('a skipped session with http_surface false neither shows the API design wait nor polls again', async () => {
    // requirement: FR-355, FR-362
    const urls = stubFetch(architectureSession({ status: 'skipped', document: null, http_surface: false }));

    const host = await renderPanel();
    expect(urls.length).toBeGreaterThanOrEqual(1);
    expect(host.textContent).not.toContain(WAIT_TEXT);

    const callsAfterAnswer = urls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_000);
    });
    await flush();

    expect(urls.length).toBe(callsAfterAnswer);
    expect(host.textContent).not.toContain(WAIT_TEXT);
  });

  test('a completed session explains that the API design was skipped and links to the task flow steps', async () => {
    // requirement: FR-354, FR-356, FR-362
    stubFetch(architectureSession({ status: 'completed', http_surface: false, task_flow_id: 'task-flow-1' }));

    const host = await renderPanel();

    expect(host.textContent).toMatch(/no http surface/i);
    expect(host.textContent).toMatch(SKIPPED_API_DESIGN);
    expect(host.textContent).not.toContain(WAIT_TEXT);
    expect(taskFlowLink(host, '?parent=task-flow-1')).toBeDefined();
    expectLinkWithExplanation(host, '?parent=task-flow-1');
    expect(host.querySelector('a[href^="?mode=api-design"]')).toBeNull();
  });

  test('a skipped session links to its task flow with the ID URL-encoded', async () => {
    // requirement: FR-356
    stubFetch(
      architectureSession({ status: 'skipped', document: null, http_surface: false, task_flow_id: 'flow 1/a&b' }),
    );

    const host = await renderPanel();

    expect(host.textContent).toMatch(/no http surface/i);
    expect(host.textContent).toMatch(SKIPPED_API_DESIGN);
    expect(taskFlowLink(host, `?parent=${encodeURIComponent('flow 1/a&b')}`)).toBeDefined();
    expectLinkWithExplanation(host, `?parent=${encodeURIComponent('flow 1/a&b')}`);
  });
});
