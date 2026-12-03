# Originally written by petrascyll
# Thanks to Leotorrez, CaveRabbit, and SilentNightSound for help
# Join AGMG: discord.gg/agmg

# 1.6 Hashes updated by HammyCatte
# 1.7 Hashes updated by shaojiang

# 2.5 update with dyanmic character data overhaul by ConfoundedHermit

# Last Updated: 2026-06-22
# Game Version at time of update: 3.0

import os
import re
import time
import json
import struct
import hashlib
import argparse
import traceback
import io
import contextlib
import functools

from dataclasses import dataclass, field
from pathlib import Path

# Extra precaution to not 'fix' 
# the same buffer multiple times
global_modified_buffers: dict[str, list[str]] = {}



# MARK: Buffer state guard
# A .buf file cannot carry a marker of its own (every byte is vertex data) and the marker we
# write into the .ini disappears as soon as the user restores that .ini from a backup - which
# is exactly the case where a second pass used to corrupt the buffer.  The ledger below closes
# that gap: next to each buffer we record the SHA1 of the content we PRODUCED for a given fix.
# A guard may only skip when the bytes on disk hash to a recorded result, so a stale entry can
# never block a repair that is still needed - the content simply will not match.
FIXER_STATE_NAME = '.zzz-fixer-state.json'
_global_fixer_state: dict[str, dict] = {}


def sha1_of(data) -> str:
    return hashlib.sha1(bytes(data)).hexdigest()


def fixer_state_path(folder) -> Path:
    return Path(folder) / FIXER_STATE_NAME


def fixer_state(folder) -> dict:
    r"""Ledger of one folder (lazy, cached per process - buffers live next to their mod)."""
    key = str(Path(folder).resolve())
    if key not in _global_fixer_state:
        state = {}
        try:
            loaded = json.loads(fixer_state_path(folder).read_text(encoding='utf-8'))
            if isinstance(loaded, dict) and isinstance(loaded.get('buffers'), dict):
                state = loaded
        except Exception:
            state = {}          # missing/unreadable/corrupt ledger: nothing is recorded
        _global_fixer_state[key] = state
    return _global_fixer_state[key]


def recorded_buffer(buffer_filepath, data, prefix) -> dict | None:
    """Entry describing `data` as a result WE produced for this buffer family, else None.

    Matching is by content hash, so the answer is about the bytes that are actually there.
    """
    buffer_filepath = Path(buffer_filepath)
    entries = fixer_state(buffer_filepath.parent).get('buffers', {})
    for fix_id, entry in entries.get(buffer_filepath.name, {}).items():
        if not fix_id.startswith(prefix) or not isinstance(entry, dict):
            continue
        if entry.get('sha1') == sha1_of(data):
            return dict(entry, fix_id=fix_id)
    return None


def record_buffer(buffer_filepath, fix_id, data, stride=None):
    """Remember that `data` is the result of `fix_id` for this buffer (written by `save`)."""
    buffer_filepath = Path(buffer_filepath)
    state = fixer_state(buffer_filepath.parent)
    state.setdefault('buffers', {}).setdefault(buffer_filepath.name, {})[fix_id] = {
        'sha1': sha1_of(data),
        'size': len(data),
        'stride': stride,
    }


def flush_fixer_state(folder):
    """Write one folder's ledger; called once the buffers of that folder are on disk."""
    key = str(Path(folder).resolve())
    if key not in _global_fixer_state:
        return
    try:
        fixer_state_path(folder).write_text(
            json.dumps(_global_fixer_state[key], indent=1, sort_keys=True) + '\n',
            encoding='utf-8')
    except Exception as e:
        print('\t\u26a0  Could not save the progress record: {}'.format(e))


def read_stride_marker(section_text) -> int | None:
    r"""The `;stride = N` line we leave behind in a resource section (None if absent)."""
    match = re.search(r'^[ \t]*;[ \t]*stride[ \t]*=[ \t]*(\d+)[ \t]*$', section_text,
                      flags=re.MULTILINE | re.IGNORECASE)
    return int(match.group(1)) if match else None


def read_blend_marker(section_text) -> str | None:
    """The `;blend_indices = remapped(<id>)` line we leave behind (None if absent)."""
    match = re.search(r'^[ \t]*;[ \t]*blend_indices[ \t]*=[ \t]*remapped\([ \t]*([0-9a-fA-F]+)[ \t]*\)[ \t]*$',
                      section_text, flags=re.MULTILINE | re.IGNORECASE)
    return match.group(1) if match else None


def blend_fix_id(old_indices, new_indices) -> str:
    """Short stable id of one blend-index mapping (used by both the marker and the ledger)."""
    seed = repr((tuple(old_indices), tuple(new_indices))).encode('utf-8')
    return hashlib.sha1(seed).hexdigest()[:12]


# MARK: Agenda 4 - the `; hash` trail
# `update_hash` writes `hash = <new>` and leaves `; hash = <old>` right below it, so the trail is
# already on disk in every mod the tool has touched. It is the only place an old block can still
# be found once its hash is gone - which is what the buffer flow needs (Agenda 4 step 0).
SECTION_BLOCK_RE = re.compile(
    r'^[ \t]*\[(?:Texture|Shader)Override[^\]]*\][^\n]*\n(.*?)(?=^[ \t]*\[|\Z)',
    flags=re.IGNORECASE | re.MULTILINE | re.DOTALL)
ACTIVE_HASH_LINE_RE = re.compile(r'^[ \t]*hash[ \t]*=[ \t]*([0-9a-fA-F]+)[ \t]*$',
                                 flags=re.MULTILINE)
TRAIL_HASH_LINE_RE = re.compile(r'^[ \t]*;[ \t]*hash[ \t]*=[ \t]*([0-9a-fA-F]+)[ \t]*$',
                                flags=re.MULTILINE)
# Agenda 4 sorts the commands in three groups: the ones that own `.buf` bytes, the ones that
# only report, and the rest (hash/section work). The trail pass runs ONLY the first group: a
# trail reaches historical blocks, and those must never add sections or move hashes again.
#
# The buffer group is split into the two fixes the GUI offers: the stride conversions
# (`zzz_12`/`zzz_13`, which write the stride line and the bytes that go with it) and the blend
# index remap (pure `.buf` work plus its marker). A buffer run may enable either part; the
# default keeps both, so every existing caller behaves exactly as before.
STRIDE_COMMAND_NAMES = frozenset({'zzz_13_remap_texcoord', 'zzz_12_shrink_texcoord_color'})
BLEND_COMMAND_NAMES = frozenset({'update_buffer_blend_indices'})
BUFFER_COMMAND_NAMES = STRIDE_COMMAND_NAMES | BLEND_COMMAND_NAMES
BUFFER_PART_NAMES = ('stride', 'buffers')
DEFAULT_BUFFER_PARTS = frozenset(BUFFER_PART_NAMES)
NEUTRAL_COMMAND_NAMES = frozenset({'log', 'skip_unfixable_update'})
# Stop for the forward walk: a module table is a chain of a handful of hops, and a cycle must
# never hang the tool.
MAX_CHAIN_HOPS = 32
# A guard that refused to write always prints `[X] WARNING`; those lines must survive the trail
# pass even when its block wrote nothing, so a mod that needs a look never goes silent.
WARNING_LINE_RE = re.compile(r'WARNING|\u26a0')


def normalize_buffer_parts(parts):
    """`parts` as a frozenset of `'stride'`/`'buffers'`; `None` means the default (both)."""
    if parts is None:
        return DEFAULT_BUFFER_PARTS
    if isinstance(parts, str):
        parts = (parts,)
    return frozenset(part for part in parts if part in BUFFER_PART_NAMES)


def buffer_command_names(parts=DEFAULT_BUFFER_PARTS):
    """The buffer command names enabled by a selection of `'stride'`/`'buffers'`."""
    names = set()
    if 'stride' in parts:
        names |= STRIDE_COMMAND_NAMES
    if 'buffers' in parts:
        names |= BLEND_COMMAND_NAMES
    return frozenset(names)


def command_allowed(class_, mode, buffer_parts=DEFAULT_BUFFER_PARTS) -> bool:
    """Whether a command may run in `mode` (`all`, `hash`, or `buffer`).

    `buffer_parts` only matters in buffer mode: it selects which buffer fixes run.
    """
    if mode == 'all':
        return True
    name = getattr(class_, '__name__', '')
    if name in NEUTRAL_COMMAND_NAMES:
        return True
    if name in BUFFER_COMMAND_NAMES:
        return mode == 'buffer' and name in buffer_command_names(buffer_parts)
    return mode != 'buffer'


def trail_hash_pairs(content):
    r"""`[(trail_hash, active_hash)]` for every section with `; hash = <old>`, without duplicates."""
    pairs = []
    for block in SECTION_BLOCK_RE.finditer(content):
        body = block.group(1)
        active = ACTIVE_HASH_LINE_RE.search(body)
        trail = TRAIL_HASH_LINE_RE.search(body)
        if not active or not trail:
            continue
        trail_hash, active_hash = trail.group(1).lower(), active.group(1).lower()
        if trail_hash != active_hash:
            pairs.append((trail_hash, active_hash))
    return list(dict.fromkeys(pairs))


def forward_hashes(commands):
    r"""Hashes `update_hash` moves a block to - read from the command table, never by running it."""
    targets = []
    for command in commands:
        if getattr(command[0], '__name__', '') != 'update_hash':
            continue
        args = command[1] if len(command) > 1 else ()
        target = args.get('new_hash') if isinstance(args, dict) else (args[0] if args else None)
        if isinstance(target, str):
            targets.append(target.lower())
    return targets


def legacy_colour_layout(buffer, stride):
    r"""True when every `stride`-byte vertex starts with 4 colour floats in [0, 1].

    Tie-breaker only: a buffer size can fit BOTH the declared legacy stride and the converted
    one (for example 3,712 vertices at 20 bytes = 74,240 bytes, which is 2,320 vertices at 32
    bytes), so size alone cannot separate the layouts.  A converted buffer read at the legacy
    stride misaligns: on the real Anby hair buffer 1,642 of 2,320 misread vertices have colour
    floats outside [0, 1] or NaN, while a genuine legacy buffer passes by construction because
    `zzz_12` packs those exact 4 floats (`<4f`) into 4 bytes.

    Only consulted when the caller actually has the bytes; without them the size-only rule
    below stays in charge.
    """
    if not buffer or stride < 16 or len(buffer) % stride:
        return False
    for offset in range(0, len(buffer), stride):
        for value in struct.unpack_from('<4f', buffer, offset):
            if value != value or value < 0.0 or value > 1.0:
                return False
    return True


def buffer_state(declared_stride, buffer_size, marker_stride, recorded_result,
                 expected_stride=None, buffer=None):
    r"""Decide what to do with a buffer whose stride shrinks by 12 bytes (`zzz_12`).

    Returns `(verdict, new_stride)`.  The decision is based on FILE STATE only
    (our ledger, our own `;stride` marker, the size of the buffer and the stride the .ini
    declares), never on an in-memory dedup set:

      `fresh`     the buffer is already converted; at most a stale `stride` line needs fixing
      `legacy`    still the legacy layout with the declared stride - safe to shrink
      `uncertain` cannot tell (the declaration does not fit the buffer) - touch nothing

    `expected_stride` is the stride the converted layout must have, supplied by a block that
    also serves mods from a newer era.  It replaces the `declared - 12` guess, so a buffer that
    is already correct is skipped instead of being shrunk a second time; without it the old
    behaviour is unchanged.  Only `declared == expected + 12` is treated as legacy, and only
    when the buffer holds a whole number of those vertices - otherwise nothing is written.

    When the size fits both layouts (divisible by the declared stride AND by the converted
    one) the tie is decided by `legacy_colour_layout`: a genuine legacy buffer starts every
    vertex with 4 colour floats, a converted buffer that is read as legacy does not.  Without
    that tie-breaker a converted buffer whose vertex count is a multiple of 8 (20-byte layout)
    would look like a whole number of 32-byte vertices and be shrunk a second time.  With no
    bytes supplied (or no tie) nothing changes for existing callers.
    """
    def fits_both_layouts():
        return (new_stride and 0 < new_stride != declared_stride
                and declared_stride > 0
                and buffer_size % declared_stride == 0
                and buffer_size % new_stride == 0)
    new_stride = expected_stride if expected_stride else declared_stride - 12
    if recorded_result:
        recorded_stride = recorded_result.get('stride')
        if expected_stride and recorded_stride and recorded_stride != expected_stride:
            # The ledger proves the bytes on disk are in another layout: a chained block
            # earlier in this run already shrank them with `declared - 12` (for example a
            # 44-byte declaration became 32).  Rewriting this section's stride to
            # `expected_stride` would describe 32-byte vertices as 20 without repacking, so
            # leave both the line and the bytes alone.
            return 'uncertain', expected_stride
        return 'fresh', (expected_stride or recorded_stride or new_stride)
    if expected_stride:
        if declared_stride == expected_stride:
            return 'fresh', new_stride
        if declared_stride == expected_stride + 12:
            if buffer_size % declared_stride != 0:
                return 'uncertain', new_stride
            if fits_both_layouts() and buffer is not None \
                    and not legacy_colour_layout(buffer, declared_stride):
                return 'uncertain', new_stride
            return 'legacy', new_stride
        return 'uncertain', new_stride
    if marker_stride is not None and new_stride > 0 \
            and buffer_size % new_stride == 0 and buffer_size % declared_stride != 0:
        return 'fresh', new_stride
    if declared_stride > 0 and buffer_size % declared_stride == 0:
        if fits_both_layouts() and buffer is not None \
                and not legacy_colour_layout(buffer, declared_stride):
            return 'uncertain', new_stride
        return 'legacy', new_stride
    return 'uncertain', new_stride


