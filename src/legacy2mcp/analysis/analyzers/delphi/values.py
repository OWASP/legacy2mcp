"""Which texts a variable or property can hold at each point of a routine, for `body.py`.

Two branches that set different SQL leave two texts, and the worse one counts.
What isn't known is `GAP`, never left out.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Callable, Iterable
from functools import lru_cache

from legacy2mcp.analysis.analyzers.vb6.body import sql_text
from legacy2mcp.analysis.analyzers.vb6.values import GAP

Texts = tuple[str, ...]

NOTHING_KNOWN: Texts = (GAP,)
EMPTY: Texts = ("",)
MAX_TEXTS = 16
MAX_CHARS = 8_000
_MAX_WAYS = 256
MAX_WORK = 4_000_000  # characters put together for one routine; past it, nothing is known any more
_MARK = re.compile("\x01(\\d+)(?:\\.(\\w+))?\x02")
_NOT_READ_YET = re.compile("\x03[^\x03]*\x03")
_FORMAT = re.compile(r"%(?:(\d{1,3}):)?-?(?:\d{1,4}|(\*))?(\.(?:\d+|\*))?([a-zA-Z%])")
# A table function or, in Firebird and InterBase, a procedure that is selected from: it can write
_SELECTED_PROCEDURE = re.compile(r"\b(?:from|join)\s+(?:(?:\w+|\"[^\"]*\")\s*\.\s*)*(\w+|\"[^\"]*\")\s*\(", re.I)
_HARMLESS_SOURCE = frozenset(
    "select unnest table generate_series openjson openxml string_split json_table xmltable values lateral json_each json_tree"
    " json_array_elements jsonb_array_elements containstable freetexttable pragma_table_info pragma_index_list"
    " pragma_index_info".split()
)
# A function in a query can write, in PostgreSQL for one. These are known not to, and `dbo.` functions of SQL Server can't.
_NAME = r'(?:[\w$#]+|"[^"]*"|\[[^\[\]]*\]|`[^`]*`)'
_FUNCTION = re.compile(rf"(?<![\w.\"\]`$#@:])({_NAME}(?:\s?\.\s?{_NAME}){{0,4}})\s*\(")
# `with a (x) as (...)`: the names of columns, not a call. So is what comes after `as` or a closing bracket.
_COLUMNS = re.compile(r"[\w\s,\"\[\]`]{0,2000}\)\s*as\s*(?:not\s+)?(?:materialized\s*)?\(", re.I)
_AFTER_ALIAS = re.compile(r"(?:\bas\s|\))\s*$", re.I)
# In any other schema, or package, a function of the same name is the application's own: `audit.log(id)`
_DATABASE_SCHEMAS = frozenset("pg_catalog information_schema sys system sysibm sysfun mysql dbms_lob utl_raw".split())
_HARMLESS_FUNCTIONS = frozenset(
    # words of the language that can stand before a bracket
    "select distinct all top from where and or not in exists any some as on using join apply over partition by order group having union except"
    " intersect minus case when then else end between like is null values with recursive within filter escape limit offset fetch first skip rows"
    " set if while return returning begin declare interval key index force use ignore option nolock containing starting similar sets cube rollup"
    # types
    " char varchar nchar nvarchar varchar2 nvarchar2 character varying decimal numeric number float real double int integer bigint smallint tinyint"
    " datetime datetime2 datetimeoffset time timestamp date binary varbinary bit text string signed unsigned"
    # functions of the common databases that only calculate or read
    " count count_big sum avg min max total stddev stdev stdevp stddev_pop stddev_samp var varp variance var_pop var_samp median list listagg string_agg"
    " group_concat array_agg json_agg jsonb_agg row_number rank dense_rank ntile lag lead first_value last_value nth_value percent_rank cume_dist"
    " percentile_cont percentile_disc grouping coalesce nullif isnull ifnull nvl nvl2 iif decode choose greatest least cast try_cast convert"
    " try_convert parse try_parse abs ceil ceiling floor round trunc truncate mod power pow sqrt exp ln log log10 log2 sign sin cos tan asin acos atan"
    " atan2 atn2 cot pi degrees radians rand random square cbrt div bin hex unhex oct conv bin_and bin_or bin_xor bin_not bin_shl bin_shr"
    " upper lower ucase lcase initcap trim ltrim rtrim btrim substr substring substring_index left right mid replace stuff reverse replicate"
    " repeat space lpad rpad padleft padright concat concat_ws length len char_length character_length octet_length bit_length datalength instr"
    " locate position charindex patindex strpos split_part ascii ascii_char ascii_val chr unicode quotename quote soundex difference translate"
    " overlay format formatmessage str str_to_date date_format to_char to_date to_number to_timestamp regexp_replace regexp_substr regexp_like"
    " regexp_matches regexp_instr regexp_count like glob match against find_in_set field elt printf typeof md5 sha1 sha2 sha256 crc32 hash"
    " hashbytes checksum binary_checksum now getdate getutcdate sysdatetime sysutcdatetime sysdatetimeoffset curdate curtime current_date"
    " current_time current_timestamp localtime localtimestamp utc_timestamp utc_date sysdate dateadd datediff datediff_big datepart datename"
    " datefromparts datetimefromparts timefromparts date_add date_sub date_part date_trunc adddate subdate addtime subtime timediff"
    " timestampdiff timestampadd timestamp_diff months_between add_months last_day next_day eomonth extract year month day hour minute second"
    " microsecond millisecond quarter week weekday weekofyear dayofweek dayofyear dayofmonth dayname monthname yearweek julianday strftime unixepoch"
    " from_unixtime unix_timestamp to_days from_days makedate maketime time_format time_to_sec sec_to_time get_format age make_date"
    " isdate isnumeric isjson json_value json_query json_extract json_object json_array json_unquote json_type json_valid json_length uuid newid"
    " newsequentialid gen_uuid char_to_uuid uuid_to_char user_name suser_name suser_sname original_login db_name db_id object_id object_name"
    " schema_name schema_id col_name col_length columnproperty objectproperty type_name type_id host_name app_name serverproperty"
    " databasepropertyex current_user session_user system_user user database schema version ident_current ident_seed ident_incr scope_identity"
    " last_insert_id last_insert_rowid lastval currval changes total_changes rowcount_big found_rows row_count connection_id error_message"
    " error_number pg_get_serial_sequence pg_table_size pg_relation_size pg_total_relation_size pg_database_size pg_size_pretty to_regclass"
    " rdb$get_context to_json to_jsonb row_to_json row array array_length array_to_string string_to_array unnest generate_series"
    " st_x st_y st_distance contains containstable freetext freetexttable openjson openxml string_split json_table xmltable json_each"
    " json_tree json_array_elements jsonb_array_elements lateral table collate pivot unpivot changetable pragma_table_info pragma_index_list pragma_index_info compress decompress".split()
)
_MACRO = re.compile(r"[!&]\w|\{\s*(?:if|iif)\b", re.I)
_DELETES = re.compile(r"\b(?:delete|drop|truncate)\b", re.I)
_WRITES = re.compile(r"\b(?:insert|update|merge|replace|create|alter|exec|execute|call|into)\b", re.I)
_ENDS_AT_SOURCE = re.compile(r"(?:\b(?:from|join|into|exec|call)|[,(])\s*$", re.I)
# What a script says before its query: `USE Shop; DECLARE @Id AS INTEGER; SET @Id = :ID;`. A comment `/*! */` is run by MySQL.
_BEFORE_QUERY = re.compile(
    r"\s+|--[^\n]*(?:\n|$)|/\*(?!!)(?:[^*]|\*(?!/))*\*/"
    r"|use\s+(?:\[\w+\]|\w+)(?:\s*;|(?=\s))"
    r"|declare\s+@\w+\s+(?:as\s+)?(?!table\b|cursor\b)\w+(?:\s*\([\d, ]+\))?\s*;"
    r"|set\s+@\w+\s*=\s*(?::\w+|\d+|null|'[^']*')\s*;"
    r"|set\s+nocount\s+(?:on|off)(?:\s*;|(?=\s))",
    re.I,
)
_TEXT_OR_COMMENT = re.compile(
    r"'[^']*'|\"[^\"]*\"|`[^`]*`|(?<![\w\]])(?<!array\s)\[[^\[\]]*\]|--[^\n]*|/\*(?!!).*?(?:\*/|$)", re.S | re.I
)
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


def union(*lists: Iterable[str]) -> Texts:
    merged = tuple(dict.fromkeys(text for texts in lists for text in texts))
    if len(merged) <= MAX_TEXTS:
        return merged
    # One more query like the others tells nothing new. Of the rest, a text that deletes is worth the most.
    others = sorted((text for text in merged if _weight(text)), key=_weight)
    if len(others) >= MAX_TEXTS:
        return (*others[1 - MAX_TEXTS:], GAP)
    return (*others, *[text for text in merged if not _weight(text)][:MAX_TEXTS - len(others)])


@lru_cache(maxsize=8192)
def _weight(text: str) -> int:
    if _DELETES.search(text):
        return 3
    if _WRITES.search(text):
        return 2
    return 0 if classify(unmarked(text), True)[0] == "read" and not _ENDS_AT_SOURCE.search(text[-80:]) else 1


def mark(position: int, slot: str = "") -> str:
    """Stands for the text of a parameter, or of a property of the object it holds."""
    return f"\x01{position}.{slot}\x02" if slot else f"\x01{position}\x02"


def marks(text: str) -> bool:
    return "\x01" in text


def not_read_yet(key: str) -> str:
    """In the first pass: whatever the other routines store under this key."""
    return f"\x03{key}\x03"


def read(text: str) -> str:
    return _NOT_READ_YET.sub(GAP, text) if "\x03" in text else text


def unmarked(text: str) -> str:
    return read(_MARK.sub(GAP, text) if "\x01" in text else text)


def fill(texts: Texts, given: Callable[[int, str], Texts]) -> Texts:
    """Put what a caller passes in the place of the parameters."""
    found: list[str] = []
    for text in texts:
        if "\x01" not in text:
            found.append(text)
            continue
        pieces: list[Texts] = []
        at = 0
        for match in _MARK.finditer(text):
            pieces += [(text[at:match.start()],), given(int(match[1]), match[2] or "")]
            at = match.end()
        found += join([*pieces, (text[at:],)])
    return union(found)


def join(pieces: list[Texts]) -> Texts:
    """Every way to put the pieces after each other."""
    count = math.prod(len(texts) for texts in pieces)
    found = (short("".join(combination)) for combination in itertools.islice(itertools.product(*pieces), _MAX_WAYS))
    return union(found, NOTHING_KNOWN if count > _MAX_WAYS else ())


def short(text: str) -> str:
    """A very long text is cut only when what is left already shows the write."""
    if len(text) <= MAX_CHARS:
        return text
    text = text[:MAX_CHARS]
    return text if classify(unmarked(text))[0] == "write" else GAP


def _cut(text: str, length: str) -> str:
    """`%.3s`. Where a text with a part that isn't known ends up being cut can't be seen."""
    if length == "?" or GAP in text or marks(text):
        return GAP
    return text[:int(length)]


def format_text(pattern: Texts, arguments: list[Texts] | None) -> Texts:
    """`Format('delete from %s', [Table])`."""
    found: list[str] = []
    for text in pattern:
        if "%" in _FORMAT.sub("", text):  # not a pattern `Format` takes
            found.append(GAP)
            continue
        pieces: list[Texts] = []
        at = following = 0
        for match in _FORMAT.finditer(text):
            pieces.append((text[at:match.start()],))
            at = match.end()
            if match[4] == "%":
                pieces.append(("%",))
                continue
            position = int(match[1]) if match[1] else following
            length = match[3][1:] if match[3] else ""
            if match[2]:  # `%*s`: the width is an argument of its own, and only adds spaces
                position += 1
            if length == "*":  # `%.*s`: so is the length the text is cut to
                given = arguments[position] if arguments is not None and position < len(arguments) else NOTHING_KNOWN
                length = given[0] if len(given) == 1 and given[0].isdecimal() and len(given[0]) < 6 else "?"
                position += 1
            following = position + 1
            if arguments is None or position >= len(arguments) or match[4] not in "sS":
                pieces.append(NOTHING_KNOWN)
            elif not length:
                pieces.append(arguments[position])
            else:
                pieces.append(tuple(_cut(given, length) for given in arguments[position]))
        found += join([*pieces, (text[at:],)])
    return union(found)


def replace_text(texts: Texts, old: Texts, new: Texts) -> Texts:
    if len(old) != 1 or not old[0] or GAP in old[0] or marks(old[0]):
        return NOTHING_KNOWN
    pattern = re.compile(re.escape(old[0]), re.I)
    return union(short(pattern.sub(lambda _: value, text)) for text in texts for value in new)


@lru_cache(maxsize=8192)
def classify(text: str, macros: bool = False) -> tuple[str, str, str]:
    """(op, table, verb) of an SQL text. What can't be seen is unknown, also a macro and a selected procedure."""
    at = 0
    while found := _BEFORE_QUERY.match(text, at):
        at = found.end()
    op, detail, verb = sql_text(text[at:] or text, False)
    if verb == "saved query":
        verb = "stored procedure"
    if op != "read":
        return op, detail, verb
    if macros and _MACRO.search(_QUOTED.sub("''", text)):
        return "unknown", "", ""
    for match in _SELECTED_PROCEDURE.finditer(_QUOTED.sub("''", text) if "'" in text else text):
        name = match[1].strip('"')
        if name.lower() not in _HARMLESS_SOURCE:
            return "unknown", "" if GAP in name else name, "stored procedure"
    if name := _unknown_function(text[at:]):
        return "unknown", "" if GAP in name else name, "stored procedure"
    return op, detail, verb


