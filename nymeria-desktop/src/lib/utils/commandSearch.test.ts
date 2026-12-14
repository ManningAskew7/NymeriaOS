import { describe, expect, it } from 'vitest';

import {
  enterMarker,
  enterSends,
  paletteInsertion,
  paletteQuery,
  paletteRows,
  type PaletteRow,
} from './commandSearch';
import type { SlashCommandInfo, SlashCommandOnEnter } from '$lib/types';

function cmd(name: string, extra: Partial<SlashCommandInfo> = {}): SlashCommandInfo {
  return {
    name,
    description: '',
    usage: `/${name}`,
    category: 'Test',
    subcommands: [],
    id: name.replace(/\s+/g, '.'),
    path: name.split(' '),
    aliases: [],
    scope: 'global',
    surfaces: [],
    agent_allowed: true,
    requires_thread: false,
    requires_admin: false,
    mutates_state: false,
    danger_level: 'safe',
    execution_kind: 'command',
    ...extra,
  };
}

/** What the user sees per row: the spelling, and the target when it differs. */
function labels(rows: PaletteRow[]): string[] {
  return rows.map((row) =>
    row.kind === 'alias' ? `${row.spelling} -> ${row.command.name}` : row.spelling
  );
}

function rowsFor(commands: SlashCommandInfo[], input: string): PaletteRow[] {
  const query = paletteQuery(input);
  return query === null ? [] : paletteRows(commands, query);
}

// A slice of the real catalog's shape (GET /commands after the vocabulary
// pass): backend order is (category, name), aliases are displayed spellings
// with the slash, listed aliases come without it.
const threadFamily = [
  cmd('thread', {
    description: 'Thread commands',
    subcommands: ['create', 'list', 'switch'],
    aliases: ['/threads', '/t'],
    on_enter: 'view',
  }),
  cmd('thread create', {
    description: 'Create a new thread',
    usage: '/thread create [title]',
    aliases: ['/thread_new', '/thread n', '/thread_create', '/thread new', '/new'],
    listed_aliases: [
      { name: 'new', usage: '/new [title]', description: 'Start a new thread' },
    ],
    tier: 'essential',
    on_enter: 'acts',
  }),
  cmd('thread list', {
    description: 'List threads',
    aliases: ['/thread_list', '/sessions'],
    params: [],
    on_enter: 'view',
  }),
  cmd('thread switch', {
    description: 'Switch to another thread',
    usage: '/thread switch <id-or-title>',
    aliases: ['/thread_switch', '/thread s', '/switch', '/resume'],
    listed_aliases: [
      { name: 'resume', usage: '/resume <id-or-title>', description: 'Open another thread' },
    ],
    tier: 'essential',
    on_enter: 'args',
  }),
];

describe('paletteQuery: when the composer text is a command being typed', () => {
  it('reads the text after the slash, kept across spaces', () => {
    expect(paletteQuery('/')).toBe('');
    expect(paletteQuery('/thr')).toBe('thr');
    expect(paletteQuery('/thread ')).toBe('thread ');
    expect(paletteQuery('/thread sw')).toBe('thread sw');
  });

  it('folds case, runs of spaces and underscores the way the backend parses them', () => {
    expect(paletteQuery('/Thread   Switch')).toBe('thread switch');
    expect(paletteQuery('/background set_url')).toBe('background set-url');
  });

  it('is not a command without a leading slash, with a space after it, or across lines', () => {
    expect(paletteQuery('')).toBeNull();
    expect(paletteQuery('hello /thread')).toBeNull();
    expect(paletteQuery('/ thread')).toBeNull();
    expect(paletteQuery('/thread\nsecond line')).toBeNull();
  });
});

