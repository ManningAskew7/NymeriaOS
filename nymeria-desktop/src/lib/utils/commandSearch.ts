/**
 * The slash-command palette, shared by both apps' composers: which rows the
 * palette shows for what the user has typed, in what order, what each row
 * inserts, and the marker saying what Enter does.
 *
 * Relevance comes in fixed tiers: exact spelling (name, listed alias, plain
 * or user alias) > the root of a family the text names (exactly, or as a
 * prefix only that root shares) > that family's subcommands > name prefix >
 * listed-alias match > plain-alias match > name substring > description
 * substring. Without tiers, a permissive description match floods the list
 * with commands whose descriptions happen to contain a common letter (e.g.
 * "h" pulls in any command mentioning "the" or "thread"). Within a tier,
 * essential commands lead, then the backend's (category, name) order holds.
 *
 * Once the text holds a space, only spellings it is still a prefix of
 * match (`/thread ` lists the thread subcommands, `/thread sw` narrows
 * them), led by the command the text spells (`/thread` itself), so the
 * palette follows a command path across spaces and closes as soon as
 * nothing but arguments can follow.
 *
 * The spelling typed always leads, so Enter on an unmoved highlight means
 * what was typed: a subcommand is taken only once it is picked or typed.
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
const FAMILY_ROOT = 1;
const FAMILY = 2;
const PREFIX = 3;
const LISTED = 4;
const ALIAS = 5;
const SUBSTRING = 6;
const DESCRIPTION = 7;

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
  const typed = q.trimEnd();
  const matches = [...command.aliases, ...(command.user_aliases ?? [])]
    .map((raw) => raw.replace(/^\//, ''))
    .filter((spelling) => fold(spelling).startsWith(q) || fold(spelling) === typed);
  if (matches.length === 0) return null;
  const preference = (spelling: string) => [
    fold(spelling) === typed ? 0 : 1,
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
 * The folded name of the command whose family `q` names: an exact name, or
 * the one root (single-word name) that `q` is a prefix of.
 */
function familyNamed(commands: SlashCommandInfo[], q: string): string | null {
  if (q === '') return null;
  const names = commands.map((command) => fold(command.name));
  if (names.includes(q)) return q;
  if (q.includes(' ')) return null;
  const roots = names.filter((name) => !name.includes(' ') && name.startsWith(q));
  return roots.length === 1 ? roots[0] : null;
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
  // What the text spells, trailing spaces aside: any row spelled so is exact.
  const typed = q.trimEnd();
  const family = familyNamed(commands, q);

  commands.forEach((command, index) => {
    const tier = tierRank(command);
    const candidates: Array<{ row: PaletteRow; rank: number; order: number }> = [];

    const name = fold(command.name);
    let nameRank: number | null;
    if (q === '' || name === typed) nameRank = EXACT;
    else if (name === family) nameRank = FAMILY_ROOT;
    else if (family !== null && name.startsWith(`${family} `)) nameRank = FAMILY;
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
      const spelling = fold(alias.name);
      const rank =
        q === '' || spelling === typed
          ? EXACT
          : spellingRank(spelling, q, LISTED) ?? descriptionRank(alias.description, q);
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
    const plainRank = plain !== null && fold(plain) === typed ? EXACT : ALIAS;
    if (plain !== null && candidates.every((candidate) => candidate.rank > plainRank)) {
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
        rank: plainRank,
        order: 0,
      });
    }

    for (const candidate of candidates) ranked.push({ ...candidate, tier, index });
  });

  // After a space with nothing to follow the command typed, what comes next
  // is its arguments: the palette closes.
  if (typed !== q && ranked.every((entry) => entry.rank === EXACT)) return [];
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
 * Whether plain Enter on `row` sends the composer text as it stands, in a
 * composer where Enter is send (mobile); otherwise Enter takes the row.
 *
 * A row the text already spells (trailing spaces aside) is sent as typed,
 * so Enter never trades a complete command for a row nobody picked. Its one
 * wait is for a command that needs input, which first gets the space its
 * arguments go after; pressed again, Enter sends.
 */
export function enterSends(row: PaletteRow, input: string): boolean {
  if (paletteQuery(input)?.trimEnd() !== fold(row.spelling)) return false;
  return row.command.on_enter !== 'args' || paletteInsertion(row) === input;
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
