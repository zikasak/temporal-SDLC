import { describe, expect, test } from 'vitest';
import { staleProviderAdapters } from '@part/src/Settings';

const NOW = Date.parse('2026-12-01T12:00:00Z');
const MAX_AGE_SECONDS = 3600;

/** An ISO 8601 time `seconds` before NOW. */
function ago(seconds: number): string {
  return new Date(NOW - seconds * 1000).toISOString();
}

describe('stale provider lists on opening the Settings tab', () => {
  test('only the lists older than the maximum age are returned', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters(
      {
        pi: { discovered_at: ago(2 * 3600) },
        claude: { discovered_at: ago(600) },
        openai: { discovered_at: ago(3601) },
      },
      NOW,
      MAX_AGE_SECONDS,
    );

    expect([...stale].sort()).toEqual(['openai', 'pi']);
  });

  test('lists younger than the maximum age are not refreshed on opening', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters(
      {
        pi: { discovered_at: ago(0) },
        claude: { discovered_at: ago(3599) },
        openai: { discovered_at: ago(2 * 3600) },
      },
      NOW,
      MAX_AGE_SECONDS,
    );

    expect(stale).toEqual(['openai']);
  });

  test('a list exactly as old as the maximum age is not stale', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters(
      {
        pi: { discovered_at: ago(MAX_AGE_SECONDS) },
        claude: { discovered_at: ago(MAX_AGE_SECONDS + 1) },
      },
      NOW,
      MAX_AGE_SECONDS,
    );

    expect(stale).toEqual(['claude']);
  });

  test('a provider with no stored list is returned with the stale ones', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters(
      {
        pi: { discovered_at: null },
        claude: { discovered_at: ago(60) },
        openai: { discovered_at: ago(86400) },
      },
      NOW,
      MAX_AGE_SECONDS,
    );

    expect([...stale].sort()).toEqual(['openai', 'pi']);
  });

  test('the maximum age given decides which lists are stale', () => {
    // requirement: FR-304
    const providers = { pi: { discovered_at: ago(600) } };

    expect(staleProviderAdapters(providers, NOW, 300)).toEqual(['pi']);
    expect(staleProviderAdapters(providers, NOW, 900)).toEqual([]);
  });
});