describe('paletteRows: relevance tiers (backlog #135)', () => {
  it('ranks prefix-on-name above substring-on-name above description-only', () => {
    const catalog = [
      cmd('model', { description: 'Switch the thread model' }), // description-only for "th"
      cmd('other', { description: 'No match tier: name substring' }), // name-substring for "th"
      cmd('think', { description: 'Reasoning effort' }), // name-prefix for "th"
    ];

    expect(labels(rowsFor(catalog, '/th'))).toEqual(['think', 'other', 'model']);
  });

  it('matches case-insensitively on both name and query (the mobile palette bug)', () => {
    expect(labels(rowsFor([cmd('Think')], '/th'))).toEqual(['Think']);
    expect(labels(rowsFor([cmd('think')], '/TH'))).toEqual(['think']);
    expect(rowsFor([cmd('model', { description: 'Switch the ACTIVE model' })], '/active')).toHaveLength(1);
  });

  it('drops commands matching in no tier', () => {
    expect(rowsFor([cmd('model', { description: 'Switch models' })], '/hook')).toEqual([]);
  });

  it('orders the full ladder: exact, prefix, listed alias, plain alias, substring, description', () => {
    const catalog = [
      cmd('information', { description: 'name substring for "fo"' }),
      cmd('watch', { aliases: ['/follow'], description: 'plain alias' }),
      cmd('thread branch', {
        aliases: ['/fork'],
        listed_aliases: [{ name: 'fork', usage: '/fork [title]', description: 'Fork this thread' }],
      }),
      cmd('notes', { description: 'Write it down fo real' }),
      cmd('focus mode', { description: 'name prefix' }),
      cmd('fo', { description: 'exact name' }),
    ];

    expect(labels(rowsFor(catalog, '/fo'))).toEqual([
      'fo',
      'focus mode',
      'fork',
      'follow -> watch',
      'information',
      'notes',
    ]);
  });

  it('puts a family the text names exactly, root first, ahead of other prefix matches', () => {
    const catalog = [
      cmd('threads-report', { description: 'Another root sharing the prefix' }),
      ...threadFamily,
    ];

    expect(labels(rowsFor(catalog, '/thread'))).toEqual([
      'thread',
      'thread create',
      'thread switch',
      'thread list',
      'threads-report',
      // Listed aliases whose own description mentions a thread, last.
      'new',
      'resume',
    ]);
  });

  it('leads each relevance tier with essential commands, then keeps backend order', () => {
    const catalog = [
      cmd('team', { tier: 'standard' }),
      cmd('triggers', { tier: 'power' }),
      cmd('thinking-log', { tier: 'power' }),
      cmd('think', { tier: 'essential' }),
      cmd('tools'), // no tier from an older backend: standard
    ];

    expect(labels(rowsFor(catalog, '/t'))).toEqual(['think', 'team', 'tools', 'triggers', 'thinking-log']);
  });
});

describe('paletteRows: the bare "/" menu', () => {
  it('lists essentials, then standard, then power, in backend order within each tier', () => {
    const catalog = [
      cmd('alias', { tier: 'power' }),
      cmd('help', { tier: 'essential' }),
      cmd('memory', { tier: 'standard' }),
      cmd('context', { tier: 'essential' }),
      cmd('activity', { tier: 'power' }),
      cmd('status', { tier: 'essential' }),
    ];

    expect(labels(rowsFor(catalog, '/'))).toEqual([
      'help',
      'context',
      'status',
      'memory',
      'alias',
      'activity',
    ]);
  });

  it('shows each listed alias as its own row right after its command, and no plain aliases', () => {
    const rows = rowsFor(threadFamily, '/');

    expect(labels(rows)).toEqual(['thread create', 'new', 'thread switch', 'resume', 'thread', 'thread list']);
    expect(rows.every((row) => row.kind !== 'alias')).toBe(true);
  });

  it('keeps the backend order unchanged for an older backend without tiers', () => {
    const catalog = [cmd('zeta'), cmd('alpha'), cmd('mid')];

    expect(labels(rowsFor(catalog, '/'))).toEqual(['zeta', 'alpha', 'mid']);
  });
});

