"""The get step: its command line, logging, and the step-by-step run.

The flags are defined once, in add_arguments(), and used by both
`python main.py get` and `python -m get_data`, so the two accept exactly the same
command line.

Two data paths share the same prompts, flags and logging.  CSV is the default;
JSON is used when the local file is a .json, when the Kaggle dataset has no CSV
at all, or when `json` is given as the format.

  CSV   games.csv  -> header fix -> tidy names -> sanity check -> games_raw
  JSON  games.json -> sanity check + jsonb landing table games_json
                   -> optional wide tables in schema staging (games, game_tags, ...)
"""

from __future__ import annotations

import argparse
import logging
import shutil
from pathlib import Path

from . import __version__, json_load, paths
from .kaggle_download import (
    _make_api,
    clear_tmp,
    download_dataset_file,
    list_dataset_files,
    parse_dataset_ref,
    plain_file_name,
)
from .prompts import PromptError, ask_text, ask_yes_no
from .sql_runner import add_behaviour_args, add_db_args, guarded, open_engine, start

log = logging.getLogger("get_data")

DATA_ROOT = paths.DATA_ROOT  # the clone, or the user's data folder when installed
TMP_DIR = paths.TMP_DIR
CONFIG_PATH = paths.CONFIG_PATH
DEFAULT_DATASET = "fronkongames/steam-games-dataset"
PREFERRED_FILE = {"csv": "games.csv", "json": "games.json"}
DEFAULT_TABLE = {"csv": "games_raw", "json": json_load.LANDING_TABLE}

FORMATS = ["csv", "json"]
DESCRIPTION = "Load the Kaggle Steam games dataset into PostgreSQL."
EPILOG = f"""\
examples (python main.py get takes exactly the same):
  python -m get_data                              ask for everything interactively
  python -m get_data csv -k {DEFAULT_DATASET} -U me -d steam
  python -m get_data json -l tmp/games.json -y    local file, yes to every y/n question
  python -m get_data json                         the dataset's JSON file instead of its CSV
  python -m get_data --dry-run                    download and check only, no database
  python -m get_data --normalise-only             rebuild staging from {DEFAULT_TABLE["json"]}

The password is never a flag. Set PGPASSWORD to skip the prompt.
Connection settings can be saved to {CONFIG_PATH.name}; delete it to forget them.
"""


# --- command line ----------------------------------------------------------------


def usage(prog: str, manual: bool = False) -> str:
    """The usage line in the documented order: what, where from, where to, place, behaviour.

    argparse would list the format word last, so the line is written out by hand.
    """
    indent = " " * (len("usage: ") + len(prog) + 1)
    lines = [
        f"{prog} [-h]{' [-m]' if manual else ''} [{{csv,json}}]",
        "[-k OWNER/NAME | -l FILE] [-f NAME]",
        "[-U USER] [-d DATABASE] [-H HOST] [-p PORT]",
        "[--table TABLE] [--normalise-only]",
        "[-y] [-v] [--log-dir LOG_DIR] [--dry-run]",
    ]
    return ("\n" + indent).join(lines)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """The get flags, in order: what, where from, where to, place, behaviour.

    The only definition of the loader's command line: main.py uses it for
    `python main.py get`, and main() below for `python -m get_data`.
    """
    what = parser.add_argument_group("what")
    what.add_argument(
        "what",
        nargs="?",
        choices=FORMATS,
        help="data format (default: csv, or json when the file is "
        ".json or the dataset has no CSV)",
    )

    source = parser.add_argument_group("where from (asked when neither is given)")
    one = source.add_mutually_exclusive_group()
    one.add_argument(
        "-k",
        "--kaggle",
        metavar="OWNER/NAME",
        help=f"Kaggle dataset, e.g. {DEFAULT_DATASET}",
    )
    one.add_argument(
        "-l",
        "--local",
        dest="local_file",
        type=Path,
        metavar="FILE",
        help="local .csv or .json file instead of a download",
    )
    source.add_argument(
        "-f",
        "--file",
        metavar="NAME",
        help="exact file to take from the Kaggle dataset",
    )

    add_db_args(parser, "where to (flag > saved config > prompt)")

    place = parser.add_argument_group("place")
    place.add_argument(
        "--table",
        help=f"target table (default: {DEFAULT_TABLE['csv']} for CSV, "
        f"{DEFAULT_TABLE['json']} for JSON)",
    )
    place.add_argument(
        "--normalise-only",
        action="store_true",
        help="skip loading; rebuild the tables in schema staging from the "
        "existing JSON landing table",
    )

    behaviour = add_behaviour_args(parser)
    behaviour.add_argument(
        "--dry-run",
        action="store_true",
        help="get, fix and check the data, but do not touch the database",
    )