def main():
    parser = argparse.ArgumentParser(
        prog="ZZZ Fix 3.0 by ConfoundedHermit",
        description=('')
    )

    parser.add_argument('ini_filepath', nargs='?', default=None, type=str)
    parser.add_argument('--mode', choices=('all', 'hash', 'buffer'), default='all',
                        help='all (default) runs both flows; hash never writes .buf bytes or a '
                             'stride line; buffer never writes a hash line or adds a section')
    args = parser.parse_args()

    if args.ini_filepath:
        if args.ini_filepath.endswith('.ini'):
            print('Passed .ini file:', args.ini_filepath)
            upgrade_ini(args.ini_filepath, mode=args.mode)
        else:
            raise Exception('Passed file is not an Ini')

    else:
        # Change the CWD to the directory this script is in
        # Nuitka: "Onefile: Finding files" in https://nuitka.net/doc/user-manual.pdf 
        # I'm not using Nuitka anymore but this distinction (probably) also applies for pyinstaller
        print('CWD: {}'.format(os.path.abspath('.')))
        process_folder('.', mode=args.mode)

    print('Done!')


# SHAMELESSLY (mostly) ripped from genshin fix script
def process_folder(folder_path, mode='all', buffer_parts=None):
    for filename in os.listdir(folder_path):
        if filename.upper().startswith('DISABLED') and filename.lower().endswith('.ini'):
            continue
        if filename.upper().startswith('DESKTOP'):
            continue

        filepath = os.path.join(folder_path, filename)
        if os.path.isdir(filepath):
            process_folder(filepath, mode=mode, buffer_parts=buffer_parts)
        elif filename.endswith('.ini'):
            print('Found .ini file:', filepath)
            upgrade_ini(filepath, mode=mode, buffer_parts=buffer_parts)


def report_skipped_unfixable(ini):
    """End-of-file summary of the parts `skip_unfixable_update` left untouched.

    Printed for every ini that hit at least one class A/C/D hash, so the CLI and
    the GUI CLI-output both show it without extra plumbing (the GUI redirects
    `sys.stdout` while running the engine).
    """
    skipped = getattr(ini, 'skipped_unfixable', None)
    if not skipped:
        return
    print()
    print('! {} part(s) were left untouched: the model changed in a newer game '
          'version,'.format(len(skipped)))
    print('! so a hash replacement there would reuse old geometry and corrupt the mod.')
    for hash, component, era in skipped:
        print('    - {:8} {}{}'.format(hash, component,
                                    ' (changed in %s)' % era if era else ''))
    print()


def report_failed_parts(ini):
    """End-of-file summary of the parts whose chain stopped on a failed command.

    `ExecutionResult.failed` used to be a silent stop: the remaining commands of that part were
    skipped, yet the file was saved and reported as fixed. Same style as
    `report_skipped_unfixable`, so the CLI and the GUI CLI panel both show it.
    """
    failed = getattr(ini, 'failed_hashes', None)
    if not failed:
        return
    print()
    print('! {} part(s) could not be repaired: the command chain stopped there,'.format(len(failed)))
    print('! so the rest of that part was left as it was.')
    for hash in failed:
        print('    - {:8}'.format(hash))
    print()


def upgrade_ini(filepath, mode='all', buffer_parts=None):
    try:
        # Errors occuring here is fine as no write operations to the ini nor any buffers are performed
        ini = Ini(filepath).upgrade(mode, buffer_parts)
    except Exception as x:
        print('Error occurred: {}'.format(x))
        print('No changes have been applied to {}!'.format(filepath))
        print()
        print(traceback.format_exc())
        print()
        return False

    try:
        # Content of the ini and any modified buffers get written to disk in this function
        # Since the code for this function is more concise and predictable, the chance of it failing
        # is low, but it can happen if Windows doesn't want to cooperate and write for whatever reason.
        ini.save()
    except Exception as X:
        print('Fatal error occurred while saving changes for {}!'.format(filepath))
        print('Its likely that your mod has been corrupted. You must redownload it from the source before attempting to fix it again.')
        print()
        print(traceback.format_exc())
        print()
        return False

    report_skipped_unfixable(ini)
    report_failed_parts(ini)
    return True


