#!/usr/bin/env python3
"""
sarray_params — submit one SLURM array job per row of a parameter file.

Each row becomes one array task; column names map to CLI argument names of
the target script. Supports grid expansion (Cartesian product over parameter
values) and Google Sheets as input.
"""

import argparse
import ast
import csv
import itertools
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path


# Job script executed on each compute node.
# SCRIPT, PARAMS_FILE, SEP, AWK_SEP, FIXED_ARGS are injected via --export.
_JOB_SCRIPT = r"""#!/bin/bash
header=$(head -n1 "$PARAMS_FILE" | tr -d '\r')
IFS="$SEP" read -r -a cols <<< "$header"

line=$(awk -F"$AWK_SEP" -v i=$SLURM_ARRAY_TASK_ID 'NR==i+1' "$PARAMS_FILE" | tr -d '\r')
# bash treats tab/space/newline as "IFS whitespace": runs of consecutive IFS
# whitespace characters collapse into a single delimiter, silently dropping
# empty TSV cells and shifting every later column's value into the previous
# column's flag (e.g. an empty 4th-column cell makes the 4th flag take the
# 5th column's value, etc., all the way to the end of the row). Substitute a
# sentinel for empty fields before splitting so bash can't collapse them,
# then blank the sentinel back out once the named variables are populated.
line=$(printf '%s' "$line" | awk -F"$AWK_SEP" -v OFS="$SEP" '{for(i=1;i<=NF;i++) if($i=="") $i="__SARRAY_EMPTY__"; print}')
IFS="$SEP" read -r "${cols[@]}" <<< "$line"
for col in "${cols[@]}"; do
    [ "${!col}" = "__SARRAY_EMPTY__" ] && printf -v "$col" ''
done

args=()
for col in "${cols[@]}"; do
    val=$(echo "${!col}" | xargs)
    if [ -n "$val" ]; then
        if [ "$val" = "True" ] || [ "$val" = "true" ]; then
            args+=("--$col")
        elif [ "$val" = "False" ] || [ "$val" = "false" ]; then
            :
        else
            args+=("--$col" "$val")
        fi
    fi
done

echo "Running: python $SCRIPT ${args[*]} $FIXED_ARGS"
python "$SCRIPT" "${args[@]}" $FIXED_ARGS
"""


def expand_line_spec(spec):
    """Expand '1-5,8,10-12' → [1, 2, 3, 4, 5, 8, 10, 11, 12]."""
    result = []
    for part in spec.split(','):
        part = part.strip()
        if '-' in part:
            s, e = part.split('-', 1)
            result.extend(range(int(s), int(e) + 1))
        else:
            result.append(int(part))
    return result


def expand_grid_values(vals_str):
    """Expand '1-5,7' or '1-5;7' → ['1','2','3','4','5','7']. Non-numeric parts are kept as-is."""
    result = []
    for part in re.split(r'[,;]', vals_str):
        part = part.strip()
        if re.match(r'^\d+-\d+$', part):
            s, e = part.split('-', 1)
            result.extend(str(i) for i in range(int(s), int(e) + 1))
        else:
            result.append(part)
    return result


def detect_sep(path):
    return ',' if str(path).endswith('.csv') else '\t'


def awk_sep_for(sep):
    if len(sep) == 1:
        return f'[{sep}]'
    return re.sub(r'([]\\^$.|?*+(){}[])', r'\\\1', sep)


def download_gsheet(url):
    sheet_id = re.search(r'/d/([^/?#]+)', url)
    gid = re.search(r'gid=(\d+)', url)
    if not sheet_id:
        raise ValueError(f"Cannot extract sheet ID from: {url}")
    sheet_id = sheet_id.group(1)
    gid = gid.group(1) if gid else '0'
    tsv_url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=tsv&gid={gid}"
    )
    dest = Path(f".gsheet_{sheet_id}_{gid}.tsv")
    print(f"Downloading Google Sheet → {dest}")
    with urllib.request.urlopen(tsv_url) as resp:
        content = resp.read()
    if content.lstrip().startswith(b'<'):
        raise RuntimeError("Received HTML — is the sheet shared publicly?")
    dest.write_bytes(content)
    return dest


