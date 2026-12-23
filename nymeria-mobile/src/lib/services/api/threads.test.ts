import { afterEach, describe, expect, it, vi } from 'vitest';

// What the new-chat page asks of the backend, over the real client: only
// `fetch` and the API's base class are stood in for.
//
// Shared byte-for-byte by desktop and mobile (drift gate EXACT_MATCH).

vi.mock('$lib/stores/config.svelte', () => ({ configStore: {} }));
vi.mock('$lib/stores/threadConfig.svelte', () => ({ threadConfigStore: {} }));
vi.mock('./chat', () => ({
  ChatApi: class {
    getBaseUrl() { return 'http://test'; }
    getHeaders() { return { Authorization: 'Bearer nym_x' }; }
  },
}));

import { ThreadsApi } from './threads';

function serve(status: number, body: unknown) {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe('ThreadsApi.listThreadsWithMetadata', () => {
  it('asks for every thread the user owns: the plain list leaves out one with nothing but an owner', async () => {
    const fetchMock = serve(200, { threads: [{ thread_id: 'one' }], total: 1 });

    const { threads } = await new ThreadsApi().listThreadsWithMetadata();

    expect(threads.map((t) => t.thread_id)).toEqual(['one']);
    const asked = new URL(fetchMock.mock.calls[0][0]);
    expect(asked.pathname).toBe('/threads');
    expect(asked.searchParams.get('owned_only')).toBe('true');
    // Which on its own would hide the channels the chat bots drive.
    expect(asked.searchParams.get('include_platform')).toBe('true');
  });
});

describe('ThreadsApi.getAccountOverview', () => {
  it('reads the account`s overview, as the signed-in user', async () => {
    const overview = { threads: { working_count: 2 }, starters: [] };
    const fetchMock = serve(200, overview);

    expect(await new ThreadsApi().getAccountOverview()).toEqual(overview);
    expect(fetchMock).toHaveBeenCalledWith('http://test/overview', {
      headers: { Authorization: 'Bearer nym_x' },
    });
  });

  it('is nothing on a backend older than the endpoint', async () => {
    serve(404, { detail: 'Not Found' });
    expect(await new ThreadsApi().getAccountOverview()).toBeNull();
  });

  it('is a failure when the backend fails, so the page keeps what it shows', async () => {
    serve(500, {});
    await expect(new ThreadsApi().getAccountOverview()).rejects.toThrow('500');
  });
});