# MARK: Ini
class Ini():
    def __init__(self, filepath):
        self.filepath = filepath
        # Read the RAW bytes so the original line ending survives: `Path.read_text()` translates
        # `\r\n` to `\n`, and `save()` used to translate it back to `\r\n` on Windows, so every
        # LF mod became a CRLF one just because the tool touched it.
        raw = Path(self.filepath).read_bytes()
        try:
            text = raw.decode('utf-8')
            self.encoding = 'utf-8'
        except UnicodeDecodeError:
            text = raw.decode('gb2312')
            self.encoding = 'gb2312'

        # A file that uses CRLF everywhere is written back with CRLF; anything else (all LF, or a
        # mixture of both) is written with LF - the form `self.content` is kept in.
        self.line_ending = ('\r\n' if text.count('\r\n') and
                            text.count('\n') == text.count('\r\n') else '\n')
        self.content = text.replace('\r\n', '\n')
        

        # The random ordering of sets is annoying
        # Use a list for the hashes that will be iterated on
        # and a set for the hashes I already iterated on
        self._hashes = []
        self._touched = False
        self._done_hashes = set()

        # Agenda 4: how many commands this flow deliberately left for the other one (printed once
        # per file, so a user who only ran one flow knows the work is not finished).
        self.deferred_buffer = 0
        self.deferred_hash = 0
        # Buffer commands the selection deliberately switched off (printed once per file so a
        # "Fix Buffers"-only run does not look silent about the stride work it skipped).
        self.skipped_buffer_parts = 0
        # Which buffer fixes this run may perform; replaced by `upgrade()`.
        self._buffer_parts = DEFAULT_BUFFER_PARTS

        # Only write the modified buffers at the very end after the ini is saved, since
        # the ini can be backed up, while backing up buffers is not not reasonable.
        # Buffer with multiple fixes: will be read from the mod directory for the first
        # fix, and from this dict in memory for subsequent fixes 
        self.modified_buffers = {
            # buffer_filepath: buffer_data
        }

        # Parts that `skip_unfixable_update` refused to rewrite (model changed in a
        # newer version). Filled while the blocks run, printed once per file by
        # `report_skipped_unfixable`. Per-ini (not module-global) so repeated runs
        # from the GUI never accumulate each other's entries.
        self.skipped_unfixable = []

        # Parts whose command chain stopped on a failed command (`create_new_section` with an
        # unresolved placeholder, ...). Printed once per file by `report_failed_parts`, so a
        # half-fixed file can never be reported as a clean success.
        self.failed_hashes = []

        # Get all (uncommented) hashes in the ini.
        # `(?:^|\n)` so a `hash =` line at offset 0 (first line of the file) is found too -
        # without it that line stayed invisible and its block never ran. Values are lowered
        # because every key of `hash_commands` is lowercase, so a mod that writes its hashes
        # in uppercase used to be skipped with "No tasks available".
        pattern = re.compile(r'(?:^|\n)\s*hash\s*=\s*([a-f0-9]*)', flags=re.IGNORECASE)
        self._hashes = [h.lower() for h in pattern.findall(self.content)]

        # `_file_hashes` stays put: the forward buffer walk runs under the hash the file carries,
        # even after the hash loop has drained `_hashes`.
        self._file_hashes = list(self._hashes)
    
    def upgrade(self, mode='all', buffer_parts=None):
        self._buffer_parts = normalize_buffer_parts(buffer_parts)
        while len(self._hashes) > 0:
            hash = self._hashes.pop()
            if hash not in self._done_hashes:
                if hash in hash_commands:
                    commands = hash_commands[hash]
                    if mode == 'buffer' and not self.buffer_commands_in(commands):
                        # Nothing this flow can do here. Running it anyway would print the
                        # block's `log` lines - hash-flow labels for work that is deferred -
                        # so only its counters are added (the totals `execute` reports).
                        self.count_deferred(commands)
                    else:
                        print(f'\tProcessing {hash}:')
                        default_args = DefaultArgs(hash=hash, ini=self, data={}, tabs=2, mode=mode,
                                                   buffer_parts=self._buffer_parts)
                        self.execute(commands, default_args)
                else:
                    print(f'\tSkipping {hash}: No tasks available')
            else:
                print(f'\tSkipping {hash}: Already Checked/Processed')

            self._done_hashes.add(str(hash).lower())

        # Auto-detect logic for Jane Doe / Dialyn blend fixes has been moved
        # to the standalone remapper tools to avoid double-remap conflicts.
        # See: Jane.remapper.py / Dialyn.remapper.py

        # Agenda 4 step 0: blocks that are only reachable through the `; hash` trail. The pass
        # runs buffer commands only, so hash mode has nothing to do there.
        if mode != 'hash':
            self.run_trail_pass()
        # ... and blocks the hash flow would only reach later (buffer mode cannot walk the chain by
        # running `update_hash`, so it reads the chain from the command table).
        if mode == 'buffer':
            self.run_buffer_chain()

        if self.deferred_buffer:
            print('\t+ {} buffer command(s) left to the buffer flow'.format(self.deferred_buffer))
        if self.deferred_hash:
            print('\t+ {} hash command(s) left to the hash flow'.format(self.deferred_hash))
        if self.skipped_buffer_parts:
            print('\t+ {} buffer command(s) skipped by the fix selection'
                  .format(self.skipped_buffer_parts))

        return self

    def buffer_commands_in(self, commands):
        """Commands of one block the current buffer selection lets run."""
        enabled = buffer_command_names(self._buffer_parts)
        return [command for command in commands
                if getattr(command[0], '__name__', '') in enabled]

    def count_deferred(self, commands):
        """Add a skipped block to the counters `execute` keeps, without printing anything."""
        enabled = buffer_command_names(self._buffer_parts)
        for command in commands:
            name = getattr(command[0], '__name__', '')
            if name in NEUTRAL_COMMAND_NAMES:
                continue
            if name in BUFFER_COMMAND_NAMES:
                if name not in enabled:
                    self.skipped_buffer_parts += 1
            else:
                self.deferred_hash += 1

    def run_trail_pass(self):
        r"""Run the buffer commands of blocks the `; hash` trail still points at.

        After the hash flow moved a hash, the old block is no longer reachable through the
        active hashes in the file. Five `blend` blocks live only in such old blocks, so their
        remap would be lost forever. Every decision is still made from the file itself (trail,
        `;stride`, `;blend_indices`, ledger, buffer size), so running this pass in either order
        gives the same bytes; nothing here writes a `hash` line.
        """
        todo = []
        for trail_hash, active_hash in trail_hash_pairs(self.content):
            # A block the active hashes already ran needs nothing from the trail.
            if trail_hash in self._done_hashes:
                continue
            buffer_commands = self.buffer_commands_in(hash_commands.get(trail_hash, ()))
            if buffer_commands:
                todo.append((trail_hash, active_hash, buffer_commands))

        results = [self.run_buffer_block(trail_hash, active_hash, commands,
                                         'section hash {}, `; hash` trail'.format(active_hash))
                   for trail_hash, active_hash, commands in todo]
        changed = results.count('wrote')
        warned = results.count('warned')

        # One line instead of one per buffer - but a guard that refused to write must never
        # disappear, because that warning is the only signal that the mod needs a look.
        if todo and not changed:
            print('\tTrail: {} block(s) reached through `; hash`, {}'.format(
                len(todo),
                '{} with a warning'.format(warned) if warned else 'nothing to fix'))

    def run_buffer_chain(self):
        r"""Run the buffer commands of the blocks the hash flow would reach after this hash.

        Buffer mode writes no hash line, so `update_hash` cannot be run to learn where the chain
        goes. The targets are literals in the module table (`(update_hash, ('5c33833e',))`), so
        the chain is read from there and nothing is written to discover it. Every block runs under
        the hash the file carries now - like the trail pass, which walks the same chain backwards -
        and a buffer whose section does not exist yet reports "no section" and writes nothing.
        """
        ahead = wrote = 0
        for active_hash in dict.fromkeys(self._file_hashes):
            current, seen = active_hash, {active_hash}
            for _hop in range(MAX_CHAIN_HOPS):
                targets = [target for target in forward_hashes(hash_commands.get(current, ()))
                           if target not in seen]
                if not targets:
                    break
                current = targets[0]
                seen.add(current)
                commands = self.buffer_commands_in(hash_commands.get(current, ()))
                if not commands:
                    continue
                ahead += 1
                if self.run_buffer_block(current, active_hash, commands,
                                         'forward chain, section hash {}'
                                         .format(active_hash)) == 'wrote':
                    wrote += 1

        if ahead and not wrote:
            print('\tChain: {} block(s) ahead of the file hash, nothing to fix'.format(ahead))

    def run_buffer_block(self, block_hash, section_hash, commands, note):
        r"""Run one buffer-only block and report it; `note` ends the header line.

        Returns `'wrote'`, `'warned'` (a guard refused to write) or `None` (already fixed).
        """
        previous_touched = self._touched
        self._touched = False                   # measure this block only
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.execute(commands, DefaultArgs(hash=block_hash, ini=self, data={}, tabs=2,
                                               section_hash=section_hash, mode='buffer',
                                               buffer_parts=self._buffer_parts))
        touched = self._touched
        self._touched = previous_touched or touched

        lines = [line for line in output.getvalue().splitlines() if line.strip()]
        if not touched:
            # Already fixed: keep only the guards that refused to write, so an up-to-date mod does
            # not repeat one "Skipping ..." line per buffer on every run.
            lines = [line for line in lines if WARNING_LINE_RE.search(line)]
            if not lines:
                return None

        print('\tProcessing {}: buffer only ({})'.format(block_hash, note))
        for line in lines:
            print(line)
        return 'wrote' if touched else 'warned'

    def execute(self, commands, default_args):
        # Neutral `log` lines describe the command that follows them, so outside `all` they
        # are held back for one step: a `log` right before a buffer command the flow leaves
        # to the other one is dropped together with it (`Fix Buffers` alone no longer prints
        # the stride conversion line, hash mode no longer prints the buffer work it defers).
        # Any other command, or the end of the list, flushes them, so every log that is still
        # true keeps its place.
        pending_logs = []

        def flush_logs():
            for pending in pending_logs:
                args = pending[1] if len(pending) > 1 else {}
                log_command = pending[0](**args) if isinstance(args, dict) else pending[0](*args)
                log_command.execute(default_args)
            pending_logs.clear()

        for command in commands:
            clss = command[0]
            name = getattr(clss, '__name__', '')
            if name == 'log' and default_args.mode in ('buffer', 'hash'):
                pending_logs.append(command)
                continue
            if not command_allowed(clss, default_args.mode, default_args.buffer_parts):
                # Counted, not printed: one line per file is enough, and the skipped class is
                # the other flow's job (`hash` skips .buf work, `buffer` skips hash work).
                if name in BUFFER_COMMAND_NAMES:
                    # Both flows leave buffer work to the other one: `hash` defers it and
                    # `buffer` switches it off, so its log lines go with it either way.
                    if default_args.mode == 'hash':
                        self.deferred_buffer += 1
                    else:
                        self.skipped_buffer_parts += 1
                    pending_logs.clear()
                else:
                    self.deferred_hash += 1
                    flush_logs()
                continue
            flush_logs()
            args = command[1] if len(command) > 1 else {}
            instance = clss(**args) if isinstance(args, dict) else clss(*args) 
            result: ExecutionResult = instance.execute(default_args)

            self._touched = self._touched or result.touched
            if result.failed:
                # The chain stops here, but the rest of the file is still saved - so the failure
                # has to stay visible (`report_failed_parts`).
                self.failed_hashes.append(default_args.hash)
                print()
                return

            if result.queue_hashes:
                # Only add the hashes that I haven't already iterated on. Keys are lowercase,
                # so queued values are normalized the same way (`str()` keeps a non-string
                # argument from turning into an AttributeError that aborts the whole file).
                self._hashes.extend(set(str(h).lower() for h in result.queue_hashes)
                                    .difference(self._done_hashes))

            if result.queue_commands:
                self.execute(result.queue_commands, default_args)

            if result.signal_break:
                flush_logs()
                return

        flush_logs()
        return default_args

    def save(self):
        if self._touched:
            basename = os.path.basename(self.filepath).split('.ini')[0]
            
            backup_dir = None
            
            # --- START HEURISTIC AV FIX ---
            # Implemented a safe upward relative traversal to locate the root ZZMI cache directory.
            # This completely eliminates the need for aggressive A-Z drive enumeration,
            # which is commonly flagged by Antivirus heuristic engines as Ransomware/Spyware behavior.
            current_path = Path(self.filepath).parent.resolve()
            for parent in [current_path] + list(current_path.parents):
                test_path = parent / 'Data' / 'ZZMI'
                if test_path.is_dir():
                    backup_dir = test_path / '(.ini) Caches'
                    break
                if parent.name.upper() == 'ZZMI':
                    backup_dir = parent / '(.ini) Caches'
                    break
                test_path_direct = parent / 'ZZMI'
                if test_path_direct.is_dir():
                    backup_dir = test_path_direct / '(.ini) Caches'
                    break
            
            if backup_dir:
                backup_dir = str(backup_dir.absolute())
            else:
                # Safe fallback: Defaulting to the local mod directory.
                backup_dir = os.path.abspath(self.filepath.split(basename+'.ini')[0])
            # --- END HEURISTIC AV FIX ---
            
            try:
                os.makedirs(backup_dir, exist_ok=True)
            except Exception as e:
                print(f"⚠  Failed to create external backup folder at '{backup_dir}': {e}")
                backup_dir = os.path.abspath(self.filepath.split(basename+'.ini')[0])
            
            backup_filename = f'DISABLED_BACKUP_{int(time.time())}_{basename}.txt'
            backup_fullpath = os.path.join(backup_dir, backup_filename)

            try:
                import shutil
                shutil.move(self.filepath, backup_fullpath)
                print(f'Created Backup: {backup_filename} at {backup_dir}')
            except Exception as e:
                print(f"⚠  Failed to relocate backup externally (Different Drive/Access): {e}")
                
                try:
                    backup_fallback_filename = f'DISABLED_BACKUP_{int(time.time())}.{basename}.txt'
                    backup_fallback_dir = os.path.abspath(self.filepath.split(basename+'.ini')[0])
                    backup_fallback_path = os.path.join(backup_fallback_dir, backup_fallback_filename)
                    
                    # Byte copy: the emergency backup must be IDENTICAL to the original, so it
                    # must not be re-encoded nor re-ended by the text layer.
                    with open(self.filepath, 'rb') as original_file:
                        original_content = original_file.read()
                    with open(backup_fallback_path, 'wb') as backup_file:
                        backup_file.write(original_content)
                    print(f'Created Backup (Emergency): {backup_fallback_filename} at {backup_fallback_dir}')
                except Exception as ex:
                    print(f"✖ Failed to create emergency backup: {ex}")

            # `newline=''` stops Python from translating on top of `self.line_ending`, so an LF
            # mod stays LF and a CRLF mod stays CRLF.
            with open(self.filepath, 'w', encoding=self.encoding, newline='') as updated_ini:
                updated_ini.write(self.content.replace('\r\n', '\n')
                                  .replace('\n', self.line_ending))

            if len(self.modified_buffers) > 0:
                print('Writing updated buffers')
                
                # --- START HEURISTIC AV FIX (.BUF) ---
                # Safe upward relative traversal for .buf backup folder.
                buf_backup_dir = None
                current_path = Path(self.filepath).parent.resolve()
                for parent in [current_path] + list(current_path.parents):
                    test_path = parent / 'Data' / 'ZZMI'
                    if test_path.is_dir():
                        buf_backup_dir = test_path / '(.buf) Backup'
                        break
                    if parent.name.upper() == 'ZZMI':
                        buf_backup_dir = parent / '(.buf) Backup'
                        break
                    test_path_direct = parent / 'ZZMI'
                    if test_path_direct.is_dir():
                        buf_backup_dir = test_path_direct / '(.buf) Backup'
                        break
                # --- END HEURISTIC AV FIX (.BUF) ---
                
                for filepath, data in self.modified_buffers.items():
                    # Backup original file before overwriting
                    original_path = Path(filepath)
                    if original_path.exists():
                        # Determine backup filepath gracefully
                        if buf_backup_dir:
                            try:
                                relative = original_path.relative_to(Path(self.filepath).parent)
                                backup_file = Path(str(buf_backup_dir)) / relative
                            except ValueError:
                                backup_file = Path(str(buf_backup_dir)) / original_path.name
                        else:
                            # Fallback: Safe local assignment within the same mod directory
                            backup_file = original_path.parent / f'DISABLED_BACKUP_{int(time.time())}_{original_path.name}'
                        
                        try:
                            os.makedirs(str(backup_file.parent), exist_ok=True)
                            import shutil
                            shutil.copy2(str(original_path), str(backup_file))
                            print(f'\tBacked up: {original_path.name} -> {backup_file}')
                        except Exception as be:
                            print(f"\t⚠  Failed to backup {original_path.name}: {be}")
                    
                    # Write the new buffer
                    with open(filepath, 'wb') as f:
                        f.write(data)
                    print('\tSaved: {}'.format(filepath))

                # Only now are the bytes on disk, so this is the moment to persist the ledger
                # that lets the next pass tell "already fixed" from "still to fix".
                for folder in {str(Path(filepath).parent) for filepath in self.modified_buffers}:
                    flush_fixer_state(folder)

            print('Updates applied')
        else:
            print('No changes applied')
        print()

    def has_hash(self, hash):
        # Hashes are lowercase everywhere (`hash_commands` keys, `Ini._hashes`), so compare in
        # that form: an uppercase hash in a mod names the same part.
        hash = str(hash).lower()
        return (
            (hash in self._hashes)
            or (hash in self._done_hashes)
        )

    def section_blocks(self, title):
        r"""Body of every `[TextureOverride<title>]` section (all copies).

        `(?:^|\n)` is used so that a section which is the FIRST line of the file
        is detected as well (without it, `\n\[` never matches at offset 0 -
        proven by the provider-file patcher test, 12 Oct 2026).
        """
        blocks = []
        pattern = re.compile(r'(?:^|\n)\[TextureOverride%s\]' % re.escape(title))
        for match in pattern.finditer(self.content):
            following = re.compile(r'\n\[').search(self.content, match.end())
            blocks.append(
                self.content[match.end():following.start() if following else len(self.content)]
            )
        return blocks

    def has_hash_in_section(self, hash, title):
        r"""Whether `[TextureOverride<title>]` already carries that hash - either as
        an ACTIVE line or as the legacy comment (`; hash = x`) written by `update_hash`.

        `has_hash` only looks at active lines, so a section whose hash was just moved
        is left behind as `; hash = <old>`; `add_section_if_missing` then treats that
        section as missing and adds a NEW COPY on every run (measured 12 Oct 2026:
        active hashes of a synthetic mod went 122 -> 123 -> 124 -> 125, i.e.
        `[TextureOverrideNicole.Hair.IB]` grew by one section per run).
        """
        if self.has_hash(hash):
            return True
        if not title or not isinstance(title, str):
            return False
        pattern = re.compile(r'^\s*;?\s*hash\s*=\s*%s\s*$' % re.escape(hash),
                             flags=re.IGNORECASE | re.MULTILINE)
        return any(pattern.search(block) for block in self.section_blocks(title))

    def rename_variant_anchor(self, hash, title, section_content=''):
        r"""Rename a bare anchor an older run titled after a variant skin.

        `add_section_if_missing` only checks whether the hash exists, so once a base-character
        mod got `[TextureOverrideJaneDoeNocturneOfLight.Hair.IB]` from an older run (last module
        won) every later run kept that title, even though the engine now adds the section as
        `[TextureOverrideJaneDoe.Hair.IB]`.  The hash is unchanged and VF2 matches sections by
        hash, so only the label is wrong - but it names the wrong character in a base mod.

        Renames only a bare anchor (hash line plus `section_content`, nothing else) that still
        carries a demoted skin's title, in a BASE mod (a skin mod carries hashes only that skin
        defines), and only when it is the sole copy - an existing correctly titled section or a
        duplicated anchor is left alone.  Returns the old title, or None when nothing changed.
        """
        hash = str(hash).lower()
        variant_titles = VARIANT_SECTION_TITLES.get(hash)
        if not variant_titles or not title or title in variant_titles:
            return None
        if (set(self._hashes) | self._done_hashes) & VARIANT_EXCLUSIVE_HASHES.get(hash, set()):
            return None
        hash_line = re.compile(r'^\s*;?\s*hash\s*=\s*%s\s*$' % re.escape(hash),
                               flags=re.IGNORECASE | re.MULTILINE)
        if any(hash_line.search(block) for block in self.section_blocks(title)):
            return None

        expected = 'hash = {}\n{}'.format(hash, section_content).strip()
        candidates = [(old, block) for old in variant_titles
                      for block in self.section_blocks(old)]
        if len(candidates) != 1:
            return None
        old_title, body = candidates[0]
        if body.strip() != expected:
            return None

        pattern = re.compile(r'^\[TextureOverride%s\]' % re.escape(old_title), flags=re.MULTILINE)
        self.content = pattern.sub(lambda match: '[TextureOverride{}]'.format(title),
                                   self.content, count=1)
        return old_title


# MARK: Commands

def get_critical_content(section):
    hash = None
    match_first_index = None
    critical_lines = []
    pattern = re.compile(r'^\s*(.*?)\s*=\s*(.*?)\s*$', flags=re.IGNORECASE)

    for line in section.splitlines():
        line_match = pattern.match(line)
        
        if line.strip().startswith('['):
            continue
        elif line_match and line_match.group(1).lower() == 'hash':
            hash = line_match.group(2)
        elif line_match and line_match.group(1).lower() == 'match_first_index':
            match_first_index = line_match.group(2)
        else:
            critical_lines.append(line)

    return '\n'.join(critical_lines), hash, match_first_index