def read_params(path, sep):
    with open(path, newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f, delimiter=sep)
        headers = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]
    # Strip \r from all values (CRLF files)
    rows = [{k: (v or '').strip('\r') for k, v in r.items()} for r in rows]
    return headers, rows


def expand_grid(headers, rows, grid_specs):
    """
    grid_specs: list of (key, [val1, val2, ...]) tuples.
    Returns (new_headers, new_rows) with one row per original × combo.
    Order: for each combo, all original rows (combos vary slowest).
    """
    new_cols = [k for k, _ in grid_specs if k not in headers]
    new_headers = headers + new_cols

    combos = list(itertools.product(*[vals for _, vals in grid_specs]))
    keys = [k for k, _ in grid_specs]

    new_rows = []
    for combo in combos:
        override = dict(zip(keys, combo))
        for row in rows:
            new_row = {**row, **override}
            new_rows.append(new_row)

    return new_headers, new_rows


class _FallbackDict(dict):
    """Returns '{key}' for missing keys so unresolved placeholders stay readable."""
    def __missing__(self, key):
        return '{' + key + '}'


def build_placeholder_dict(row, headers, fixed_args, script_defaults=None):
    """Merge values into a dict for {placeholder} resolution.

    Priority mirrors argparse's last-wins rule (fixed_args appear after TSV args
    in the printed command, so they win): fixed_args > TSV row > script_defaults.
    Only --key val pairs from fixed_args are parsed; flags and positional args
    are ignored.
    """
    merged = dict(script_defaults or {})
    for col in headers:
        val = (row.get(col) or '').strip()
        if val and val.lower() != 'false':
            merged[col] = val
    i = 0
    while i < len(fixed_args):
        token = fixed_args[i]
        if token.startswith('--'):
            key = token[2:].replace('-', '_')
            if i + 1 < len(fixed_args) and not fixed_args[i + 1].startswith('-'):
                merged[key] = fixed_args[i + 1]
                i += 2
            else:
                merged[key] = 'True'
                i += 1
        else:
            i += 1
    return _FallbackDict(merged)


def resolve_arglist(arglist, placeholder_dict):
    """Resolve {placeholders} in argument values within an args list (display only)."""
    resolved = []
    i = 0
    while i < len(arglist):
        token = arglist[i]
        resolved.append(token)
        if (token.startswith('-')
                and i + 1 < len(arglist)
                and not arglist[i + 1].startswith('-')):
            val = arglist[i + 1]
            if '{' in val:
                val = val.format_map(placeholder_dict)
            resolved.append(val)
            i += 2
        else:
            i += 1
    return resolved


def row_to_args(row, headers, placeholder_dict=None):
    args = []
    for col in headers:
        val = (row.get(col) or '').strip()
        if not val:
            continue
        if placeholder_dict is not None and '{' in val:
            val = val.format_map(placeholder_dict)
        if val.lower() == 'true':
            args.append(f'--{col}')
        elif val.lower() == 'false':
            pass
        else:
            args += [f'--{col}', val]
    return args


def get_script_accepted_args(script):
    """Run 'python script --help' and return the set of accepted --arg names.

    Names are normalized to underscores. Returns None if the help output cannot
    be obtained or contains no recognizable options (validation is then skipped).
    """
    try:
        result = subprocess.run(
            [sys.executable, script, '--help'],
            capture_output=True, text=True, timeout=10,
        )
        output = result.stdout + result.stderr
        accepted = {
            m.group(1).replace('-', '_')
            for m in re.finditer(r'--([a-zA-Z][a-zA-Z0-9_-]*)', output)
        }
        return accepted or None
    except Exception:
        return None