def _without_texts(found: re.Match[str]) -> str:
    text = found[0]
    return "''" if text[0] == "'" else " " if text[0] in "-/" else text.replace("(", " ")


def _unknown_function(text: str) -> str:
    """The first function in a query that isn't known to be harmless."""
    if "\\'" not in text and "$$" not in text:  # with those it isn't sure where a text ends, so all of it is looked at
        text = _TEXT_OR_COMMENT.sub(_without_texts, text)
    for match in _FUNCTION.finditer(text):
        name = re.sub(r"\s", "", match[1])
        schema, _, last = name.lower().rpartition(".")
        known = last.strip('"[]`') in _HARMLESS_FUNCTIONS and (not schema or schema.strip('"[]`') in _DATABASE_SCHEMAS)
        if known or re.match(r"\[?dbo\]?\.", name, re.I):
            continue
        if not _AFTER_ALIAS.search(text[max(0, match.start() - 20):match.start()]) and not _COLUMNS.match(text, match.end()):
            return name.strip('"[]`')
    return ""


class State:
    """What is known at one point: `id|slot` -> texts, and `@id` -> the objects a variable stands for."""

    def __init__(self, initial: Callable[[str], Texts]):
        self.now: dict[str, Texts] = {}
        self.initial = initial
        self.traces: list[dict[str, Texts]] = []  # everything stored since a `try` or a loop began

    def get(self, key: str) -> Texts:
        found = self.now.get(key)
        return self.initial(key) if found is None else found

    def set(self, key: str, texts: Texts) -> None:
        self.now[key] = texts
        for trace in self.traces:
            trace[key] = union(trace.get(key, ()), texts)

    def copy(self) -> dict[str, Texts]:
        return dict(self.now)

    def merge(self, states: list[dict[str, Texts]]) -> None:
        """Go on after branches that ended in these states."""
        if len(states) == 1:
            self.now = states[0]
            return
        merged = dict(states[0])
        # Only what differs: comparing whole states key by key takes long in a routine with many branches.
        changed = dict.fromkeys(key for state in states[1:] for key, _ in state.items() ^ merged.items())
        for key in changed:
            values = [state.get(key) for state in states]
            merged[key] = union(*(self.initial(key) if v is None else v for v in values))
        self.now = merged