# Returns all resources used by a commandlist
# Hardcoded to only return vb1 i.e. texcoord resources for now
# (TextureOverride sections are special commandlists)
def process_commandlist(ini_content: str, commandlist: str, target: str):
    # The captured field name is compared case-insensitively: the pattern below is
    # IGNORECASE, so `VB1 =`/`RUN =` must behave like `vb1 =`/`run =`. The target is
    # escaped as well because it is interpolated into the pattern.
    target = target.lower()
    line_pattern = re.compile(r'^\s*(run|{})\s*=\s*(.*)\s*$'.format(re.escape(target)), flags=re.IGNORECASE)
    resources = []

    for line in commandlist.splitlines():
        line_match = line_pattern.match(line)
        if not line_match: continue

        if line_match.group(1).lower() == target:
            resources.append(line_match.group(2))

        # Must check the commandlists that are run within the
        # the current commandlist for the resource as well
        elif line_match.group(1).lower() == 'run':
            commandlist_title = line_match.group(2)
            pattern = get_section_title_pattern(commandlist_title)
            commandlist_match = pattern.search(ini_content + '\n[')
            if commandlist_match:
                sub_resources = process_commandlist(ini_content, commandlist_match.group(1), target)
                resources.extend(sub_resources)

    return resources


@dataclass
class DefaultArgs():
    hash : str
    ini  : Ini
    tabs : int
    data : dict[str, str]
    # Set only by the `; hash` trail pass: the hash the file carries NOW, while `hash` stays the
    # historical block being executed. Buffer commands look sections up under this value.
    section_hash : str = None
    # Agenda 4: which command classes may run - 'all' (default), 'hash', or 'buffer'.
    mode : str = 'all'
    # Buffer mode only: which buffer fixes run - a subset of {'stride', 'buffers'}.
    # The default keeps both, so a caller that does not pass anything is unchanged.
    buffer_parts : frozenset = DEFAULT_BUFFER_PARTS


@dataclass
class ExecutionResult():
    touched        : bool = False
    failed         : bool = False
    signal_break   : bool = False
    queue_hashes   : tuple[str] = None
    queue_commands : tuple[str] = None


@dataclass(init=False)
class log():
    text: tuple[str]

    def __init__(self, *text):
        self.text = text

    def execute(self, default_args: DefaultArgs):
        tabs        = default_args.tabs

        info  = self.text[0]
        hash  = self.text[1] if len(self.text) > 1 else ''
        title = self.text[2] if len(self.text) > 2 else ''
        rest  = self.text[3:] if len(self.text) > 3 else []

        s = '{}{:34}'.format('\t'*tabs, info)
        if hash  : s += ' - {:8}'.format(hash)
        if title : s += ' - {}'.format(title) 
        if rest  : s += ' - '.join(rest)

        print(s)

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass
class skip_unfixable_update():
    r"""A transition whose model changed. Writes NOTHING - only reports.

    For these hashes (class A/C/D in AIWorks/transisi_tidak_dapat_diperbaiki.json)
    a hash replacement is what BREAKS the mod: the old mesh/weights get renamed to
    the new hash, so the game renders old geometry as if it were the new model.
    The provider file comments them out (取消更新) and the DB transition log marks
    them 不可修复 (not repairable), so the correct action is to leave the part as
    it is and TELL the user, instead of writing `; hash = <old>` as if it worked.

    Registered per component-era group (1 IB + 4 VB) in the character modules, so
    a mod of that era gets one warning per skipped part plus an end-of-file summary
    (`report_skipped_unfixable`).
    """
    component : str = ''
    era       : str = ''

    def execute(self, default_args: DefaultArgs):
        tabs = default_args.tabs
        hash = default_args.hash
        pad  = '\t' * tabs

        head = '{}{:34}'.format(pad, '! Skipped (model changed):')
        head += ' {:8}'.format(hash)
        if self.component:
            head += ' - {}'.format(self.component)
        print(head)
        print('{}\t   old geometry/weights cannot be reused in {} - part left untouched'
              .format(pad, self.era or 'a newer version'))

        skipped = getattr(default_args.ini, 'skipped_unfixable', None)
        if skipped is not None:
            skipped.append((hash, self.component, self.era))

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass
class update_hash():
    new_hash: str

    def execute(self, default_args: DefaultArgs):
        ini         = default_args.ini
        active_hash = default_args.hash

        # `(?:^|\n)` so a `hash =` line at offset 0 is replaced as well; at offset 0 the
        # captured prefix is empty, so the output simply starts with the new hash line.
        # `(?![0-9A-Fa-f])` closes the value: without it a shorter hash also rewrote a longer hash
        # that merely starts with it (`cafebabe` cut `hash = cafebabe11` into `cafebabe99` + `11`).
        pattern = re.compile(r'((?:^|\n)\s*)(hash\s*=\s*{})(?![0-9A-Fa-f])'.format(active_hash),
                             flags=re.IGNORECASE)
        ini.content, sub_count = pattern.subn(r'\1hash = {}\n; \2'.format(self.new_hash), ini.content)

        default_args.hash = self.new_hash

        # `touched` follows the provider file (3.2H): only a real substitution is a change, so a
        # part that is already up to date no longer prints "Updates applied" and no longer makes
        # a backup for a file that ends up byte-identical.
        note = ('+ Updating {} hash(es) to {}'.format(sub_count, self.new_hash) if sub_count else
                '+ hash = {} is already the latest'.format(active_hash))

        return ExecutionResult(
            touched        = sub_count > 0,
            failed         = False,
            signal_break   = False,
            queue_hashes   = (self.new_hash,),
            queue_commands = (
                (log, (note,)),
            )
        )


@dataclass
class comment_sections():

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini
        hash = default_args.hash

        pattern = get_section_hash_pattern(hash)
        new_ini_content = ''

        prev_j = 0
        commented_count = 0
        section_matches = pattern.finditer(ini.content)
        for section_match in section_matches:
            i, j = section_match.span(1)
            commented_section = '\n'.join(['; ' + line for line in section_match.group(1).splitlines()])
            commented_count  += 1

            new_ini_content += ini.content[prev_j:i] + commented_section
            prev_j = j

        new_ini_content += ini.content[prev_j:]
        
        ini.content = new_ini_content

        # 0 sections commented = nothing changed: no "Updates applied", no backup.
        return ExecutionResult(
            touched        = commented_count > 0,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = (
                (log, ('- Commented {} relevant section(s)'.format(commented_count),)),
            )
        )


@dataclass
class comment_commandlists():
    commandlist_title: str

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini

        pattern = get_section_title_pattern(self.commandlist_title)
        new_ini_content = ''

        prev_j = 0
        commented_count = 0
        commandlist_matches = pattern.finditer(ini.content)
        for commandlist_match in commandlist_matches:
            i, j = commandlist_match.span(1)
            commented_commandlist = '\n'.join(['; ' + line for line in commandlist_match.group(1).splitlines()])
            commented_count  += 1

            new_ini_content += ini.content[prev_j:i] + commented_commandlist
            prev_j = j

        new_ini_content += ini.content[prev_j:]
        
        ini.content = new_ini_content

        # 0 commandlists commented = nothing changed: no "Updates applied", no backup.
        return ExecutionResult(
            touched        = commented_count > 0,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = (
                (log, ('- Commented {} relevant commandlist(s)'.format(commented_count),)),
            )
        )