def find_unknown_args(headers, fixed_args, accepted):
    """Return a list of argument names not present in accepted.

    Checks TSV column headers (each becomes --col) and --key tokens in fixed_args.
    Names are normalized to underscores before comparison.
    """
    unknown = []
    for col in headers:
        if col.replace('-', '_') not in accepted:
            unknown.append(f'--{col}')
    i = 0
    while i < len(fixed_args):
        token = fixed_args[i]
        if token.startswith('--'):
            key = token[2:].replace('-', '_')
            if key not in accepted:
                unknown.append(token)
        i += 1
    return unknown


def get_script_arg_defaults(script_path):
    """Parse argparse default values from a script using AST (no execution).

    Looks for add_argument(..., default=<literal>) calls and returns
    {dest: str(default)} for all non-None literal defaults. Falls back to {}
    on any error so callers can always treat the return value as a plain dict.
    """
    try:
        tree = ast.parse(Path(script_path).read_text())
    except (OSError, SyntaxError):
        return {}

    defaults = {}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'add_argument'
        ):
            continue
        default_val = None
        dest = None
        for kw in node.keywords:
            if (kw.arg == 'default'
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is not None):
                default_val = str(kw.value.value)
            if kw.arg == 'dest' and isinstance(kw.value, ast.Constant):
                dest = kw.value.s
        if default_val is None:
            continue
        if dest is None:
            str_args = [
                a.value for a in node.args
                if isinstance(a, ast.Constant) and isinstance(a.value, str)
            ]
            long_names = [s for s in str_args if s.startswith('--')]
            if long_names:
                dest = long_names[-1].lstrip('-').replace('-', '_')
        if dest:
            defaults[dest] = default_val
    return defaults


def write_tsv(path, headers, rows, sep):
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(
            f, fieldnames=headers, delimiter=sep, extrasaction='ignore'
        )
        writer.writeheader()
        writer.writerows(rows)