describe('paletteRows: aliases', () => {
  it('surfaces a built-in alias, labelled as typed and naming its target', () => {
    const rows = rowsFor(threadFamily, '/sessions');

    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ kind: 'alias', spelling: 'sessions', usage: '/sessions' });
    expect(rows[0].command.name).toBe('thread list');
  });

  it('surfaces a listed alias as its own row with its own description and usage', () => {
    const rows = rowsFor(threadFamily, '/ne');

    expect(rows[0]).toMatchObject({
      kind: 'listed',
      spelling: 'new',
      description: 'Start a new thread',
      usage: '/new [title]',
    });
    expect(rows[0].command.name).toBe('thread create');
    // `/new` is also in `aliases`; it is never a second, plain-alias row.
    expect(rows.filter((row) => row.kind === 'alias')).toEqual([]);
  });

  it("surfaces the user's own alias", () => {
    const catalog = [cmd('model', { usage: '/model [name]', user_aliases: ['/gm'] }), cmd('memory')];

    const rows = rowsFor(catalog, '/g');

    expect(labels(rows)).toEqual(['gm -> model']);
    expect(rows[0].usage).toBe('/gm [name]');
  });

  it('never lists a plain alias whose command already has a better row', () => {
    // `/thread` matches every flat `/thread_*` and spaced `/thread *` alias,
    // but each target is already listed by name: no duplicate rows.
    const rows = rowsFor(threadFamily, '/thread');
    const named = rows.filter((row) => row.kind !== 'listed').map((row) => row.command.id);

    expect(rows.every((row) => row.kind !== 'alias')).toBe(true);
    expect(new Set(named).size).toBe(named.length);
  });

  it('lets an alias stand in for a command that only matched further down', () => {
    // "switch" is a substring of `thread switch` and a plain alias of it:
    // one row, at the alias tier, labelled with the alias.
    const catalog = [cmd('model', { description: 'switch the model' }), ...threadFamily];

    expect(labels(rowsFor(catalog, '/switch'))).toEqual(['switch -> thread switch', 'model']);
  });

  it('labels the row with the best matching spelling: exact, then spaced over flat, then shorter', () => {
    const labelFor = (aliases: string[], input: string) =>
      labels(rowsFor([cmd('target', { aliases })], input));

    expect(labelFor(['/ab-cd', '/ab_c'], '/ab_c')).toEqual(['ab_c -> target']);
    // Flat `family_verb` spellings exist for chat platforms that reject spaces.
    expect(labelFor(['/ab_cdef', '/ab cdefg'], '/ab')).toEqual(['ab cdefg -> target']);
    expect(labelFor(['/abcdef', '/abc'], '/ab')).toEqual(['abc -> target']);
    // The real flat and spaced spellings of `/thread create`.
    expect(labels(rowsFor(threadFamily, '/thread n'))).toEqual(['thread n -> thread create']);
    expect(labels(rowsFor(threadFamily, '/thread_n'))).toEqual(['thread_new -> thread create']);
  });
});

describe('paletteRows: the spelling typed leads', () => {
  const catalog = [
    cmd('think', { tier: 'essential' }),
    cmd('model', { tier: 'essential' }),
    cmd('memory', { user_aliases: ['/m'] }),
    cmd('newsletter'),
    ...threadFamily,
  ];

  it('ranks an exact alias, listed alias or user alias as exact', () => {
    expect(labels(rowsFor(catalog, '/t'))[0]).toBe('t -> thread');
    // The user's own alias, ahead of the other command it prefixes.
    expect(labels(rowsFor(catalog, '/m')).slice(0, 2)).toEqual(['m -> memory', 'model']);
    expect(labels(rowsFor(catalog, '/new')).slice(0, 2)).toEqual(['new', 'newsletter']);
  });

  it('opens the family a prefix only one root shares, root first', () => {
    expect(labels(rowsFor(catalog, '/thr'))).toEqual(labels(rowsFor(catalog, '/thread')));
    expect(labels(rowsFor(catalog, '/thr'))[0]).toBe('thread');
  });
});

describe('paletteRows: across spaces', () => {
  it('lists the subcommands after a family root and a space, root first', () => {
    const catalog = [
      cmd('model', { description: 'Switch the thread model' }), // would match "thread " by description
      ...threadFamily,
    ];

    expect(labels(rowsFor(catalog, '/thread '))).toEqual([
      'thread',
      'thread create',
      'thread switch',
      'thread list',
    ]);
  });

  it('narrows to the subcommands the text is still a prefix of', () => {
    expect(labels(rowsFor(threadFamily, '/thread sw'))).toEqual(['thread switch']);
    expect(labels(rowsFor([cmd('hooks history', { aliases: ['/hooks log'] })], '/hooks lo'))).toEqual([
      'hooks log -> hooks history',
    ]);
  });

  it('closes once the text is arguments rather than a command', () => {
    const catalog = [...threadFamily, cmd('compact', { usage: '/compact [focus instruction]' })];

    expect(rowsFor(catalog, '/thread switch my-thread')).toEqual([]);
    expect(rowsFor(catalog, '/thread switch ')).toEqual([]);
    expect(rowsFor(catalog, '/compact focus on the tests')).toEqual([]);
  });
});