@dataclass(kw_only=True)
class remove_section():
    capture_content : str = None
    capture_position: str = None

    def execute(self, default_args: DefaultArgs):
        ini         = default_args.ini
        active_hash = default_args.hash
        data        = default_args.data

        pattern = get_section_hash_pattern(active_hash)
        section_match = pattern.search(ini.content)
        if not section_match: raise Exception('Bad regex')
        start, end = section_match.span(1)

        if self.capture_content:
            data[self.capture_content] = get_critical_content(section_match.group(1))[0]
        if self.capture_position:
            data[self.capture_position] = str(start)

        ini.content = ini.content[:start] + ini.content[end:]

        return ExecutionResult(
            touched        = True,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass(kw_only=True)
class remove_indexed_sections():
    capture_content         : str = None
    capture_indexed_content : str = None
    capture_position        : str = None

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini
        hash = default_args.hash
        data = default_args.data
        
        pattern = get_section_hash_pattern(hash)
        new_ini_content = ''   # ini with ib sections removed
        position        = -1   # First Occurence Deletion Start Position
        prev_end         = 0
        removed_count    = 0   # 0 = nothing matched, so nothing may claim a change

        section_matches = pattern.finditer(ini.content)
        for section_match in section_matches:
            if re.search(r'\n\s*match_first_index\s*=', section_match.group(1), flags=re.IGNORECASE):
                if self.capture_indexed_content:
                    critical_content, _, match_first_index = get_critical_content(section_match.group(1))
                    placeholder = '{}{}{}'.format(self.capture_indexed_content, match_first_index, self.capture_indexed_content)
                    data[placeholder] = critical_content
            else:
                if self.capture_content:
                    critical_content = get_critical_content(section_match.group(1))[0]
                    placeholder = self.capture_content
                    data[placeholder] = critical_content

            start, end = section_match.span()
            if position == -1:
                position = start

            new_ini_content += ini.content[prev_end:start]
            prev_end = end
            removed_count += 1

        new_ini_content += ini.content[prev_end:]
        ini.content = new_ini_content

        if self.capture_position:
            # Never -1: `create_new_section` inserts with content[:pos] + new + content[pos:],
            # so -1 would drop the new section INSIDE the last line of the file (proven by the
            # no-trailing-newline fixture).  With no matching section the new content simply
            # belongs at the end of the file.
            data[self.capture_position] = str(position if position >= 0 else len(ini.content))

        return ExecutionResult(
            touched        = removed_count > 0,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass(kw_only=True)
class capture_section():
    capture_content  : str = None
    capture_position : str = None

    def execute(self, default_args: DefaultArgs):
        ini         = default_args.ini
        active_hash = default_args.hash
        data        = default_args.data

        pattern = get_section_hash_pattern(active_hash)
        section_match = pattern.search(ini.content)
        if not section_match: raise Exception('Bad regex')
        _, end = section_match.span(1)

        if self.capture_content:
            data[self.capture_content] = get_critical_content(section_match.group(1))[0]
        if self.capture_position:
            data[self.capture_position] = str(end + 1)

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass(kw_only=True)
class create_new_section():
    section_content  : str
    saved_position   : str = None
    capture_position : str = None

    def execute(self, default_args: DefaultArgs):
        ini         = default_args.ini
        data        = default_args.data

        pos = -1
        if self.saved_position and self.saved_position in data:
            pos = int(data[self.saved_position])

        for placeholder, value in data.items():
            if placeholder.startswith('_'):
                continue
            self.section_content = self.section_content.replace(placeholder, value)

        for emoji in ['🍰', '🌲', '🤍']:
            if emoji in self.section_content:
                print('Section substitution failed')
                print(self.section_content)
                return ExecutionResult(
                    touched        = False,
                    failed         = True,
                    signal_break   = False,
                    queue_hashes   = None,
                    queue_commands = None
                )
  
        if self.capture_position:
            data[self.capture_position] = str(len(self.section_content) + pos)

        ini.content = ini.content[:pos] + self.section_content + ini.content[pos:]

        return ExecutionResult(
            touched        = True,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = None
        )


@dataclass(kw_only=True)
class transfer_indexed_sections():
    # The field must stay `src_indices`: execute() reads self.src_indices and every
    # caller (Grace.py, Lucy.py) passes src_indices=... .  Any other name makes those
    # modules raise TypeError, which aborts the whole mod file (found 13 Oct 2026).
    trg_indices: tuple[str] = None
    src_indices: tuple[str] = None
    # A module writes ONE index map and hands the same dict to this command and to the
    # attached `check_indexed_sections` (see `register_index_checks`): the transfer ignores
    # these two, the check repairs a stale `match_index_count` with them.  Without the
    # fields here the shared map would raise TypeError.
    trg_counts : tuple[str] = None
    fix        : bool = False

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini
        # The local name deliberately shadows the builtin `hash`: every expression
        # below needs default_args.hash.  Referring to the builtin by accident built
        # a pattern that matched nothing, so the command returned as a silent no-op
        # (also found 13 Oct 2026).
        hash = default_args.hash
        data = default_args.data

        title = None
        p = get_section_hash_pattern(hash)
        ib_matches = p.findall(ini.content)
        indexed_ib_count = 0
        current_indices = set()
        for m in ib_matches:
            first = re.search(r'\n\s*match_first_index\s*=\s*([0-9]+)', m)
            if first:
                indexed_ib_count += 1
                current_indices.add(first.group(1))
                if not title: title = re.match(r'^\[TextureOverride(.*?)\]', m, flags=re.IGNORECASE).group(1)[:-1]
            else:
                if not title: title = re.match(r'^\[TextureOverride(.*?)\]', m, flags=re.IGNORECASE).group(1)[:-2]

        if indexed_ib_count == 0:
            return ExecutionResult()

        # A hash that did NOT change (Orphie 2.2 -> 3.3) is visited on every pass, so the
        # transfer must recognise the state it already produced: without this the second
        # pass captured nothing, `remove_indexed_sections` deleted every section and
        # `create_new_section` then failed on the leftover `\U0001f90d<index>\U0001f90d`
        # placeholder, leaving the file with the deletion.
        src_needed = {str(index) for index in self.src_indices if str(index) != '-1'}
        trg_needed = {str(index) for index in self.trg_indices if str(index) != '-1'}
        if current_indices == trg_needed:
            return ExecutionResult()

        # Every source index is copied into the rebuilt section, so a source that is already
        # gone cannot be captured again: refuse instead of deleting sections whose
        # placeholder would then stay unresolved, and stop the chain visibly.
        missing = src_needed - current_indices
        if missing:
            print('Indexed transfer refused: source indices {} are missing, so the '
                  'sections cannot be rebuilt.'.format(', '.join(sorted(missing))))
            return ExecutionResult(failed=True)

        # The rebuild drops every indexed section of this hash, so an index in neither map
        # (a hand-written section, or a segmentation this map was never made for) is deleted
        # without being asked: say so.  An index that IS mapped from src but lost its target
        # is the intended shrink and stays silent.
        outside = current_indices - src_needed - trg_needed
        if outside:
            print('Indexed transfer: index(es) {} are not in the index map, so their '
                  'sections are removed.'.format(', '.join(sorted(outside))))

        unindexed_ib_content = '\n'.join([
            f'[TextureOverride{title}IB]',
            f'hash = {hash}',
            '🍰',
            '',
            ''
        ])

        alpha = [
            'A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J',
            'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T',
            'U', 'V', 'W', 'X', 'Y', 'Z'
        ]
        content = ''
        for i, (trg_index, src_index) in enumerate(zip(self.trg_indices, self.src_indices)):
            content += '\n'.join([
                f'[TextureOverride{title}{alpha[i]}]',
                f'hash = {hash}',
                f'match_first_index = {trg_index}',
                f'🤍{src_index}🤍' if src_index != '-1' else 'ib = null',
                '',
                ''
            ])

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = (
                (remove_indexed_sections, {'capture_content': '🍰', 'capture_indexed_content': '🤍', 'capture_position': '🌲'}),
                (create_new_section,      {'saved_position': '🌲', 'section_content': content}),
                (create_new_section,      {'saved_position': '🌲', 'section_content': unindexed_ib_content}),
            ) if indexed_ib_count < len(ib_matches) else (
                (remove_indexed_sections, {'capture_indexed_content': '🤍', 'capture_position': '🌲'}),
                (create_new_section,      {'saved_position': '🌲', 'section_content': content}),
            ),
        )


# Patterns used by `check_indexed_sections` more than once.
SECTION_TITLE_RE = re.compile(r'\s*\[(?:Texture|Shader)Override([^\]]*)\]')
MATCH_FIRST_RE   = re.compile(r'\nmatch_first_index\s*=\s*([0-9]+)')
MATCH_COUNT_RE   = re.compile(r'\nmatch_index_count\s*=\s*([0-9]+)')
HANDLING_SKIP_RE = re.compile(r'(?im)^[ \t]*handling[ \t]*=[ \t]*skip[ \t]*$')
DRAW_AUTO_RE     = re.compile(r'(?im)^[ \t]*drawindexed[ \t]*=[ \t]*auto[ \t]*$')


def indexed_segments(indices, counts):
    """`[(start, count|None)]` for an index map, deriving missing counts.

    `counts` may list only the last segment: every other count is the difference
    to the next segment start (the same rule the transfer entry relies on).  A
    count is left as None when it cannot be derived, so callers never invent one.
    """
    starts = [str(i) for i in (indices or ())]
    given  = [str(c) for c in (counts or ())]
    out = []
    for pos, start in enumerate(starts):
        count = given[pos] if pos < len(given) and given[pos] not in ('', 'None') else None
        out.append((start, count))
    for pos in range(len(out) - 1):
        start, count = out[pos]
        nxt = out[pos + 1][0]
        if count is None and start.lstrip('-').isdigit() and nxt.lstrip('-').isdigit():
            out[pos] = (start, str(int(nxt) - int(start)))
    return out


@dataclass()
class check_indexed_sections():
    r"""Consistency self-check for indexed sections that already carry the NEW hash.

    `update_hash` entries are keyed by the OLD hash, so once a file was processed
    by an older build and already carries the new hash, those entries never run
    again: a stale `match_index_count`, a duplicate section, or an index that
    disappeared from the new segmentation can no longer be noticed.  This command
    is attached to the NEW hash (see `register_index_checks`) and re-checks the
    indexed sections against the same index map as the transfer.

    Report-only by default: it prints one line per problem and writes NOTHING.
    `fix=True` rewrites stale `match_index_count` values and comments out
    sections whose index no longer exists.  A missing `ib = null` section is
    only reported - creating it stays the transfer entry's job on purpose, so a
    report-only run can never change the ini.

    Two detections cover the "new segment" case: an indexed section without
    `match_index_count` while the map gained a segment (it then covers the new
    segment as well), and an old-style `handling = skip` + `drawindexed = auto`
    section without `match_first_index` (it draws every index of the IB).  Both
    are reported by default; `fix=True` writes the bound - `match_index_count`
    taken from the derivable next-segment start, and `match_first_index = 0`.
    The count of the LAST segment is never derived, so it is never invented.
    """
    src_indices : tuple[str] = None
    src_counts  : tuple[str] = None
    trg_indices : tuple[str] = None
    trg_counts  : tuple[str] = None
    drop_indices: tuple[str] = None
    fix         : bool = False

    # --------------------------------------------------------------- writing
    @staticmethod
    def title_of(block):
        """`[TextureOverride...]` name inside a section block ('' when absent)."""
        found = SECTION_TITLE_RE.match(block)
        return found.group(1) if found else ''

    @staticmethod
    def insert(block, anchor, line):
        """`block` with `line` inserted after the first `anchor = ...` line."""
        filled = re.sub(r'(\n' + anchor + r'[ \t]*=[^\n]*)',
                        lambda match: match.group(1) + '\n' + line, block, count=1)
        return None if filled == block else filled

    @staticmethod
    def apply_edits(content, edits):
        """Apply `(start, end, replacement)` bottom-up so earlier offsets stay valid."""
        for start, end, replacement in reversed(edits):
            content = content[:start] + replacement + content[end:]
        return content

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini
        hash = default_args.hash

        trg_segments = indexed_segments(self.trg_indices, self.trg_counts)
        src_segments = indexed_segments(self.src_indices, self.src_counts)
        expected = {start: count for start, count in trg_segments if count is not None}
        legacy   = {count for _start, count in src_segments if count is not None}
        trg_set  = {str(i) for i in (self.trg_indices or ()) if str(i) != '-1'}
        drop_set = {str(i) for i in (self.drop_indices or ())}
        # The map gained a segment in a newer game version: sections written for the
        # old segmentation can now cover (or redraw) the new one.
        added_segment  = bool(src_segments) and len(trg_segments) > len(src_segments)
        last_trg_start = str(trg_segments[-1][0]) if trg_segments else None

        content = ini.content

        # 1) Old-style whole-IB sections (`handling = skip` + `drawindexed = auto`
        #    without `match_first_index`) draw every index of the IB, so they would
        #    draw the segment the map gained.  Visited first: with `fix` they become
        #    indexed sections, and step 2 then compares the section it just wrote.
        auto_notes, auto_edits = [], []
        if added_segment:
            for section in get_section_hash_pattern(hash).finditer(content):
                block = section.group(1)
                if MATCH_FIRST_RE.search(block) or not (
                        HANDLING_SKIP_RE.search(block) and DRAW_AUTO_RE.search(block)):
                    continue
                title  = self.title_of(block)
                filled = self.insert(block, 'hash', 'match_first_index = 0') if self.fix else None
                if filled:
                    auto_edits.append((section.start(1), section.end(1), filled))
                    auto_notes.append(
                        '+ {}: match_first_index = 0 added so the new segment {} '
                        'stays out'.format(title, last_trg_start))
                else:
                    auto_notes.append(
                        '! {}: handling = skip + drawindexed = auto without '
                        'match_first_index; the new segment {} is drawn as well '
                        '(suggest match_first_index = 0)'.format(title, last_trg_start))
        # Bottom-up keeps the earlier offsets valid, so the scan below can run on the
        # already-updated text and report its own offsets.
        content = self.apply_edits(content, auto_edits)

        # 2) Indexed sections, each compared with the segment of the map it came from.
        notes, edits = [], []
        present, seen = set(), set()
        for section in get_section_hash_pattern(hash).finditer(content):
            block = section.group(1)
            first = MATCH_FIRST_RE.search(block)
            if not first:
                continue
            index  = first.group(1)
            count  = MATCH_COUNT_RE.search(block)
            count  = count.group(1) if count else None
            title  = self.title_of(block)
            start, end = section.start(1), section.end(1)

            if index in seen:
                notes.append('! {}: duplicate section for index {}'.format(title, index))
            seen.add(index)
            present.add(index)

            if index in drop_set:
                notes.append('! {}: index {} no longer exists in the new segments '
                             '(section should be commented)'.format(title, index))
                if self.fix:
                    edits.append((start, end, '\n'.join(
                        '; ' + line for line in block.splitlines())))
                continue

            # A section without `match_index_count` is a valid state (the transfer
            # writes indexed sections without counts); only an existing, wrong value
            # is repaired, and a missing bound only matters once the map grew.
            want = expected.get(index)
            if want is not None and count is not None and count != want:
                why = 'stale legacy count' if count in legacy else 'mismatch'
                notes.append('! {}: match_index_count = {} -> {} ({})'.format(
                    title, count, want, why))
                if self.fix:
                    edits.append((start, end, re.sub(
                        r'(\nmatch_index_count\s*=\s*)[0-9]+',
                        lambda match: match.group(1) + want, block, count=1)))
            elif index not in trg_set:
                notes.append('! {}: index {} is outside the index map '
                             '(left untouched)'.format(title, index))
            elif added_segment and count is None and want is not None \
                    and index != last_trg_start:
                # Derivable count, absent value: without it the section covers the new
                # segment too.  Reported by default; `fix` writes the bound.
                filled = self.insert(block, 'match_first_index',
                                     'match_index_count = {}'.format(want)) if self.fix else None
                if filled:
                    edits.append((start, end, filled))
                    notes.append('+ {}: index {} got match_index_count = {} so the new '
                                 'segment {} stays out'.format(
                                     title, index, want, last_trg_start))
                else:
                    notes.append('! {}: index {} has no match_index_count; without it '
                                 'the new segment {} is covered as well '
                                 '(expected {})'.format(title, index, last_trg_start, want))
            # A target segment whose count cannot be derived (the last one) is a valid
            # state: only membership is checked, never an invented count.
        content = self.apply_edits(content, edits)

        # 3) A `-1` source segment needs the skeleton section the transfer writes.
        if present:
            for src_index, trg_index in zip(self.src_indices or (), self.trg_indices or ()):
                if str(src_index) == '-1' and str(trg_index) != '-1' \
                        and str(trg_index) not in present:
                    notes.append('! missing section for index {} (ib = null)'.format(trg_index))

        changed = len(auto_edits) + len(edits)
        if changed:
            ini.content = content

        return ExecutionResult(
            touched        = changed > 0,
            failed         = False,
            signal_break   = False,
            queue_hashes   = None,
            queue_commands = tuple((log, (note,)) for note in (auto_notes + notes)),
        )


def register_index_checks(commands_table):
    r"""Attach `check_indexed_sections` to the NEW hash of every indexed transfer.

    The check is derived from the very same index map, so a module declares its
    segmentation once.  Report-only is the default; a module opts into the repair
    by declaring `'fix': True` in that same index map (the gate proves the report
    first, so the repair is a deliberate decision per module).
    """
    added = 0
    for key, commands in list(commands_table.items()):
        index_map = next((command[1] for command in commands
                          if command[0] is transfer_indexed_sections
                          and isinstance(command[1], dict)), None)
        if not index_map:
            continue
        # The check belongs on the hash the sections end up carrying: the NEW hash when the
        # entry renames the part, otherwise the very same key (a hash that did not change
        # still has its sections rebuilt on every pass, stale `match_index_count` included).
        rename = next((command[1] for command in commands if command[0] is update_hash), None)
        new_hash = key if rename is None else (
            rename['new_hash'] if isinstance(rename, dict) else (
                rename[0] if isinstance(rename, (tuple, list)) else rename))
        target = commands_table.setdefault(new_hash, [])
        if any(item[0] is check_indexed_sections for item in target):
            continue
        # Only the fields this command declares: a module may grow extra keys in its
        # transfer entry, and passing one through would raise TypeError at run time.
        # `fix` stays report-only by default (see check_indexed_sections).
        target.append((check_indexed_sections, {
            field: index_map[field] for field in (
                'src_indices', 'src_counts', 'trg_indices', 'trg_counts', 'drop_indices', 'fix')
            if field in index_map}))
        added += 1
    return added


@dataclass()
class multiply_section_if_missing():
    equiv_hashes: tuple[str] | str
    extra_title : tuple[str]

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini

        if (type(self.equiv_hashes) is not tuple):
            self.equiv_hashes = (self.equiv_hashes,)
        for equiv_hash in self.equiv_hashes:
            if ini.has_hash(equiv_hash) or ini.has_hash_in_section(equiv_hash, self.extra_title):
                return ExecutionResult(
                    touched        = False,
                    failed         = False,
                    signal_break   = False,
                    queue_hashes   = None,
                    queue_commands = (
                        (log, ('/ Skipping Section Multiplication',  f'{equiv_hash}', f'[...{self.extra_title}]',)),
                    ),
                )
        equiv_hash = self.equiv_hashes[0]

        content = '\n'.join([
            '',
            f'[TextureOverride{self.extra_title}]',
            f'hash = {equiv_hash}',
            '🍰',
            '',
        ])

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = (equiv_hash,),
            queue_commands = (
                (log,                ('+ Multiplying Section', f'{equiv_hash}', f'[...{self.extra_title}]')),
                (capture_section,    {'capture_content': '🍰', 'capture_position': '🌲'}),
                (create_new_section, {'saved_position': '🌲', 'section_content': content}),
            ),
        )