def build_log_pattern(log_dir, log_prefix, job_name):
    parts = []
    if log_dir:
        parts.append(log_dir.rstrip('/') + '/')
    if log_prefix:
        parts.append(log_prefix + '_')
    if job_name:
        parts.append('%x_')
    parts.append('slurm-%A_%a.out')
    return ''.join(parts)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('script', help='Python script to run')
    parser.add_argument('params', help='TSV/CSV parameter file or Google Sheets URL')
    parser.add_argument('--dry-run', '--dryrun', '--dry_run',
                        dest='dry_run', action='store_true',
                        help='Print commands without submitting')
    parser.add_argument('--lines', default=None,
                        help='Row selection, 1-based (e.g. 1-5,8,10-12)')
    parser.add_argument('--sep', default=None,
                        help='Column separator (default: auto-detect from extension)')
    parser.add_argument('--grid', action='append', default=[],
                        metavar='KEY=V1;V2;...',
                        help='Replicate each row for each value of KEY, '
                             'semicolon-separated. Repeatable; multiple --grid '
                             'args produce the Cartesian product.')
    parser.add_argument('--time', default='09:00:00', help='Wall time (HH:MM:SS)')
    parser.add_argument('--mem', default='64G', help='Memory per job')
    parser.add_argument('--cpus', default='8', help='CPUs per job')
    parser.add_argument('--gpus', default=None, help='Number of GPUs')
    parser.add_argument('--gpu-type', dest='gpu_type', default=None,
                        help='GPU model (e.g. a100)')
    parser.add_argument('--max-parallel', dest='max_parallel', default=None,
                        type=int, help='Max simultaneously running array tasks')
    parser.add_argument('--log-dir', dest='log_dir', default=None,
                        help='Directory for SLURM log files')
    parser.add_argument('--log-prefix', dest='log_prefix', default=None,
                        help='Prefix for SLURM log filenames')
    parser.add_argument('--job-name', dest='job_name', default=None,
                        help="SLURM job name (the array's sbatch --job-name, shown in "
                             "squeue's NAME column and usable as %%x in --log-dir/--log-prefix "
                             "patterns). Overrides the older convention of reading it from an "
                             "'experiment_name' TSV column.")
    parser.add_argument('--dependency', default=None,
                        help='SLURM dependency (e.g. afterok:12345)')
    parser.add_argument('--yes', '-y', action='store_true',
                        help='Skip confirmation prompt and submit immediately')

    args, fixed_args = parser.parse_known_args()

    # ── Load params ──────────────────────────────────────────────────────────
    params_path = args.params
    if params_path.startswith('https://docs.google.com/spreadsheets/'):
        params_path = str(download_gsheet(params_path))

    sep = args.sep if args.sep else detect_sep(params_path)
    headers, rows = read_params(params_path, sep)

    if not rows:
        print(f"Error: {params_path} has no data rows", file=sys.stderr)
        sys.exit(1)

    # ── Grid expansion ───────────────────────────────────────────────────────
    grid_tmp = None
    if args.grid:
        grid_specs = []
        for spec in args.grid:
            key, _, vals_str = spec.partition('=')
            grid_specs.append((key.strip(), expand_grid_values(vals_str)))

        n_orig = len(rows)
        n_combos = 1
        for _, vals in grid_specs:
            n_combos *= len(vals)

        headers, rows = expand_grid(headers, rows, grid_specs)
        print(f"Grid expansion: {n_combos} combo(s) × {n_orig} row(s) = {len(rows)} jobs")

        grid_tmp = Path(f'.sarray_grid_{os.getpid()}.tsv')
        write_tsv(grid_tmp, headers, rows, sep)
        params_path = str(grid_tmp)

    # ── Line selection → remap to sequential array ───────────────────────────
    lines_tmp = None
    if args.lines:
        line_nums = expand_line_spec(args.lines)
        valid = [i for i in line_nums if 1 <= i <= len(rows)]
        if len(valid) != len(line_nums):
            print(
                f"Warning: {len(line_nums) - len(valid)} line number(s) out of range "
                f"(file has {len(rows)} rows)",
                file=sys.stderr,
            )
        rows = [rows[i - 1] for i in valid]
        lines_tmp = Path(f'.sarray_lines_{os.getpid()}.tsv')
        write_tsv(lines_tmp, headers, rows, sep)
        params_path = str(lines_tmp)

    n = len(rows)
    array_spec = f'1-{n}'
    max_parallel_str = f'%{args.max_parallel}' if args.max_parallel else ''

    def _cleanup_tmps():
        if grid_tmp:
            grid_tmp.unlink(missing_ok=True)
        if lines_tmp:
            lines_tmp.unlink(missing_ok=True)

    # Check against SLURM's MaxArraySize
    try:
        import subprocess as _sp
        _out = _sp.check_output(['scontrol', 'show', 'config'], text=True, stderr=_sp.DEVNULL)
        for _line in _out.splitlines():
            if 'MaxArraySize' in _line:
                _max = int(_line.split('=')[1].strip())
                if n > _max:
                    batches = []
                    lo = 1
                    while lo <= n:
                        hi = min(lo + _max - 1, n)
                        batches.append(f'--lines={lo}-{hi}')
                        lo = hi + 1
                    batch_cmds = '\n  '.join(batches)
                    print(
                        f"Error: {n} jobs exceeds SLURM MaxArraySize={_max}.\n"
                        f"Submit in {len(batches)} batches:\n  {batch_cmds}",
                        file=sys.stderr,
                    )
                    _cleanup_tmps()
                    sys.exit(1)
                break
    except Exception:
        pass

    # ── Argument validation ───────────────────────────────────────────────────
    accepted_args = get_script_accepted_args(args.script)
    if accepted_args is not None:
        unknown = find_unknown_args(headers, fixed_args, accepted_args)
        if unknown:
            print(
                f"Error: the following arguments are not accepted by '{args.script}':",
                file=sys.stderr,
            )
            for u in unknown:
                print(f"  {u}", file=sys.stderr)
            _cleanup_tmps()
            sys.exit(1)

    # ── Dry-run ──────────────────────────────────────────────────────────────
    if args.dry_run:
        script_defaults = get_script_arg_defaults(args.script)
        sep = '-' * 47
        print(f'[Dry-run] {n} jobs would be generated:')
        for row in rows:
            placeholder_dict = build_placeholder_dict(
                row, headers, fixed_args, script_defaults=script_defaults
            )
            cli_args = row_to_args(row, headers, placeholder_dict=placeholder_dict)
            resolved_fixed = resolve_arglist(fixed_args, placeholder_dict)
            print(sep)
            print('python', args.script, *cli_args, *resolved_fixed)
        print(sep)
        _cleanup_tmps()
        return

    # ── Job name: explicit --job-name, else the older experiment_name-column ──
    # convention (kept for backward compatibility with existing callers).
    job_name = (args.job_name or '').strip()
    if not job_name and not args.log_prefix and 'experiment_name' in headers:
        first = expand_line_spec(array_spec)[0] - 1
        job_name = (rows[first].get('experiment_name') or '').strip()

    # ── Confirmation prompt ──────────────────────────────────────────────────
    if not args.yes:
        n_selected = len(expand_line_spec(array_spec))
        gpu_summary = ''
        if args.gpus:
            gpu_summary = f", {args.gpus}× {args.gpu_type or 'GPU'}"
        print(f"\n  Script  : {args.script}")
        print(f"  Params  : {params_path}")
        if job_name:
            print(f"  Job name: {job_name}")
        print(f"  Jobs    : {n_selected}  (array: {array_spec})")
        print(f"  Resources: {args.time}, {args.mem} RAM, {args.cpus} CPUs{gpu_summary}")
        if args.dependency:
            print(f"  Dependency: {args.dependency}")
        if fixed_args:
            print(f"  Fixed   : {' '.join(fixed_args)}")
        print()
        try:
            answer = input("Submit? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            if grid_tmp:
                grid_tmp.unlink(missing_ok=True)
            return
        if answer not in ('y', 'yes'):
            print("Aborted.")
            _cleanup_tmps()
            return

    # ── sbatch ───────────────────────────────────────────────────────────────
    log_pattern = build_log_pattern(args.log_dir, args.log_prefix, job_name)

    gpu_args = []
    if args.gpus:
        gres = (
            f"gpu:{args.gpu_type}:{args.gpus}" if args.gpu_type
            else f"gpu:{args.gpus}"
        )
        gpu_args = [f'--gres={gres}']

    awk_sep = awk_sep_for(sep)
    fixed_args_str = ' '.join(fixed_args)

    sbatch_cmd = [
        'sbatch',
        f'--output={log_pattern}',
        *([ f'--job-name={job_name}' ] if job_name else []),
        *([ f'--dependency={args.dependency}' ] if args.dependency else []),
        f'--array={array_spec}{max_parallel_str}',
        f'--time={args.time}',
        f'--mem={args.mem}',
        '-c', args.cpus,
        *gpu_args,
        (
            f'--export=ALL'
            f',SCRIPT={args.script}'
            f',PARAMS_FILE={params_path}'
            f',SEP={sep}'
            f',AWK_SEP={awk_sep}'
            f',FIXED_ARGS={fixed_args_str}'
        ),
    ]

    result = subprocess.run(sbatch_cmd, input=_JOB_SCRIPT.encode())

    if result.returncode == 0:
        if lines_tmp:
            print(f"Note: {lines_tmp} can be removed once all array tasks complete.")
        if grid_tmp:
            print(f"Note: {grid_tmp} can be removed once all array tasks complete.")
    else:
        _cleanup_tmps()

    sys.exit(result.returncode)


if __name__ == '__main__':
    main()