describe('paletteInsertion: what taking a row puts in the composer', () => {
  function first(commands: SlashCommandInfo[], input: string): string {
    return paletteInsertion(rowsFor(commands, input)[0]);
  }

  it('adds a trailing space only for a command that takes arguments or has subcommands', () => {
    expect(first(threadFamily, '/thread')).toBe('/thread ');
    expect(first(threadFamily, '/thread sw')).toBe('/thread switch ');
    expect(first(threadFamily, '/thread l')).toBe('/thread list');
    expect(first([cmd('status')], '/sta')).toBe('/status');
  });

  it('reads declared params before the usage line', () => {
    // A schema with zero params takes nothing even if the usage says more;
    // a schema'd param counts even when the usage line omits it.
    expect(first([cmd('clear', { usage: '/clear [ignored]', params: [] })], '/clear')).toBe('/clear');
    expect(
      first(
        [
          cmd('think', {
            params: [
              {
                name: 'level',
                kind: 'positional',
                type: 'str',
                required: false,
                choices: [],
                repeatable: false,
                aliases: [],
                description: '',
                no_echo: false,
              },
            ],
          }),
        ],
        '/think'
      )
    ).toBe('/think ');
  });

  it('inserts the spelling shown on the row, not the canonical path', () => {
    expect(first(threadFamily, '/ne')).toBe('/new ');
    expect(first(threadFamily, '/sessions')).toBe('/sessions');
    expect(first(threadFamily, '/switch')).toBe('/switch ');
  });
});

describe('enterSends: plain Enter where Enter is send (mobile)', () => {
  /** Enter presses with the highlight left where the palette put it. */
  function pressEnter(commands: SlashCommandInfo[], typed: string): { trail: string[]; sent: string | null } {
    let input = typed;
    const trail: string[] = [];
    for (let press = 0; press < 4; press++) {
      const [row] = rowsFor(commands, input);
      if (row === undefined || enterSends(row, input)) return { trail, sent: input.trim() };
      input = paletteInsertion(row);
      trail.push(input);
    }
    return { trail, sent: null };
  }

  it('sends a command the text already spells, not a row nobody picked', () => {
    expect(pressEnter(threadFamily, '/thread')).toEqual({ trail: [], sent: '/thread' });
    expect(pressEnter(threadFamily, '/thread ')).toEqual({ trail: [], sent: '/thread' });
    expect(pressEnter(threadFamily, '/t')).toEqual({ trail: [], sent: '/t' });
    expect(pressEnter(threadFamily, '/new')).toEqual({ trail: [], sent: '/new' });
  });

  it('takes a partly typed row first, then sends it', () => {
    expect(pressEnter(threadFamily, '/thr')).toEqual({ trail: ['/thread '], sent: '/thread' });
  });

  it('waits once for the input a command needs, then sends', () => {
    expect(pressEnter(threadFamily, '/thread switch')).toEqual({
      trail: ['/thread switch '],
      sent: '/thread switch',
    });
  });

  it('takes the row the user moved the highlight to', () => {
    const list = rowsFor(threadFamily, '/thread ').find((row) => row.spelling === 'thread list');

    expect(list).toBeDefined();
    expect(enterSends(list!, '/thread ')).toBe(false);
    expect(paletteInsertion(list!)).toBe('/thread list');
  });
});

describe('enterMarker: what Enter does, one vocabulary with the terminal client', () => {
  const vocabulary: Array<[SlashCommandOnEnter, string, boolean]> = [
    ['view', 'shows', false],
    ['args', 'input', false],
    ['acts', 'runs', true],
    ['picker', 'panel', false],
    ['menu', 'menu', false],
    ['confirm', 'asks', true],
  ];

  it.each(vocabulary)('%s reads "%s" (changes state: %s)', (onEnter, label, changesState) => {
    expect(enterMarker(cmd('x', { on_enter: onEnter }))).toMatchObject({ label, changesState });
  });

  it('shows no marker from a backend that sends none, or one this client does not know', () => {
    expect(enterMarker(cmd('x'))).toBeNull();
    expect(enterMarker(cmd('x', { on_enter: 'stream' as SlashCommandOnEnter }))).toBeNull();
  });

  it('gives an alias row its target command marker', () => {
    const [newRow] = rowsFor(threadFamily, '/new');
    const [sessionsRow] = rowsFor(threadFamily, '/sessions');

    expect(enterMarker(newRow.command)?.label).toBe('runs');
    expect(enterMarker(sessionsRow.command)?.label).toBe('shows');
  });
});