@dataclass()
class add_ib_check_if_missing():

    def execute(self, default_args: DefaultArgs):
        ini  = default_args.ini
        hash = default_args.hash
        
        pattern         = get_section_hash_pattern(hash)
        
        section_matches = list(pattern.finditer(ini.content))

        needs_check       = False
        new_sections      = ''
        
        injected_commands = []

        # --- PRE-SCAN TO DETECT GLOBAL HASH THEME ---
        global_inject_command = r"CommandListSkinTexture" # Default to legacy method
        for m in section_matches:
            st = m.group(1)
            # Check if ZZMI footprint is found anywhere in this Hash group
            if re.search(r'\n\s*Resource\\ZZMI\\[a-zA-Z]+\s*=\s*ref', st, flags=re.IGNORECASE) or \
               re.search(r'\n\s*run\s*=\s*CommandList\\ZZMI', st, flags=re.IGNORECASE):
                global_inject_command = r"CommandList\ZZMI\SetTextures"
                break
            # Check if RabbitFX footprint is found anywhere in this Hash group
            elif re.search(r'\n\s*(?:\$|Resource)\\RabbitFX\\[a-zA-Z]+\s*=', st, flags=re.IGNORECASE) or \
                 re.search(r'\n\s*run\s*=\s*CommandList\\RabbitFX', st, flags=re.IGNORECASE):
                global_inject_command = r"CommandList\RabbitFX\SetTextures"
                break

        for section_match in section_matches:
            section_text = section_match.group(1)
            
            has_any_command = re.search(r'\n\s*run\s*=\s*(?:CommandList|CustomShader)', section_text, flags=re.IGNORECASE)
            has_old = re.search(r'\n\s*run\s*=\s*CommandListSkinTexture', section_text, flags=re.IGNORECASE)
            has_zzmi = re.search(r'\n\s*run\s*=\s*CommandList\\ZZMI\\SetTextures', section_text, flags=re.IGNORECASE)
            has_rabbitfx = re.search(r'\n\s*run\s*=\s*CommandList\\RabbitFX', section_text, flags=re.IGNORECASE)

            is_commented_any_commands = re.search(r'\n\s*;\s*run\s*=\s*(?:CommandList|CustomShader)', section_text, flags=re.IGNORECASE)
            is_commented_old = re.search(r'\n\s*;\s*run\s*=\s*CommandListSkinTexture', section_text, flags=re.IGNORECASE)
            is_commented_zzmi = re.search(r'\n\s*;\s*run\s*=\s*CommandList\\ZZMI\\SetTextures', section_text, flags=re.IGNORECASE)
            is_commented_rabbit = re.search(r'\n\s*;\s*run\s*=\s*CommandList\\RabbitFX', section_text, flags=re.IGNORECASE)
            
            is_disabled_by_if = re.search(r'if\s+0\s*==\s*1\s*\n\s*run\s*=', section_text, flags=re.IGNORECASE)
            
            if has_any_command or has_old or has_zzmi or has_rabbitfx or is_commented_any_commands or is_commented_old or is_commented_zzmi or is_commented_rabbit or is_disabled_by_if:
                new_sections += section_match.group()
                continue

            if not re.search(r'\n\s*match_first_index\s*=', section_text, flags=re.IGNORECASE):
                new_sections += section_match.group()
                continue

            needs_check = True
            
            command_to_inject = global_inject_command
            
            if command_to_inject not in injected_commands:
                injected_commands.append(command_to_inject)

            new_sections += re.sub(
                r'\n\s*match_first_index\s*=.*?\n',
                lambda m: f"{m.group(0)}run = {command_to_inject}\n",
                section_match.group(),
                flags=re.IGNORECASE, count=1
            )

        log_messages = []
        if needs_check:
            for cmd in injected_commands:
                log_messages.append((log, (f'+ Adding `run = {cmd}` to indexed mesh',)))
            
            return ExecutionResult(
                touched        = False,
                failed         = False,
                signal_break   = False,
                queue_hashes   = None,
                queue_commands = tuple(log_messages) + (
                    (remove_indexed_sections, {'capture_position': '🌲'}),
                    (create_new_section,      {'saved_position': '🌲', 'section_content': new_sections}),
                )
            )
        else:
            return ExecutionResult(
                touched        = False,
                failed         = False,
                signal_break   = False,
                queue_hashes   = None,
                queue_commands = (
                    (log, ('/ Skipping CommandList Addition',)),
                ),
            )


@dataclass
class add_section_if_missing():
    equiv_hashes    : tuple[str] | str
    section_title   : str = None
    section_content : str = field(default='')

    def execute(self, default_args: DefaultArgs):
        ini = default_args.ini

        if (type(self.equiv_hashes) is not tuple):
            self.equiv_hashes = (self.equiv_hashes,)
        for equiv_hash in self.equiv_hashes:
            if ini.has_hash(equiv_hash) or ini.has_hash_in_section(equiv_hash, self.section_title):
                renamed = ini.rename_variant_anchor(equiv_hash, self.section_title,
                                                    self.section_content)
                if renamed:
                    return ExecutionResult(
                        touched        = True,
                        failed         = False,
                        signal_break   = False,
                        queue_hashes   = None,
                        queue_commands = (
                            (log, ('+ Renaming Section', equiv_hash,
                                   f'[...{renamed}] -> [...{self.section_title}]',)),
                        ),
                    )
                return ExecutionResult(
                    touched        = False,
                    failed         = False,
                    signal_break   = False,
                    queue_hashes   = None,
                    queue_commands = (
                        (log, ('/ Skipping Section Addition', equiv_hash, f'[...{self.section_title}]',)),
                    ),
                )
        equiv_hash = self.equiv_hashes[0]

        section = '\n[TextureOverride{}]\n'.format(self.section_title)
        section += 'hash = {}\n'.format(equiv_hash)
        section += self.section_content

        return ExecutionResult(
            touched        = False,
            failed         = False,
            signal_break   = False,
            queue_hashes   = (equiv_hash,),
            queue_commands = (
                (log,                ('+ Adding Section', equiv_hash, f'[...{self.section_title}]',)),
                (capture_section,    {'capture_position': '🌲'}),
                (create_new_section, {'saved_position': '🌲', 'section_content': section}),
            ),
        )


BLEND_STRIDE = 32   # blend buffer layout: 4 weights (4f) + 4 indices (4I)


def blend_vertex_count(ini, blend_hash, buffer_filepath):
    r"""Vertex count of the same mesh, read from its Blend buffer (`32 bytes/vertex`).

    A texcoord buffer whose length is a multiple of BOTH strides (36 and 48) cannot
    be told apart by size alone.  The Blend buffer of the same mesh never changes
    length here (only its indices are remapped), so its vertex count settles it.
    `blend_hash` is the Blend section's own hash and finds the buffer regardless of
    the file name; without it the name is derived from the texcoord buffer name.

    Returns `(vertex_count, source)` or `(None, reason)`; a caller must touch nothing
    when no count can be established.
    """
    path = None
    source = None

    if blend_hash:
        section = get_section_hash_pattern(blend_hash).search(ini.content)
        if section:
            for resource in process_commandlist(ini.content, section.group(1), 'vb2'):
                match = get_section_title_pattern(resource).search(ini.content)
                if not match:
                    continue
                found = re.search(r'^\s*filename\s*=\s*(.*)\s*$', match.group(1),
                                  flags=re.IGNORECASE | re.MULTILINE)
                if not found:
                    continue
                candidate = Path(Path(ini.filepath).parent/found.group(1).strip())
                if candidate.exists():
                    path, source = candidate, 'Blend hash {}'.format(blend_hash)
                    break

    if path is None:
        candidate = Path(re.sub(r'texcoord', 'Blend', str(buffer_filepath), count=1,
                                flags=re.IGNORECASE))
        if candidate != buffer_filepath and candidate.exists():
            path, source = candidate, 'the Blend buffer of the same name'

    if path is None:
        return None, 'no Blend buffer of this mesh was found'
    try:
        size = path.stat().st_size
    except OSError as error:
        return None, 'Blend buffer {} is unreadable ({})'.format(path.name, error)
    if size <= 0 or size % BLEND_STRIDE != 0:
        return None, 'Blend buffer {} ({} bytes) is not a multiple of the {} byte stride'.format(
            path.name, size, BLEND_STRIDE)
    return size // BLEND_STRIDE, source


@dataclass
class zzz_13_remap_texcoord():
    id: str
    old_format: tuple[str]
    new_format: tuple[str]
    # Optional: the hash of this mesh's Blend section.  It is only consulted when a
    # buffer's length fits BOTH strides (see `blend_vertex_count`); without it the
    # Blend buffer is looked up by file name, and a buffer that stays undecidable is
    # left untouched.
    blend_hash: str = None

    def execute(self, default_args: DefaultArgs):
        # GUARD-FACE32: decide first, write later. Every decision is based on
        # FILE STATE (buffer size + the ;stride marker we wrote ourselves),
        # never on an in-memory global dedup set that is lost when the tool is
        # run again. Without the guard, a second run corrupts the buffer.
        ini  = default_args.ini
        hash = default_args.hash
        tabs = default_args.tabs

        if (len(self.old_format) != len(self.new_format)): raise Exception()
        old_stride = struct.calcsize('<' + ''.join(self.old_format))
        new_stride = struct.calcsize('<' + ''.join(self.new_format))

        offset = 0
        offsets = [0]
        for format_chunk in self.old_format:
            offset += struct.calcsize(f'<{format_chunk}')
            offsets.append(offset)

        # Agenda 4: a block reached through the `; hash` trail must find the section under the
        # hash the file carries now, because this block's own hash is only a comment by then.
        lookup = default_args.section_hash or hash
        pattern = get_section_hash_pattern(lookup)
        section_match = pattern.search(ini.content)
        if not section_match:
            print('{}Skipping texcoord remap {}: no [Texture|Shader]Override section with this hash'.format('\t'*tabs, hash))
            return ExecutionResult(touched=False)
        resources = process_commandlist(ini.content, section_match.group(1), 'vb1')

        line_pattern = re.compile(r'^\s*(filename|stride)\s*=\s*(.*)\s*$', flags=re.IGNORECASE)
        marker_pattern = re.compile(r'^\s*;\s*stride\s*=\s*(\d+)\s*$', flags=re.IGNORECASE)

        # 1) collect candidates -- not a single byte has been modified yet
        candidates = []
        for resource in resources:
            pattern = get_section_title_pattern(resource)
            resource_section_match = pattern.search(ini.content)
            if not resource_section_match:
                continue

            declared_stride = None
            buffer_filename = None
            marker_stride = None
            for line in resource_section_match.group(1).splitlines():
                line_match = line_pattern.match(line)
                if line_match:
                    if line_match.group(1).lower() == 'filename':
                        if buffer_filename is None:
                            buffer_filename = line_match.group(2)
                    else:
                        try:
                            declared_stride = int(line_match.group(2))
                        except ValueError:
                            declared_stride = None
                    continue
                marker_match = marker_pattern.match(line)
                if marker_match:
                    marker_stride = int(marker_match.group(1))
            candidates.append((resource, resource_section_match, declared_stride,
                             buffer_filename, marker_stride))

        # 2) decide per buffer (guard based on file state)
        plan = []
        for resource, resource_section_match, declared_stride, buffer_filename, marker_stride in candidates:
            if not buffer_filename:
                print('{}Skipping {}: resource section has no filename line'.format('\t'*tabs, resource))
                continue
            if declared_stride is None:
                print('{}Skipping {}: resource section has no stride line'.format('\t'*tabs, resource))
                continue

            buffer_filepath = Path(Path(ini.filepath).parent/buffer_filename)
            buffer_dict_key = str(buffer_filepath.absolute())
            if buffer_dict_key in ini.modified_buffers:
                buffer = ini.modified_buffers[buffer_dict_key]
            elif buffer_filepath.exists():
                buffer = buffer_filepath.read_bytes()
            else:
                print('{}Skipping {}: buffer {} not found'.format('\t'*tabs, resource, buffer_filename))
                continue

            if marker_stride is not None and declared_stride == new_stride:
                print('{}Skipping {}: already converted (stride = {} + ;stride marker = {})'.format('\t'*tabs, resource, new_stride, marker_stride))
                continue
            if len(buffer) % old_stride != 0:
                print('{}Skipping {}: buffer of {} bytes is not a multiple of the old stride {} (not the legacy format, or already 48)'.format('\t'*tabs, resource, len(buffer), old_stride))
                continue
            if len(buffer) % new_stride == 0:
                # Both strides divide the buffer, so its length alone cannot tell the two
                # formats apart.  The Blend buffer of the same mesh can: it keeps its 32
                # byte stride, so its vertex count times a stride must equal this length.
                vertex_count, source = blend_vertex_count(ini, self.blend_hash, buffer_filepath)
                if vertex_count and vertex_count * new_stride == len(buffer):
                    print('{}Skipping {}: already converted ({} vertices x {} bytes, from {})'.format(
                        '\t'*tabs, resource, vertex_count, new_stride, source))
                    continue
                if not (vertex_count and vertex_count * old_stride == len(buffer)):
                    why = source if vertex_count is None else \
                        'those vertices ({}) fit neither stride'.format(vertex_count)
                    print('{}Skipping {}: buffer of {} bytes is ambiguous (fits both the old stride {} '
                          'and the new stride {}) and {}'.format(
                              '\t'*tabs, resource, len(buffer), old_stride, new_stride, why))
                    continue
                print('{}[V] {}: ambiguous size confirmed as the legacy format by {} '
                      '({} vertices x {} bytes)'.format(
                          '\t'*tabs, resource, source, vertex_count, old_stride))
            if declared_stride != old_stride:
                print('{}[X] WARNING [{}]! Expected buffer stride {} but got {} instead. Overriding and continuing.'.format('\t'*tabs, resource, old_stride, declared_stride))
            plan.append((resource, resource_section_match, buffer_dict_key, buffer_filename))

        if not plan:
            return ExecutionResult(touched=False)

        # 3) only now are they modified; from the last span backwards so the other spans stay valid
        for resource, resource_section_match, buffer_dict_key, buffer_filename in sorted(
                plan, key=lambda item: item[1].start(1), reverse=True):
            modified_resource_section = []
            for line in resource_section_match.group(1).splitlines():
                line_match = line_pattern.match(line)
                if line_match and line_match.group(1).lower() == 'stride':
                    modified_resource_section.append('stride = {}'.format(new_stride))
                    modified_resource_section.append(';'+line)
                else:
                    modified_resource_section.append(line)

            modified_resource_section = '\n'.join(modified_resource_section)
            i, j = resource_section_match.span(1)
            ini.content = ini.content[:i] + modified_resource_section + ini.content[j:]

        # 4) repack the buffer (vcount uses old_stride -> always integral because of the guard)
        global global_modified_buffers
        for resource, resource_section_match, buffer_dict_key, buffer_filename in plan:
            if buffer_dict_key not in global_modified_buffers:
                global_modified_buffers[buffer_dict_key] = []
            fix_id = f'{self.id}-texcoord_remap'
            if fix_id in global_modified_buffers[buffer_dict_key]: continue
            else: global_modified_buffers[buffer_dict_key].append(fix_id)

            if buffer_dict_key in ini.modified_buffers:
                buffer = ini.modified_buffers[buffer_dict_key]
            else:
                buffer = Path(buffer_dict_key).read_bytes()

            vcount = len(buffer) // old_stride
            new_buffer = bytearray()
            for i in range(vcount):
                for j, (old_chunk, new_chunk) in enumerate(zip(self.old_format, self.new_format)):
                    if offsets[j] < old_stride and offsets[j+1] <= old_stride:
                        if old_chunk != new_chunk:
                            if (j == 0 and old_chunk == '4B' and new_chunk == '4f'):
                                new_buffer.extend(struct.pack('<4f', *[b/255 for b in struct.unpack_from('<4B', buffer, i*old_stride + 0)]))
                            elif (j == 0 and old_chunk == '4f' and new_chunk == '4B'):
                                new_buffer.extend(struct.pack('<4B', *[max(0, min(255, int(b * 255))) if b == b else 0 for b in struct.unpack_from('<4f', buffer, i*old_stride + 0)]))
                            else:
                                new_buffer.extend(struct.pack(f'<{new_chunk}', *struct.unpack_from(f'<{old_chunk}', buffer, i*old_stride+offsets[j])))
                        else:
                            new_buffer.extend(buffer[i*old_stride + offsets[j]: i*old_stride + offsets[j+1]])
                    else:
                        new_buffer.extend(struct.pack(f'<{new_chunk}', *([0] * int(new_chunk[0]))))

            ini.modified_buffers[buffer_dict_key] = new_buffer

        # Every `plan` entry rewrote its resource section above, so a non-empty plan IS a change
        # (an empty plan returned earlier).
        return ExecutionResult(
            touched=bool(plan)
        )

