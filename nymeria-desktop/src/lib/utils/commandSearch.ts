/**
 * The slash-command palette, shared by both apps' composers: which rows the
 * palette shows for what the user has typed, in what order, what each row
 * inserts, and the marker saying what Enter does.
 *
 * Relevance comes in fixed tiers: exact name > the subcommands of a family
 * the text names exactly > name prefix > listed-alias match > plain-alias
 * match > name substring > description substring. Without tiers, a
 * permissive description match floods the list with commands whose
 * descriptions happen to contain a common letter (e.g. "h" pulls in any
 * command mentioning "the" or "thread"). Within a tier, essential commands
 * lead, then the backend's (category, name) order holds.
 *
 * Once the text holds a space, only spellings it is still a prefix of
 * match (`/thread ` lists the thread subcommands, `/thread sw` narrows
 * them), so the palette follows a command path across spaces and closes
 * as soon as the text is free-text arguments.
 *
 * Deliberately NOT `toolSearch.ts::filterToolSearch`: the palette wants
 * deterministic tiers that keep the backend's order within each tier, no
 * fuzzy/subsequence lane admitting loose matches, and no alphabetical
 * re-sort. toolSearch stays the answer for scored typeahead over tool panels.
 */

import type { SlashCommandInfo, SlashCommandOnEnter } from '$lib/types';

/** One palette row. `command` is the catalog entry it runs: an alias row's target. */
export interface PaletteRow {
  /** Unique within one result, for the keyed `#each`. */
  key: string;
  /** `listed`: an alias the backend promotes to its own row. `alias`: any
   *  other alias spelling, built-in or the user's own, shown only when typed. */
  kind: 'command' | 'listed' | 'alias';
  /** What the row shows and inserts, without the slash. */
  spelling: string;
  description: string;
  usage: string;
  command: SlashCommandInfo;
}

// Lower is more relevant.
const EXACT = 0;
const FAMILY = 1;
const PREFIX = 2;
const LISTED = 3;
const ALIAS = 4;
const SUBSTRING = 5;
const DESCRIPTION = 6;

// An older backend sends no tier; every entry is then 'standard' and the
// backend's own order stands.
const TIER_RANK: Record<string, number> = { essential: 0, standard: 1, power: 2 };

/**
 * One spelling for matching: lowercase, runs of whitespace as one space
 * (trailing space kept: `thread ` asks for subcommands), `_` as `-` (the
 * backend folds the two and displays the hyphen).
 */
function fold(text: string): string {
  return text.toLowerCase().replace(/\s+/g, ' ').replace(/_/g, '-');
}

/**
 * The palette query for the composer text, or null when the text is not a
 * command being typed: no leading `/`, a space straight after it, or a
 * second line.
 */
export function paletteQuery(input: string): string | null {
  if (!input.startsWith('/')) return null;
  const rest = input.slice(1);
  if (/^\s/.test(rest) || /[\r\n]/.test(rest)) return null;
  return fold(rest);
}

function tierRank(command: SlashCommandInfo): number {
  return TIER_RANK[command.tier ?? 'standard'] ?? TIER_RANK.standard;
}

/** A name-like spelling's tier against `q`, or null when it does not match.
 *  Substring and description tiers apply only to a single-token query. */
function spellingRank(spelling: string, q: string, prefixRank: number): number | null {
  if (spelling.startsWith(q)) return prefixRank;
  if (!q.includes(' ') && spelling.includes(q)) return SUBSTRING;
  return null;
}

function descriptionRank(description: string, q: string): number | null {
  return !q.includes(' ') && fold(description).includes(q) ? DESCRIPTION : null;
}

/**
 * The usage line for an alias spelling: the entry's usage with the alias
 * swapped in for the path, so the row shows the arguments it takes
 * (`/sessions` rather than `/thread list`). The backend builds listed-alias
 * usage the same way.
 */
function aliasUsage(command: SlashCommandInfo, spelling: string): string {
  const canonical = `/${command.name}`;
  const suffix = command.usage.startsWith(canonical) ? command.usage.slice(canonical.length) : '';
  return `/${spelling}${suffix}`;
}

/**
 * The plain alias spelling (built-in or the user's own) that best matches
 * `q`, if any: an exact match first, then a spaced spelling over a flat
 * `family_verb` one (those exist for chat platforms that reject spaces),
 * then the shorter. A listed alias is in `aliases` too, but whenever it
 * matches here its own row outranks the plain one, so it never shows twice.
 */