def build_parser() -> argparse.ArgumentParser:
    """The parser of `python -m get_data`: the same flags as `python main.py get`."""
    parser = argparse.ArgumentParser(
        prog="python -m get_data",
        usage=usage("python -m get_data"),
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_arguments(parser)
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    return parser


# --- data source ---------------------------------------------------------------

SOURCE_QUESTION = "Kaggle dataset (owner/name or URL) or path to a local CSV/JSON file"


def classify_source(text: str) -> tuple[str, str | Path]:
    """Tell a local file from a Kaggle dataset: ('local', Path) or ('kaggle', 'owner/name')."""
    text = text.strip().strip('"').strip("'")
    if text.lower().endswith((".csv", ".json")) or Path(text).is_file():
        return "local", Path(text)
    return "kaggle", parse_dataset_ref(text)


def step_get_file(args) -> Path:
    """Resolve the data source to a local file, downloading into tmp/ if needed."""
    if args.local_file:
        path = args.local_file
    elif args.kaggle:
        path = _from_kaggle(parse_dataset_ref(args.kaggle), args)
    else:
        kind, value = classify_source(
            ask_text(
                SOURCE_QUESTION,
                default=DEFAULT_DATASET,
                flag_hint="--kaggle or --local",
            )
        )
        path = value if kind == "local" else _from_kaggle(value, args)

    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    if args.what and data_format(path) != args.what:
        raise ValueError(
            f"Asked for {args.what.upper()}, but {path.name} is a "
            f"{data_format(path).upper()} file"
        )
    log.info("Using %s (%.1f MB)", path, path.stat().st_size / 1e6)
    return path


def _choose_kaggle_file(files: list[tuple[str, int]], args) -> str:
    """Pick the file to download: --file, else the requested format, else CSV, else JSON."""
    names = [n for n, _ in files]
    listing = ", ".join(f"{n} ({b / 1e6:.0f} MB)" for n, b in files)
    log.info("Dataset files: %s", listing)
    if args.file:
        if args.file not in names:
            raise FileNotFoundError(
                f"{args.file} is not in the dataset. Available: {', '.join(names)}"
            )
        return args.file

    by_fmt = {
        fmt: [n for n in names if n.lower().endswith("." + fmt)]
        for fmt in ("csv", "json")
    }
    if args.what:
        fmt = args.what
        if not by_fmt[fmt]:
            raise FileNotFoundError(
                f"{fmt.upper()} requested, but the dataset has no "
                f".{fmt} file. Available: {', '.join(names)}"
            )
    elif by_fmt["csv"]:
        fmt = "csv"
    elif by_fmt["json"]:
        fmt = "json"
        log.info("The dataset has no CSV file; using its JSON file")
    else:
        raise FileNotFoundError(
            f"The dataset has neither a CSV nor a JSON file. Available: {', '.join(names)}"
        )

    candidates = by_fmt[fmt]
    if PREFERRED_FILE[fmt] in candidates or len(candidates) == 1:
        return (
            PREFERRED_FILE[fmt] if PREFERRED_FILE[fmt] in candidates else candidates[0]
        )
    return ask_text(
        f"Several {fmt.upper()} files; which one? ({', '.join(candidates)})",
        default=candidates[0],
        flag_hint="--file",
    )


LARGE_DOWNLOAD = 100_000_000  # bytes: a bigger file is announced with its size and confirmed


def size_text(size: float) -> str:
    """A byte count conversion: 1.0 GB, 401 MB."""
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"


def confirm_download(file_name: str, size: int) -> None:
    """Before a large download, warn with its size and the free space, then ask.

    -y answers yes, so an unattended run (docker compose up) still logs the warning.
    No stops the run before anything is downloaded.
    """
    if size < LARGE_DOWNLOAD:
        return
    folder = next(p for p in (TMP_DIR, *TMP_DIR.parents) if p.exists())
    free = shutil.disk_usage(folder).free
    log.warning("%s is %s: the download can take several minutes. Free space in %s: %s",
                file_name, size_text(size), TMP_DIR, size_text(free))
    if free < size:
        log.warning("That is less than %s needs. Free some space first", file_name)
    if not ask_yes_no(f"Download {file_name} ({size_text(size)}) from Kaggle?"):
        raise RuntimeError(f"Download of {file_name} cancelled; nothing was downloaded")


def _from_kaggle(dataset: str, args) -> Path:
    api = _make_api()  # one authenticated client for listing and download
    files = list_dataset_files(dataset, api)
    file_name = plain_file_name(_choose_kaggle_file(files, args))
    target = TMP_DIR / file_name
    if target.is_file() and ask_yes_no(
        f"{target.relative_to(DATA_ROOT)} is left over from an earlier run. "
        "Reuse it instead of downloading?"
    ):
        return target
    confirm_download(file_name, dict(files).get(file_name, 0))
    return download_dataset_file(dataset, file_name, TMP_DIR, api)


def data_format(path: Path) -> str:
    """The data format of a file, by its extension: json for .json, csv otherwise."""
    return "json" if path.suffix.lower() == ".json" else "csv"


# --- shared steps --------------------------------------------------------------


def connect(args):
    """The shared connection (up to three password attempts), offering to save the
    settings afterwards.  The caller disposes the engine."""
    return open_engine(args, offer_save=True)


def step_cleanup(used: Path | None) -> None:
    """Offer to clear tmp/ only when this run worked from a file inside it."""
    if used is None or not used.resolve().is_relative_to(TMP_DIR.resolve()):
        return
    if not TMP_DIR.is_dir() or not any(TMP_DIR.iterdir()):
        return
    size_mb = sum(f.stat().st_size for f in TMP_DIR.rglob("*") if f.is_file()) / 1e6
    if ask_yes_no(f"Delete the downloaded files in tmp/ ({size_mb:.1f} MB)?"):
        clear_tmp(TMP_DIR, DATA_ROOT)
    else:
        log.info("Kept tmp/ (it is git-ignored and will be offered for reuse next run)")


# --- CSV steps -----------------------------------------------------------------
# transform imports pandas, which takes most of a second to load; it is imported in
# these steps only, so `python main.py --help` and the other parts start instantly.
# pylint: disable=import-outside-toplevel


def step_fix_header(csv_path: Path):
    """Read the CSV, offering to repair the shifted 'DiscountDLC count' header first."""
    from . import transform

    columns = transform.read_header(csv_path)
    if not transform.header_is_shifted(columns):
        log.info("Header check: no shifted header found, reading the file as is")
        return transform.read_csv(csv_path)

    log.warning(
        "Header check: '%s' is two names glued together, so every column after it "
        "is shifted",
        transform.GLUED_HEADER,
    )
    if ask_yes_no(f"Fix the header by splitting it into {transform.SPLIT_HEADER}?"):
        df = transform.read_csv(csv_path, names=transform.fix_shifted_header(columns))
        log.info("Header fixed")
        return df

    log.warning("Header left as is. The sanity check will most likely stop the run")
    return transform.read_csv(csv_path)


def step_tidy_columns(df):
    """Offer snake_case column names, show the shape before and after, then confirm."""
    if not ask_yes_no(
        "Tidy column names to snake_case (e.g. 'Estimated owners' -> estimated_owners)?"
    ):
        log.info("Keeping the original column names")
        return df

    from . import transform

    log.info("Shape before tidying: %s", df.shape)
    tidied, changes = transform.tidy_column_names(df)
    log.info("Shape after tidying:  %s", tidied.shape)
    if not changes:
        log.info("All column names are already tidy")
        return df

    log.info("%d of %d column names would change:", len(changes), df.shape[1])
    width = max(len(old) for old, _ in changes)
    for old, new in changes:
        log.info("  %-*s -> %s", width, old, new)

    if ask_yes_no("Apply these column name changes?"):
        log.info("Column names updated")
        return tidied
    log.info("Changes discarded, keeping the original column names")
    return df


def step_sanity_check(df) -> str:
    """Stop on a broken file; log what passed; return the appid column's name."""
    from . import transform

    summary = transform.sanity_check(df)
    blanks = summary["blank_discounts"]
    log.info(
        "Sanity check passed: %d rows x %d columns, every appid is numeric and unique, "
        "every discount is within 0-100%s",
        summary["rows"],
        summary["columns"],
        f" ({blanks} blank)" if blanks else "",
    )
    return summary["appid_column"]


def run_csv(csv_path: Path, table: str, engine) -> None:
    """Repair, tidy and check the CSV, then upload it; engine is None on a dry run."""
    from .db import upload_with_primary_key  # pylint: disable=import-outside-toplevel

    df = step_fix_header(csv_path)
    df = step_tidy_columns(df)
    pk_column = step_sanity_check(df)
    if engine is None:
        log.info("Dry run: skipping the database upload")
        return
    upload_with_primary_key(df, engine, table, pk_column)


# --- JSON steps ----------------------------------------------------------------


def step_normalise(engine, landing_table: str) -> None:
    """Offer to rebuild the staging tables, then to drop their old copies in public."""
    schema = json_load.STAGING_SCHEMA
    if not ask_yes_no(
        f"Build the {len(json_load.NORMALISED_TABLES)} wide tables in schema "
        f"{schema} (games, game_tags, ...) from {landing_table}? Existing "
        f"tables in {schema} are replaced."
    ):
        log.info(
            "Staging tables not built. Rerun with --normalise-only to build them later"
        )
        return
    json_load.normalise(engine, landing_table)

    legacy = json_load.legacy_tables(engine)
    if not legacy:
        return
    old = json_load.LEGACY_SCHEMA
    log.info("Earlier versions built the same tables in %s: %s", old, ", ".join(legacy))
    if ask_yes_no(
        f"Drop these old copies from {old}? They are now in {schema}.", default=False
    ):
        json_load.drop_legacy(engine, legacy)
    else:
        log.info("Kept the old copies in %s", old)


def run_json(json_path: Path, table: str, engine) -> None:
    """Check and load the JSON, then offer the staging tables; engine is None on a dry run."""
    if engine is None:
        inv = json_load.scan(json_path)
        inv.log_summary()
        log.info("Dry run: skipping the database upload")
        return
    # sanity check and landing load happen in one pass; any failure rolls everything back
    inv = json_load.load_landing(json_path, engine, table)
    inv.log_summary()
    step_normalise(engine, table)


def run_normalise_only(args) -> None:
    """Rebuild schema staging from the JSON landing table already loaded."""
    table = args.table or DEFAULT_TABLE["json"]
    if args.dry_run:
        log.info("Dry run with --normalise-only: nothing to do")
        return
    engine = connect(args)
    try:
        step_normalise(engine, table)
    finally:
        engine.dispose()


# --- main --------------------------------------------------------------------


def run(args, state: dict) -> None:
    """Get the file, then load it as CSV or JSON."""
    if args.normalise_only:
        run_normalise_only(args)
        return

    # Connect first, except on a dry run: a wrong password or a dead tunnel then shows
    # up before minutes of downloading and repairing a 400 MB file, not after them.
    engine = None if args.dry_run else connect(args)
    try:
        path = step_get_file(args)
        state["used"] = path  # cleanup looks at this, even if a later step fails
        fmt = data_format(path)
        table = args.table or DEFAULT_TABLE[fmt]
        log.info("Format: %s -> table %s", fmt.upper(), table)
        if fmt == "json":
            run_json(path, table, engine)
        else:
            run_csv(path, table, engine)
    finally:
        if engine is not None:
            engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Entry point of ``python -m get_data``."""
    return run_cli(build_parser().parse_args(argv))


def run_cli(args) -> int:
    """Run the loader with parsed arguments, from `python -m get_data` or main.py.

    ``args.what`` is 'csv', 'json' or None (CSV unless the file or dataset is JSON only).
    """
    start(args)
    log.debug("get_data %s started with %s", __version__, vars(args))

    state: dict = {"used": None}

    def work():
        run(args, state)
        log.info("Done")

    # unlike the other steps, the loader connects only when it reaches the upload
    exit_code = guarded(work, log, args.log_dir)
    if exit_code == 130:
        return exit_code  # interrupted: skip the cleanup question; files stay for reuse
    try:
        step_cleanup(state["used"])
    except (PromptError, KeyboardInterrupt):
        pass
    return exit_code