@dataclass
class zzz_12_shrink_texcoord_color():
    id: str
    # Optional: the stride the converted layout must have.  A block from the legacy era only
    # sees that era's mods, so `declared - 12` is enough; a block that also serves mods already
    # converted by an earlier run MUST pass this, or a correct 4B buffer is shrunk again
    # (24 -> 12).  Left empty the old behaviour is kept.
    new_stride: int = None

    def execute(self, default_args: DefaultArgs):
        # GUARD (Fase 4): the texcoord colour buffer shrinks by 12 bytes per vertex
        # (4f -> 4B).  Every decision below is taken from FILE STATE - our ledger, our own
        # `;stride` marker, the buffer size and the stride the .ini declares - and nothing is
        # written before all decisions are in.  Without the guard a second pass (for example
        # after the user restored the .ini from a backup) shrank the buffer AGAIN, corrupting
        # it, while an ini that was already updated kept a stale `stride` line forever.
        ini  = default_args.ini
        hash = default_args.hash
        tabs = default_args.tabs

        # Agenda 4: same `section_hash` indirection as `zzz_13` - the trail pass reaches this
        # block while the section already carries the current hash.
        lookup = default_args.section_hash or hash
        pattern = get_section_hash_pattern(lookup)
        section_match = pattern.search(ini.content)
        if not section_match:
            print('{}Skipping texcoord colour shrink: no [Texture|Shader]Override section with this hash'.format('\t'*tabs))
            return ExecutionResult(touched=False)
        resources = process_commandlist(ini.content, section_match.group(1), 'vb1')

        line_pattern = re.compile(r'^\s*(filename|stride)\s*=\s*(.*)\s*$', flags=re.IGNORECASE)

        # 1) collect candidates and decide per buffer -- not a single byte has been modified yet
        decisions  = {}          # buffer_dict_key -> (verdict, new_stride, declared, name, bytes)
        candidates = []          # (resource, section_match, declared_stride, buffer_dict_key)
        for resource in resources:
            pattern = get_section_title_pattern(resource)
            resource_section_match = pattern.search(ini.content)
            if not resource_section_match:
                continue

            declared_stride = None
            buffer_filename = None
            for line in resource_section_match.group(1).splitlines():
                line_match = line_pattern.match(line)
                if not line_match:
                    continue
                if line_match.group(1).lower() == 'filename':
                    if buffer_filename is None:
                        buffer_filename = line_match.group(2)
                else:
                    try:
                        declared_stride = int(line_match.group(2))
                    except ValueError:
                        declared_stride = None

            if not buffer_filename:
                print('{}Skipping {}: resource section has no filename line'.format('\t'*tabs, resource))
                continue
            if declared_stride is None or declared_stride <= 12:
                print('{}Skipping {}: resource section has no usable stride line'.format('\t'*tabs, resource))
                continue

            buffer_filepath = Path(Path(ini.filepath).parent/buffer_filename)
            buffer_dict_key = str(buffer_filepath.absolute())

            if buffer_dict_key not in decisions:
                if buffer_dict_key in ini.modified_buffers:
                    buffer = ini.modified_buffers[buffer_dict_key]
                elif buffer_filepath.exists():
                    buffer = buffer_filepath.read_bytes()
                else:
                    print('{}Skipping {}: buffer {} not found'.format('\t'*tabs, resource, buffer_filename))
                    continue

                verdict, new_stride = buffer_state(
                    declared_stride, len(buffer),
                    read_stride_marker(resource_section_match.group(1)),
                    recorded_buffer(buffer_filepath, buffer, 'zzz_12_shrink:'),
                    self.new_stride, buffer)
                if verdict == 'uncertain':
                    print('{}[X] WARNING [{}]! {} bytes do not fit the stride {} this section declares '
                          '(converted buffers are {} bytes/vertex), so nothing was written for it.'
                          .format('\t'*tabs, resource, len(buffer), declared_stride, new_stride))
                    continue
                decisions[buffer_dict_key] = (verdict, new_stride, declared_stride,
                                              buffer_filename, buffer)

            verdict, new_stride, _declared, buffer_filename, _buffer = decisions[buffer_dict_key]
            candidates.append((resource, resource_section_match, declared_stride, buffer_dict_key))

        if not candidates:
            return ExecutionResult(touched=False)

        # 2) only now do we write: the stride line, and for legacy buffers the repacked bytes.
        # `changed` stays False when every candidate was already converted, so a no-op pass is
        # not reported as an update (and makes no backup).
        changed = False
        for resource, resource_section_match, declared_stride, buffer_dict_key in sorted(
                candidates, key=lambda item: item[1].start(1), reverse=True):
            verdict, new_stride, _declared, buffer_filename, _buffer = decisions[buffer_dict_key]
            if declared_stride == new_stride:
                print('{}Skipping {}: already converted (stride = {})'.format('\t'*tabs, resource, new_stride))
                continue

            modified_resource_section = []
            for line in resource_section_match.group(1).splitlines():
                line_match = line_pattern.match(line)
                if line_match and line_match.group(1).lower() == 'stride':
                    modified_resource_section.append('stride = {}'.format(new_stride))
                    if verdict == 'legacy':
                        modified_resource_section.append(';'+line)
                else:
                    modified_resource_section.append(line)

            modified_resource_section = '\n'.join(modified_resource_section)
            i, j = resource_section_match.span(1)
            ini.content = ini.content[:i] + modified_resource_section + ini.content[j:]

            changed = True
            if verdict == 'legacy':
                print('{}Shrinking texcoord colour buffer {}: stride {} -> {}'.format(
                    '\t'*tabs, buffer_filename, declared_stride, new_stride))
            else:
                print('{}Fixing stale stride of {}: {} -> {} (buffer already converted, bytes left alone)'
                      .format('\t'*tabs, buffer_filename, declared_stride, new_stride))

        # 3) repack every legacy buffer exactly once (the in-process set is a second net only)
        global global_modified_buffers
        for buffer_dict_key, (verdict, new_stride, declared, buffer_name, buffer) in decisions.items():
            if verdict != 'legacy':
                continue
            fix_id = f'{self.id}-zzz_12_shrink_texcoord_color'
            if buffer_dict_key not in global_modified_buffers:
                global_modified_buffers[buffer_dict_key] = []
            if fix_id in global_modified_buffers[buffer_dict_key]:
                print('{}Skipping {}: already repacked in this run'.format('\t'*tabs, buffer_name))
                continue
            global_modified_buffers[buffer_dict_key].append(fix_id)

            vcount = len(buffer) // declared
            new_buffer = bytearray()
            for i in range(vcount):
                new_buffer.extend(struct.pack(
                        '<4B',
                        *[
                            max(0, min(255, int(f * 255))) if f == f else 0
                            for f in struct.unpack_from('<4f', buffer, i*declared + 0)
                        ]
                    ))
                new_buffer.extend(buffer[i*declared + 16: i*declared + declared])

            ini.modified_buffers[buffer_dict_key] = new_buffer
            record_buffer(Path(buffer_dict_key), 'zzz_12_shrink:{}'.format(new_stride),
                        new_buffer, new_stride)
            changed = True

        return ExecutionResult(
            touched=changed
        )