function bestPlainAlias(command: SlashCommandInfo, q: string): string | null {
  const matches = [...command.aliases, ...(command.user_aliases ?? [])]
    .map((raw) => raw.replace(/^\//, ''))
    .filter((spelling) => fold(spelling).startsWith(q));
  if (matches.length === 0) return null;
  const preference = (spelling: string) => [
    fold(spelling) === q ? 0 : 1,
    spelling.includes('_') ? 1 : 0,
    spelling.length,
  ];
  // A stable sort keeps the backend's alias order between equal spellings.
  return matches.sort((a, b) => {
    const [pa, pb] = [preference(a), preference(b)];
    return pa[0] - pb[0] || pa[1] - pb[1] || pa[2] - pb[2];
  })[0];
}

/**
 * The rows for `q` (a `paletteQuery` result), most relevant first.
 *
 * An empty query lists every command and listed alias, essentials first.
 * Otherwise a command matches by name or description, each listed alias by
 * its own spelling or description, and a plain alias by spelling only. A
 * plain alias row appears only when it outranks every other row of its
 * command, and then stands in for the canonical row: one row per command,
 * labelled with the spelling the user is typing.
 */
export function paletteRows(commands: SlashCommandInfo[], q: string): PaletteRow[] {
  const ranked: Array<{ row: PaletteRow; rank: number; tier: number; index: number; order: number }> = [];
  const familyRoot = q !== '' && commands.some((command) => fold(command.name) === q);

  commands.forEach((command, index) => {
    const tier = tierRank(command);
    const candidates: Array<{ row: PaletteRow; rank: number; order: number }> = [];

    const name = fold(command.name);
    let nameRank: number | null;
    if (q === '' || name === q) nameRank = EXACT;
    else if (familyRoot && name.startsWith(`${q} `)) nameRank = FAMILY;
    else nameRank = spellingRank(name, q, PREFIX) ?? descriptionRank(command.description, q);
    if (nameRank !== null) {
      candidates.push({
        row: {
          key: `command:${command.id}`,
          kind: 'command',
          spelling: command.name,
          description: command.description,
          usage: command.usage,
          command,
        },
        rank: nameRank,
        order: 0,
      });
    }

    (command.listed_aliases ?? []).forEach((alias, aliasIndex) => {
      const rank =
        q === ''
          ? EXACT
          : spellingRank(fold(alias.name), q, LISTED) ?? descriptionRank(alias.description, q);
      if (rank === null) return;
      candidates.push({
        row: {
          key: `listed:${command.id}:${alias.name}`,
          kind: 'listed',
          spelling: alias.name,
          description: alias.description,
          usage: alias.usage,
          command,
        },
        rank,
        order: aliasIndex + 1,
      });
    });

    const plain = q === '' ? null : bestPlainAlias(command, q);
    if (plain !== null && candidates.every((candidate) => candidate.rank > ALIAS)) {
      // The alias row stands in for the canonical row, which ranked below it.
      const canonical = candidates.findIndex((candidate) => candidate.row.kind === 'command');
      if (canonical !== -1) candidates.splice(canonical, 1);
      candidates.push({
        row: {
          key: `alias:${command.id}`,
          kind: 'alias',
          spelling: plain,
          description: command.description,
          usage: aliasUsage(command, plain),
          command,
        },
        rank: ALIAS,
        order: 0,
      });
    }

    for (const candidate of candidates) ranked.push({ ...candidate, tier, index });
  });

  ranked.sort(
    (a, b) => a.rank - b.rank || a.tier - b.tier || a.index - b.index || a.order - b.order
  );
  return ranked.map((entry) => entry.row);
}

/** Whether the command wants more typed after its name: arguments or a subcommand. */
function wantsMore(command: SlashCommandInfo): boolean {
  if (command.subcommands.length > 0) return true;
  if (Array.isArray(command.params)) return command.params.length > 0;
  // No declared schema: the usage line is the only word on arguments.
  return command.usage.trim().length > `/${command.name}`.length;
}

/**
 * The composer text a row inserts: its own spelling, plus a trailing space
 * only when the command takes arguments or has subcommands (the space is
 * where the user keeps typing; a complete command is left ready to send).
 */
export function paletteInsertion(row: PaletteRow): string {
  return `/${row.spelling}${wantsMore(row.command) ? ' ' : ''}`;
}

/**
 * The action marker vocabulary, shared with the terminal client: what
 * pressing Enter on a bare command does.
 */
const ON_ENTER_MARKERS: Record<SlashCommandOnEnter, { label: string; hint: string }> = {
  view: { label: 'shows', hint: 'Shows information and changes nothing' },
  picker: { label: 'panel', hint: 'Opens a panel to choose from' },
  menu: { label: 'menu', hint: 'Opens a menu of its subcommands' },
  args: { label: 'input', hint: 'Needs more input before it runs' },
  acts: { label: 'runs', hint: 'Runs as soon as you send it and changes something' },
  confirm: { label: 'asks', hint: 'Asks for confirmation before it changes anything' },
};

export interface EnterMarker {
  label: string;
  hint: string;
  /** Sending it changes state (`acts`, `confirm`); styled apart from read-only markers. */
  changesState: boolean;
}

/** The row marker for `command`, or null from a backend that sends no
 *  (or an unknown) `on_enter`. */
export function enterMarker(command: SlashCommandInfo): EnterMarker | null {
  const onEnter = command.on_enter;
  const marker = onEnter ? ON_ENTER_MARKERS[onEnter] : undefined;
  if (!marker) return null;
  return { ...marker, changesState: onEnter === 'acts' || onEnter === 'confirm' };
}
