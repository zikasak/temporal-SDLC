import { describe, expect, test } from 'vitest';
import { staleProviderAdapters } from '@part/src/Settings';

// A fixed "now": 2026-12-11T12:00:00Z, in milliseconds since the epoch.
const NOW = Date.UTC(2026, 11, 11, 12, 0, 0);
const HOUR = 3600;

/** The ISO 8601 time `seconds` before NOW. */
function ago(seconds: number): string {
  return new Date(NOW - seconds * 1000).toISOString();
}

function sorted(names: string[]): string[] {
  return [...names].sort();
}

describe('which stored provider lists are refreshed when the Settings tab opens', () => {
  test('returns only the providers whose stored list is older than the maximum age', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters({
      pi: { discovered_at: ago(2 * HOUR) },
      claude: { discovered_at: ago(10 * 60) },
    }, NOW, HOUR);
    expect(stale).toEqual(['pi']);
  });

  test('returns nothing when every stored list is younger than the maximum age', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters({
      pi: { discovered_at: ago(60) },
      claude: { discovered_at: ago(HOUR - 1) },
    }, NOW, HOUR);
    expect(stale).toEqual([]);
    // The same lists are returned once they are older than a shorter maximum age.
    expect(sorted(staleProviderAdapters({
      pi: { discovered_at: ago(60) },
      claude: { discovered_at: ago(HOUR - 1) },
    }, NOW, 30))).toEqual(['claude', 'pi']);
  });

  test('does not return a list exactly as old as the maximum age', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters({
      pi: { discovered_at: ago(HOUR) },
      claude: { discovered_at: ago(HOUR + 1) },
    }, NOW, HOUR);
    expect(stale).toEqual(['claude']);
  });

  test('also returns the providers that have no stored list', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters({
      pi: { discovered_at: null },
      claude: { discovered_at: ago(60) },
      openai: { discovered_at: null },
    }, NOW, HOUR);
    expect(sorted(stale)).toEqual(['openai', 'pi']);
  });

  test('uses the maximum age it is given', () => {
    // requirement: FR-304
    const providers = {
      pi: { discovered_at: ago(10 * 60) },
      claude: { discovered_at: ago(2 * 60) },
    };
    expect(sorted(staleProviderAdapters(providers, NOW, 5 * 60))).toEqual(['pi']);
    expect(staleProviderAdapters(providers, NOW, 15 * 60)).toEqual([]);
    expect(sorted(staleProviderAdapters(providers, NOW, 60))).toEqual(['claude', 'pi']);
  });

  test('returns every provider when all lists are older than the maximum age', () => {
    // requirement: FR-304
    const stale = staleProviderAdapters({
      pi: { discovered_at: ago(5 * HOUR) },
      claude: { discovered_at: ago(24 * HOUR) },
      openai: { discovered_at: ago(HOUR + 60) },
    }, NOW, HOUR);
    expect(sorted(stale)).toEqual(['claude', 'openai', 'pi']);
  });

  test('returns nothing when there are no providers', () => {
    // requirement: FR-304
    expect(staleProviderAdapters({}, NOW, HOUR)).toEqual([]);
    // With a provider that has no stored list, it is returned, so the function does answer.
    expect(staleProviderAdapters({ pi: { discovered_at: null } }, NOW, HOUR)).toEqual(['pi']);
  });
});