@dataclass
class update_buffer_blend_indices():
    hash       : str
    old_indices: tuple[int]
    new_indices: tuple[int]

    def execute(self, default_args: DefaultArgs):
        # GUARD (Fase 4): blend indices may be remapped ONCE - a second pass maps the already
        # mapped values again (34 -> 39 -> 35) and silently breaks the geometry.  There is no
        # size change to look at here, so the guard uses the `;blend_indices` marker we leave in
        # the .ini plus the content ledger, both of which survive a restored .ini and a shared
        # buffer.  Nothing is written before every decision is in.
        ini  = default_args.ini
        tabs = default_args.tabs
        fix_id = blend_fix_id(self.old_indices, self.new_indices)
        blend_stride = 32

        # Agenda 4: try this block's own anchor first, then the hash the file carries now
        # (`section_hash`), so a block reached through the `; hash` trail still finds its section.
        lookup = self.hash
        section_match = get_section_hash_pattern(lookup).search(ini.content)
        if not section_match and default_args.section_hash \
                and str(default_args.section_hash).lower() != str(self.hash).lower():
            lookup = default_args.section_hash
            section_match = get_section_hash_pattern(lookup).search(ini.content)
        if not section_match:
            print('{}Skipping blend index remap: no [Texture|Shader]Override section with this hash'.format('\t'*tabs))
            return ExecutionResult(touched=False)
        resources = process_commandlist(ini.content, section_match.group(1), 'vb2')

        line_pattern = re.compile(r'^\s*(filename|stride)\s*=\s*(.*)\s*$', flags=re.IGNORECASE)

        # 1) collect candidates and decide per buffer -- nothing has been modified yet
        decisions  = {}          # buffer_dict_key -> (bytes, name, filepath)
        candidates = []          # (resource, section_match, buffer_dict_key)
        for resource in resources:
            pattern = get_section_title_pattern(resource)
            resource_section_match = pattern.search(ini.content)
            if not resource_section_match:
                continue

            buffer_filename = None
            for line in resource_section_match.group(1).splitlines():
                line_match = line_pattern.match(line)
                if line_match and line_match.group(1).lower() == 'filename':
                    if buffer_filename is None:
                        buffer_filename = line_match.group(2)

            if not buffer_filename:
                print('{}Skipping {}: resource section has no filename line'.format('\t'*tabs, resource))
                continue

            buffer_filepath = Path(Path(ini.filepath).parent/buffer_filename)
            buffer_dict_key = str(buffer_filepath.absolute())

            if buffer_dict_key not in decisions:
                if buffer_dict_key in ini.modified_buffers:
                    buffer = ini.modified_buffers[buffer_dict_key]
                elif buffer_filepath.exists():
                    buffer = buffer_filepath.read_bytes()
                else:
                    print('{}Skipping {}: buffer {} not found'.format('\t'*tabs, resource, buffer_filename))
                    continue

                if len(buffer) % blend_stride != 0:
                    print('{}[X] WARNING [{}]! buffer {} of {} bytes is not a multiple of the '
                          '{} byte blend stride, so nothing was written for it.'
                          .format('\t'*tabs, resource, buffer_filename, len(buffer), blend_stride))
                    continue
                marker = read_blend_marker(resource_section_match.group(1))
                if marker and marker.lower() == fix_id:
                    print('{}Skipping {}: already remapped by this mapping (marker {})'
                          .format('\t'*tabs, resource, fix_id))
                    continue
                if recorded_buffer(buffer_filepath, buffer, 'blend_remap:'):
                    print('{}Skipping {}: buffer {} already carries the result of a recorded remap'
                          .format('\t'*tabs, resource, buffer_filename))
                    continue
                decisions[buffer_dict_key] = (buffer, buffer_filename, buffer_filepath)

            candidates.append((resource, resource_section_match, buffer_dict_key))

        if not candidates:
            return ExecutionResult(touched=False)

        # 2) only now do we write: the marker in the resource section, then the mapped bytes.
        # `changed` stays False when every candidate was skipped, so a no-op pass is not reported
        # as an update (and makes no backup).
        changed = False
        handled = set()
        for resource, resource_section_match, buffer_dict_key in sorted(
                candidates, key=lambda item: item[1].start(1), reverse=True):
            buffer, buffer_filename, buffer_filepath = decisions[buffer_dict_key]
            if buffer_dict_key in handled:
                print('{}Skipping {}: buffer {} is already handled by another section'
                      .format('\t'*tabs, resource, buffer_filename))
                continue
            handled.add(buffer_dict_key)

            modified_resource_section = list(resource_section_match.group(1).splitlines())
            modified_resource_section.append(';blend_indices = remapped({})'.format(fix_id))
            modified_resource_section = '\n'.join(modified_resource_section)
            i, j = resource_section_match.span(1)
            ini.content = ini.content[:i] + modified_resource_section + ini.content[j:]

            new_buffer = bytearray()
            vertex_count = len(buffer)//blend_stride
            for i in range(vertex_count):
                blend_weights  = struct.unpack_from('<4f', buffer, i*blend_stride + 0)
                blend_indices  = struct.unpack_from('<4I', buffer, i*blend_stride + 16)

                new_buffer.extend(struct.pack('<4f4I', *blend_weights, *[
                    vgx if vgx not in self.old_indices
                    else self.new_indices[self.old_indices.index(vgx)]
                    for vgx in blend_indices
                ]))

            ini.modified_buffers[buffer_dict_key] = new_buffer
            record_buffer(buffer_filepath, 'blend_remap:' + fix_id, new_buffer, blend_stride)
            changed = True
            print('{}Remapping {} blend indices of {} (mapping {})'.format(
                '\t'*tabs, vertex_count, buffer_filename, fix_id))

        return ExecutionResult(
            touched=changed
        )

# MARK: Character Data Loader

# `hash -> titles` that only a DEMOTED variant skin used for that hash, and the hashes only
# those skins carry; both filled by `preferred_hash_owners`.  `Ini.rename_variant_anchor`
# uses them to rename a bare anchor an older run created with the skin's title, but NOT
# inside a skin mod (24 Nov 2026).
VARIANT_SECTION_TITLES = {}
VARIANT_EXCLUSIVE_HASHES = {}


def variant_anchor_data(blocks, names, base, key):
    r"""What a demoted skin module says about `key`: its anchor titles, and hashes only it has.

    A skin module usually adds the anchor of its IB hash from its TEXTURE hashes
    (`add_section_if_missing('3275b812', 'JaneDoeNocturneOfLight.Hair.IB', ...)` inside the
    `b33a9770`/`40fca454` blocks), so the title is not in `blocks[skin][key]` itself but
    anywhere in that module's blocks.  The exclusive hashes are what lets
    `Ini.rename_variant_anchor` keep the author's title inside a skin mod.
    """
    base_hashes = set(blocks[base])
    titles, exclusive = set(), set()
    for name in names:
        if name == base:
            continue
        exclusive.update(set(blocks[name]) - base_hashes)
        for commands in blocks[name].values():
            for command in commands:
                if command[0] is not add_section_if_missing or len(command) < 2:
                    continue
                args = command[1]
                if not isinstance(args, tuple) or len(args) < 2 or not isinstance(args[1], str):
                    continue
                targets = args[0] if isinstance(args[0], tuple) else (args[0],)
                if key in tuple(str(target).lower() for target in targets):
                    titles.add(args[1])
    return titles, exclusive


def preferred_hash_owners(merged_commands, loaded_blocks):
    r"""Let the BASE character own the hashes its variant skins repeat.

    A skin module (`JaneDoeNocturneOfLight`, `AliceSeaOfTime`, `BelleSummerSkies`, ...)
    repeats many hashes of the character it is based on.  `dict.update()` lets the last
    module win, so in a base-character mod the block that ran belonged to the skin and the
    section it created was titled after that skin
    (`[TextureOverrideJaneDoeNocturneOfLight.Hair.IB]`).

    When one module name is a prefix of every other owner - `JaneDoe` is a prefix of
    `JaneDoeNocturneOfLight` - that base module's block is used instead.  Hashes shared by
    characters with no such relation keep the previous behaviour (last module wins), so
    only variant skins are affected.

    `loaded_blocks` is a list of `(character_name, {hash: commands})`; returns the number of
    hashes that were switched to their base module.  The titles the demoted skins used for a
    switched hash are recorded in `VARIANT_SECTION_TITLES`, so a section an older run titled
    after the skin is renamed as well instead of being left behind.

    A `check_indexed_sections` with `fix=True` that the caller attached to the replaced
    block is carried over: it is the repair derived from that module's index map, and
    switching the block would throw it away (Velina's stale `match_index_count` stopped
    being corrected, 23 Nov 2026).  A report-only check is not carried: it writes nothing,
    and keeping it re-routes the section that `add_ib_check_if_missing` adds for the same
    hash through the variant's queue, which titles it after the skin again.
    """
    owners = {}
    for name, commands in loaded_blocks:
        for key in commands:
            owners.setdefault(key, []).append(name)
    blocks = dict(loaded_blocks)

    switched = 0
    for key, names in owners.items():
        if len(names) < 2:
            continue
        base = min(names, key=len)
        if all(name == base or name.startswith(base) for name in names):
            base_commands = list(blocks[base][key])
            attached = [command for command in merged_commands.get(key, ())
                        if command[0] is check_indexed_sections
                        and isinstance(command[1], dict) and command[1].get('fix')
                        and all(item[0] is not check_indexed_sections
                                for item in base_commands)]
            merged_commands[key] = base_commands + attached
            titles, exclusive = variant_anchor_data(blocks, names, base, key)
            if titles:
                VARIANT_SECTION_TITLES[key] = titles
                VARIANT_EXCLUSIVE_HASHES[key] = exclusive
            switched += 1
    return switched


def load_character_modules():
    """
    Dynamically loads all character modules from PlayerCharacterPYData folder.
    Returns merged hash_commands dictionary.
    """
    import importlib
    import sys
    from pathlib import Path
    
    if getattr(sys, 'frozen', False):
        base_path = Path(sys._MEIPASS) / 'Assets'
    else:
        base_path = Path(__file__).parent / 'Assets'
    
    character_data_path = base_path / 'PlayerCharacterPYData'
    
    command_classes = {
        'log': log,
        'update_hash': update_hash,
        'comment_sections': comment_sections,
        'comment_commandlists': comment_commandlists,
        'remove_section': remove_section,
        'remove_indexed_sections': remove_indexed_sections,
        'capture_section': capture_section,
        'create_new_section': create_new_section,
        'transfer_indexed_sections': transfer_indexed_sections,
        'multiply_section_if_missing': multiply_section_if_missing,
        'add_ib_check_if_missing': add_ib_check_if_missing,
        'add_section_if_missing': add_section_if_missing,
        'zzz_13_remap_texcoord': zzz_13_remap_texcoord,
        'zzz_12_shrink_texcoord_color': zzz_12_shrink_texcoord_color,
        'update_buffer_blend_indices': update_buffer_blend_indices,
        'skip_unfixable_update': skip_unfixable_update,
        'check_indexed_sections': check_indexed_sections,
    }
    
    merged_commands = {}
    loaded_blocks = []
    
    sys.path.insert(0, str(character_data_path.parent))
    
    try:
        if character_data_path.is_dir():
            # Source tree / onedir build: the folder itself is the roster.
            character_files = [f for f in character_data_path.glob('*.py')
                               if f.name != '__init__.py']
            character_names = sorted(f.stem for f in character_files)
        else:
            # Onefile build keeps the modules inside the PYZ archive, so there is no folder to
            # list; CHARACTERS is the roster there and check-init-sync.py keeps it in step with
            # the files, so a module that is missing from one is missing from both.
            character_names = sorted(importlib.import_module('PlayerCharacterPYData').CHARACTERS)
        
        print(f'Loading {len(character_names)} character modules...')
        
        for char_name in character_names:
            try:
                module = importlib.import_module(f'PlayerCharacterPYData.{char_name}')
                
                if hasattr(module, 'get_hash_commands'):
                    char_commands = module.get_hash_commands(**command_classes)
                    
                    collisions = set(merged_commands.keys()) & set(char_commands.keys())
                    if collisions:
                        print(f'  Warning: {char_name} has hash collisions: {collisions}')
                    
                    merged_commands.update(char_commands)
                    loaded_blocks.append((char_name, char_commands))
                    print(f'  [V] Loaded {char_name}')
                else:
                    print(f'  [X] Skipped {char_name}: missing get_hash_commands()')
                    
            except Exception as e:
                print(f'  [X] Failed to load {char_name}: {e}')
        
        checks = register_index_checks(merged_commands)
        if checks:
            print(f'[V] Indexed section checks attached: {checks}')

        # Hashes a variant skin repeats: keep them on the base character, so a section the
        # engine adds is not titled after the skin.  Runs last on purpose - the ownership it
        # installs decides which block titles the sections, and `preferred_hash_owners`
        # keeps the checks `register_index_checks` just attached.
        switched = preferred_hash_owners(merged_commands, loaded_blocks)
        if switched:
            print('[V] Variant-skin hashes follow the base character')

        print()
        
    finally:
        sys.path.remove(str(character_data_path.parent))
    
    return merged_commands


try:
    hash_commands = load_character_modules()
except Exception as e:
    print(f'\nFATAL ERROR: Failed to load character modules!')
    print(f'Error: {e}')
    print('\nAll character data must be loaded from individual module files.')
    print('Please ensure the Assets/PlayerCharacterPYData directory exists and contains valid character modules.')
    print(traceback.format_exc())
    input('\nPress "Enter" to quit...\n')
    raise SystemExit(1)


# MARK: Regex
@functools.lru_cache(maxsize=None)
def get_section_hash_pattern(hash) -> re.Pattern:
    # `re.escape` keeps a hash/title that contains regex metacharacters from being read as a
    # pattern: an unescaped `CommandList\RabbitFX\...` raised `re.error: bad escape \R` and
    # aborted the whole file, while `\Z` in `CommandList\ZZMI\...` silently matched nothing.
    # `str()` keeps the old behaviour for a non-string argument (the pattern simply never
    # matches) instead of turning it into a TypeError that aborts the whole file.
    return re.compile(
        r'''
            ^(
                [ \t]*?\[(?:Texture|Shader)Override.*\][ \t]*
                (?:\n
                    (?![ \t]*?(?:\[|hash\s*=))
                    .*$
                )*?
                (?:\n\s*hash\s*=\s*{}[ \t]*)
                (?:
                    (?:\n(?![ \t]*?\[).*$)*
                    (?:\n[\t ]*?[\$\w].*$)
                )?
            )\s*
        '''.format(re.escape(str(hash))),
        flags=re.VERBOSE|re.IGNORECASE|re.MULTILINE
    )


@functools.lru_cache(maxsize=None)
def get_section_title_pattern(title) -> re.Pattern:
    # Section titles are literal text (`CommandList\ZZMI\SetTextures`, `Belle.Hair.IB`),
    # never patterns: see AIWorks/_audit_engine/fase_1_census_judul.txt. `str()` for the same
    # reason as in `get_section_hash_pattern`.
    return re.compile(
        r'''
            ^(
                [ \t]*?\[{}\]
                (?:
                    (?:\n(?![ \t]*?\[).*$)*
                    (?:\n[\t ]*?[\$\w].*$)
                )?
            )\s*
        '''.format(re.escape(str(title))),
        flags=re.VERBOSE|re.IGNORECASE|re.MULTILINE
    )

# MARK: RUN
if __name__ == '__main__':
    try: main()
    except Exception as x:
        print('\nError Occurred: {}\n'.format(x))
        print(traceback.format_exc())
    finally:
        input('\nPress "Enter" to quit...\n')